import asyncio
import pathlib
import sys

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).parent))
from sim import SimBus, default_motors  # noqa: E402

import sdn  # noqa: E402
from bus import SdnBus, SdnNack, SdnTimeout  # noqa: E402
from sdn import Frame, Msg, MoveTo  # noqa: E402


def test_address_order_matches_somfy_guide():
    # Guide: NodeID 05:04:03 -> 00:01:02 is sent as 03 04 05 02 01 00 (before inversion)
    f = Frame(msg=Msg.GET_NODE_ADDR, src=sdn.parse_address("05:04:03"), dest=sdn.parse_address("00.01.02"))
    wire = sdn.encode(f)
    logical = bytes(0xFF - b for b in wire[:-2])
    assert logical[3:9] == bytes.fromhex("030405020100")


def test_encode_moveto_ip_exact_bytes():
    f = Frame(
        msg=Msg.CTRL_MOVETO,
        src=b"\x00\x00\x01",
        dest=sdn.parse_address("0A.0B.0C"),
        data=sdn.moveto_data(MoveTo.IP, 2),
        ack_requested=True,
    )
    wire = sdn.encode(f)
    logical = bytes(0xFF - b for b in wire[:-2])
    assert logical == bytes.fromhex("03 8F 00 010000 0C0B0A 02 0200 00")
    total = sum(wire[:-2])
    assert wire[-2:] == bytes((total >> 8 & 0xFF, total & 0xFF))
    assert len(wire) == 15


def test_round_trip_and_resync():
    frames = [
        Frame(msg=Msg.POST_MOTOR_POSITION, src=b"\x0b\x11\x01", dest=b"\x00\x00\x01", data=bytes([0x10, 0x02, 42, 0, 3])),
        Frame(msg=Msg.ACK, src=b"\x0b\x11\x02", dest=b"\x00\x00\x01"),
    ]
    stream = b"\x12\x99" + sdn.encode(frames[0]) + b"\x00" + sdn.encode(frames[1])
    dec = sdn.FrameDecoder()
    out = []
    for i in range(0, len(stream), 3):  # split reads
        out += dec.feed(stream[i : i + 3])
    assert out == frames
    pos = sdn.parse_position(out[0].data)
    assert (pos.pulses, pos.percent, pos.ip) == (0x210, 42, 3)


def test_bad_checksum_rejected():
    wire = bytearray(sdn.encode(Frame(msg=Msg.ACK, src=b"\x01\x02\x03", dest=b"\x00\x00\x01")))
    wire[-1] ^= 0x01
    assert sdn.FrameDecoder().feed(bytes(wire)) == []


async def _bus(noise=False):
    sim = SimBus(default_motors(), noise=noise)
    bus = SdnBus("sim://", opener=sim.open)
    await bus.connect()
    return sim, bus


@pytest.mark.asyncio
@pytest.mark.parametrize("noise", [False, True])
async def test_discovery_and_labels(noise):
    sim, bus = await _bus(noise)
    found = await bus.collect(Msg.GET_NODE_ADDR, Msg.POST_NODE_ADDR, window=0.3)
    assert sorted(sdn.format_address(f.src) for f in found) == ["0B.11.01", "0B.11.02", "0B.11.03", "0B.11.04"]
    lbl = await bus.request(found[0].src, Msg.GET_NODE_LABEL, Msg.POST_NODE_LABEL)
    assert sdn.parse_label(lbl.data).startswith("Mask")
    await bus.close()


@pytest.mark.asyncio
async def test_moveto_ip_ack_status_and_nack():
    sim, bus = await _bus()
    top = sdn.parse_address("0B.11.01")
    await bus.command(top, Msg.CTRL_MOVETO, sdn.moveto_data(MoveTo.IP, 3))
    st = sdn.parse_status((await bus.request(top, Msg.GET_MOTOR_STATUS, Msg.POST_MOTOR_STATUS)).data)
    assert st.running and st.direction == sdn.Direction.DOWN
    sim.step_all(100000)
    pos = sdn.parse_position((await bus.request(top, Msg.GET_MOTOR_POSITION, Msg.POST_MOTOR_POSITION)).data)
    assert pos.percent == 35 and pos.ip == 3
    with pytest.raises(SdnNack):
        await bus.command(top, Msg.CTRL_MOVETO, sdn.moveto_data(MoveTo.IP, 9))
    await bus.close()


@pytest.mark.asyncio
async def test_small_jog_nacked_like_hardware():
    sim, bus = await _bus()
    top = sdn.parse_address("0B.11.01")
    with pytest.raises(SdnNack) as err:
        await bus.command(top, Msg.CTRL_MOVEOF, sdn.jog_pulses_data(sdn.MIN_JOG_PULSES - 1))
    assert err.value.code == 0x01
    with pytest.raises(SdnNack):
        await bus.command(top, Msg.SET_MOTOR_LIMITS,
                          sdn.set_limits_data(sdn.LimitFunction.JOG_PULSES, sdn.Limit.DOWN, 5))
    await bus.command(top, Msg.CTRL_MOVEOF, sdn.jog_pulses_data(sdn.MIN_JOG_PULSES))
    await bus.close()


@pytest.mark.asyncio
async def test_retry_then_timeout():
    sim, bus = await _bus()
    top = sdn.parse_address("0B.11.01")
    sim.drop_next = 1  # first attempt lost on the wire
    await bus.request(top, Msg.GET_MOTOR_STATUS, Msg.POST_MOTOR_STATUS, timeout=0.1)
    with pytest.raises(SdnTimeout):
        await bus.request(sdn.parse_address("0B.11.99"), Msg.GET_MOTOR_STATUS, Msg.POST_MOTOR_STATUS, timeout=0.05, retries=1)
    await bus.close()


@pytest.mark.asyncio
async def test_spacing_between_frames():
    sim, bus = await _bus()
    loop = asyncio.get_running_loop()
    times = []
    orig = sim._receive
    sim._receive = lambda w: (times.append(loop.time()), orig(w))  # type: ignore[method-assign]
    top = sdn.parse_address("0B.11.01")
    for _ in range(3):
        await bus.request(top, Msg.GET_MOTOR_STATUS, Msg.POST_MOTOR_STATUS)
    gaps = [b - a for a, b in zip(times, times[1:])]
    assert all(g >= 0.025 for g in gaps), gaps
    await bus.close()


def test_new_payloads_match_sonesse30_tables():
    # SET_MOTOR_IP: function, IP index, 16-bit LSB-first value
    assert sdn.set_ip_data(sdn.IpFunction.PULSES, 5, 0x08AE) == bytes([0x02, 0x05, 0xAE, 0x08])
    assert sdn.set_ip_data(sdn.IpFunction.CURRENT_POSITION, 3) == bytes([0x01, 0x03, 0x00, 0x00])
    assert sdn.set_ip_data(sdn.IpFunction.DELETE, 0) == bytes([0x00, 0x00, 0x00, 0x00])
    with pytest.raises(ValueError):
        sdn.set_ip_data(sdn.IpFunction.PERCENT, 17, 10)
    # SET_MOTOR_LIMITS: function, target (00 down / 01 up), value
    assert sdn.set_limits_data(sdn.LimitFunction.PULSES, sdn.Limit.DOWN, 3040) == bytes([0x02, 0x00, 0xE0, 0x0B])
    assert sdn.set_limits_data(sdn.LimitFunction.JOG_PULSES, sdn.Limit.UP, 20) == bytes([0x05, 0x01, 20, 0])
    # CTRL_MOVEOF jog, CTRL_MOVETO pulses
    assert sdn.jog_pulses_data(300) == bytes([0x02, 0x2C, 0x01, 0x00])
    assert sdn.jog_pulses_data(-7) == bytes([0x03, 0x07, 0x00, 0x00])
    assert sdn.moveto_data(MoveTo.POSITION_PULSES, 1234) == bytes([0x03, 0xD2, 0x04, 0x00])
    # Whole frame: SET_MOTOR_IP is 15 bytes like MOVETO
    f = Frame(msg=Msg.SET_MOTOR_IP, src=b"\x00\x00\x01", dest=b"\x0b\x11\x01",
              data=sdn.set_ip_data(sdn.IpFunction.CURRENT_POSITION, 2), ack_requested=True)
    assert len(sdn.encode(f)) == 15 and sdn.decode(sdn.encode(f)) == f


def test_parse_limits_and_ip():
    assert sdn.parse_limits(bytes([0, 0, 0xE0, 0x0B])) == sdn.Limits(up=0, down=3040)
    ip = sdn.parse_motor_ip(bytes([2, 0x58, 0x02, 20, 0, 0, 0, 0, 0x80]))
    assert (ip.index, ip.pulses, ip.percent, ip.is_set) == (2, 600, 20, True)
    unset = sdn.parse_motor_ip(bytes([4, 0xFF, 0xFF, 0xFF, 0, 0, 0, 0, 0x80]))
    assert not unset.is_set and unset.pulses is None

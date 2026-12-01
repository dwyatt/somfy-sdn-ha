import asyncio
from unittest.mock import patch

import pytest

from custom_components.somfy_sdn_rs485.pysomfysdn import protocol as sdn
from custom_components.somfy_sdn_rs485.pysomfysdn.bus import SdnBus, SdnNack, SdnTimeout
from custom_components.somfy_sdn_rs485.pysomfysdn.protocol import Frame, Msg, MoveTo
from custom_components.somfy_sdn_rs485.pysomfysdn.testing import SimBus, default_motors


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


@pytest.fixture(autouse=True)
def fast_bus(request):
    """No real 4800-baud wire time or 100 ms gaps, except where a test checks the pacing itself."""
    if request.node.name == "test_spacing_between_frames":
        yield
        return
    with (
        patch("custom_components.somfy_sdn_rs485.pysomfysdn.bus.T_REQ", 0),
        patch("custom_components.somfy_sdn_rs485.pysomfysdn.bus.BYTE_TIME", 0),
    ):
        yield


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


# ------------------------------------------------------------ motor settings (experimental)


def test_motor_setting_payloads():
    assert sdn.rolling_speed_data(28, 30, 16) == bytes([28, 30, 16])
    with pytest.raises(ValueError):
        sdn.rolling_speed_data(256, 0, 0)
    assert sdn.label_data("Top") == b"Top" + b" " * 13
    with pytest.raises(ValueError):
        sdn.label_data("x" * 17)
    with pytest.raises(ValueError):
        sdn.label_data("Gauche é")
    # SET_GROUP_ADDR: slot sent 0-based, address LSB first like the frame header
    assert sdn.group_addr_data(1, sdn.parse_address("01.01.20")) == bytes([0x00, 0x20, 0x01, 0x01])
    assert sdn.group_addr_data(16, None) == bytes([0x0F, 0, 0, 0])
    assert sdn.get_group_addr_data(3) == bytes([0x02])
    with pytest.raises(ValueError):
        sdn.group_addr_data(17, None)
    with pytest.raises(ValueError):
        sdn.group_addr_data(1, sdn.parse_address("0B.11.01"))  # not a group address
    assert sdn.is_group_address(sdn.parse_address("01.01.7F"))
    assert not sdn.is_group_address(sdn.BROADCAST)


def test_motor_setting_parsers():
    assert sdn.parse_rolling_speed(bytes([28, 30, 16, 0, 0, 0])) == sdn.RollingSpeed(28, 30, 16)
    assert sdn.parse_motor_direction(b"\x01") is sdn.MotorDirection.REVERSED
    assert sdn.parse_motor_direction(b"\x07") == 7
    assert sdn.parse_group_addr(bytes([0x00, 0x20, 0x01, 0x01])) == (1, sdn.parse_address("01.01.20"))
    assert sdn.parse_group_addr(bytes([0x04, 0, 0, 0])) == (5, None)
    assert sdn.parse_group_addr(bytes([0x04, 0xFF, 0x01, 0x01])) == (5, None)
    v = sdn.parse_version(bytes([0x40, 0xE2, 0x01, ord("A"), 3, 0]))
    assert (v.reference, v.letter, v.number, v.profile) == (123456, "A", 3, 0)
    assert str(v) == "123456 A03 (profile 0)"
    assert sdn.parse_serial(b"000123SM2547\x00\x00") == "000123SM2547"


@pytest.mark.asyncio
async def test_motor_settings_round_trip():
    sim, bus = await _bus()
    top = sdn.parse_address("0B.11.01")
    motor = sim.motors[top]

    await bus.command(top, Msg.SET_MOTOR_ROLLING_SPEED, sdn.rolling_speed_data(20, 99, 10))
    frame = await bus.request(top, Msg.GET_MOTOR_ROLLING_SPEED, Msg.POST_MOTOR_ROLLING_SPEED)
    assert sdn.parse_rolling_speed(frame.data) == sdn.RollingSpeed(20, 20, 10)  # "down" byte ignored

    await bus.command(top, Msg.SET_NODE_LABEL, sdn.label_data("Top"))
    assert sdn.parse_label((await bus.request(top, Msg.GET_NODE_LABEL, Msg.POST_NODE_LABEL)).data) == "Top"

    await bus.command(top, Msg.SET_MOTOR_DIRECTION, bytes([sdn.MotorDirection.REVERSED]))
    frame = await bus.request(top, Msg.GET_MOTOR_DIRECTION, Msg.POST_MOTOR_DIRECTION)
    assert sdn.parse_motor_direction(frame.data) is sdn.MotorDirection.REVERSED

    await bus.command(top, Msg.CTRL_WINK)
    assert motor.winks == 1

    frame = await bus.request(top, Msg.GET_NODE_APP_VERSION, Msg.POST_NODE_APP_VERSION)
    assert sdn.parse_version(frame.data).reference == 123456
    with pytest.raises(SdnNack):
        await bus.command(top, Msg.SET_MOTOR_DIRECTION, bytes([5]))
    await bus.close()


@pytest.mark.asyncio
async def test_group_move_reaches_only_members():
    sim, bus = await _bus()
    group = sdn.parse_address("01.01.20")
    members = [sdn.parse_address("0B.11.01"), sdn.parse_address("0B.11.02")]
    for addr in members:
        await bus.command(addr, Msg.SET_GROUP_ADDR, sdn.group_addr_data(2, group))
    frame = await bus.request(members[0], Msg.GET_GROUP_ADDR, Msg.POST_GROUP_ADDR, sdn.get_group_addr_data(2))
    assert sdn.parse_group_addr(frame.data) == (2, group)

    sim.tx_log.clear()
    await bus.send(group, Msg.CTRL_MOVETO, sdn.moveto_data(MoveTo.IP, 3))
    await asyncio.sleep(0.05)
    # Sent the SDN way: group address as the source, destination 00.00.00, no ACK requested
    (sent,) = sim.tx_log
    assert (sent.src, sent.dest, sent.ack_requested) == (group, sdn.NO_ADDRESS, False)
    assert str(sent).startswith("CTRL_MOVETO group 01.01.20 ")
    sim.step_all(100000)
    for addr, motor in sim.motors.items():
        assert (motor.current_ip() == 3) == (addr in members)

    await bus.command(members[0], Msg.SET_GROUP_ADDR, sdn.group_addr_data(2, None))
    frame = await bus.request(members[0], Msg.GET_GROUP_ADDR, Msg.POST_GROUP_ADDR, sdn.get_group_addr_data(2))
    assert sdn.parse_group_addr(frame.data) == (2, None)
    await bus.close()


@pytest.mark.asyncio
async def test_reversing_direction_swaps_limits_and_mirrors_ips():
    sim, bus = await _bus()
    top = sdn.parse_address("0B.11.01")
    sim.motors[top].down = 1000
    await bus.command(top, Msg.SET_MOTOR_IP, sdn.set_ip_data(sdn.IpFunction.PULSES, 1, 750))
    await bus.command(top, Msg.SET_MOTOR_DIRECTION, bytes([sdn.MotorDirection.REVERSED]))
    frame = await bus.request(top, Msg.GET_MOTOR_IP, Msg.POST_MOTOR_IP, bytes([1]))
    assert sdn.parse_motor_ip(frame.data).pulses == 250
    lim = sdn.parse_limits((await bus.request(top, Msg.GET_MOTOR_LIMITS, Msg.POST_MOTOR_LIMITS)).data)
    assert lim == sdn.Limits(up=0, down=1000)
    frame = await bus.request(top, Msg.GET_MOTOR_ROLLING_SPEED, Msg.POST_MOTOR_ROLLING_SPEED)
    assert sdn.parse_rolling_speed(frame.data) == sdn.RollingSpeed(28, 28, 16)  # speeds untouched
    await bus.close()


@pytest.mark.asyncio
async def test_limit_by_pulses_refused_like_hardware():
    sim, bus = await _bus()
    top = sdn.parse_address("0B.11.01")
    with pytest.raises(SdnNack) as err:
        await bus.command(top, Msg.SET_MOTOR_LIMITS, sdn.set_limits_data(sdn.LimitFunction.PULSES, sdn.Limit.DOWN, 900))
    assert err.value.code == 0xFF  # "busy", as the Sonesse 30 answers
    assert sim.motors[top].down == 3000
    await bus.close()


@pytest.mark.asyncio
async def test_cli_clear_groups(capsys):
    from custom_components.somfy_sdn_rs485.pysomfysdn import cli
    from custom_components.somfy_sdn_rs485.pysomfysdn.bus import SdnError

    sim, bus = await _bus()
    top = sdn.parse_address("0B.11.01")
    sim.motors[top].groups = {1: sdn.parse_address("01.01.01"), 5: sdn.parse_address("01.01.07")}

    args = cli.build_parser().parse_args(["sim://", "clear-groups", "0B.11.01"])
    with pytest.raises(SdnError, match="--yes"):
        await cli.execute(bus, args, top, wait=False)
    assert len(sim.motors[top].groups) == 2  # untouched without confirmation

    args = cli.build_parser().parse_args(["sim://", "clear-groups", "0B.11.01", "--yes"])
    await cli.execute(bus, args, top, wait=False)
    assert sim.motors[top].groups == {}
    out = capsys.readouterr().out
    assert "01.01.01 cleared" in out and "01.01.07 cleared" in out and "2 slot(s) cleared" in out

    await cli.execute(bus, args, top, wait=False)
    assert "no groups set" in capsys.readouterr().out
    await bus.close()


def test_group_command_header_bytes():
    # ccutrer/somfy_sdn serializes a group move with the group in src: 01.01.05 -> FA FE FE on the wire
    bus = SdnBus("sim://", opener=None)
    f = bus._frame(sdn.parse_address("01.01.05"), Msg.CTRL_MOVETO, sdn.moveto_data(MoveTo.IP, 2))
    wire = sdn.encode(f)
    assert wire[3:6] == bytes.fromhex("FAFEFE")  # src, reversed and inverted
    assert wire[6:9] == bytes.fromhex("FFFFFF")  # dest 00.00.00, inverted
    assert sdn.decode(wire) == f


@pytest.mark.asyncio
async def test_group_address_in_destination_reaches_nobody():
    sim, bus = await _bus()
    group = sdn.parse_address("01.01.20")
    top = sdn.parse_address("0B.11.01")
    await bus.command(top, Msg.SET_GROUP_ADDR, sdn.group_addr_data(1, group))
    # The old, wrong form (group in dest, controller in src) is ignored, like on the Sonesse 30
    await bus._write(Frame(msg=Msg.CTRL_MOVETO, src=bus.controller, dest=group, data=sdn.moveto_data(MoveTo.IP, 3)))
    await asyncio.sleep(0.05)
    assert sim.motors[top].target is None
    await bus.close()

"""End-to-end tests of the HA integration against simulated motors."""

from datetime import timedelta
from unittest.mock import patch

import pytest
import voluptuous as vol
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_fire_time_changed

from homeassistant import config_entries
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import dt as dt_util

from custom_components.somfy_sdn_rs485.pysomfysdn.testing import SimBus, default_motors

from custom_components.somfy_sdn_rs485.const import DOMAIN
from custom_components.somfy_sdn_rs485.helpers import get_device

PORT = "esphome-hass://esphome/01ABC?port_name=Somfy+SDN"


@pytest.fixture
def sim():
    bus = SimBus(default_motors())
    with (
        patch("custom_components.somfy_sdn_rs485.pysomfysdn.bus.serialx_opener", return_value=bus.open),
        # Keep the suite fast: no 4800-baud wire time, short timeouts for silent motors, short discovery
        patch("custom_components.somfy_sdn_rs485.pysomfysdn.bus.T_REQ", 0),
        patch("custom_components.somfy_sdn_rs485.pysomfysdn.bus.BYTE_TIME", 0),
        patch("custom_components.somfy_sdn_rs485.pysomfysdn.bus.UNICAST_TIMEOUT", 0.05),
        patch("custom_components.somfy_sdn_rs485.config_flow.DISCOVERY_WINDOW", 0.05),
        patch("custom_components.somfy_sdn_rs485.coordinator.GROUP_SETTLE", 0),
        # Wall-clock grace before a just-commanded preset gives way to the motors' positions; tests that
        # need it set their own (HA's fake time doesn't advance time.monotonic)
        patch("custom_components.somfy_sdn_rs485.coordinator.PENDING_GRACE", 0),
    ):
        yield bus


def last(motor, msg):
    return next(f for f in reversed(motor.received) if f.msg == msg)


@pytest.fixture(autouse=True)
async def unload_entries(hass: HomeAssistant):
    yield
    for entry in hass.config_entries.async_entries(DOMAIN):
        await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


@pytest.fixture(autouse=True)
def no_usb_setup():
    # The `usb` dependency needs host hardware access; stub it for tests.
    import homeassistant.components.usb  # noqa: F401

    with patch("homeassistant.components.usb.async_setup", return_value=True):
        yield


MOTORS = {"0B.11.01": "Masking Top", "0B.11.02": "Masking Bottom", "0B.11.03": "Masking Left",
          "0B.11.04": "Masking Right"}
PRESETS = "1: Full\n2: Scope 2.39\n3: 4:3"


def _group(name="Screen Masking", motors=None, presets=PRESETS, mode="unicast") -> dict:
    return {
        "data": {"name": name, "motors": list(motors or MOTORS), "presets": presets, "group_mode": mode},
        "subentry_type": "preset_group",
        "title": name,
        "unique_id": None,
    }


async def _setup(hass: HomeAssistant, groups: list[dict] | None = None) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Somfy SDN RS485",
        unique_id="-".join(sorted(MOTORS)),
        data={"port": PORT, "motors": dict(MOTORS)},
        options={"poll_interval": 30},
        subentries_data=[_group()] if groups is None else groups,
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    return entry


def _group_id(entry, name="Screen Masking") -> str:
    return next(s.subentry_id for s in entry.subentries.values() if s.title == name)


def _defaults(result) -> dict:
    return {str(k): k.default() for k in result["data_schema"].schema if callable(getattr(k, "default", None))}


async def test_config_flow_discovers_and_names(hass: HomeAssistant, sim) -> None:
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})
    assert result["type"] is FlowResultType.FORM and result["step_id"] == "user"

    with patch("custom_components.somfy_sdn_rs485.async_setup_entry", return_value=True):
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {"port": PORT})
        assert result["step_id"] == "motors"
        assert result["description_placeholders"]["count"] == "4"
        assert _defaults(result)["motors"] == list(MOTORS)  # everything that answered

        bad = await hass.config_entries.flow.async_configure(result["flow_id"], {"motors": ["zz"]})
        assert bad["errors"] == {"motors": "invalid_address"}

        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"motors": ["0b.11.01", "0B.11.03", "0B.11.04"]}
        )
        assert result["step_id"] == "names"
        assert _defaults(result) == {"0B.11.01": "Mask Top", "0B.11.03": "Mask Left", "0B.11.04": "Mask Right"}

        bad = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"0B.11.01": "Top", "0B.11.03": "Side", "0B.11.04": "side"}
        )
        assert bad["errors"] == {"base": "duplicate_name"}
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"0B.11.01": "Top", "0B.11.03": "Left", "0B.11.04": "Right"}
        )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "Somfy SDN RS485"
    assert result["data"] == {"port": PORT, "motors": {"0B.11.01": "Top", "0B.11.03": "Left", "0B.11.04": "Right"}}
    assert result["options"] == {"poll_interval": 30}
    entry = result["result"]
    assert entry.version == 1
    (group,) = entry.subentries.values()
    assert group.subentry_type == "preset_group" and group.title == "All motors"
    assert group.data["motors"] == ["0B.11.01", "0B.11.03", "0B.11.04"]


async def test_config_flow_cannot_connect(hass: HomeAssistant) -> None:
    async def fail():
        raise OSError("nope")

    with patch("custom_components.somfy_sdn_rs485.pysomfysdn.bus.serialx_opener", return_value=fail):
        result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {"port": PORT})
    assert result["errors"] == {"base": "cannot_connect"}


async def test_entities_presets_and_covers(hass: HomeAssistant, sim) -> None:
    await _setup(hass)

    covers = sorted(s.entity_id for s in hass.states.async_all("cover"))
    assert covers == ["cover.masking_bottom", "cover.masking_left", "cover.masking_right", "cover.masking_top"]
    select = hass.states.get("select.screen_masking_preset")
    assert select.attributes["options"] == ["Full", "Scope 2.39", "4:3"]
    assert select.state == "Full"  # every sim motor starts parked at IP1 (0%)
    assert hass.states.get("cover.masking_top").attributes["current_position"] == 100

    await hass.services.async_call(
        "select", "select_option", {"entity_id": select.entity_id, "option": "Scope 2.39"}, blocking=True
    )
    for m in sim.motors.values():
        assert m.received[-1].msg == 0x03 or any(f.msg == 0x03 for f in m.received)
    top = hass.states.get("cover.masking_top")
    assert top.state == "closing"

    sim.step_all(100000)
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=2))
    await hass.async_block_till_done(wait_background_tasks=True)
    assert hass.states.get("select.screen_masking_preset").state == "Scope 2.39"
    assert hass.states.get("cover.masking_top").attributes["current_position"] == 80
    assert hass.states.get("cover.masking_left").attributes["current_position"] == 60

    await hass.services.async_call(
        "cover", "set_cover_position", {"entity_id": "cover.masking_left", "position": 75}, blocking=True
    )
    sim.step_all(100000)
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=4))
    await hass.async_block_till_done(wait_background_tasks=True)
    assert hass.states.get("cover.masking_left").attributes["current_position"] == 75
    assert hass.states.get("select.screen_masking_preset").state == "unknown"

    await hass.services.async_call(
        DOMAIN, "move_to_ip", {"entity_id": "cover.masking_left", "ip": 3}, blocking=True
    )
    sim.step_all(100000)
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=6))
    await hass.async_block_till_done(wait_background_tasks=True)
    assert hass.states.get("cover.masking_left").attributes["current_position"] == 85

    await hass.services.async_call("button", "press", {"entity_id": "button.somfy_sdn_rs485_stop_all"}, blocking=True)
    assert all(m.received[-3].msg == 0x02 or any(f.msg == 0x02 for f in m.received) for m in sim.motors.values())

    # IP not stored in motor -> NACK surfaces as an error
    with pytest.raises(HomeAssistantError, match="NACK"):
        await hass.services.async_call(
            DOMAIN, "move_to_ip", {"entity_id": "cover.masking_top", "ip": 9}, blocking=True
        )


async def _start_reconfigure(hass: HomeAssistant, entry):
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_RECONFIGURE, "entry_id": entry.entry_id}
    )
    assert result["type"] is FlowResultType.FORM and result["step_id"] == "reconfigure"
    return await hass.config_entries.flow.async_configure(result["flow_id"], {"port": PORT})


async def test_reconfigure_rescans_and_reassigns(hass: HomeAssistant, sim) -> None:
    from homeassistant.helpers import device_registry as dr

    entry = await _setup(hass)
    reader = sim.reader
    options = dict(entry.options)

    result = await _start_reconfigure(hass, entry)
    assert result["step_id"] == "motors"
    assert result["description_placeholders"]["count"] == "4"
    assert result["description_placeholders"]["missing"] == ""
    assert sim.reader is reader  # scanned through the running bus, no second connection

    # Drop the bottom motor and rename the left one
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"motors": ["0B.11.01", "0B.11.03", "0B.11.04"]}
    )
    assert result["step_id"] == "names"
    assert _defaults(result)["0B.11.03"] == "Masking Left"  # current names, not the motor labels
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"0B.11.01": "Masking Top", "0B.11.03": "Stage Left", "0B.11.04": "Masking Right"}
    )
    assert result["type"] is FlowResultType.ABORT and result["reason"] == "reconfigure_successful"
    await hass.async_block_till_done(wait_background_tasks=True)

    assert entry.data["motors"] == {"0B.11.01": "Masking Top", "0B.11.03": "Stage Left", "0B.11.04": "Masking Right"}
    assert entry.unique_id == "0B.11.01-0B.11.03-0B.11.04"
    assert dict(entry.options) == options
    devices = dr.async_get(hass)
    assert get_device(devices, "0B.11.02", entry.entry_id) is None
    assert get_device(devices, "0B.11.03", entry.entry_id).name == "Stage Left"
    # Renaming keeps the entity ID (it's stored in the entity registry)
    assert hass.states.get("cover.masking_left").attributes["sdn_address"] == "0B.11.03"
    assert hass.states.get("cover.masking_bottom") is None
    assert hass.states.get("select.screen_masking_preset").attributes["motors"] == ["0B.11.01", "0B.11.03", "0B.11.04"]


async def test_reconfigure_keeps_silent_motor(hass: HomeAssistant, sim) -> None:
    entry = await _setup(hass)
    del sim.motors[bytes.fromhex("0B1103")]

    result = await _start_reconfigure(hass, entry)
    assert result["description_placeholders"]["count"] == "3"
    assert "0B.11.03" in result["description_placeholders"]["missing"]
    assert "0B.11.03" in _defaults(result)["motors"]  # still selected


async def test_unavailable_motor(hass: HomeAssistant, sim) -> None:
    right = bytes.fromhex("0B1104")
    del sim.motors[right]
    await _setup(hass)
    assert hass.states.get("cover.masking_right").state == "unavailable"
    assert hass.states.get("cover.masking_top").state == "open"
    # A silent motor isn't asked for each setting in turn: every unanswered read holds the bus ~1.4 s
    reads = {f.msg for f in sim.tx_log if f.dest == right}
    assert 0x25 not in reads  # GET_MOTOR_IP: skipped after the limits read timed out
    assert len([f for f in sim.tx_log if f.dest == right]) <= 3 * 6  # a few reads, with retries


async def test_options_flow(hass: HomeAssistant, sim) -> None:
    entry = await _setup(hass)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"poll_interval": 20})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert dict(entry.options) == {"poll_interval": 20}


async def _group_flow(hass: HomeAssistant, entry, user_input: dict, subentry_id: str | None = None):
    context = {"source": "user"} if subentry_id is None else {"source": "reconfigure", "subentry_id": subentry_id}
    result = await hass.config_entries.subentries.async_init((entry.entry_id, "preset_group"), context=context)
    assert result["type"] is FlowResultType.FORM
    return await hass.config_entries.subentries.async_configure(result["flow_id"], user_input)


async def test_preset_group_subentries(hass: HomeAssistant, sim) -> None:
    from homeassistant.helpers import device_registry as dr

    entry = await _setup(hass)
    group = {"name": "Sides", "motors": ["0B.11.03", "0B.11.04"], "presets": "1: Open\n2: Narrow",
             "group_mode": "unicast"}

    bad = await _group_flow(hass, entry, {**group, "name": "screen masking", "presets": "nonsense"})
    assert bad["errors"] == {"name": "duplicate_group", "presets": "invalid_presets"}
    bad = await _group_flow(hass, entry, {**group, "group_mode": "broadcast"})
    assert bad["errors"] == {"group_mode": "broadcast_needs_all_motors"}

    result = await _group_flow(hass, entry, group)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done(wait_background_tasks=True)
    sides = hass.states.get("select.sides_preset")
    assert sides.attributes["options"] == ["Open", "Narrow"]
    assert sides.state == "Open"  # both side motors parked at IP1

    # Only the group's motors move
    sim.tx_log.clear()
    await hass.services.async_call("select", "select_option", {"entity_id": sides.entity_id, "option": "Narrow"},
                                   blocking=True)
    assert sorted(f.dest.hex() for f in sim.tx_log if f.msg == 0x03) == ["0b1103", "0b1104"]
    await _tick(hass, sim)
    assert hass.states.get("select.sides_preset").state == "Narrow"
    assert hass.states.get("select.screen_masking_preset").state == "unknown"  # top/bottom still at IP1

    # Edit the masking group: broadcast is allowed because it holds every motor
    result = await _group_flow(hass, entry, {"name": "Screen Masking", "motors": list(MOTORS),
                                             "presets": "1: Open\n2: Scope", "group_mode": "broadcast"},
                               subentry_id=_group_id(entry))
    assert result["type"] is FlowResultType.ABORT and result["reason"] == "reconfigure_successful"
    await hass.async_block_till_done(wait_background_tasks=True)
    select = hass.states.get("select.screen_masking_preset")
    assert select.attributes["options"] == ["Open", "Scope"]

    sim.tx_log.clear()
    await hass.services.async_call("select", "select_option", {"entity_id": select.entity_id, "option": "Scope"},
                                   blocking=True)
    moves = [f for f in sim.tx_log if f.msg == 0x03]
    assert len(moves) == 1 and moves[0].dest == b"\xff\xff\xff"

    # Removing a group removes its select and device
    sid = _group_id(entry, "Sides")
    assert hass.config_entries.async_remove_subentry(entry, sid)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert hass.states.get("select.sides_preset") is None
    assert get_device(dr.async_get(hass), sid, entry.entry_id) is None


async def test_partial_group_never_broadcasts(hass: HomeAssistant, sim) -> None:
    # A stored broadcast flag on a partial group (e.g. after a motor was added) falls back to unicast.
    await _setup(hass, [_group("Pair", ["0B.11.01", "0B.11.02"], mode="broadcast")])
    sim.tx_log.clear()
    await hass.services.async_call("select", "select_option", {"entity_id": "select.pair_preset", "option": "4:3"},
                                   blocking=True)
    assert sorted(f.dest.hex() for f in sim.tx_log if f.msg == 0x03) == ["0b1101", "0b1102"]


def _sim(sim, address: str):
    return sim.motors[bytes.fromhex(address.replace(".", ""))]


async def test_sdn_group_mode(hass: HomeAssistant, sim) -> None:
    entry = await _setup(hass)
    # A keypad already uses 01.01.01 on one motor: allocation must skip it.
    keypad = bytes((1, 1, 1))
    _sim(sim, "0B.11.04").groups[1] = keypad
    sides = {"name": "Sides", "motors": ["0B.11.01", "0B.11.03"], "presets": "1: Open\n2: Narrow",
             "group_mode": "multicast"}
    result = await _group_flow(hass, entry, sides)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"]["group_address"] == "01.01.02"
    await hass.async_block_till_done(wait_background_tasks=True)
    group = bytes((1, 1, 2))
    assert [group in _sim(sim, a).groups.values() for a in MOTORS] == [True, False, True, False]
    assert _sim(sim, "0B.11.04").groups == {1: keypad}  # untouched

    # One frame to the group address; only the members move
    sim.tx_log.clear()
    await hass.services.async_call("select", "select_option", {"entity_id": "select.sides_preset", "option": "Narrow"},
                                   blocking=True)
    moves = [f for f in sim.tx_log if f.msg == 0x03]
    # SDN group commands carry the group as the source, with destination 00.00.00
    assert len(moves) == 1 and (moves[0].src, moves[0].dest) == (group, b"\x00\x00\x00")
    assert [_sim(sim, a).target is not None for a in MOTORS] == [True, False, True, False]
    await _tick(hass, sim)
    assert hass.states.get("select.sides_preset").state == "Narrow"

    # Swap a member: the address follows, and is kept
    sid = _group_id(entry, "Sides")
    result = await _group_flow(hass, entry, {**sides, "motors": ["0B.11.01", "0B.11.02"]}, subentry_id=sid)
    assert result["type"] is FlowResultType.ABORT
    await hass.async_block_till_done(wait_background_tasks=True)
    assert entry.subentries[sid].data["group_address"] == "01.01.02"
    assert [group in _sim(sim, a).groups.values() for a in MOTORS] == [True, True, False, False]

    # Back to unicast: the address is cleared everywhere
    result = await _group_flow(hass, entry, {**sides, "group_mode": "unicast"}, subentry_id=sid)
    assert result["type"] is FlowResultType.ABORT
    await hass.async_block_till_done(wait_background_tasks=True)
    assert "group_address" not in entry.subentries[sid].data
    assert not any(group in _sim(sim, a).groups.values() for a in MOTORS)
    assert _sim(sim, "0B.11.04").groups == {1: keypad}


async def test_sdn_group_no_free_slot(hass: HomeAssistant, sim) -> None:
    entry = await _setup(hass)
    _sim(sim, "0B.11.02").groups = {slot: bytes((1, 1, 0x80 + slot)) for slot in range(1, 17)}
    result = await _group_flow(hass, entry, {"name": "Pair", "motors": ["0B.11.01", "0B.11.02"],
                                             "presets": "1: Open", "group_mode": "multicast"})
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "no_free_group_slot"}
    assert result["description_placeholders"]["motor"] == "Masking Bottom"
    assert not _sim(sim, "0B.11.01").groups  # nothing half-written


def _target(frame) -> str:
    """Who a frame is for: the group (sent as the source, to 00.00.00) or the destination."""
    return (frame.src if frame.dest == b"\x00\x00\x00" else frame.dest).hex()


def _moves(sim) -> list[str]:
    return [_target(f) for f in sim.tx_log if f.msg == 0x03]


async def _select(hass: HomeAssistant, entity_id: str, option: str) -> None:
    await hass.services.async_call("select", "select_option", {"entity_id": entity_id, "option": option},
                                   blocking=True)


async def _pair_group(hass: HomeAssistant):
    entry = await _setup(hass)
    result = await _group_flow(hass, entry, {"name": "Pair", "motors": ["0B.11.01", "0B.11.02"],
                                             "presets": "1: Open\n2: Mid", "group_mode": "multicast"})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done(wait_background_tasks=True)
    return entry


async def test_group_frame_confirmed_without_fallback(hass: HomeAssistant, sim) -> None:
    await _pair_group(hass)
    sim.tx_log.clear()
    await _select(hass, "select.pair_preset", "Mid")
    assert _moves(sim) == ["010101"]  # both started on the group frame: nothing resent

    # Already at the IP: neither motor runs, but both are parked there, so nothing is resent either
    await _tick(hass, sim)
    sim.tx_log.clear()
    await _select(hass, "select.pair_preset", "Mid")
    assert _moves(sim) == ["010101"]


async def test_group_frame_missed_falls_back_to_unicast(hass: HomeAssistant, sim) -> None:
    await _pair_group(hass)
    _sim(sim, "0B.11.02").groups.clear()  # e.g. a keypad cleared its slot: it won't hear the group frame
    sim.tx_log.clear()
    await _select(hass, "select.pair_preset", "Mid")
    assert _moves(sim) == ["010101", "0b1102"]
    assert _sim(sim, "0B.11.01").target is not None and _sim(sim, "0B.11.02").target is not None
    await _tick(hass, sim)
    assert hass.states.get("select.pair_preset").state == "Mid"


async def test_group_frame_refusal_is_reported(hass: HomeAssistant, sim) -> None:
    await _pair_group(hass)
    del _sim(sim, "0B.11.02").ips[2]  # heard the frame but has no IP 2: it doesn't move
    sim.tx_log.clear()
    with pytest.raises(HomeAssistantError, match="Masking Bottom"):
        await _select(hass, "select.pair_preset", "Mid")
    assert _moves(sim) == ["010101", "0b1102"]
    assert _sim(sim, "0B.11.01").target is not None


async def test_missed_broadcast_stop_is_resent(hass: HomeAssistant, sim) -> None:
    await _setup(hass, [_group(mode="broadcast")])
    await _select(hass, "select.screen_masking_preset", "Scope 2.39")
    assert all(m.target is not None for m in sim.motors.values())
    stop_all = next(s.entity_id for s in hass.states.async_all("button") if s.entity_id.endswith("stop_all"))
    sim.tx_log.clear()
    sim.drop_next = 1  # the broadcast stop is lost
    await hass.services.async_call("button", "press", {"entity_id": stop_all}, blocking=True)
    stops = [f.dest.hex() for f in sim.tx_log if f.msg == 0x02]
    assert stops == ["ffffff", "0b1101", "0b1102", "0b1103", "0b1104"]
    assert all(m.target is None for m in sim.motors.values())


async def _setup_pair(hass: HomeAssistant, sim, top_ips: dict[int, int], left_ips: dict[int, int]):
    """A preset group of Masking Top + Masking Left with the given stored IPs (pulses)."""
    _sim(sim, "0B.11.01").ips = dict(top_ips)
    _sim(sim, "0B.11.03").ips = dict(left_ips)
    await _setup(hass, [_group("Pair", ["0B.11.01", "0B.11.03"])])
    await hass.async_block_till_done(wait_background_tasks=True)


async def test_preset_state_with_shared_positions(hass: HomeAssistant, sim) -> None:
    # Top doesn't move between Full and 4:3 (IP1 and IP3 both at 0); Left does.
    await _setup_pair(hass, sim, {1: 0, 2: 600, 3: 0}, {1: 0, 2: 1200, 3: 450})
    await _select(hass, "select.pair_preset", "4:3")
    await _tick(hass, sim, 6)
    # The motor reports only the lowest IP at a shared position...
    assert hass.states.get("cover.masking_top").attributes["intermediate_position"] == 1
    # ...but the group still knows it is at 4:3
    assert hass.states.get("select.pair_preset").state == "4:3"
    assert hass.states.get("select.pair_preset").attributes["intermediate_position"] == 3

    await _select(hass, "select.pair_preset", "Full")
    await _tick(hass, sim, 6)
    assert hass.states.get("select.pair_preset").state == "Full"

    # A member that is off its stored position: unknown
    await hass.services.async_call(DOMAIN, "move_to_pulses", {"entity_id": "cover.masking_left", "pulses": 10},
                                   blocking=True)
    await _tick(hass, sim, 6)
    assert hass.states.get("select.pair_preset").state == "unknown"


async def test_preset_state_identical_presets_prefers_last_selected(hass: HomeAssistant, sim) -> None:
    # Scope 2.39 (IP2) and 4:3 (IP3) are the same positions on every motor
    await _setup_pair(hass, sim, {1: 0, 2: 600, 3: 600}, {1: 0, 2: 1200, 3: 1200})
    await _select(hass, "select.pair_preset", "4:3")
    await _tick(hass, sim, 6)
    assert hass.states.get("select.pair_preset").state == "4:3"
    await _select(hass, "select.pair_preset", "Scope 2.39")
    await _tick(hass, sim)
    assert hass.states.get("select.pair_preset").state == "Scope 2.39"


async def _poll_mid_travel(hass: HomeAssistant, sim) -> None:
    sim.step_all(300)  # partway: still running
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=2))
    await hass.async_block_till_done(wait_background_tasks=True)


FAR_IPS = ({1: 0, 2: 600, 3: 1500}, {1: 0, 2: 1200, 3: 2400})


async def test_preset_shown_while_moving_to_it(hass: HomeAssistant, sim) -> None:
    await _setup_pair(hass, sim, *FAR_IPS)
    await _select(hass, "select.pair_preset", "4:3")
    await _poll_mid_travel(hass, sim)
    assert any(m.target is not None for m in sim.motors.values())  # really mid-move
    assert hass.states.get("select.pair_preset").state == "4:3"  # not "unknown"
    await _tick(hass, sim, 6)
    assert hass.states.get("select.pair_preset").state == "4:3"


async def test_stopping_a_preset_move_shows_unknown(hass: HomeAssistant, sim) -> None:
    await _setup_pair(hass, sim, *FAR_IPS)
    await _select(hass, "select.pair_preset", "4:3")
    await _poll_mid_travel(hass, sim)
    await hass.services.async_call("cover", "stop_cover", {"entity_id": "cover.masking_top"}, blocking=True)
    await _tick(hass, sim, 6)
    assert hass.states.get("select.pair_preset").state == "unknown"  # top stopped short of IP3


async def test_preset_move_that_fails_shows_unknown_after_grace(hass: HomeAssistant, sim) -> None:
    top_ips, left_ips = FAR_IPS
    await _setup_pair(hass, sim, top_ips, {1: 0, 2: 1200})  # Left has no IP3: it refuses the move
    with pytest.raises(HomeAssistantError, match="Masking Left"):
        await _select(hass, "select.pair_preset", "4:3")
    await _tick(hass, sim, 6)
    assert hass.states.get("select.pair_preset").state == "unknown"


async def test_just_commanded_preset_shown_before_motors_report(hass: HomeAssistant, sim) -> None:
    await _setup_pair(hass, sim, *FAR_IPS)
    coordinator = hass.config_entries.async_entries(DOMAIN)[0].runtime_data
    with patch("custom_components.somfy_sdn_rs485.coordinator.PENDING_GRACE", 60):
        await _select(hass, "select.pair_preset", "4:3")
        # Pretend the motors haven't started yet: still parked at Full
        for m in sim.motors.values():
            m.target = None
        await _tick(hass, sim)
        assert hass.states.get("select.pair_preset").state == "4:3"  # not Full, not unknown
        assert coordinator.current_group_ip(_group_id(hass.config_entries.async_entries(DOMAIN)[0], "Pair")) == 3


async def _setup_multicast_pair(hass: HomeAssistant, sim, top_ips: dict[int, int], left_ips: dict[int, int]):
    """An SDN group (multicast) preset group of Masking Top + Masking Left, address 01.01.01."""
    group_addr = bytes((1, 1, 1))
    for addr, ips in (("0B.11.01", top_ips), ("0B.11.03", left_ips)):
        _sim(sim, addr).ips = dict(ips)
        _sim(sim, addr).groups = {1: group_addr}
    group = _group("Pair", ["0B.11.01", "0B.11.03"], mode="multicast")
    group["data"]["group_address"] = "01.01.01"
    entry = await _setup(hass, [group])
    await hass.async_block_till_done(wait_background_tasks=True)
    return entry


async def test_group_check_motor_already_at_shared_position(hass: HomeAssistant, sim, caplog) -> None:
    # Top's IP3 is at 0, like IP1, and Top is parked there: it doesn't move and reports IP1
    await _setup_multicast_pair(hass, sim, {1: 0, 2: 600, 3: 0}, {1: 0, 2: 1200, 3: 2400})
    sim.tx_log.clear()
    await _select(hass, "select.pair_preset", "4:3")
    assert _moves(sim) == ["010101"]  # no direct resend to Top
    assert "did not act" not in caplog.text


async def test_group_check_short_move_already_finished(hass: HomeAssistant, sim, caplog) -> None:
    # Top's IP3 shares IP2's position; its short move is over before the check, and it reports IP2
    entry = await _setup_multicast_pair(hass, sim, {1: 0, 2: 100, 3: 100}, {1: 0, 2: 1200, 3: 2400})
    coordinator = entry.runtime_data
    read = coordinator._read_status_position

    async def after_travel(motor):
        sim.motors[motor.addr].step(100000)  # this motor has finished by the time it is checked
        return await read(motor)

    sim.tx_log.clear()
    with patch.object(coordinator, "_read_status_position", after_travel):
        await _select(hass, "select.pair_preset", "4:3")
    assert _moves(sim) == ["010101"]
    assert "did not act" not in caplog.text
    assert _sim(sim, "0B.11.01").pos == 100


async def test_preset_state_after_moving_outside_ha(hass: HomeAssistant, sim) -> None:
    # Nothing selected in HA: motors parked at their IP2 positions (e.g. by a keypad) read as IP2
    await _setup_pair(hass, sim, {1: 0, 2: 600, 3: 0}, {1: 0, 2: 1200, 3: 450})
    _sim(sim, "0B.11.01").pos = 600
    _sim(sim, "0B.11.03").pos = 1200
    await _tick(hass, sim, 31)  # next regular poll
    assert hass.states.get("select.pair_preset").state == "Scope 2.39"


async def _tick(hass: HomeAssistant, sim, seconds: float = 2) -> None:
    sim.step_all(100000)
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=seconds))
    await hass.async_block_till_done(wait_background_tasks=True)


async def test_settings_readout(hass: HomeAssistant, sim) -> None:
    await _setup(hass)
    await hass.async_block_till_done(wait_background_tasks=True)
    attrs = hass.states.get("cover.masking_left").attributes
    assert attrs["up_limit_pulses"] == 0 and attrs["down_limit_pulses"] == 3000
    assert attrs["stored_ips"] == {1: {"percent": 0, "pulses": 0}, 2: {"percent": 40, "pulses": 1200},
                                   3: {"percent": 15, "pulses": 450}}
    assert hass.states.get("number.masking_left_position_pulses").attributes["max"] == 3000


async def test_precise_positioning(hass: HomeAssistant, sim) -> None:
    from homeassistant.exceptions import ServiceValidationError

    await _setup(hass)
    await hass.async_block_till_done(wait_background_tasks=True)
    top = sim.motors[bytes.fromhex("0B1101")]

    await hass.services.async_call("number", "set_value",
                                   {"entity_id": "number.masking_top_position_pulses", "value": 1234}, blocking=True)
    assert last(top, 0x03).data == bytes([0x03, 0xD2, 0x04, 0x00])
    await _tick(hass, sim)
    assert hass.states.get("number.masking_top_position_pulses").state == "1234"

    await hass.services.async_call(DOMAIN, "jog", {"entity_id": "cover.masking_top", "pulses": -34}, blocking=True)
    assert last(top, 0x04).data == bytes([0x03, 34, 0, 0])  # MOVEOF jog up 34 pulses
    await _tick(hass, sim, 4)
    assert top.pos == 1200

    await hass.services.async_call("number", "set_value",
                                   {"entity_id": "number.masking_top_jog_step", "value": 7}, blocking=True)
    for i, key in enumerate(["jog_down", "jog_down", "jog_up"]):
        await hass.services.async_call("button", "press", {"entity_id": f"button.masking_top_{key}"}, blocking=True)
        await _tick(hass, sim, 6 + 2 * i)
    assert top.pos == 1207
    # Steps below the motor's 10-pulse jog minimum go out as absolute moves, never as a MOVEOF it would NACK
    assert last(top, 0x03).data == bytes([0x03, 1207 & 0xFF, 1207 >> 8, 0x00])
    assert last(top, 0x04).data == bytes([0x03, 34, 0, 0])

    # A small jog at the up limit is a no-op, as a real jog would be
    await hass.services.async_call("number", "set_value",
                                   {"entity_id": "number.masking_top_position_pulses", "value": 0}, blocking=True)
    await _tick(hass, sim, 8)
    sent = len(top.received)
    await hass.services.async_call(DOMAIN, "jog", {"entity_id": "cover.masking_top", "pulses": -5}, blocking=True)
    assert not any(f.msg in (0x03, 0x04) for f in top.received[sent:])
    assert top.pos == 0

    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(DOMAIN, "move_to_pulses", {"entity_id": "cover.masking_top", "pulses": 3001},
                                       blocking=True)


async def test_set_ips_and_save_preset(hass: HomeAssistant, sim) -> None:
    await _setup(hass)
    await hass.async_block_till_done(wait_background_tasks=True)
    left = sim.motors[bytes.fromhex("0B1103")]

    await hass.services.async_call(DOMAIN, "set_ip", {"entity_id": "cover.masking_left", "ip": 5, "mode": "pulses",
                                                      "value": 2222}, blocking=True)
    await hass.services.async_call(DOMAIN, "set_ip", {"entity_id": "cover.masking_left", "ip": 6, "mode": "percent",
                                                      "value": 50}, blocking=True)
    assert left.ips[5] == 2222 and left.ips[6] == 1500
    stored = hass.states.get("cover.masking_left").attributes["stored_ips"]
    assert stored[5]["pulses"] == 2222 and stored[6]["percent"] == 50

    await hass.services.async_call(DOMAIN, "set_ip", {"entity_id": "cover.masking_left", "ip": 6, "mode": "delete"},
                                   blocking=True)
    assert 6 not in left.ips and 6 not in hass.states.get("cover.masking_left").attributes["stored_ips"]

    # Position every shade by hand, then save that as the "4:3" preset (IP3)
    for ent, pulses in [("top", 100), ("bottom", 200), ("left", 300), ("right", 400)]:
        await hass.services.async_call(DOMAIN, "move_to_pulses", {"entity_id": f"cover.masking_{ent}", "pulses": pulses},
                                       blocking=True)
    await _tick(hass, sim)
    await hass.services.async_call(DOMAIN, "save_preset", {"entity_id": "select.screen_masking_preset",
                                                           "preset": "4:3"}, blocking=True)
    assert [m.ips[3] for m in sim.motors.values()] == [100, 200, 300, 400]
    await _tick(hass, sim, 4)
    assert hass.states.get("select.screen_masking_preset").state == "4:3"


async def test_limits(hass: HomeAssistant, sim) -> None:
    from homeassistant.exceptions import ServiceValidationError

    await _setup(hass)
    await hass.async_block_till_done(wait_background_tasks=True)
    bottom = sim.motors[bytes.fromhex("0B1102")]

    # Drive to the down limit, then go 40 pulses past it with the limit-adjust jog and store it
    await hass.services.async_call("cover", "close_cover", {"entity_id": "cover.masking_bottom"}, blocking=True)
    await _tick(hass, sim)
    await hass.services.async_call(DOMAIN, "jog", {"entity_id": "cover.masking_bottom", "pulses": 40}, blocking=True)
    await _tick(hass, sim, 4)
    assert bottom.pos == 3000  # normal jog stops at the limit
    await hass.services.async_call(DOMAIN, "limit_jog", {"entity_id": "cover.masking_bottom", "pulses": 40},
                                   blocking=True)
    assert last(bottom, 0x11).data == bytes([0x05, 0x00, 40, 0])
    await _tick(hass, sim, 6)
    assert bottom.pos == 3040
    with pytest.raises(ServiceValidationError):  # below the motor's 10-pulse minimum; can't be emulated
        await hass.services.async_call(DOMAIN, "limit_jog", {"entity_id": "cover.masking_bottom", "pulses": 5},
                                       blocking=True)
    await hass.services.async_call(DOMAIN, "set_limit", {"entity_id": "cover.masking_bottom", "limit": "down"},
                                   blocking=True)
    assert last(bottom, 0x11).data == bytes([0x01, 0x00, 0, 0])  # always "at the current position"
    assert hass.states.get("cover.masking_bottom").attributes["down_limit_pulses"] == 3040

    # Bring the limit in: move inside the travel, then set it there
    await hass.services.async_call(DOMAIN, "move_to_pulses", {"entity_id": "cover.masking_bottom", "pulses": 2500},
                                   blocking=True)
    await _tick(hass, sim, 6)
    await hass.services.async_call(DOMAIN, "set_limit", {"entity_id": "cover.masking_bottom", "limit": "down"},
                                   blocking=True)
    assert bottom.down == 2500
    assert hass.states.get("cover.masking_bottom").attributes["down_limit_pulses"] == 2500

    # A pulse-count limit isn't offered any more (the motor refuses it)
    with pytest.raises(vol.Invalid):
        await hass.services.async_call(DOMAIN, "set_limit", {"entity_id": "cover.masking_bottom", "limit": "down",
                                                             "mode": "pulses", "value": 2000}, blocking=True)


async def test_motor_settings_entities(hass: HomeAssistant, sim) -> None:
    from homeassistant.helpers import device_registry as dr, entity_registry as er

    from custom_components.somfy_sdn_rs485.pysomfysdn import protocol as sdn

    entry = await _setup(hass)
    top = sdn.parse_address("0B.11.01")
    motor = sim.motors[top]

    assert hass.states.get("number.masking_top_rolling_speed").state == "28"
    assert hass.states.get("number.masking_top_slow_speed").state == "16"
    assert hass.states.get("text.masking_top_motor_label").state == "Mask Top"
    device = get_device(dr.async_get(hass), "0B.11.01", entry.entry_id)
    assert device.serial_number == "000123SM2547"
    assert device.sw_version == "123456 A03 (profile 0), stack 10000 B01 (profile 0)"
    direction = er.async_get(hass).async_get("select.masking_top_motor_direction")
    assert direction is not None and direction.disabled_by is er.RegistryEntryDisabler.INTEGRATION

    await hass.services.async_call("button", "press", {"entity_id": "button.masking_top_identify"}, blocking=True)
    assert motor.winks == 1

    await hass.services.async_call(
        "number", "set_value", {"entity_id": "number.masking_top_rolling_speed", "value": 20}, blocking=True
    )
    await hass.async_block_till_done()
    assert motor.speed == (20, 20, 16)
    assert hass.states.get("number.masking_top_rolling_speed").state == "20"
    await hass.services.async_call(
        "number", "set_value", {"entity_id": "number.masking_top_slow_speed", "value": 10}, blocking=True
    )
    assert motor.speed == (20, 20, 10)

    await hass.services.async_call(
        "text", "set_value", {"entity_id": "text.masking_top_motor_label", "value": "Top"}, blocking=True
    )
    await hass.async_block_till_done()
    assert motor.label == "Top"
    assert hass.states.get("text.masking_top_motor_label").state == "Top"
    with pytest.raises(Exception):
        await hass.services.async_call(
            "text", "set_value", {"entity_id": "text.masking_top_motor_label", "value": "Gauche é"}, blocking=True
        )

    # Reversing mirrors the IPs (IP2 = 20% of 3000 = 600 pulses -> 2400); the cover re-reads them.
    await entry.runtime_data.async_set_direction("0B.11.01", sdn.MotorDirection.REVERSED)
    await hass.async_block_till_done()
    assert motor.motor_direction == sdn.MotorDirection.REVERSED
    stored = hass.states.get("cover.masking_top").attributes["stored_ips"]
    assert stored[2]["pulses"] == 2400

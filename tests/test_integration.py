"""End-to-end tests of the HA integration against simulated motors."""

from datetime import timedelta
import pathlib
import sys
from unittest.mock import patch

import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_fire_time_changed

from homeassistant import config_entries
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import dt as dt_util

sys.path.insert(0, str(pathlib.Path(__file__).parent))
from sim import SimBus, default_motors  # noqa: E402

from custom_components.somfy_sdn.const import DOMAIN  # noqa: E402

PORT = "esphome-hass://esphome/01ABC?port_name=Somfy+SDN"


@pytest.fixture
def sim():
    bus = SimBus(default_motors())
    with (
        patch("custom_components.somfy_sdn.bus.serialx_opener", return_value=bus.open),
        patch("custom_components.somfy_sdn.bus.T_REQ", 0.002),  # keep the suite fast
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


async def _setup(hass: HomeAssistant) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Screen Masking",
        data={
            "port": PORT,
            "motors": {"top": "0B.11.01", "bottom": "0B.11.02", "left": "0B.11.03", "right": "0B.11.04"},
        },
        options={"presets": "1: Full\n2: Scope 2.39\n3: 4:3", "group_mode": "unicast", "poll_interval": 30},
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    return entry


async def test_config_flow_discovers_and_assigns(hass: HomeAssistant, sim) -> None:
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})
    assert result["type"] is FlowResultType.FORM and result["step_id"] == "user"

    with patch("custom_components.somfy_sdn.async_setup_entry", return_value=True):
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {"port": PORT})
        assert result["step_id"] == "motors"
        assert result["description_placeholders"]["count"] == "4"
        # suggested values come from motor labels ("Mask Top" -> top)
        schema = {str(k): k.description for k in result["data_schema"].schema}
        assert schema["left"]["suggested_value"] == "0B.11.03"

        bad = await hass.config_entries.flow.async_configure(result["flow_id"], {"top": "zz", "bottom": "0B.11.02"})
        assert bad["errors"] == {"top": "invalid_address"}

        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {"top": "0b.11.01", "bottom": "0B.11.02", "left": "0B.11.03", "right": "0B.11.04"},
        )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"]["motors"]["top"] == "0B.11.01"
    assert result["data"]["port"] == PORT


async def test_config_flow_cannot_connect(hass: HomeAssistant) -> None:
    async def fail():
        raise OSError("nope")

    with patch("custom_components.somfy_sdn.bus.serialx_opener", return_value=fail):
        result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {"port": PORT})
    assert result["errors"] == {"base": "cannot_connect"}


async def test_entities_presets_and_covers(hass: HomeAssistant, sim) -> None:
    await _setup(hass)

    covers = sorted(s.entity_id for s in hass.states.async_all("cover"))
    assert covers == ["cover.masking_bottom", "cover.masking_left", "cover.masking_right", "cover.masking_top"]
    select = hass.states.get("select.screen_masking_masking_preset")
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
    assert hass.states.get("select.screen_masking_masking_preset").state == "Scope 2.39"
    assert hass.states.get("cover.masking_top").attributes["current_position"] == 80
    assert hass.states.get("cover.masking_left").attributes["current_position"] == 60

    await hass.services.async_call(
        "cover", "set_cover_position", {"entity_id": "cover.masking_left", "position": 75}, blocking=True
    )
    sim.step_all(100000)
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=4))
    await hass.async_block_till_done(wait_background_tasks=True)
    assert hass.states.get("cover.masking_left").attributes["current_position"] == 75
    assert hass.states.get("select.screen_masking_masking_preset").state == "unknown"

    await hass.services.async_call(
        DOMAIN, "move_to_ip", {"entity_id": "cover.masking_left", "ip": 3}, blocking=True
    )
    sim.step_all(100000)
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=6))
    await hass.async_block_till_done(wait_background_tasks=True)
    assert hass.states.get("cover.masking_left").attributes["current_position"] == 85

    await hass.services.async_call("button", "press", {"entity_id": "button.screen_masking_stop_all"}, blocking=True)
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

    # Swap left/right and drop the bottom edge
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"top": "0B.11.01", "left": "0B.11.04", "right": "0B.11.03"}
    )
    assert result["type"] is FlowResultType.ABORT and result["reason"] == "reconfigure_successful"
    await hass.async_block_till_done(wait_background_tasks=True)

    assert entry.data["motors"] == {"top": "0B.11.01", "left": "0B.11.04", "right": "0B.11.03"}
    assert entry.unique_id == "0B.11.01-0B.11.03-0B.11.04"
    assert dict(entry.options) == options
    devices = dr.async_get(hass)
    assert devices.async_get_device({(DOMAIN, "0B.11.02")}) is None
    assert devices.async_get_device({(DOMAIN, "0B.11.04")}).name == "Masking Left"
    assert devices.async_get_device({(DOMAIN, "0B.11.01")}).name == "Masking Top"
    # Entity IDs follow the edge, not the motor
    assert hass.states.get("cover.masking_left").attributes["sdn_address"] == "0B.11.04"
    assert hass.states.get("cover.masking_right").attributes["sdn_address"] == "0B.11.03"
    assert hass.states.get("cover.masking_bottom") is None


async def test_reconfigure_keeps_silent_motor(hass: HomeAssistant, sim) -> None:
    entry = await _setup(hass)
    del sim.motors[bytes.fromhex("0B1103")]

    result = await _start_reconfigure(hass, entry)
    assert result["description_placeholders"]["count"] == "3"
    assert "0B.11.03" in result["description_placeholders"]["missing"]
    schema = {str(k): k.description for k in result["data_schema"].schema}
    assert schema["left"]["suggested_value"] == "0B.11.03"  # still assigned


async def test_unavailable_motor(hass: HomeAssistant, sim) -> None:
    del sim.motors[bytes.fromhex("0B1104")]
    await _setup(hass)
    assert hass.states.get("cover.masking_right").state == "unavailable"
    assert hass.states.get("cover.masking_top").state == "open"


async def test_options_flow(hass: HomeAssistant, sim) -> None:
    entry = await _setup(hass)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    bad = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {"presets": "nonsense", "group_mode": "broadcast", "poll_interval": 20},
    )
    assert bad["errors"] == {"presets": "invalid_presets"}
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {"presets": "1: Open\n2: Scope", "group_mode": "broadcast", "poll_interval": 20},
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done(wait_background_tasks=True)
    select = hass.states.get("select.screen_masking_masking_preset")
    assert select.attributes["options"] == ["Open", "Scope"]

    sim.tx_log.clear()
    await hass.services.async_call("select", "select_option", {"entity_id": select.entity_id, "option": "Scope"},
                                   blocking=True)
    moves = [f for f in sim.tx_log if f.msg == 0x03]
    assert len(moves) == 1 and moves[0].dest == b"\xff\xff\xff"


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
    await hass.services.async_call(DOMAIN, "save_preset", {"entity_id": "select.screen_masking_masking_preset",
                                                           "preset": "4:3"}, blocking=True)
    assert [m.ips[3] for m in sim.motors.values()] == [100, 200, 300, 400]
    await _tick(hass, sim, 4)
    assert hass.states.get("select.screen_masking_masking_preset").state == "4:3"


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
    await hass.services.async_call(DOMAIN, "set_limit", {"entity_id": "cover.masking_bottom", "limit": "down",
                                                         "mode": "current_position"}, blocking=True)
    assert hass.states.get("cover.masking_bottom").attributes["down_limit_pulses"] == 3040

    await hass.services.async_call(DOMAIN, "set_limit", {"entity_id": "cover.masking_bottom", "limit": "down",
                                                         "mode": "pulses", "value": 2500}, blocking=True)
    assert bottom.down == 2500
    assert hass.states.get("cover.masking_bottom").attributes["down_limit_pulses"] == 2500

    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(DOMAIN, "set_limit", {"entity_id": "cover.masking_bottom", "limit": "up",
                                                             "mode": "pulses", "value": 10}, blocking=True)


async def test_motor_settings_entities(hass: HomeAssistant, sim) -> None:
    from homeassistant.helpers import device_registry as dr, entity_registry as er

    from custom_components.somfy_sdn import sdn

    entry = await _setup(hass)
    top = sdn.parse_address("0B.11.01")
    motor = sim.motors[top]

    assert hass.states.get("number.masking_top_rolling_speed").state == "28"
    assert hass.states.get("number.masking_top_slow_speed").state == "16"
    assert hass.states.get("text.masking_top_motor_label").state == "Mask Top"
    device = dr.async_get(hass).async_get_device(identifiers={(DOMAIN, "0B.11.01")})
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

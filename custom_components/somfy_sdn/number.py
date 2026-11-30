"""Per-motor encoder (pulse) position, jog step size, and rolling/slow speed."""

from __future__ import annotations

from homeassistant.components.number import NumberEntity, NumberMode, RestoreNumber
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import SdnConfigEntry
from .const import DEFAULT_JOG_STEP
from .entity import SdnMotorEntity


async def async_setup_entry(
    hass: HomeAssistant, entry: SdnConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    coordinator = entry.runtime_data
    entities = []
    for motor in coordinator.motors:
        entities += [
            SdnPulsePosition(coordinator, motor),
            SdnJogStep(coordinator, motor),
            SdnSpeed(coordinator, motor, "rolling_speed"),
            SdnSpeed(coordinator, motor, "slow_speed"),
        ]
    async_add_entities(entities)


class SdnPulsePosition(SdnMotorEntity, NumberEntity):
    """Absolute position in encoder pulses from the up limit. Setting it moves the shade there."""

    _attr_translation_key = "position_pulses"
    _attr_mode = NumberMode.BOX
    _attr_native_min_value = 0
    _attr_native_step = 1

    def __init__(self, coordinator, motor) -> None:
        super().__init__(coordinator, motor)
        self._attr_unique_id = f"{motor.address}_position_pulses"

    @property
    def native_max_value(self) -> float:
        limits = self.coordinator.limits.get(self.motor.address)
        return limits.down if limits and limits.down else 65535

    @property
    def native_value(self) -> float | None:
        state = self.state_data
        return None if state is None else state.pulses

    async def async_set_native_value(self, value: float) -> None:
        await self.coordinator.async_move_to_pulses(self.motor.address, int(value))


class SdnJogStep(SdnMotorEntity, RestoreNumber):
    """How many pulses the Jog up / Jog down buttons move. Remembered across restarts."""

    _attr_translation_key = "jog_step"
    _attr_entity_category = EntityCategory.CONFIG
    _attr_mode = NumberMode.BOX
    _attr_native_min_value = 1
    _attr_native_max_value = 10000
    _attr_native_step = 1

    def __init__(self, coordinator, motor) -> None:
        super().__init__(coordinator, motor)
        self._attr_unique_id = f"{motor.address}_jog_step"

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        last = await self.async_get_last_number_data()
        value = int(last.native_value) if last and last.native_value else DEFAULT_JOG_STEP
        self.coordinator.jog_steps[self.motor.address] = value

    @property
    def available(self) -> bool:
        return True

    @property
    def native_value(self) -> float:
        return self.coordinator.jog_steps.get(self.motor.address, DEFAULT_JOG_STEP)

    async def async_set_native_value(self, value: float) -> None:
        self.coordinator.jog_steps[self.motor.address] = int(value)
        self.async_write_ha_state()


class SdnSpeed(SdnMotorEntity, NumberEntity):
    """Rolling speed (both directions on a Sonesse 30) or slow speed, stored in the motor.

    The range is left wide; the motor refuses values it doesn't support (NACK "data out of range").
    """

    _attr_entity_category = EntityCategory.CONFIG
    _attr_mode = NumberMode.BOX
    _attr_native_min_value = 1
    _attr_native_max_value = 255
    _attr_native_step = 1

    def __init__(self, coordinator, motor, key: str) -> None:
        super().__init__(coordinator, motor)
        self.key = key
        self._attr_translation_key = key
        self._attr_unique_id = f"{motor.address}_{key}"

    @property
    def native_value(self) -> float | None:
        speeds = self.coordinator.speeds.get(self.motor.address)
        if speeds is None:
            return None
        return speeds.up if self.key == "rolling_speed" else speeds.slow

    async def async_set_native_value(self, value: float) -> None:
        if self.key == "rolling_speed":
            await self.coordinator.async_set_speed(self.motor.address, speed=int(value))
        else:
            await self.coordinator.async_set_speed(self.motor.address, slow=int(value))

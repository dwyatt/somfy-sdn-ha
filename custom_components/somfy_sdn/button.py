"""Stop-all button, plus per-motor jog up/down and identify buttons."""

from __future__ import annotations

from homeassistant.components.button import ButtonDeviceClass, ButtonEntity
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import SdnConfigEntry
from .entity import SdnHubEntity, SdnMotorEntity


async def async_setup_entry(
    hass: HomeAssistant, entry: SdnConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    coordinator = entry.runtime_data
    entities: list[ButtonEntity] = [SdnStopAllButton(coordinator)]
    for motor in coordinator.motors:
        entities += [
            SdnJogButton(coordinator, motor, -1),
            SdnJogButton(coordinator, motor, 1),
            SdnIdentifyButton(coordinator, motor),
        ]
    async_add_entities(entities)


class SdnStopAllButton(SdnHubEntity, ButtonEntity):
    _attr_translation_key = "stop_all"

    def __init__(self, coordinator) -> None:
        super().__init__(coordinator, "stop_all")

    async def async_press(self) -> None:
        await self.coordinator.async_stop()


class SdnJogButton(SdnMotorEntity, ButtonEntity):
    """Move by the motor's "Jog step" pulses. Up = toward the up limit (count decreases)."""

    def __init__(self, coordinator, motor, direction: int) -> None:
        super().__init__(coordinator, motor)
        self.direction = direction
        key = "jog_up" if direction < 0 else "jog_down"
        self._attr_translation_key = key
        self._attr_unique_id = f"{motor.address}_{key}"

    async def async_press(self) -> None:
        await self.coordinator.async_jog_step(self.motor.address, self.direction)


class SdnIdentifyButton(SdnMotorEntity, ButtonEntity):
    """Wink: the motor gives a short jog so you can see which one it is."""

    _attr_device_class = ButtonDeviceClass.IDENTIFY
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, coordinator, motor) -> None:
        super().__init__(coordinator, motor)
        self._attr_unique_id = f"{motor.address}_identify"

    async def async_press(self) -> None:
        await self.coordinator.async_wink(self.motor.address)

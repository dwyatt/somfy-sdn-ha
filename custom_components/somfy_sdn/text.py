"""Per-motor label stored in the motor (shown by discovery and used as the default motor name)."""

from __future__ import annotations

from homeassistant.components.text import TextEntity
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import SdnConfigEntry
from .entity import SdnMotorEntity
from .pysomfysdn.protocol import LABEL_LEN


async def async_setup_entry(
    hass: HomeAssistant, entry: SdnConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    coordinator = entry.runtime_data
    async_add_entities(SdnLabelText(coordinator, motor) for motor in coordinator.motors)


class SdnLabelText(SdnMotorEntity, TextEntity):
    _attr_translation_key = "label"
    _attr_entity_category = EntityCategory.CONFIG
    _attr_native_max = LABEL_LEN
    _attr_pattern = r"^[\x20-\x7E]*$"  # printable ASCII

    def __init__(self, coordinator, motor) -> None:
        super().__init__(coordinator, motor)
        self._attr_unique_id = f"{motor.address}_label"

    @property
    def native_value(self) -> str | None:
        return self.coordinator.labels.get(self.motor.address)

    async def async_set_value(self, value: str) -> None:
        await self.coordinator.async_set_label(self.motor.address, value)

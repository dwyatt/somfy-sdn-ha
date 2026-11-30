"""Masking preset selector (moves every motor to the same IP index), plus per-motor direction."""

from __future__ import annotations

import voluptuous as vol

from homeassistant.components.select import SelectEntity
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import config_validation as cv, entity_platform
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import SdnConfigEntry
from .const import ATTR_IP, ATTR_PRESET, SERVICE_SAVE_PRESET
from .entity import SdnHubEntity, SdnMotorEntity
from .sdn import MotorDirection


async def async_setup_entry(
    hass: HomeAssistant, entry: SdnConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    coordinator = entry.runtime_data
    entities: list[SelectEntity] = [SdnPresetSelect(coordinator)]
    entities += [SdnDirectionSelect(coordinator, motor) for motor in coordinator.motors]
    async_add_entities(entities)
    entity_platform.async_get_current_platform().async_register_entity_service(
        SERVICE_SAVE_PRESET,
        {
            vol.Optional(ATTR_PRESET): cv.string,
            vol.Optional(ATTR_IP): vol.All(vol.Coerce(int), vol.Range(min=1, max=16)),
        },
        "async_save_preset",
    )


class SdnPresetSelect(SdnHubEntity, SelectEntity):
    _attr_translation_key = "preset"

    def __init__(self, coordinator) -> None:
        super().__init__(coordinator, "preset")
        self._by_name = {name: ip for ip, name in coordinator.presets.items()}
        self._attr_options = list(coordinator.presets.values())

    @property
    def current_option(self) -> str | None:
        ip = self.coordinator.current_preset_ip
        return self.coordinator.presets.get(ip) if ip is not None else None

    @property
    def extra_state_attributes(self) -> dict[str, int | None]:
        return {"intermediate_position": self.coordinator.current_preset_ip}

    async def async_select_option(self, option: str) -> None:
        await self.coordinator.async_move_all_to_ip(self._by_name[option])

    async def async_save_preset(self, preset: str | None = None, ip: int | None = None) -> None:
        """Store every motor's current position as this preset's IP."""
        if preset is not None:
            if preset not in self._by_name:
                raise ServiceValidationError(f"Unknown preset {preset!r}; options are {self.options}")
            if ip is not None and ip != self._by_name[preset]:
                raise ServiceValidationError("Give either a preset or an IP index, not conflicting ones")
            ip = self._by_name[preset]
        if ip is None:
            raise ServiceValidationError("Give a preset name or an IP index")
        await self.coordinator.async_save_preset(ip)


class SdnDirectionSelect(SdnMotorEntity, SelectEntity):
    """Which way the motor turns. Reversing swaps the limits and mirrors every IP, so it's off by default."""

    _attr_translation_key = "direction"
    _attr_entity_category = EntityCategory.CONFIG
    _attr_entity_registry_enabled_default = False
    _attr_options = ["standard", "reversed"]

    def __init__(self, coordinator, motor) -> None:
        super().__init__(coordinator, motor)
        self._attr_unique_id = f"{motor.address}_direction"

    @property
    def current_option(self) -> str | None:
        direction = self.coordinator.directions.get(self.motor.address)
        return direction.name.lower() if isinstance(direction, MotorDirection) else None

    async def async_select_option(self, option: str) -> None:
        await self.coordinator.async_set_direction(self.motor.address, MotorDirection[option.upper()])

    async def async_save_preset(self, preset: str | None = None, ip: int | None = None) -> None:
        # save_preset is registered for every select on this platform; it only applies to the preset select.
        raise ServiceValidationError("Save presets on the Masking preset select, not on a motor direction select")

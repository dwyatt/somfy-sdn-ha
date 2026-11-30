"""Preset selector per preset group (moves the group's motors to the same IP index), plus per-motor direction."""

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
from .coordinator import PresetGroup
from .entity import SdnGroupEntity, SdnMotorEntity
from .pysomfysdn.protocol import MotorDirection


async def async_setup_entry(
    hass: HomeAssistant, entry: SdnConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    coordinator = entry.runtime_data
    async_add_entities(SdnDirectionSelect(coordinator, motor) for motor in coordinator.motors)
    for group in coordinator.groups.values():
        async_add_entities([SdnPresetSelect(coordinator, group)], config_subentry_id=group.id)
    entity_platform.async_get_current_platform().async_register_entity_service(
        SERVICE_SAVE_PRESET,
        {
            vol.Optional(ATTR_PRESET): cv.string,
            vol.Optional(ATTR_IP): vol.All(vol.Coerce(int), vol.Range(min=1, max=16)),
        },
        "async_save_preset",
    )


class SdnPresetSelect(SdnGroupEntity, SelectEntity):
    _attr_translation_key = "preset"

    def __init__(self, coordinator, group: PresetGroup) -> None:
        super().__init__(coordinator, group, "preset")
        self._by_name = {name: ip for ip, name in group.presets.items()}
        self._attr_options = list(group.presets.values())

    @property
    def available(self) -> bool:
        return super().available and bool(self.preset_group.motors)

    @property
    def current_option(self) -> str | None:
        ip = self.coordinator.current_group_ip(self.preset_group.id)
        return self.preset_group.presets.get(ip) if ip is not None else None

    @property
    def extra_state_attributes(self) -> dict[str, object]:
        return {
            "intermediate_position": self.coordinator.current_group_ip(self.preset_group.id),
            "motors": [m.address for m in self.preset_group.motors],
        }

    async def async_select_option(self, option: str) -> None:
        await self.coordinator.async_move_group_to_ip(self.preset_group.id, self._by_name[option])

    async def async_save_preset(self, preset: str | None = None, ip: int | None = None) -> None:
        """Store the current position of every motor in this group as this preset's IP."""
        if preset is not None:
            if preset not in self._by_name:
                raise ServiceValidationError(f"Unknown preset {preset!r}; options are {self.options}")
            if ip is not None and ip != self._by_name[preset]:
                raise ServiceValidationError("Give either a preset or an IP index, not conflicting ones")
            ip = self._by_name[preset]
        if ip is None:
            raise ServiceValidationError("Give a preset name or an IP index")
        await self.coordinator.async_save_group_preset(self.preset_group.id, ip)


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
        raise ServiceValidationError("Save presets on a preset group's Preset select, not on a motor direction select")

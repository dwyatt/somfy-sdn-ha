"""One cover per masking motor, plus the per-motor positioning/IP/limit actions."""

from __future__ import annotations

from typing import Any

import voluptuous as vol

from homeassistant.components.cover import (
    ATTR_POSITION,
    CoverDeviceClass,
    CoverEntity,
    CoverEntityFeature,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_platform
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import SdnConfigEntry
from .const import (
    ATTR_IP,
    ATTR_LIMIT,
    ATTR_MODE,
    ATTR_PULSES,
    ATTR_VALUE,
    IP_MODES,
    LIMIT_MODES,
    SERVICE_JOG,
    SERVICE_LIMIT_JOG,
    SERVICE_MOVE_TO_IP,
    SERVICE_MOVE_TO_PULSES,
    SERVICE_READ_SETTINGS,
    SERVICE_SET_IP,
    SERVICE_SET_LIMIT,
)
from .entity import SdnMotorEntity
from .sdn import Direction, MoveTo

IP_INDEX = vol.All(vol.Coerce(int), vol.Range(min=1, max=16))
SIGNED_PULSES = vol.All(vol.Coerce(int), vol.Range(min=-65535, max=65535), vol.NotIn([0]))


async def async_setup_entry(
    hass: HomeAssistant, entry: SdnConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    coordinator = entry.runtime_data
    async_add_entities(SdnCover(coordinator, motor) for motor in coordinator.motors)

    platform = entity_platform.async_get_current_platform()
    platform.async_register_entity_service(SERVICE_MOVE_TO_IP, {vol.Required(ATTR_IP): IP_INDEX}, "async_move_to_ip")
    platform.async_register_entity_service(
        SERVICE_MOVE_TO_PULSES,
        {vol.Required(ATTR_PULSES): vol.All(vol.Coerce(int), vol.Range(min=0, max=65535))},
        "async_move_to_pulses",
    )
    platform.async_register_entity_service(SERVICE_JOG, {vol.Required(ATTR_PULSES): SIGNED_PULSES}, "async_jog")
    platform.async_register_entity_service(
        SERVICE_SET_IP,
        {
            vol.Required(ATTR_IP): vol.All(vol.Coerce(int), vol.Range(min=0, max=16)),
            vol.Required(ATTR_MODE): vol.In(IP_MODES),
            vol.Optional(ATTR_VALUE): vol.All(vol.Coerce(int), vol.Range(min=0, max=65535)),
        },
        "async_set_ip",
    )
    platform.async_register_entity_service(
        SERVICE_SET_LIMIT,
        {
            vol.Required(ATTR_LIMIT): vol.In(["up", "down"]),
            vol.Required(ATTR_MODE): vol.In(LIMIT_MODES),
            vol.Optional(ATTR_VALUE): vol.All(vol.Coerce(int), vol.Range(min=1, max=65535)),
        },
        "async_set_limit",
    )
    platform.async_register_entity_service(
        SERVICE_LIMIT_JOG, {vol.Required(ATTR_PULSES): SIGNED_PULSES}, "async_limit_jog"
    )
    platform.async_register_entity_service(SERVICE_READ_SETTINGS, None, "async_read_settings")


class SdnCover(SdnMotorEntity, CoverEntity):
    """A masking shade.

    Home Assistant: 100 = open = shade at its UP limit (rolled up / screen uncovered).
    Somfy SDN:        0 % = UP limit (0 pulses), 100 % = DOWN limit.
    """

    _attr_name = None
    _attr_device_class = CoverDeviceClass.SHADE
    _attr_supported_features = (
        CoverEntityFeature.OPEN | CoverEntityFeature.CLOSE | CoverEntityFeature.STOP | CoverEntityFeature.SET_POSITION
    )

    @property
    def current_cover_position(self) -> int | None:
        state = self.state_data
        if state is None or state.percent is None:
            return None
        return 100 - max(0, min(100, state.percent))

    @property
    def is_closed(self) -> bool | None:
        pos = self.current_cover_position
        return None if pos is None else pos == 0

    def _moving(self, direction: Direction) -> bool:
        state = self.state_data
        return bool(state and state.status and state.status.running and state.status.direction == direction)

    @property
    def is_opening(self) -> bool:
        return self._moving(Direction.UP)

    @property
    def is_closing(self) -> bool:
        return self._moving(Direction.DOWN)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        state = self.state_data
        attrs: dict[str, Any] = {"sdn_address": self.motor.address, "role": self.motor.role}
        if state:
            attrs["intermediate_position"] = state.ip
            attrs["position_pulses"] = state.pulses
            if state.status:
                attrs["last_stop_cause"] = state.status.cause_text
        if limits := self.coordinator.limits.get(self.motor.address):
            attrs["up_limit_pulses"] = limits.up
            attrs["down_limit_pulses"] = limits.down
        if table := self.coordinator.ip_table.get(self.motor.address):
            attrs["stored_ips"] = {
                idx: {"percent": ip.percent, "pulses": ip.pulses}
                for idx, ip in sorted(table.items())
                if ip.is_set
            }
        return attrs

    async def async_open_cover(self, **kwargs: Any) -> None:
        await self.coordinator.async_move(self.motor.address, MoveTo.UP_LIMIT)

    async def async_close_cover(self, **kwargs: Any) -> None:
        await self.coordinator.async_move(self.motor.address, MoveTo.DOWN_LIMIT)

    async def async_stop_cover(self, **kwargs: Any) -> None:
        await self.coordinator.async_stop(self.motor.address)

    async def async_set_cover_position(self, **kwargs: Any) -> None:
        await self.coordinator.async_move(self.motor.address, MoveTo.POSITION_PERCENT, 100 - kwargs[ATTR_POSITION])

    # ---- entity actions

    async def async_move_to_ip(self, ip: int) -> None:
        await self.coordinator.async_move_to_ip(self.motor.address, ip)

    async def async_move_to_pulses(self, pulses: int) -> None:
        await self.coordinator.async_move_to_pulses(self.motor.address, pulses)

    async def async_jog(self, pulses: int) -> None:
        await self.coordinator.async_jog(self.motor.address, pulses)

    async def async_set_ip(self, ip: int, mode: str, value: int | None = None) -> None:
        await self.coordinator.async_set_ip(self.motor.address, ip, mode, value)

    async def async_set_limit(self, limit: str, mode: str, value: int | None = None) -> None:
        await self.coordinator.async_set_limit(self.motor.address, limit, mode, value)

    async def async_limit_jog(self, pulses: int) -> None:
        await self.coordinator.async_limit_jog(self.motor.address, pulses)

    async def async_read_settings(self) -> None:
        await self.coordinator.async_read_settings([self.motor])
        await self.coordinator.async_read_config([self.motor])

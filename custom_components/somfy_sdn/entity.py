"""Base entity."""

from __future__ import annotations

from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN
from .coordinator import Motor, MotorState, SdnCoordinator


class SdnHubEntity(CoordinatorEntity[SdnCoordinator]):
    """Entity attached to the masking controller (all motors)."""

    _attr_has_entity_name = True

    def __init__(self, coordinator: SdnCoordinator, key: str) -> None:
        super().__init__(coordinator)
        entry_id = coordinator.config_entry.entry_id
        self._attr_unique_id = f"{entry_id}_{key}"
        self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, entry_id)})


class SdnMotorEntity(CoordinatorEntity[SdnCoordinator]):
    """Entity for a single motor."""

    _attr_has_entity_name = True

    def __init__(self, coordinator: SdnCoordinator, motor: Motor) -> None:
        super().__init__(coordinator)
        self.motor = motor
        self._attr_unique_id = motor.address
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, motor.address)},
            name=f"Masking {motor.role.title()}",
            manufacturer="Somfy",
            model="Sonesse 30 RS485",
            # serial_number and sw_version are read from the motor (SdnCoordinator.async_read_device_info)
            via_device=(DOMAIN, coordinator.config_entry.entry_id),
        )

    @property
    def state_data(self) -> MotorState | None:
        return (self.coordinator.data or {}).get(self.motor.address)

    @property
    def available(self) -> bool:
        state = self.state_data
        return super().available and state is not None and state.available

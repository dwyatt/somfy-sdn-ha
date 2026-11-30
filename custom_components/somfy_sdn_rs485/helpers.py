"""Small Home Assistant compatibility helpers."""

from __future__ import annotations

from homeassistant.helpers import device_registry as dr

from .const import DOMAIN


def get_device(registry: dr.DeviceRegistry, key: str, config_entry_id: str) -> dr.DeviceEntry | None:
    """The device this entry registered with identifier (DOMAIN, key): a motor address or a group's subentry id.

    Newer Home Assistant versions scope device identifiers to a config entry and deprecate the global
    ``async_get_device`` lookup; older ones (the integration supports 2026.5+) only have the global lookup.
    """
    if lookup := getattr(registry, "async_get_device_by_identifier", None):
        return lookup((DOMAIN, key), config_entry_id)
    return registry.async_get_device(identifiers={(DOMAIN, key)})


_HAS_VIA_DEVICE_ID = "via_device_id" in getattr(dr.DeviceInfo, "__annotations__", {})


def via_hub(hub_device_id: str | None, config_entry_id: str) -> dict[str, object]:
    """DeviceInfo keys linking a device to the controller (hub) device.

    Newer Home Assistant versions take the hub's device-registry id (``via_device_id``) and deprecate the
    identifier-based ``via_device``; older ones only accept ``via_device``.
    """
    if _HAS_VIA_DEVICE_ID:
        return {"via_device_id": hub_device_id} if hub_device_id else {}
    return {"via_device": (DOMAIN, config_entry_id)}

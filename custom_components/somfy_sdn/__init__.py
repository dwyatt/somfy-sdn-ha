"""Somfy SDN (RS485) motors via an ESPHome serial proxy or any serial port."""

from __future__ import annotations

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryNotReady, HomeAssistantError
from homeassistant.helpers import device_registry as dr

from .const import CONF_PORT, DOMAIN
from .coordinator import SdnCoordinator
from .pysomfysdn.bus import SdnBus, SdnError

PLATFORMS = [Platform.BUTTON, Platform.COVER, Platform.NUMBER, Platform.SELECT, Platform.TEXT]

type SdnConfigEntry = ConfigEntry[SdnCoordinator]


async def async_setup_entry(hass: HomeAssistant, entry: SdnConfigEntry) -> bool:
    bus = SdnBus(entry.data[CONF_PORT])
    try:
        await bus.connect()
    except ConfigEntryNotReady:
        raise
    except (OSError, TimeoutError, ConnectionError, ValueError, SdnError, HomeAssistantError) as err:
        raise ConfigEntryNotReady(f"Cannot open SDN bus: {err}") from err

    coordinator = SdnCoordinator(hass, entry, bus)
    try:
        await coordinator.async_config_entry_first_refresh()
    except Exception:
        await bus.close()
        raise

    entry.runtime_data = coordinator

    hub = dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, entry.entry_id)},
        name=entry.title,
        manufacturer="Somfy",
        model="SDN controller",
    )
    coordinator.hub_device_id = hub.id

    entry.async_on_unload(entry.add_update_listener(_async_reload))
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    # Limits, stored IPs, motor settings and firmware info: ~23 queries per motor, so read them in the background
    entry.async_create_background_task(hass, coordinator.async_read_all(), "somfy_sdn_read_settings")
    return True


async def _async_reload(hass: HomeAssistant, entry: SdnConfigEntry) -> None:
    await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: SdnConfigEntry) -> bool:
    unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unloaded:
        await entry.runtime_data.bus.close()
    return unloaded


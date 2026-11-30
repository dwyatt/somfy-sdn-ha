"""Config and options flow for Somfy SDN screen masking."""

from __future__ import annotations

import logging
from typing import Any

import voluptuous as vol

from homeassistant.config_entries import (
    SOURCE_RECONFIGURE,
    ConfigEntry,
    ConfigEntryState,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
)
from homeassistant.core import callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.selector import (
    BooleanSelector,
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    SerialPortSelector,
    TextSelector,
    TextSelectorConfig,
)

from . import sdn
from .bus import SdnBus, SdnError
from .const import (
    CONF_GROUP_MODE,
    CONF_MOTORS,
    CONF_POLL_INTERVAL,
    CONF_PORT,
    CONF_PRESETS,
    CONF_ZERO_BASED_IP,
    DEFAULT_POLL_INTERVAL,
    DEFAULT_PRESETS,
    DOMAIN,
    GROUP_MODE_BROADCAST,
    GROUP_MODE_UNICAST,
    ROLES,
    parse_presets,
)
from .sdn import Msg

_LOGGER = logging.getLogger(__name__)


async def discover_on_bus(bus: SdnBus) -> dict[str, str]:
    """Broadcast GET_NODE_ADDR on an open bus and return {address: label}."""
    found: dict[str, str] = {}
    replies = await bus.collect(Msg.GET_NODE_ADDR, Msg.POST_NODE_ADDR, window=1.5)
    for frame in sorted(replies, key=lambda f: f.src):
        addr = sdn.format_address(frame.src)
        try:
            label = sdn.parse_label((await bus.request(frame.src, Msg.GET_NODE_LABEL, Msg.POST_NODE_LABEL)).data)
        except SdnError:
            label = ""
        found[addr] = label
    return found


async def discover_motors(port: str) -> dict[str, str]:
    """Open the bus, discover, and close it again."""
    bus = SdnBus(port)
    await bus.connect()
    try:
        return await discover_on_bus(bus)
    finally:
        await bus.close()


_DISCOVERY_ERRORS = (OSError, TimeoutError, ConnectionError, ValueError, SdnError, HomeAssistantError)


class SdnConfigFlow(ConfigFlow, domain=DOMAIN):
    """Set up the masking controller."""

    VERSION = 1

    def __init__(self) -> None:
        self._port: str | None = None
        self._discovered: dict[str, str] = {}

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        return SdnOptionsFlow()

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            port = user_input[CONF_PORT]
            self._async_abort_entries_match({CONF_PORT: port})
            try:
                self._discovered = await discover_motors(port)
            except _DISCOVERY_ERRORS as err:
                _LOGGER.debug("Could not open %s: %s", port, err)
                errors["base"] = "cannot_connect"
            except Exception:
                _LOGGER.exception("Unexpected error opening SDN bus")
                errors["base"] = "unknown"
            else:
                self._port = port
                return await self.async_step_motors()

        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema({vol.Required(CONF_PORT): SerialPortSelector()}),
            errors=errors,
        )

    async def async_step_reconfigure(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Rescan the bus and reassign the masking edges of an existing entry."""
        entry = self._get_reconfigure_entry()
        errors: dict[str, str] = {}
        if user_input is not None:
            port = user_input[CONF_PORT]
            try:
                if entry.state is ConfigEntryState.LOADED and port == entry.data[CONF_PORT]:
                    # The running integration holds the port (one subscriber per serial proxy),
                    # so scan through its bus; the bus lock interleaves this with polling.
                    self._discovered = await discover_on_bus(entry.runtime_data.bus)
                else:
                    self._discovered = await discover_motors(port)
            except _DISCOVERY_ERRORS as err:
                _LOGGER.debug("Could not scan %s: %s", port, err)
                errors["base"] = "cannot_connect"
            except Exception:
                _LOGGER.exception("Unexpected error scanning SDN bus")
                errors["base"] = "unknown"
            else:
                self._port = port
                return await self.async_step_motors()

        return self.async_show_form(
            step_id="reconfigure",
            data_schema=vol.Schema(
                {vol.Required(CONF_PORT, default=entry.data[CONF_PORT]): SerialPortSelector()}
            ),
            errors=errors,
        )

    def _finish_reconfigure(self, motors: dict[str, str]) -> ConfigFlowResult:
        entry = self._get_reconfigure_entry()
        old: dict[str, str] = entry.data[CONF_MOTORS]
        # Entities are keyed by motor address and named after the edge. A motor that changed edge
        # or was unassigned loses its device + entities, so they come back under the new edge's
        # names (otherwise cover.masking_left could end up driving the right edge).
        new_role = {addr: role for role, addr in motors.items()}
        registry = dr.async_get(self.hass)
        for role, addr in old.items():
            if new_role.get(addr) != role and (device := registry.async_get_device({(DOMAIN, addr)})):
                registry.async_update_device(device.id, remove_config_entry_id=entry.entry_id)
        return self.async_update_reload_and_abort(
            entry,
            unique_id="-".join(sorted(motors.values())),
            data_updates={CONF_PORT: self._port, CONF_MOTORS: motors},
        )

    async def async_step_motors(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        reconfiguring = self.source == SOURCE_RECONFIGURE
        current: dict[str, str] = self._get_reconfigure_entry().data[CONF_MOTORS] if reconfiguring else {}
        if user_input is not None:
            motors: dict[str, str] = {}
            for role in ROLES:
                if value := (user_input.get(role) or "").strip():
                    try:
                        motors[role] = sdn.format_address(sdn.parse_address(value))
                    except ValueError:
                        errors[role] = "invalid_address"
            if not motors and not errors:
                errors["base"] = "no_motors"
            elif len(set(motors.values())) != len(motors):
                errors["base"] = "duplicate_address"
            if not errors and reconfiguring:
                unique_id = "-".join(sorted(motors.values()))
                entry_id = self._get_reconfigure_entry().entry_id
                if any(
                    e.unique_id == unique_id and e.entry_id != entry_id
                    for e in self._async_current_entries(include_ignore=False)
                ):
                    errors["base"] = "already_configured_other"
                else:
                    return self._finish_reconfigure(motors)
            if not errors:
                await self.async_set_unique_id("-".join(sorted(motors.values())))
                self._abort_if_unique_id_configured()
                return self.async_create_entry(
                    title="Screen Masking",
                    data={CONF_PORT: self._port, CONF_MOTORS: motors},
                    options={
                        CONF_PRESETS: DEFAULT_PRESETS,
                        CONF_ZERO_BASED_IP: False,
                        CONF_GROUP_MODE: GROUP_MODE_UNICAST,
                        CONF_POLL_INTERVAL: DEFAULT_POLL_INTERVAL,
                    },
                )

        options = [
            SelectOptionDict(value=addr, label=f"{addr}  {label}".strip())
            for addr, label in self._discovered.items()
        ] + [
            SelectOptionDict(value=addr, label=f"{addr}  (not answering)")
            for addr in current.values()
            if addr not in self._discovered
        ]
        # Reconfigure keeps the current assignments, even for a motor that didn't answer this time,
        # so a briefly silent motor isn't dropped. Then pre-fill empty roles by matching motor labels
        # like "Top"/"Left", else in discovery order.
        defaults: dict[str, str] = dict(current)
        remaining = [a for a in self._discovered if a not in current.values()]
        for role in ROLES:
            if role in defaults:
                continue
            match = next((a for a in remaining if role in self._discovered[a].lower()), None)
            if match:
                defaults[role] = match
                remaining.remove(match)
        for role in ROLES:
            if role not in defaults and remaining:
                defaults[role] = remaining.pop(0)

        selector = SelectSelector(
            SelectSelectorConfig(options=options, custom_value=True, mode=SelectSelectorMode.DROPDOWN)
        )
        schema = vol.Schema(
            {
                vol.Optional(role, description={"suggested_value": defaults.get(role)}): selector
                for role in ROLES
            }
        )
        return self.async_show_form(
            step_id="motors",
            data_schema=schema,
            errors=errors,
            description_placeholders={
                "count": str(len(self._discovered)),
                "found": "\n".join(f"- `{a}` {l}" for a, l in self._discovered.items()) or "- none",
                "missing": "".join(
                    f"\n\nAssigned but not answering: `{a}` ({r.title()})."
                    for r, a in current.items()
                    if a not in self._discovered
                ),
            },
        )


class SdnOptionsFlow(OptionsFlow):
    """Presets and behaviour."""

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            try:
                parse_presets(user_input[CONF_PRESETS])
            except ValueError:
                errors[CONF_PRESETS] = "invalid_presets"
            else:
                user_input[CONF_POLL_INTERVAL] = int(user_input[CONF_POLL_INTERVAL])
                return self.async_create_entry(data=user_input)

        opts = {**self.config_entry.options, **(user_input or {})}
        schema = vol.Schema(
            {
                vol.Required(CONF_PRESETS, default=opts.get(CONF_PRESETS, DEFAULT_PRESETS)): TextSelector(
                    TextSelectorConfig(multiline=True)
                ),
                vol.Required(CONF_GROUP_MODE, default=opts.get(CONF_GROUP_MODE, GROUP_MODE_UNICAST)): SelectSelector(
                    SelectSelectorConfig(
                        options=[GROUP_MODE_UNICAST, GROUP_MODE_BROADCAST],
                        translation_key=CONF_GROUP_MODE,
                        mode=SelectSelectorMode.LIST,
                    )
                ),
                vol.Required(CONF_ZERO_BASED_IP, default=opts.get(CONF_ZERO_BASED_IP, False)): BooleanSelector(),
                vol.Required(
                    CONF_POLL_INTERVAL, default=opts.get(CONF_POLL_INTERVAL, DEFAULT_POLL_INTERVAL)
                ): NumberSelector(
                    NumberSelectorConfig(min=5, max=600, step=1, unit_of_measurement="s", mode=NumberSelectorMode.BOX)
                ),
            }
        )
        return self.async_show_form(step_id="init", data_schema=schema, errors=errors)

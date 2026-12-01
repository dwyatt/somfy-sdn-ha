"""Config flow (port + motors), preset-group subentry flow, and options flow for Somfy SDN."""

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
    ConfigSubentryData,
    ConfigSubentryFlow,
    OptionsFlow,
    SubentryFlowResult,
)
from homeassistant.core import callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.selector import (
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

from .const import (
    CONF_GROUP_ADDRESS,
    CONF_GROUP_MODE,
    CONF_MOTORS,
    CONF_NAME,
    CONF_POLL_INTERVAL,
    CONF_PORT,
    CONF_PRESETS,
    DEFAULT_POLL_INTERVAL,
    DEFAULT_PRESETS,
    DEFAULT_TITLE,
    DOMAIN,
    GROUP_MODE_BROADCAST,
    GROUP_MODE_MULTICAST,
    GROUP_MODE_UNICAST,
    SUBENTRY_PRESET_GROUP,
    parse_presets,
)
from .coordinator import GroupSlotsFull, stored_group_address
from .helpers import get_device
from .pysomfysdn import protocol as sdn
from .pysomfysdn.bus import SdnBus, SdnError
from .pysomfysdn.protocol import Msg

_LOGGER = logging.getLogger(__name__)

DEFAULT_GROUP_NAME = "All motors"
DISCOVERY_WINDOW = 1.5  # seconds to gather replies to the broadcast address scan


async def discover_on_bus(bus: SdnBus) -> dict[str, str]:
    """Broadcast GET_NODE_ADDR on an open bus and return {address: label}."""
    found: dict[str, str] = {}
    replies = await bus.collect(Msg.GET_NODE_ADDR, Msg.POST_NODE_ADDR, window=DISCOVERY_WINDOW)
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


def _unique_id(motors: dict[str, str]) -> str:
    return "-".join(sorted(motors))


class SdnConfigFlow(ConfigFlow, domain=DOMAIN):
    """Set up an SDN bus: pick the serial port, then choose and name the motors."""

    VERSION = 1

    def __init__(self) -> None:
        self._port: str | None = None
        self._discovered: dict[str, str] = {}
        self._selected: list[str] = []

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        return SdnOptionsFlow()

    @classmethod
    @callback
    def async_get_supported_subentry_types(cls, config_entry: ConfigEntry) -> dict[str, type[ConfigSubentryFlow]]:
        return {SUBENTRY_PRESET_GROUP: PresetGroupSubentryFlow}

    def _current_motors(self) -> dict[str, str]:
        return dict(self._get_reconfigure_entry().data[CONF_MOTORS]) if self.source == SOURCE_RECONFIGURE else {}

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
        """Rescan the bus, then change which motors are used and what they're called."""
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
            data_schema=vol.Schema({vol.Required(CONF_PORT, default=entry.data[CONF_PORT]): SerialPortSelector()}),
            errors=errors,
        )

    async def async_step_motors(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Choose which motors on the bus this entry controls."""
        errors: dict[str, str] = {}
        current = self._current_motors()
        if user_input is not None:
            selected: list[str] = []
            for value in user_input.get(CONF_MOTORS, []):
                try:
                    addr = sdn.format_address(sdn.parse_address(value))
                except ValueError:
                    errors[CONF_MOTORS] = "invalid_address"
                    break
                if addr not in selected:
                    selected.append(addr)
            if not selected and not errors:
                errors["base"] = "no_motors"
            if not errors:
                self._selected = selected
                return await self.async_step_names()

        options = [
            SelectOptionDict(value=addr, label=f"{addr}  {label}".strip()) for addr, label in self._discovered.items()
        ] + [
            SelectOptionDict(value=addr, label=f"{addr}  {name} (not answering)")
            for addr, name in current.items()
            if addr not in self._discovered
        ]
        # Reconfigure keeps the current motors, even one that didn't answer this time, so a briefly
        # silent motor isn't dropped. A first setup selects everything that answered.
        default = list(current) if current else list(self._discovered)
        return self.async_show_form(
            step_id="motors",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_MOTORS, default=default): SelectSelector(
                        SelectSelectorConfig(
                            options=options, multiple=True, custom_value=True, mode=SelectSelectorMode.LIST
                        )
                    )
                }
            ),
            errors=errors,
            description_placeholders={
                "count": str(len(self._discovered)),
                "missing": "".join(
                    f"\n\nNot answering: `{a}` ({n})." for a, n in current.items() if a not in self._discovered
                ),
            },
        )

    async def async_step_names(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Name each motor. The name becomes its device name (and, on first setup, its entity IDs)."""
        current = self._current_motors()
        errors: dict[str, str] = {}
        if user_input is not None:
            motors = {addr: (user_input.get(addr) or "").strip() for addr in self._selected}
            names = [n for n in motors.values() if n]
            if len(names) != len(motors):
                errors["base"] = "missing_name"
            elif len({n.casefold() for n in names}) != len(names):
                errors["base"] = "duplicate_name"
            elif self.source == SOURCE_RECONFIGURE:
                entry_id = self._get_reconfigure_entry().entry_id
                if any(
                    e.unique_id == _unique_id(motors) and e.entry_id != entry_id
                    for e in self._async_current_entries(include_ignore=False)
                ):
                    errors["base"] = "already_configured_other"
                else:
                    return self._finish_reconfigure(motors)
            else:
                await self.async_set_unique_id(_unique_id(motors))
                self._abort_if_unique_id_configured()
                return self.async_create_entry(
                    title=DEFAULT_TITLE,
                    data={CONF_PORT: self._port, CONF_MOTORS: motors},
                    options={CONF_POLL_INTERVAL: DEFAULT_POLL_INTERVAL},
                    subentries=[
                        ConfigSubentryData(
                            data={
                                CONF_NAME: DEFAULT_GROUP_NAME,
                                CONF_MOTORS: list(motors),
                                CONF_PRESETS: DEFAULT_PRESETS,
                                CONF_GROUP_MODE: GROUP_MODE_UNICAST,
                            },
                            subentry_type=SUBENTRY_PRESET_GROUP,
                            title=DEFAULT_GROUP_NAME,
                            unique_id=None,
                        )
                    ],
                )

        def default_name(addr: str) -> str:
            return current.get(addr) or self._discovered.get(addr) or f"Motor {addr}"

        schema = vol.Schema(
            {
                vol.Required(addr, default=(user_input or {}).get(addr, default_name(addr))): TextSelector()
                for addr in self._selected
            }
        )
        return self.async_show_form(step_id="names", data_schema=schema, errors=errors)

    def _finish_reconfigure(self, motors: dict[str, str]) -> ConfigFlowResult:
        entry = self._get_reconfigure_entry()
        removed = set(entry.data[CONF_MOTORS]) - set(motors)
        registry = dr.async_get(self.hass)
        for addr in removed:
            if device := get_device(registry, addr, entry.entry_id):
                registry.async_remove_device(device.id)
        # Preset groups keep any removed motor in their stored list: the coordinator ignores addresses
        # that aren't configured motors, and the group form only offers (and saves) current ones. Rewriting
        # the subentries here would fire a second reload on top of the one this update triggers.
        # The entry's update listener reloads it.
        return self.async_update_and_abort(
            entry,
            unique_id=_unique_id(motors),
            data_updates={CONF_PORT: self._port, CONF_MOTORS: motors},
        )


class PresetGroupSubentryFlow(ConfigSubentryFlow):
    """Add or edit a preset group: motors that move to the same intermediate position (IP) together."""

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> SubentryFlowResult:
        return await self._async_step_group("user", user_input, None)

    async def async_step_reconfigure(self, user_input: dict[str, Any] | None = None) -> SubentryFlowResult:
        return await self._async_step_group("reconfigure", user_input, self._get_reconfigure_subentry().data)

    async def _async_step_group(
        self, step_id: str, user_input: dict[str, Any] | None, current: Any
    ) -> SubentryFlowResult:
        entry = self._get_entry()
        motors: dict[str, str] = dict(entry.data[CONF_MOTORS])
        errors: dict[str, str] = {}
        placeholders = {"motor": "", "error": ""}
        if user_input is not None:
            name = user_input[CONF_NAME].strip()
            members = [a for a in motors if a in user_input.get(CONF_MOTORS, [])]
            editing = self._get_reconfigure_subentry().subentry_id if step_id == "reconfigure" else None
            others = [
                s.title
                for s in entry.subentries.values()
                if s.subentry_type == SUBENTRY_PRESET_GROUP and s.subentry_id != editing
            ]
            if not name:
                errors[CONF_NAME] = "missing_name"
            elif name.casefold() in {t.casefold() for t in others}:
                errors[CONF_NAME] = "duplicate_group"
            if not members:
                errors[CONF_MOTORS] = "no_motors"
            try:
                parse_presets(user_input[CONF_PRESETS])
            except ValueError:
                errors[CONF_PRESETS] = "invalid_presets"
            if user_input[CONF_GROUP_MODE] == GROUP_MODE_BROADCAST and len(members) != len(motors):
                # A broadcast reaches every motor on the bus, not just the group's.
                errors[CONF_GROUP_MODE] = "broadcast_needs_all_motors"
            data = {
                CONF_NAME: name,
                CONF_MOTORS: members,
                CONF_PRESETS: user_input[CONF_PRESETS],
                CONF_GROUP_MODE: user_input[CONF_GROUP_MODE],
            }
            if not errors:
                await self._async_sync_motors(entry, editing, current, data, errors, placeholders)
            if not errors:
                if step_id == "user":
                    return self.async_create_entry(title=name, data=data)
                # The entry's update listener reloads it.
                return self.async_update_and_abort(entry, self._get_reconfigure_subentry(), title=name, data=data)

        values = {**(current or {}), **(user_input or {})}
        schema = vol.Schema(
            {
                vol.Required(CONF_NAME, default=values.get(CONF_NAME, "")): TextSelector(),
                vol.Required(CONF_MOTORS, default=list(values.get(CONF_MOTORS, motors))): SelectSelector(
                    SelectSelectorConfig(
                        options=[SelectOptionDict(value=a, label=f"{n} ({a})") for a, n in motors.items()],
                        multiple=True,
                        mode=SelectSelectorMode.LIST,
                    )
                ),
                vol.Required(CONF_PRESETS, default=values.get(CONF_PRESETS, DEFAULT_PRESETS)): TextSelector(
                    TextSelectorConfig(multiline=True)
                ),
                vol.Required(CONF_GROUP_MODE, default=values.get(CONF_GROUP_MODE, GROUP_MODE_UNICAST)): SelectSelector(
                    SelectSelectorConfig(
                        options=[GROUP_MODE_UNICAST, GROUP_MODE_MULTICAST, GROUP_MODE_BROADCAST],
                        translation_key=CONF_GROUP_MODE,
                        mode=SelectSelectorMode.LIST,
                    )
                ),
            }
        )
        return self.async_show_form(
            step_id=step_id,
            data_schema=schema,
            errors=errors,
            description_placeholders=placeholders,
        )

    async def _async_sync_motors(
        self,
        entry: ConfigEntry,
        editing: str | None,
        current: Any,
        data: dict[str, Any],
        errors: dict[str, str],
        placeholders: dict[str, str],
    ) -> None:
        """Write (or clear) the group's SDN group address in the motors, and store it in ``data``."""
        previous = stored_group_address(current)
        if data[CONF_GROUP_MODE] != GROUP_MODE_MULTICAST and previous is None:
            return
        if entry.state is not ConfigEntryState.LOADED:
            errors["base"] = "not_loaded"
            return
        coordinator = entry.runtime_data
        others = {
            a
            for s in entry.subentries.values()
            if s.subentry_type == SUBENTRY_PRESET_GROUP and s.subentry_id != editing
            if (a := stored_group_address(s.data)) is not None
        }
        multicast = data[CONF_GROUP_MODE] == GROUP_MODE_MULTICAST
        try:
            address = await coordinator.async_sync_group_address(
                previous if multicast else None,
                data[CONF_MOTORS] if multicast else [],
                previous=previous,
                exclude=frozenset(others),
            )
        except GroupSlotsFull as err:
            errors["base"] = "no_free_group_slot"
            placeholders["motor"] = str(err)
        except (SdnError, OSError, ConnectionError, TimeoutError, HomeAssistantError) as err:
            _LOGGER.debug("Could not write SDN group address: %s", err)
            errors["base"] = "group_sync_failed"
            placeholders["error"] = str(err)
        else:
            if multicast and address is not None:
                data[CONF_GROUP_ADDRESS] = sdn.format_address(address)


class SdnOptionsFlow(OptionsFlow):
    """Polling behaviour (presets live in the preset groups)."""

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if user_input is not None:
            return self.async_create_entry(data={CONF_POLL_INTERVAL: int(user_input[CONF_POLL_INTERVAL])})

        schema = vol.Schema(
            {
                vol.Required(
                    CONF_POLL_INTERVAL,
                    default=self.config_entry.options.get(CONF_POLL_INTERVAL, DEFAULT_POLL_INTERVAL),
                ): NumberSelector(
                    NumberSelectorConfig(min=5, max=600, step=1, unit_of_measurement="s", mode=NumberSelectorMode.BOX)
                ),
            }
        )
        return self.async_show_form(step_id="init", data_schema=schema)

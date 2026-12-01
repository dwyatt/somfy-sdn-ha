"""Polling coordinator and command layer for the SDN motors."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import timedelta
import logging
import time

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.debounce import Debouncer
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .const import (
    CONF_GROUP_ADDRESS,
    CONF_GROUP_MODE,
    CONF_MOTORS,
    CONF_NAME,
    CONF_POLL_INTERVAL,
    CONF_PRESETS,
    DEFAULT_JOG_STEP,
    DEFAULT_POLL_INTERVAL,
    DEFAULT_PRESETS,
    DOMAIN,
    FAST_POLL,
    FAST_POLL_DURATION,
    GROUP_MODE_BROADCAST,
    GROUP_MODE_MULTICAST,
    GROUP_SETTLE,
    IP_MATCH_TOLERANCE,
    IP_MODE_CURRENT,
    PENDING_GRACE,
    IP_MODE_DELETE,
    IP_MODE_PERCENT,
    IP_MODE_PULSES,
    SUBENTRY_PRESET_GROUP,
    parse_presets,
)
from .helpers import get_device
from .pysomfysdn import protocol as sdn
from .pysomfysdn.bus import SdnBus, SdnError, SdnTimeout
from .pysomfysdn.protocol import IntermediatePosition, IpFunction, Limit, LimitFunction, Limits, Msg, MoveTo

_LOGGER = logging.getLogger(__name__)


@dataclass(slots=True)
class MotorState:
    available: bool
    percent: int | None = None  # Somfy convention: 0 = up limit, 100 = down limit
    pulses: int | None = None
    ip: int | None = None
    status: sdn.Status | None = None


@dataclass(frozen=True, slots=True)
class Motor:
    name: str
    address: str

    @property
    def addr(self) -> bytes:
        return sdn.parse_address(self.address)


@dataclass(slots=True)
class PresetGroup:
    """Motors that move to the same IP together (a config subentry)."""

    id: str
    name: str
    motors: list[Motor]
    presets: dict[int, str] = field(default_factory=dict)  # IP index -> preset name
    broadcast: bool = False  # only honoured when the group holds every motor on the bus
    group_address: bytes | None = None  # SDN group address (01.01.xx) the members hold, in multicast mode


class GroupSlotsFull(Exception):
    """A motor has no free group-address slot; the message is the motor name."""


def stored_group_address(data) -> bytes | None:
    """The SDN group address a preset group's stored data says its motors hold (multicast mode only)."""
    if not data or data.get(CONF_GROUP_MODE) != GROUP_MODE_MULTICAST or not data.get(CONF_GROUP_ADDRESS):
        return None
    try:
        addr = sdn.parse_address(data[CONF_GROUP_ADDRESS])
    except ValueError:
        return None
    return addr if sdn.is_group_address(addr) else None


class SdnCoordinator(DataUpdateCoordinator[dict[str, MotorState]]):
    """Owns the bus; polls status/position and sends commands."""

    config_entry: ConfigEntry

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry, bus: SdnBus) -> None:
        self.slow_interval = timedelta(seconds=entry.options.get(CONF_POLL_INTERVAL, DEFAULT_POLL_INTERVAL))
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=DOMAIN,
            update_interval=self.slow_interval,
            always_update=False,
            # Default cooldown is 10 s, which would delay fast polling after back-to-back commands
            request_refresh_debouncer=Debouncer(hass, _LOGGER, cooldown=0.3, immediate=True),
        )
        self.bus = bus
        self.hub_device_id: str | None = None  # set by async_setup_entry once the hub device exists
        self.motors = [Motor(name, address) for address, name in entry.data[CONF_MOTORS].items()]
        by_address = {m.address: m for m in self.motors}
        self.groups: dict[str, PresetGroup] = {}
        for subentry_id, subentry in entry.subentries.items():
            if subentry.subentry_type != SUBENTRY_PRESET_GROUP:
                continue
            data = subentry.data
            try:
                presets = parse_presets(data.get(CONF_PRESETS, DEFAULT_PRESETS))
            except ValueError as err:
                _LOGGER.warning("Preset group %s has invalid presets: %s", subentry.title, err)
                presets = {}
            self.groups[subentry_id] = PresetGroup(
                id=subentry_id,
                name=data.get(CONF_NAME, subentry.title),
                motors=[by_address[a] for a in data.get(CONF_MOTORS, []) if a in by_address],
                presets=presets,
                broadcast=data.get(CONF_GROUP_MODE) == GROUP_MODE_BROADCAST,
                group_address=stored_group_address(data),
            )
        self._fast_until = 0.0
        # Settings read from the motors (refreshed at startup and after every change)
        self.limits: dict[str, Limits | None] = {}
        self.ip_table: dict[str, dict[int, IntermediatePosition]] = {}
        self.speeds: dict[str, sdn.RollingSpeed] = {}
        self.directions: dict[str, sdn.MotorDirection | int] = {}
        self.labels: dict[str, str] = {}
        # Per-motor jog step in pulses (owned by the "Jog step" number entities)
        self.jog_steps: dict[str, int] = {}
        # Preset IP last selected per preset group (tie-break when presets share positions)
        self._last_group_ip: dict[str, int] = {}
        # Preset move in progress per group: (IP, monotonic time commanded). Shown while it runs.
        self._pending_group_ip: dict[str, tuple[int, float]] = {}

    # ------------------------------------------------------------------ polling

    async def _async_update_data(self) -> dict[str, MotorState]:
        try:
            await self.bus.connect()
        except (OSError, TimeoutError, ConnectionError, ValueError, SdnError, HomeAssistantError) as err:
            raise UpdateFailed(f"Cannot open SDN bus: {err}") from err

        data: dict[str, MotorState] = {}
        for motor in self.motors:
            data[motor.address] = await self._poll_motor(motor)

        if not any(s.available for s in data.values()):
            raise UpdateFailed("No SDN motor answered")

        self._expire_pending(data)
        moving = any(s.status and s.status.running for s in data.values())
        if moving:
            self._fast_until = max(self._fast_until, time.monotonic() + 3)
        self.update_interval = FAST_POLL if time.monotonic() < self._fast_until else self.slow_interval
        return data

    def _expire_pending(self, data: dict[str, MotorState]) -> None:
        """Forget preset moves whose motors have all stopped (once the motors had time to start)."""
        now = time.monotonic()
        for group_id, (_ip, since) in list(self._pending_group_ip.items()):
            group = self.groups.get(group_id)
            states = [data.get(m.address) for m in group.motors] if group else []
            running = any(s and s.status and s.status.running for s in states)
            if not running and now - since >= PENDING_GRACE:
                del self._pending_group_ip[group_id]

    async def _read_status_position(self, motor: Motor) -> tuple[sdn.Status, sdn.Position]:
        status = sdn.parse_status(
            (await self.bus.request(motor.addr, Msg.GET_MOTOR_STATUS, Msg.POST_MOTOR_STATUS)).data
        )
        pos = sdn.parse_position(
            (await self.bus.request(motor.addr, Msg.GET_MOTOR_POSITION, Msg.POST_MOTOR_POSITION)).data
        )
        return status, pos

    async def _poll_motor(self, motor: Motor) -> MotorState:
        try:
            status, pos = await self._read_status_position(motor)
        except SdnTimeout:
            _LOGGER.debug("Motor %s (%s) did not answer", motor.name, motor.address)
            return MotorState(available=False)
        except (SdnError, ValueError) as err:
            _LOGGER.debug("Motor %s (%s) poll failed: %s", motor.name, motor.address, err)
            return MotorState(available=False)
        if status.status in (sdn.MotorStatus.BLOCKED, sdn.MotorStatus.LOCKED) or status.cause >= 0x20 and status.cause != 0xFF:
            _LOGGER.warning(
                "SDN motor %s (%s) status=%s cause=%s",
                motor.name,
                motor.address,
                sdn.MotorStatus(status.status).name if status.status <= 3 else status.status,
                status.cause_text,
            )
        return MotorState(available=True, percent=pos.percent, pulses=pos.pulses, ip=pos.ip, status=status)

    def _boost(self) -> None:
        self._fast_until = time.monotonic() + FAST_POLL_DURATION
        self.update_interval = FAST_POLL

    # ------------------------------------------------------------------ commands

    async def _command(
        self,
        motors: list[Motor],
        msg: Msg,
        data: bytes,
        *,
        broadcast: bool = False,
        multicast: bytes | None = None,
        done: Callable[[Motor, sdn.Status, sdn.Position], bool] | None = None,
        pending: tuple[str, int] | None = None,
        boost: bool = True,
    ) -> None:
        """Send ``msg`` to ``motors``: one group/broadcast frame if asked for, else one ACKed frame each.

        A group or broadcast frame gets no ACK. With ``done``, each motor is polled shortly afterwards and
        ``done(motor, status, position)`` says whether it acted on the frame; any that didn't (or didn't answer)
        get the command directly, ACKed, so they still act and a refusal is reported.

        Any command to a motor ends the preset moves in progress for the groups it belongs to;
        ``pending`` (group id, IP) records a new one, shown by that group's Preset select until it ends.
        """
        touched = set(motors)
        for group_id, group in self.groups.items():
            if touched & set(group.motors):
                self._pending_group_ip.pop(group_id, None)
        if pending is not None:
            self._pending_group_ip[pending[0]] = (pending[1], time.monotonic())
        errors: list[str] = []
        try:
            await self.bus.connect()
            if multicast is not None:
                # One frame to an SDN group address: only the motors holding it act, all at once.
                await self.bus.send(multicast, msg, data)
                if done is not None:
                    await self._verify_group_frame(motors, msg, data, done, sdn.format_address(multicast), errors)
            elif broadcast and len(motors) > 1 and set(motors) == set(self.motors):
                # One frame, all motors start together. It reaches every motor on the bus, so it's only
                # used when the command is meant for all of them.
                await self.bus.send(sdn.BROADCAST, msg, data)
                if done is not None:
                    await self._verify_group_frame(motors, msg, data, done, "broadcast", errors)
            else:
                for motor in motors:
                    try:
                        await self.bus.command(motor.addr, msg, data)
                    except SdnError as err:
                        errors.append(f"{motor.name}: {err}")
        except (SdnError, OSError, ConnectionError, TimeoutError) as err:
            raise HomeAssistantError(f"SDN bus error: {err}") from err
        finally:
            if boost:
                self._boost()
            await self.async_request_refresh()
        if errors:
            raise HomeAssistantError("SDN command failed for " + "; ".join(errors))

    async def _verify_group_frame(
        self,
        motors: list[Motor],
        msg: Msg,
        data: bytes,
        done: Callable[[Motor, sdn.Status, sdn.Position], bool],
        via: str,
        errors: list[str],
    ) -> None:
        """Poll each motor after an unacknowledged frame and send the command directly to any that missed it."""
        await asyncio.sleep(GROUP_SETTLE)
        for motor in motors:
            try:
                acted = done(motor, *await self._read_status_position(motor))
            except (SdnError, ValueError):
                acted = False
            if acted:
                continue
            _LOGGER.warning(
                "SDN motor %s (%s) did not act on the %s frame; sending the command directly. If this keeps "
                "happening with an SDN group, re-save the preset group to rewrite the motor's group address",
                motor.name,
                motor.address,
                via,
            )
            try:
                await self.bus.command(motor.addr, msg, data)
            except SdnError as err:
                errors.append(f"{motor.name}: {err}")

    def motor(self, address: str) -> Motor:
        return next(m for m in self.motors if m.address == address)

    async def async_move(self, address: str, function: MoveTo, value: int = 0) -> None:
        await self._command([self.motor(address)], Msg.CTRL_MOVETO, sdn.moveto_data(function, value))

    async def async_move_to_ip(self, address: str, ip: int) -> None:
        await self.async_move(address, MoveTo.IP, ip)

    async def async_stop(self, address: str | None = None) -> None:
        motors = self.motors if address is None else [self.motor(address)]
        # Stopping everything broadcasts if a preset group that holds every motor is set to broadcast.
        broadcast = address is None and any(
            g.broadcast and set(g.motors) == set(self.motors) for g in self.groups.values()
        )
        await self._command(
            motors,
            Msg.CTRL_STOP,
            sdn.STOP_DATA,
            broadcast=broadcast,
            done=lambda _motor, status, _pos: not status.running,
        )

    async def async_move_group_to_ip(self, group_id: str, ip: int) -> None:
        group = self.groups[group_id]
        self._last_group_ip[group_id] = ip
        await self._command(
            group.motors,
            Msg.CTRL_MOVETO,
            sdn.moveto_data(MoveTo.IP, ip),
            broadcast=group.broadcast,
            multicast=group.group_address,
            # Heard the frame: moving, or already at that IP's position (checked on position: a motor at a
            # position shared by several IPs reports only the lowest of them).
            done=lambda motor, status, pos: status.running or self._at_ip(motor.address, pos.pulses, pos.ip, ip),
            pending=(group_id, ip),
        )

    # ---- SDN group addresses (multicast preset groups)

    async def async_read_group_slots(self, motor: Motor) -> dict[int, bytes | None]:
        """Read a motor's 16 group-address slots: {1-based slot: address or None if empty}."""
        slots: dict[int, bytes | None] = {}
        for slot in range(1, sdn.GROUP_SLOTS + 1):
            frame = await self.bus.request(
                motor.addr, Msg.GET_GROUP_ADDR, Msg.POST_GROUP_ADDR, sdn.get_group_addr_data(slot)
            )
            slots[slot] = sdn.parse_group_addr(frame.data)[1]
        return slots

    async def async_sync_group_address(
        self,
        address: bytes | None,
        members: list[str],
        *,
        previous: bytes | None = None,
        exclude: frozenset[bytes] = frozenset(),
    ) -> bytes | None:
        """Make ``address`` held by exactly the ``members`` (motor addresses) and clear ``previous``.

        With ``address`` None and ``members`` non-empty, a free group address is allocated: one not held
        by any motor (a keypad or hand-made group) and not in ``exclude``. Returns the address used.
        Raises GroupSlotsFull (with the motor name) if a member has no free slot, SdnError on bus failures
        or when every group address is taken.
        """
        await self.bus.connect()
        slots = {m.address: await self.async_read_group_slots(m) for m in self.motors}
        if address is None and members:
            held = {a for s in slots.values() for a in s.values() if a} | set(exclude)
            address = next(
                (a for a in (bytes((1, 1, x)) for x in range(1, 0xFF)) if a not in held), None
            )
            if address is None:
                raise SdnError("no unused SDN group address (01.01.01-01.01.FE) is left")
        member_set = set(members) if address is not None else set()
        # Check for room first so a failure doesn't leave the motors half-updated.
        for motor in self.motors:
            have = slots[motor.address]
            if motor.address in member_set and address not in have.values():
                if all(a is not None and a != previous for a in have.values()):
                    raise GroupSlotsFull(motor.name)
        for motor in self.motors:
            have = slots[motor.address]
            for slot, held_addr in have.items():
                if held_addr is not None and held_addr == previous and previous != address:
                    await self.bus.command(motor.addr, Msg.SET_GROUP_ADDR, sdn.group_addr_data(slot, None))
                    have[slot] = None
            want = motor.address in member_set
            holding = [slot for slot, a in have.items() if a is not None and a == address]
            if want and not holding:
                slot = next(slot for slot, a in have.items() if a is None)
                await self.bus.command(motor.addr, Msg.SET_GROUP_ADDR, sdn.group_addr_data(slot, address))
            elif not want:
                for slot in holding:
                    await self.bus.command(motor.addr, Msg.SET_GROUP_ADDR, sdn.group_addr_data(slot, None))
        return address

    # ---- precise positioning (encoder pulses; 0 = up limit, increasing downward)

    def _check_pulses(self, address: str, pulses: int) -> None:
        limits = self.limits.get(address)
        if pulses < 0 or (limits is not None and pulses > limits.down):
            top = limits.down if limits else 65535
            raise ServiceValidationError(f"Pulse position {pulses} is outside 0..{top} for this motor")

    async def async_move_to_pulses(self, address: str, pulses: int) -> None:
        self._check_pulses(address, pulses)
        await self.async_move(address, MoveTo.POSITION_PULSES, pulses)

    async def async_jog(self, address: str, pulses: int) -> None:
        """Relative move by encoder pulses: positive = down, negative = up. Stops at the limits."""
        if pulses == 0:
            return
        motor = self.motor(address)
        if abs(pulses) >= sdn.MIN_JOG_PULSES:
            await self._command([motor], Msg.CTRL_MOVEOF, sdn.jog_pulses_data(pulses))
            return
        # The motor refuses jogs below MIN_JOG_PULSES, so move to an absolute position instead.
        try:
            await self.bus.connect()
            current = sdn.parse_position(
                (await self.bus.request(motor.addr, Msg.GET_MOTOR_POSITION, Msg.POST_MOTOR_POSITION)).data
            ).pulses
        except (SdnError, OSError, ConnectionError, TimeoutError, ValueError) as err:
            raise HomeAssistantError(f"Could not read the position of {motor.name}: {err}") from err
        limits = self.limits.get(address)
        target = max(0, current + pulses)
        if limits is not None:
            target = min(target, limits.down)
        if target != current:  # already at the limit in that direction: nothing to do, like a jog
            await self.async_move(address, MoveTo.POSITION_PULSES, target)

    async def async_jog_step(self, address: str, direction: int) -> None:
        await self.async_jog(address, direction * self.jog_steps.get(address, DEFAULT_JOG_STEP))

    async def async_next_ip(self, address: str, down: bool) -> None:
        func = sdn.MoveOf.NEXT_IP_DOWN if down else sdn.MoveOf.NEXT_IP_UP
        await self._command([self.motor(address)], Msg.CTRL_MOVEOF, sdn.moveof_data(func))

    # ---- intermediate positions

    async def async_set_ip(self, address: str, ip: int, mode: str, value: int | None = None) -> None:
        motor = self.motor(address)
        if mode == IP_MODE_DELETE:
            data = sdn.set_ip_data(IpFunction.DELETE, ip)
        elif mode == IP_MODE_CURRENT:
            data = sdn.set_ip_data(IpFunction.CURRENT_POSITION, ip)
        elif value is None:
            raise ServiceValidationError(f"A value is required to set an IP by {mode}")
        elif mode == IP_MODE_PERCENT:
            if not 0 <= value <= 100:
                raise ServiceValidationError("Percent must be 0-100")
            data = sdn.set_ip_data(IpFunction.PERCENT, ip, value)
        elif mode == IP_MODE_PULSES:
            self._check_pulses(address, value)
            data = sdn.set_ip_data(IpFunction.PULSES, ip, value)
        else:
            raise ServiceValidationError(f"Unknown mode {mode}")
        try:
            await self._command([motor], Msg.SET_MOTOR_IP, data, boost=False)
        finally:
            await self.async_read_settings([motor], ips=None if ip == 0 else [ip])

    async def async_save_group_preset(self, group_id: str, ip: int) -> None:
        """Store the current position of every motor in the group as IP ``ip``."""
        motors = self.groups[group_id].motors
        try:
            await self._command(motors, Msg.SET_MOTOR_IP, sdn.set_ip_data(IpFunction.CURRENT_POSITION, ip), boost=False)
        finally:
            await self.async_read_settings(motors, ips=[ip])

    # ---- limits

    async def async_set_limit(self, address: str, limit: str) -> None:
        """Set a limit at the motor's current position (it refuses a limit given as a pulse count)."""
        motor = self.motor(address)
        target = Limit.UP if limit == "up" else Limit.DOWN
        data = sdn.set_limits_data(LimitFunction.CURRENT_POSITION, target)
        try:
            await self._command([motor], Msg.SET_MOTOR_LIMITS, data, boost=False)
        finally:
            await self.async_read_settings([motor])

    async def async_limit_jog(self, address: str, pulses: int) -> None:
        """Adjustment jog used while setting limits. This CAN move past the current limits."""
        if pulses == 0 or abs(pulses) > 0xFFFF:
            raise ServiceValidationError("pulses must be non-zero and within +/-65535")
        if abs(pulses) < sdn.MIN_JOG_PULSES:
            # No absolute equivalent exists for moving past the limits, so this can't be emulated.
            raise ServiceValidationError(f"The motor's minimum limit jog is {sdn.MIN_JOG_PULSES} pulses")
        target = Limit.DOWN if pulses > 0 else Limit.UP
        await self._command(
            [self.motor(address)], Msg.SET_MOTOR_LIMITS, sdn.set_limits_data(LimitFunction.JOG_PULSES, target, abs(pulses))
        )

    # ---- motor settings (confirmed on Sonesse 30 RS485)

    async def async_wink(self, address: str) -> None:
        await self._command([self.motor(address)], Msg.CTRL_WINK, b"", boost=False)

    async def async_set_speed(self, address: str, speed: int | None = None, slow: int | None = None) -> None:
        """Rolling speed (both directions: the motor ignores the separate "down" byte) and slow speed."""
        motor = self.motor(address)
        current = self.speeds.get(address)
        if current is None:
            await self.async_read_config([motor])
            current = self.speeds.get(address)
            if current is None:
                raise HomeAssistantError(f"Could not read the current speeds of {motor.name}")
        speed = current.up if speed is None else speed
        slow = current.slow if slow is None else slow
        try:
            data = sdn.rolling_speed_data(speed, speed, slow)
        except ValueError as err:
            raise ServiceValidationError(str(err)) from err
        try:
            await self._command([motor], Msg.SET_MOTOR_ROLLING_SPEED, data, boost=False)
        finally:
            await self.async_read_config([motor])

    async def async_set_direction(self, address: str, direction: sdn.MotorDirection) -> None:
        """Reversing swaps the limits and mirrors every IP (new = down - old), so re-read those too."""
        motor = self.motor(address)
        try:
            await self._command([motor], Msg.SET_MOTOR_DIRECTION, bytes((direction,)), boost=False)
        finally:
            await self.async_read_settings([motor])
            await self.async_read_config([motor])

    async def async_set_label(self, address: str, text: str) -> None:
        motor = self.motor(address)
        try:
            data = sdn.label_data(text)
        except ValueError as err:
            raise ServiceValidationError(str(err)) from err
        try:
            await self._command([motor], Msg.SET_NODE_LABEL, data, boost=False)
        finally:
            await self.async_read_config([motor])

    # ---- settings readout

    async def async_read_all(self) -> None:
        """Startup readout: limits and IPs, motor settings, then firmware/serial for the device page."""
        await self.async_read_settings()
        await self.async_read_config()
        await self.async_read_device_info()

    async def async_read_config(self, motors: list[Motor] | None = None) -> None:
        """Read rolling/slow speed, direction and label from the motors."""
        for motor in motors or self.motors:
            reads = (
                (Msg.GET_MOTOR_ROLLING_SPEED, Msg.POST_MOTOR_ROLLING_SPEED, sdn.parse_rolling_speed, self.speeds),
                (Msg.GET_MOTOR_DIRECTION, Msg.POST_MOTOR_DIRECTION, sdn.parse_motor_direction, self.directions),
                (Msg.GET_NODE_LABEL, Msg.POST_NODE_LABEL, sdn.parse_label, self.labels),
            )
            for get, post, parse, cache in reads:
                try:
                    cache[motor.address] = parse((await self.bus.request(motor.addr, get, post)).data)
                except SdnTimeout as err:
                    _LOGGER.debug("%s is not answering, skipping its settings: %s", motor.address, err)
                    break  # each timeout holds the bus for ~1.4 s: don't spend more on a silent motor
                except (SdnError, ValueError) as err:
                    _LOGGER.debug("Could not read %s of %s: %s", get.name, motor.address, err)
        self.async_update_listeners()

    async def async_read_device_info(self) -> None:
        """Put each motor's firmware version and serial number on its device page."""
        registry = dr.async_get(self.hass)
        for motor in self.motors:
            try:
                app = sdn.parse_version(
                    (await self.bus.request(motor.addr, Msg.GET_NODE_APP_VERSION, Msg.POST_NODE_APP_VERSION)).data
                )
                stack = sdn.parse_version(
                    (await self.bus.request(motor.addr, Msg.GET_NODE_STACK_VERSION, Msg.POST_NODE_STACK_VERSION)).data
                )
                serial = sdn.parse_serial(
                    (await self.bus.request(motor.addr, Msg.GET_NODE_SERIAL_NUMBER, Msg.POST_NODE_SERIAL_NUMBER)).data
                )
            except (SdnError, ValueError) as err:
                _LOGGER.debug("Could not read firmware/serial of %s: %s", motor.address, err)
                continue
            if device := get_device(registry, motor.address, self.config_entry.entry_id):
                registry.async_update_device(device.id, sw_version=f"{app}, stack {stack}", serial_number=serial or None)

    async def async_read_settings(self, motors: list[Motor] | None = None, ips: list[int] | None = None) -> None:
        """Read limits and stored IPs (all 16 unless ``ips`` is given) from the motors."""
        for motor in motors or self.motors:
            try:
                self.limits[motor.address] = sdn.parse_limits(
                    (await self.bus.request(motor.addr, Msg.GET_MOTOR_LIMITS, Msg.POST_MOTOR_LIMITS)).data
                )
            except SdnTimeout as err:
                _LOGGER.debug("%s is not answering, skipping its limits and IPs: %s", motor.address, err)
                continue  # each timeout holds the bus for ~1.4 s: don't spend 16 more on a silent motor
            except (SdnError, ValueError) as err:
                _LOGGER.debug("Could not read limits of %s: %s", motor.address, err)
            table = self.ip_table.setdefault(motor.address, {})
            for idx in ips or range(1, 17):
                try:
                    frame = await self.bus.request(motor.addr, Msg.GET_MOTOR_IP, Msg.POST_MOTOR_IP, bytes([idx]))
                    table[idx] = sdn.parse_motor_ip(frame.data)
                except SdnTimeout as err:
                    _LOGGER.debug("%s stopped answering at IP%s: %s", motor.address, idx, err)
                    break
                except (SdnError, ValueError) as err:
                    _LOGGER.debug("Could not read IP%s of %s: %s", idx, motor.address, err)
            self.async_update_listeners()

    # ------------------------------------------------------------------ derived state

    def current_group_ip(self, group_id: str) -> int | None:
        """The preset IP every motor in the group is parked at, or None.

        Matched on positions against each motor's stored IPs: when several IPs share a pulse count the
        motor reports only the lowest of them, so its reported IP can't tell them apart. If several of
        the group's presets match, the one last selected for this group wins, else the lowest.

        While a preset move commanded from here is in progress, that preset is reported: during the
        travel, and for a short grace period before the motors report running.
        """
        if not self.data:
            return None
        group = self.groups[group_id]
        states = {m.address: self.data.get(m.address) for m in group.motors}
        if not states or any(s is None or not s.available for s in states.values()):
            return None
        pending = self._pending_group_ip.get(group_id)
        if any(s.status and s.status.running for s in states.values()):
            return pending[0] if pending else None
        if pending and time.monotonic() - pending[1] < PENDING_GRACE:
            # Just commanded: the motors may not report running yet (still parked at the old preset).
            return pending[0]
        return self._match_group_ip(group_id, states)

    def _at_ip(self, address: str, pulses: int | None, reported_ip: int | None, ip: int) -> bool:
        """Whether a motor at ``pulses`` is at its stored IP ``ip``.

        Judged on position: at a position shared by several IPs the motor reports only the lowest. Falls
        back to the motor's report until its IP table has been read.
        """
        stored = self.ip_table.get(address, {}).get(ip)
        if stored is None or pulses is None:
            return reported_ip == ip
        return stored.is_set and abs(pulses - stored.pulses) <= IP_MATCH_TOLERANCE

    def _match_group_ip(self, group_id: str, states: dict[str, MotorState]) -> int | None:
        """The group preset whose stored positions every (stopped) motor is at, or None."""
        group = self.groups[group_id]
        matches = [
            ip
            for ip in sorted(group.presets)
            if all(self._at_ip(a, s.pulses, s.ip, ip) for a, s in states.items())
        ]
        if not matches:
            return None
        last = self._last_group_ip.get(group_id)
        return last if last in matches else matches[0]

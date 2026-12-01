"""Somfy Digital Network (SDN, ILTv3) framing for RS485 motors such as the Sonesse 30 RS485.

This module has no Home Assistant imports so it can be reused by the bench CLI and tests.

Wire format (per the Somfy SDN Integration Guide and the ccutrer/somfy_sdn reference library):

    MSG(1) LEN(1) NODE_TYPE(1) SRC(3) DEST(3) DATA(0..21) CHECKSUM(2)

* Serial settings: 4800 baud, 8 data bits, odd parity, 1 stop bit.
* LEN is the total frame length (header + data + checksum); bit 7 requests an ACK/NACK.
* Addresses are written on labels as ``AA.BB.CC`` and sent least-significant byte first (``CC BB AA``).
* Multi-byte numbers in DATA are little-endian.
* Every byte except the checksum is inverted (``0xFF - b``) on the wire.
* CHECKSUM is the 16-bit sum of the inverted wire bytes, big-endian, not inverted.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import IntEnum
import re

BAUDRATE = 4800
HEADER_LEN = 9
CHECKSUM_LEN = 2
MIN_FRAME_LEN = HEADER_LEN + CHECKSUM_LEN  # 11
MAX_FRAME_LEN = 43  # spec says 32; be tolerant when parsing like the reference library
ACK_FLAG = 0x80

CONTROLLER_NODE_TYPE = 0x00
BROADCAST = b"\xff\xff\xff"
NO_ADDRESS = b"\x00\x00\x00"  # destination of a group command (the group address goes in the source)
DEFAULT_CONTROLLER_ADDRESS = b"\x00\x00\x01"

IP_NONE = 0xFF


class Msg(IntEnum):
    """ILTv3 message IDs used by this integration."""

    CTRL_MOVE = 0x01
    CTRL_STOP = 0x02
    CTRL_MOVETO = 0x03
    CTRL_MOVEOF = 0x04
    CTRL_WINK = 0x05
    GET_MOTOR_POSITION = 0x0C
    POST_MOTOR_POSITION = 0x0D
    GET_MOTOR_STATUS = 0x0E
    POST_MOTOR_STATUS = 0x0F
    SET_MOTOR_LIMITS = 0x11
    SET_MOTOR_DIRECTION = 0x12
    SET_MOTOR_ROLLING_SPEED = 0x13
    SET_MOTOR_IP = 0x15
    GET_MOTOR_LIMITS = 0x21
    GET_MOTOR_DIRECTION = 0x22
    GET_MOTOR_ROLLING_SPEED = 0x23
    GET_MOTOR_IP = 0x25
    POST_MOTOR_LIMITS = 0x31
    POST_MOTOR_DIRECTION = 0x32
    POST_MOTOR_ROLLING_SPEED = 0x33
    POST_MOTOR_IP = 0x35
    GET_NODE_ADDR = 0x40
    GET_GROUP_ADDR = 0x41
    GET_NODE_LABEL = 0x45
    GET_NODE_SERIAL_NUMBER = 0x4C
    SET_GROUP_ADDR = 0x51
    SET_NODE_LABEL = 0x55
    POST_NODE_ADDR = 0x60
    POST_GROUP_ADDR = 0x61
    POST_NODE_LABEL = 0x65
    POST_NODE_SERIAL_NUMBER = 0x6C
    NACK = 0x6F
    GET_NODE_STACK_VERSION = 0x70
    POST_NODE_STACK_VERSION = 0x71
    GET_NODE_APP_VERSION = 0x74
    POST_NODE_APP_VERSION = 0x75
    ACK = 0x7F


class MoveTo(IntEnum):
    """CTRL_MOVETO function codes."""

    DOWN_LIMIT = 0x00
    UP_LIMIT = 0x01
    IP = 0x02
    POSITION_PULSES = 0x03
    POSITION_PERCENT = 0x04


class MoveOf(IntEnum):
    """CTRL_MOVEOF function codes (relative moves; stay within the limits)."""

    NEXT_IP_DOWN = 0x00
    NEXT_IP_UP = 0x01
    JOG_DOWN_PULSES = 0x02
    JOG_UP_PULSES = 0x03
    JOG_DOWN_MS = 0x04  # value in 10 ms units
    JOG_UP_MS = 0x05


class LimitFunction(IntEnum):
    """SET_MOTOR_LIMITS function codes (Sonesse 30 RS485 instructions)."""

    DELETE = 0x00  # clears BOTH limits
    CURRENT_POSITION = 0x01
    PULSES = 0x02  # position in pulses from the up limit; refused by the Sonesse 30 (NACK busy), not used
    JOG_MS = 0x04  # adjustment jog, 10 ms units
    JOG_PULSES = 0x05  # adjustment jog, pulses


class Limit(IntEnum):
    """SET_MOTOR_LIMITS target; doubles as jog direction for the JOG functions."""

    DOWN = 0x00
    UP = 0x01


class IpFunction(IntEnum):
    """SET_MOTOR_IP function codes."""

    DELETE = 0x00  # IP index 0 = all IPs
    CURRENT_POSITION = 0x01
    PULSES = 0x02  # from the up limit
    PERCENT = 0x03
    DISTRIBUTE = 0x04  # value = number of evenly spaced IPs


class MotorStatus(IntEnum):
    STOPPED = 0x00
    RUNNING = 0x01
    BLOCKED = 0x02
    LOCKED = 0x03


class Direction(IntEnum):
    """Travel direction reported in POST_MOTOR_STATUS."""

    DOWN = 0x00
    UP = 0x01
    UNKNOWN = 0xFF


class MotorDirection(IntEnum):
    """SET/POST_MOTOR_DIRECTION: which way the motor turns for "down" (not the travel direction)."""

    STANDARD = 0x00
    REVERSED = 0x01


NACK_CODES = {
    0x01: "data out of range",
    0x10: "unknown message",
    0x11: "message length error",
    0xFF: "busy",
}

STATUS_CAUSES = {
    0x00: "target reached",
    0x01: "explicit command",
    0x02: "wink",
    0x10: "limits not set",
    0x11: "IP not set",
    0x12: "polarity not set",
    0x20: "obstacle",
    0x21: "over-current",
    0x22: "thermal",
    0x30: "run time exceeded",
    0x32: "timeout",
    0xFF: "reset/power-up",
}

_ADDR_RE = re.compile(r"^\s*([0-9a-fA-F]{2})[.:\-\s]?([0-9a-fA-F]{2})[.:\-\s]?([0-9a-fA-F]{2})\s*$")


def parse_address(text: str) -> bytes:
    """Parse an address as printed on the motor label (``0A.1B.2C``) into 3 bytes in printed order."""
    match = _ADDR_RE.match(text)
    if not match:
        raise ValueError(f"Invalid SDN address: {text!r}")
    return bytes(int(group, 16) for group in match.groups())


def format_address(addr: bytes) -> str:
    return ".".join(f"{b:02X}" for b in addr)


def is_group_address(addr: bytes) -> bool:
    """SDN group addresses have the form 01.01.xx."""
    return len(addr) == 3 and addr[0] == 0x01 and addr[1] == 0x01


def _invert(data: bytes | bytearray) -> bytes:
    return bytes(0xFF - b for b in data)


def _checksum(wire: bytes | bytearray) -> bytes:
    total = sum(wire) & 0xFFFF
    return bytes((total >> 8, total & 0xFF))


@dataclass(frozen=True, slots=True)
class Frame:
    """A decoded SDN frame. ``src``/``dest`` are in printed (label) order."""

    msg: int
    src: bytes
    dest: bytes
    data: bytes = b""
    node_type: int = CONTROLLER_NODE_TYPE
    ack_requested: bool = False

    def __str__(self) -> str:
        try:
            name = Msg(self.msg).name
        except ValueError:
            name = f"0x{self.msg:02X}"
        if is_group_address(self.src) and self.dest == NO_ADDRESS:
            route = f"group {format_address(self.src)}"
        else:
            route = f"{format_address(self.src)} -> {format_address(self.dest)}"
        return (
            f"{name} {route}"
            f" type=0x{self.node_type:02X} data={self.data.hex(' ') or '-'}"
            f"{' (ack)' if self.ack_requested else ''}"
        )


def encode(frame: Frame) -> bytes:
    """Encode a frame to the bytes that go on the wire."""
    if len(frame.src) != 3 or len(frame.dest) != 3:
        raise ValueError("SDN addresses are 3 bytes")
    length = MIN_FRAME_LEN + len(frame.data)
    if length > 32:
        raise ValueError("SDN frame too long")
    logical = bytearray((frame.msg, length | (ACK_FLAG if frame.ack_requested else 0), frame.node_type))
    logical += frame.src[::-1]
    logical += frame.dest[::-1]
    logical += frame.data
    wire = _invert(logical)
    return wire + _checksum(wire)


class FrameDecoder:
    """Incremental decoder that resynchronises on garbage and split reads."""

    def __init__(self) -> None:
        self._buf = bytearray()

    def __len__(self) -> int:
        return len(self._buf)

    def feed(self, chunk: bytes) -> list[Frame]:
        self._buf += chunk
        frames: list[Frame] = []
        while len(self._buf) >= MIN_FRAME_LEN:
            length = (0xFF - self._buf[1]) & 0x7F
            if length < MIN_FRAME_LEN or length > MAX_FRAME_LEN:
                del self._buf[0]
                continue
            if len(self._buf) < length:
                break  # wait for the rest (call discard_stale() if it never arrives)
            wire = bytes(self._buf[:length])
            if _checksum(wire[:-CHECKSUM_LEN]) != wire[-CHECKSUM_LEN:]:
                del self._buf[0]
                continue
            del self._buf[:length]
            frames.append(_decode_wire(wire))
        return frames

    def discard_stale(self) -> list[Frame]:
        """Drop one byte of an incomplete frame that never completed, then rescan."""
        if not self._buf:
            return []
        del self._buf[0]
        return self.feed(b"")


def _decode_wire(wire: bytes) -> Frame:
    logical = _invert(wire[:-CHECKSUM_LEN])
    return Frame(
        msg=logical[0],
        ack_requested=bool(logical[1] & ACK_FLAG),
        node_type=logical[2],
        src=logical[3:6][::-1],
        dest=logical[6:9][::-1],
        data=logical[9:],
    )


def decode(wire: bytes) -> Frame:
    """Decode exactly one wire frame (raises ValueError if invalid)."""
    frames = FrameDecoder().feed(wire)
    if len(frames) != 1:
        raise ValueError("Not a single valid SDN frame")
    return frames[0]


# ---------------------------------------------------------------- payload helpers


def moveto_data(function: MoveTo, value: int = 0) -> bytes:
    """CTRL_MOVETO payload: function, 16-bit LE value, reserved/speed byte."""
    value &= 0xFFFF
    return bytes((function, value & 0xFF, value >> 8, 0x00))


STOP_DATA = b"\x00"


def moveof_data(function: MoveOf, value: int = 0) -> bytes:
    """CTRL_MOVEOF payload: function, 16-bit LE amount, reserved."""
    value &= 0xFFFF
    return bytes((function, value & 0xFF, value >> 8, 0x00))


def set_limits_data(function: LimitFunction, target: Limit, value: int = 0) -> bytes:
    """SET_MOTOR_LIMITS payload: function, target/direction, 16-bit LE value."""
    value &= 0xFFFF
    return bytes((function, target, value & 0xFF, value >> 8))


def set_ip_data(function: IpFunction, index: int, value: int = 0) -> bytes:
    """SET_MOTOR_IP payload: function, IP index (1-16, 0 = all for delete), 16-bit LE value."""
    if not 0 <= index <= 16:
        raise ValueError("IP index must be 0-16")
    value &= 0xFFFF
    return bytes((function, index, value & 0xFF, value >> 8))


# Smallest CTRL_MOVEOF / SET_MOTOR_LIMITS jog the motor accepts. Observed on Sonesse 30 RS485
# hardware: jogs below this are refused with NACK 0x01 (data out of range). Absolute moves
# (CTRL_MOVETO pulses) have no such minimum, so smaller relative moves are done that way.
MIN_JOG_PULSES = 10


def jog_pulses_data(pulses: int) -> bytes:
    """Signed relative move: positive = down (count increases), negative = up."""
    if pulses == 0 or abs(pulses) > 0xFFFF:
        raise ValueError("pulses must be non-zero and within 16 bits")
    func = MoveOf.JOG_DOWN_PULSES if pulses > 0 else MoveOf.JOG_UP_PULSES
    return moveof_data(func, abs(pulses))


@dataclass(frozen=True, slots=True)
class Limits:
    up: int  # pulses; always 0 on a Sonesse 30 once set
    down: int  # pulses from the up limit

    @property
    def travel(self) -> int:
        return self.down - self.up


def parse_limits(data: bytes) -> Limits:
    if len(data) < 4:
        raise ValueError("POST_MOTOR_LIMITS too short")
    return Limits(up=data[0] | (data[1] << 8), down=data[2] | (data[3] << 8))


@dataclass(frozen=True, slots=True)
class Position:
    pulses: int
    percent: int
    ip: int | None  # 1-based IP index the motor is sitting at, None if not at an IP


def parse_position(data: bytes) -> Position:
    if len(data) < 3:
        raise ValueError("POST_MOTOR_POSITION too short")
    ip = data[4] if len(data) > 4 else IP_NONE
    return Position(
        pulses=data[0] | (data[1] << 8),
        percent=data[2],
        ip=None if ip in (IP_NONE, 0) else ip,
    )


@dataclass(frozen=True, slots=True)
class Status:
    status: int
    direction: int
    source: int
    cause: int

    @property
    def running(self) -> bool:
        return self.status == MotorStatus.RUNNING

    @property
    def cause_text(self) -> str:
        return STATUS_CAUSES.get(self.cause, f"0x{self.cause:02X}")


def parse_status(data: bytes) -> Status:
    if len(data) < 4:
        raise ValueError("POST_MOTOR_STATUS too short")
    return Status(*data[:4])


@dataclass(frozen=True, slots=True)
class IntermediatePosition:
    index: int
    percent: int | None  # None = IP not set
    pulses: int | None = None

    @property
    def is_set(self) -> bool:
        return self.percent is not None


def parse_motor_ip(data: bytes) -> IntermediatePosition:
    """POST_MOTOR_IP: index, 16-bit LE pulses, percent (FFh/FFFFh = not set)."""
    if len(data) < 4:
        raise ValueError("POST_MOTOR_IP too short")
    pulses = data[1] | (data[2] << 8)
    pct = data[3]
    unset = pct == 0xFF
    return IntermediatePosition(
        index=data[0],
        percent=None if unset else pct,
        pulses=None if unset or pulses == 0xFFFF else pulses,
    )


def parse_label(data: bytes) -> str:
    return data.decode("ascii", errors="replace").strip(" \x00")


# ------------------------------------------------- motor settings (from ccutrer/somfy_sdn; experimental)

LABEL_LEN = 16
GROUP_SLOTS = 16
_EMPTY_GROUPS = (b"\x00\x00\x00", b"\x01\x01\xff")


def label_data(text: str) -> bytes:
    """SET_NODE_LABEL payload: 16 ASCII bytes, space-padded."""
    try:
        raw = text.encode("ascii")
    except UnicodeEncodeError as err:
        raise ValueError("Label must be plain ASCII") from err
    if len(raw) > LABEL_LEN:
        raise ValueError(f"Label is at most {LABEL_LEN} characters")
    return raw.ljust(LABEL_LEN, b" ")


@dataclass(frozen=True, slots=True)
class RollingSpeed:
    up: int
    down: int
    slow: int


def rolling_speed_data(up: int, down: int, slow: int) -> bytes:
    """SET_MOTOR_ROLLING_SPEED payload: up, down, slow speed, one byte each.

    Observed on Sonesse 30 RS485: the "up" byte sets the speed for both directions (POST reports it
    as up and down) and the "down" byte is ignored. The slow speed is separate.
    """
    for value in (up, down, slow):
        if not 0 <= value <= 0xFF:
            raise ValueError("Speeds must be 0-255")
    return bytes((up, down, slow))


def parse_rolling_speed(data: bytes) -> RollingSpeed:
    if len(data) < 3:
        raise ValueError("POST_MOTOR_ROLLING_SPEED too short")
    return RollingSpeed(up=data[0], down=data[1], slow=data[2])


def parse_motor_direction(data: bytes) -> MotorDirection | int:
    if len(data) < 1:
        raise ValueError("POST_MOTOR_DIRECTION too short")
    try:
        return MotorDirection(data[0])
    except ValueError:
        return data[0]


def _check_slot(slot: int) -> None:
    if not 1 <= slot <= GROUP_SLOTS:
        raise ValueError(f"Group slot must be 1-{GROUP_SLOTS}")


def get_group_addr_data(slot: int) -> bytes:
    """GET_GROUP_ADDR payload: slot 1-16, sent 0-based."""
    _check_slot(slot)
    return bytes((slot - 1,))


def group_addr_data(slot: int, group: bytes | None) -> bytes:
    """SET_GROUP_ADDR payload: slot (0-based), address LSB first. None clears the slot."""
    _check_slot(slot)
    if group is None:
        group = b"\x00\x00\x00"
    elif not is_group_address(group):
        raise ValueError("Group addresses have the form 01.01.xx")
    return bytes((slot - 1,)) + group[::-1]


def parse_group_addr(data: bytes) -> tuple[int, bytes | None]:
    """POST_GROUP_ADDR: (1-based slot, group address in printed order or None if empty)."""
    if len(data) < 4:
        raise ValueError("POST_GROUP_ADDR too short")
    group = bytes(data[1:4][::-1])
    return data[0] + 1, None if group in _EMPTY_GROUPS else group


@dataclass(frozen=True, slots=True)
class Version:
    reference: int
    letter: str
    number: int
    profile: int

    def __str__(self) -> str:
        return f"{self.reference} {self.letter}{self.number:02d} (profile {self.profile})"


def parse_version(data: bytes) -> Version:
    """POST_NODE_APP_VERSION / POST_NODE_STACK_VERSION: ref u24 LE, index letter, index number, profile."""
    if len(data) < 6:
        raise ValueError("Version reply too short")
    return Version(
        reference=data[0] | (data[1] << 8) | (data[2] << 16),
        letter=chr(data[3]) if 0x20 <= data[3] < 0x7F else "?",
        number=data[4],
        profile=data[5],
    )


parse_serial = parse_label

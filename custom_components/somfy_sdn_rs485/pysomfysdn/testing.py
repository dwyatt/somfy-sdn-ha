"""In-memory simulation of Sonesse 30 RS485 motors on an SDN bus (for tests and the CLI --simulate flag).

Models the behaviour observed on real Sonesse 30 RS485 motors, e.g. the 10-pulse minimum jog, one rolling
speed for both directions, and direction reversal mirroring the limits and IPs.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import random

from . import protocol as sdn
from .protocol import BROADCAST, Frame, FrameDecoder, Msg, MoveTo, encode


@dataclass
class SimMotor:
    """Pulse-accurate model: up limit = 0 pulses, down limit = `down` pulses, IPs stored in pulses."""

    addr: bytes
    label: str
    ips_pct: dict[int, int] = field(default_factory=dict)  # initial IPs as percent
    down: int | None = 3000
    pos: int = 0
    target: int | None = None
    direction: int = sdn.Direction.UNKNOWN
    received: list[Frame] = field(default_factory=list)
    ips: dict[int, int] = field(default_factory=dict)  # 1-based index -> pulses
    speed: tuple[int, int, int] = (28, 28, 16)  # up, down, slow
    motor_direction: int = sdn.MotorDirection.STANDARD
    groups: dict[int, bytes] = field(default_factory=dict)  # 1-based slot -> group address (printed order)
    winks: int = 0

    def __post_init__(self) -> None:
        for idx, pct in self.ips_pct.items():
            self.ips[idx] = round(pct * self.down / 100)

    @property
    def percent(self) -> int:
        return 0 if not self.down else max(0, min(100, round(self.pos * 100 / self.down)))

    def step(self, amount: int = 300) -> None:
        if self.target is None:
            return
        if abs(self.target - self.pos) <= amount:
            self.pos, self.target = self.target, None
        else:
            self.pos += amount if self.target > self.pos else -amount

    def current_ip(self) -> int:
        if self.target is not None:
            return 0xFF
        for idx, pulses in self.ips.items():
            if pulses == self.pos:
                return idx
        return 0xFF

    def _go(self, tgt: int, clamp: bool = True) -> None:
        if clamp and self.down is not None:
            tgt = max(0, min(self.down, tgt))
        self.direction = sdn.Direction.DOWN if tgt > self.pos else sdn.Direction.UP
        self.target = tgt if tgt != self.pos else None

    def handle(self, f: Frame) -> list[Frame] | None:
        """Return reply frames (None = no reply)."""
        self.received.append(f)
        reply = lambda msg, data=b"": Frame(msg=msg, src=self.addr, dest=f.src, data=data, node_type=0x02)  # noqa: E731
        ack = [reply(Msg.ACK)] if f.ack_requested else None
        nack = lambda code: [reply(Msg.NACK, bytes([code]))] if f.ack_requested else None  # noqa: E731
        d = f.data
        val = d[2] | (d[3] << 8) if len(d) >= 4 else 0
        if f.msg == Msg.GET_NODE_ADDR:
            return [reply(Msg.POST_NODE_ADDR)]
        if f.msg == Msg.GET_NODE_LABEL:
            return [reply(Msg.POST_NODE_LABEL, self.label.ljust(16).encode())]
        if f.msg == Msg.SET_NODE_LABEL:
            if len(d) != sdn.LABEL_LEN:
                return nack(0x11)
            self.label = d.decode("ascii").rstrip()
            return ack
        if f.msg == Msg.CTRL_WINK:
            self.winks += 1
            return ack
        if f.msg == Msg.GET_NODE_APP_VERSION:
            return [reply(Msg.POST_NODE_APP_VERSION, bytes([0x40, 0xE2, 0x01, ord("A"), 3, 0]))]
        if f.msg == Msg.GET_NODE_STACK_VERSION:
            return [reply(Msg.POST_NODE_STACK_VERSION, bytes([0x10, 0x27, 0x00, ord("B"), 1, 0]))]
        if f.msg == Msg.GET_NODE_SERIAL_NUMBER:
            return [reply(Msg.POST_NODE_SERIAL_NUMBER, b"000123SM2547")]
        if f.msg == Msg.GET_MOTOR_ROLLING_SPEED:
            return [reply(Msg.POST_MOTOR_ROLLING_SPEED, bytes(self.speed) + b"\x00\x00\x00")]
        if f.msg == Msg.SET_MOTOR_ROLLING_SPEED:
            if len(d) != 3:
                return nack(0x11)
            self.speed = (d[0], d[0], d[2])  # like the Sonesse 30: "up" sets both, "down" is ignored
            return ack
        if f.msg == Msg.GET_MOTOR_DIRECTION:
            return [reply(Msg.POST_MOTOR_DIRECTION, bytes([self.motor_direction]))]
        if f.msg == Msg.SET_MOTOR_DIRECTION:
            if len(d) != 1 or d[0] > 1:
                return nack(0x01)
            if d[0] != self.motor_direction and self.down is not None:
                # Like the Sonesse 30: the limits swap ends and every position is mirrored across the travel.
                self.pos = self.down - self.pos
                self.ips = {i: self.down - p for i, p in self.ips.items()}
                self.target = None
            self.motor_direction = d[0]
            return ack
        if f.msg == Msg.GET_GROUP_ADDR:
            if len(d) != 1 or d[0] >= sdn.GROUP_SLOTS:
                return nack(0x01)
            group = self.groups.get(d[0] + 1, b"\x00\x00\x00")
            return [reply(Msg.POST_GROUP_ADDR, bytes([d[0]]) + group[::-1])]
        if f.msg == Msg.SET_GROUP_ADDR:
            if len(d) != 4 or d[0] >= sdn.GROUP_SLOTS:
                return nack(0x01)
            group = bytes(d[1:4][::-1])
            if group == b"\x00\x00\x00":
                self.groups.pop(d[0] + 1, None)
            else:
                self.groups[d[0] + 1] = group
            return ack
        if f.msg == Msg.GET_MOTOR_POSITION:
            p = self.pos & 0xFFFF
            return [reply(Msg.POST_MOTOR_POSITION, bytes([p & 0xFF, p >> 8, self.percent, 0, self.current_ip()]))]
        if f.msg == Msg.GET_MOTOR_STATUS:
            running = self.target is not None
            return [reply(Msg.POST_MOTOR_STATUS, bytes([1 if running else 0, self.direction, 1, 1 if running else 0]))]
        if f.msg == Msg.GET_MOTOR_LIMITS:
            down = 0xFFFF if self.down is None else self.down
            return [reply(Msg.POST_MOTOR_LIMITS, bytes([0, 0, down & 0xFF, down >> 8]))]
        if f.msg == Msg.GET_MOTOR_IP:
            idx = d[0]
            if idx in self.ips and self.down:
                pl = self.ips[idx]
                pct = round(pl * 100 / self.down)
                return [reply(Msg.POST_MOTOR_IP, bytes([idx, pl & 0xFF, pl >> 8, pct, 0, 0, 0, 0, 0x80]))]
            return [reply(Msg.POST_MOTOR_IP, bytes([idx, 0xFF, 0xFF, 0xFF, 0, 0, 0, 0, 0x80]))]
        if f.msg == Msg.CTRL_STOP:
            self.target = None
            return ack
        if f.msg == Msg.CTRL_MOVETO:
            func, value = d[0], d[1] | (d[2] << 8)
            if self.down is None and func != MoveTo.UP_LIMIT:
                return nack(0x01)
            if func == MoveTo.UP_LIMIT:
                tgt = 0
            elif func == MoveTo.DOWN_LIMIT:
                tgt = self.down
            elif func == MoveTo.POSITION_PERCENT:
                if value > 100:
                    return nack(0x01)
                tgt = round(value * self.down / 100)
            elif func == MoveTo.POSITION_PULSES:
                if value > self.down:
                    return nack(0x01)
                tgt = value
            elif func == MoveTo.IP:
                if value not in self.ips:
                    return nack(0x01)
                tgt = self.ips[value]
            else:
                return nack(0x01)
            self._go(tgt)
            return ack
        if f.msg == Msg.CTRL_MOVEOF:
            func, value = d[0], d[1] | (d[2] << 8)
            if func in (sdn.MoveOf.JOG_DOWN_PULSES, sdn.MoveOf.JOG_UP_PULSES) and value < sdn.MIN_JOG_PULSES:
                return nack(0x01)  # like the real motor
            if func == sdn.MoveOf.JOG_DOWN_PULSES:
                self._go(self.pos + value)
            elif func == sdn.MoveOf.JOG_UP_PULSES:
                self._go(self.pos - value)
            elif func in (sdn.MoveOf.NEXT_IP_DOWN, sdn.MoveOf.NEXT_IP_UP):
                down = func == sdn.MoveOf.NEXT_IP_DOWN
                cands = sorted(p for p in self.ips.values() if (p > self.pos if down else p < self.pos))
                if not cands:
                    return nack(0x01)
                self._go(cands[0] if down else cands[-1])
            else:
                return nack(0x01)
            return ack
        if f.msg == Msg.SET_MOTOR_IP:
            func, idx = d[0], d[1]
            if func == sdn.IpFunction.DELETE:
                if idx == 0:
                    self.ips.clear()
                else:
                    self.ips.pop(idx, None)
                return ack
            if not 1 <= idx <= 16 or self.down is None:
                return nack(0x01)
            if func == sdn.IpFunction.CURRENT_POSITION:
                self.ips[idx] = self.pos
            elif func == sdn.IpFunction.PULSES and val <= self.down:
                self.ips[idx] = val
            elif func == sdn.IpFunction.PERCENT and val <= 100:
                self.ips[idx] = round(val * self.down / 100)
            else:
                return nack(0x01)
            return ack
        if f.msg == Msg.SET_MOTOR_LIMITS:
            func, tgt = d[0], d[1]
            if func == sdn.LimitFunction.DELETE:
                self.down = None
                self.ips.clear()
            elif func == sdn.LimitFunction.CURRENT_POSITION:
                if tgt == sdn.Limit.DOWN:
                    if self.pos <= 0:
                        return nack(0x01)
                    self.down = self.pos
                else:  # new up limit becomes 0; re-reference everything
                    shift = self.pos
                    self.down = None if self.down is None else self.down - shift
                    self.ips = {i: p - shift for i, p in self.ips.items()}
                    self.pos = 0
            elif func == sdn.LimitFunction.PULSES:
                return nack(0xFF)  # like the Sonesse 30: a limit given as a pulse count is refused ("busy")
            elif func == sdn.LimitFunction.JOG_PULSES:
                if val < sdn.MIN_JOG_PULSES:
                    return nack(0x01)
                self._go(self.pos + (val if tgt == sdn.Limit.DOWN else -val), clamp=False)
            else:
                return nack(0x01)
            return ack
        return nack(0x10)


class SimBus:
    """Fake serial port: a StreamReader for RX and a writer whose writes are processed by the motors."""

    def __init__(self, motors: list[SimMotor], *, noise: bool = False) -> None:
        self.motors = {m.addr: m for m in motors}
        self.noise = noise
        self.reader: asyncio.StreamReader | None = None
        self.tx_log: list[Frame] = []
        self.drop_next = 0

    async def open(self):
        self.reader = asyncio.StreamReader()
        return self.reader, _Writer(self)

    def _receive(self, wire: bytes) -> None:
        for f in FrameDecoder().feed(wire):
            self.tx_log.append(f)
            if self.drop_next:
                self.drop_next -= 1
                continue
            if f.dest == BROADCAST:
                targets = list(self.motors.values())
            elif sdn.is_group_address(f.src) and f.dest == sdn.NO_ADDRESS:
                # A group command: group address in the source. Like the hardware, a group address in
                # the destination reaches nobody (falls through to the unicast lookup below).
                targets = [m for m in self.motors.values() if f.src in m.groups.values()]
            else:
                targets = [self.motors.get(f.dest)]
            for i, m in enumerate(t for t in targets if t):
                replies = m.handle(f)
                if replies:
                    loop = asyncio.get_running_loop()
                    if self.noise:  # replies spaced out like real Trep, so split reads don't interleave
                        loop.call_later(0.01 + 0.03 * i, self._emit, replies)
                    else:
                        loop.call_soon(self._emit, replies)

    def _emit(self, replies: list[Frame]) -> None:
        assert self.reader is not None
        for r in replies:
            wire = encode(r)
            if self.noise:
                wire = bytes([random.randrange(256)]) + wire
                half = len(wire) // 2
                self.reader.feed_data(wire[:half])
                asyncio.get_running_loop().call_later(0.005, self.reader.feed_data, wire[half:])
            else:
                self.reader.feed_data(wire)

    def step_all(self, amount: int = 300) -> None:
        for m in self.motors.values():
            m.step(amount)


class _Writer:
    def __init__(self, bus: SimBus) -> None:
        self.bus = bus

    def write(self, data: bytes) -> None:
        self.bus._receive(data)

    async def drain(self) -> None:
        return None

    def close(self) -> None:
        if self.bus.reader:
            self.bus.reader.feed_eof()

    async def wait_closed(self) -> None:
        return None


def default_motors() -> list[SimMotor]:
    ips = {1: 0, 2: 20, 3: 35}
    return [
        SimMotor(sdn.parse_address("0B.11.01"), "Mask Top", dict(ips)),
        SimMotor(sdn.parse_address("0B.11.02"), "Mask Bottom", dict(ips)),
        SimMotor(sdn.parse_address("0B.11.03"), "Mask Left", {1: 0, 2: 40, 3: 15}),
        SimMotor(sdn.parse_address("0B.11.04"), "Mask Right", {1: 0, 2: 40, 3: 15}),
    ]

"""Async SDN bus master over any serialx URL (esphome-hass://, esphome://, /dev/tty..., socket://)."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
import contextlib
import logging
import time
from typing import Any

from .protocol import (
        BAUDRATE,
        BROADCAST,
        CONTROLLER_NODE_TYPE,
        DEFAULT_CONTROLLER_ADDRESS,
        NACK_CODES,
        NO_ADDRESS,
        Frame,
        FrameDecoder,
        Msg,
        encode,
        format_address,
        is_group_address,
    )

_LOGGER = logging.getLogger(__name__)

BYTE_TIME = 11 / BAUDRATE  # start + 8 data + parity + stop
# SDN guide: master waits >= 25 ms of bus silence; the Sonesse 30 RS485 instructions ask for
# >= 100 ms between messages, so use the stricter value.
T_REQ = 0.100
UNICAST_TIMEOUT = 0.45  # spec: slave replies within 5-255 ms, plus proxy latency
STALE_PARTIAL = 0.25

Opener = Callable[[], Awaitable[tuple[asyncio.StreamReader, Any]]]


class SdnError(Exception):
    """Base error."""


class SdnTimeout(SdnError, TimeoutError):
    """No reply from a motor."""


class SdnNack(SdnError):
    """Motor refused a command."""

    def __init__(self, addr: bytes, code: int) -> None:
        self.code = code
        super().__init__(f"{format_address(addr)} NACK: {NACK_CODES.get(code, f'0x{code:02X}')}")


class SdnNotConnected(SdnError, ConnectionError):
    """Serial port is not open."""


def serialx_opener(url: str) -> Opener:
    async def _open() -> tuple[asyncio.StreamReader, Any]:
        import serialx  # imported lazily so tests can run without it

        return await serialx.open_serial_connection(
            url=url,
            baudrate=BAUDRATE,
            parity=serialx.Parity.ODD,
            stopbits=serialx.StopBits.ONE,
        )

    return _open


class SdnBus:
    """Half-duplex SDN master. All transactions are serialised and spaced per the SDN timing rules."""

    def __init__(
        self,
        url: str,
        *,
        controller: bytes = DEFAULT_CONTROLLER_ADDRESS,
        opener: Opener | None = None,
    ) -> None:
        self.url = url
        self.controller = controller
        self._opener = opener or serialx_opener(url)
        self._reader: asyncio.StreamReader | None = None
        self._writer: Any = None
        self._read_task: asyncio.Task | None = None
        self._lock = asyncio.Lock()
        self._decoder = FrameDecoder()
        self._waiters: list[tuple[Callable[[Frame], bool], asyncio.Future[Frame] | asyncio.Queue[Frame]]] = []
        self._quiet_at = 0.0  # monotonic time at which the bus is expected to be idle
        self._closing = False
        self.on_disconnect: Callable[[], None] | None = None
        self.on_unsolicited: Callable[[Frame], None] | None = None
        self.on_raw: Callable[[bytes], None] | None = None  # every received chunk, before decoding

    # ------------------------------------------------------------------ connection

    @property
    def connected(self) -> bool:
        return self._read_task is not None and not self._read_task.done()

    async def connect(self) -> None:
        if self.connected:
            return
        self._closing = False
        self._reader, self._writer = await self._opener()
        self._decoder = FrameDecoder()
        self._read_task = asyncio.create_task(self._read_loop(), name="somfy_sdn_rs485_reader")
        _LOGGER.debug("Opened SDN bus on %s", _redact(self.url))

    async def close(self) -> None:
        self._closing = True
        task, self._read_task = self._read_task, None
        if task:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        writer, self._writer = self._writer, None
        if writer is not None:
            writer.close()
            with contextlib.suppress(Exception):
                await writer.wait_closed()

    async def _read_loop(self) -> None:
        assert self._reader is not None
        try:
            while True:
                try:
                    chunk = await asyncio.wait_for(self._reader.read(256), STALE_PARTIAL)
                except TimeoutError:
                    frames = self._decoder.discard_stale() if len(self._decoder) else []
                else:
                    if not chunk:
                        raise ConnectionError("serial port closed")
                    self._quiet_at = max(self._quiet_at, time.monotonic() + T_REQ)
                    # Raw bytes, so garbage the decoder drops (wrong baud/parity, noise) is still visible.
                    _LOGGER.debug("RX raw [%s]", chunk.hex(" "))
                    if self.on_raw:
                        self.on_raw(chunk)
                    frames = self._decoder.feed(chunk)
                for frame in frames:
                    self._dispatch(frame)
        except asyncio.CancelledError:
            raise
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("SDN bus connection lost: %s", err)
        finally:
            for _, sink in self._waiters:
                if isinstance(sink, asyncio.Future) and not sink.done():
                    sink.set_exception(SdnNotConnected("SDN bus connection lost"))
            if self._read_task is asyncio.current_task():
                self._read_task = None
            if self.on_disconnect and not self._closing:
                self.on_disconnect()

    def _dispatch(self, frame: Frame) -> None:
        _LOGGER.debug("RX %s", frame)
        if frame.src == self.controller:
            return  # our own echo, if the transceiver loops TX back to RX
        handled = False
        for predicate, sink in list(self._waiters):
            if predicate(frame):
                handled = True
                if isinstance(sink, asyncio.Queue):
                    sink.put_nowait(frame)
                elif not sink.done():
                    sink.set_result(frame)
        if not handled and self.on_unsolicited:
            self.on_unsolicited(frame)

    # ------------------------------------------------------------------ transmit

    async def _write(self, frame: Frame) -> None:
        if not self.connected or self._writer is None:
            raise SdnNotConnected("SDN bus is not connected")
        wait = self._quiet_at - time.monotonic()
        if wait > 0:
            await asyncio.sleep(wait)
        wire = encode(frame)
        _LOGGER.debug("TX %s [%s]", frame, wire.hex(" "))
        self._writer.write(wire)
        await self._writer.drain()
        self._quiet_at = time.monotonic() + len(wire) * BYTE_TIME + T_REQ

    def _frame(self, dest: bytes, msg: int, data: bytes = b"", ack: bool = False) -> Frame:
        src = self.controller
        if is_group_address(dest):
            # SDN group commands carry the group address as the SOURCE, with destination 00.00.00;
            # motors ignore a group address in the destination (ccutrer/somfy_sdn Message#initialize).
            src, dest = dest, NO_ADDRESS
        return Frame(
            msg=msg,
            src=src,
            dest=dest,
            data=data,
            node_type=CONTROLLER_NODE_TYPE,
            ack_requested=ack,
        )

    async def _transact(
        self, frame: Frame, predicate: Callable[[Frame], bool], timeout: float, retries: int
    ) -> Frame:
        async with self._lock:
            last: Exception = SdnTimeout(f"No reply from {format_address(frame.dest)}")
            for attempt in range(retries + 1):
                fut: asyncio.Future[Frame] = asyncio.get_running_loop().create_future()
                entry = (predicate, fut)
                self._waiters.append(entry)
                try:
                    await self._write(frame)
                    return await asyncio.wait_for(fut, timeout + len(encode(frame)) * BYTE_TIME)
                except TimeoutError:
                    _LOGGER.debug("Timeout (attempt %s) waiting for reply to %s", attempt + 1, frame)
                    last = SdnTimeout(f"No reply from {format_address(frame.dest)} to {Msg(frame.msg).name}")
                finally:
                    self._waiters.remove(entry)
            raise last

    async def request(
        self,
        dest: bytes,
        msg: Msg,
        reply: Msg,
        data: bytes = b"",
        *,
        timeout: float | None = None,
        retries: int = 2,
    ) -> Frame:
        """Send a GET to one motor and return its POST reply."""
        frame = self._frame(dest, msg, data)

        def match(f: Frame) -> bool:
            return f.src == dest and f.msg in (reply, Msg.NACK)

        result = await self._transact(frame, match, UNICAST_TIMEOUT if timeout is None else timeout, retries)
        if result.msg == Msg.NACK:
            raise SdnNack(dest, result.data[0] if result.data else 0)
        return result

    async def command(
        self,
        dest: bytes,
        msg: Msg,
        data: bytes = b"",
        *,
        timeout: float | None = None,
        retries: int = 2,
    ) -> None:
        """Send a control/SET message to one motor with ACK requested."""
        frame = self._frame(dest, msg, data, ack=True)

        def match(f: Frame) -> bool:
            return f.src == dest and f.msg in (Msg.ACK, Msg.NACK)

        result = await self._transact(frame, match, UNICAST_TIMEOUT if timeout is None else timeout, retries)
        if result.msg == Msg.NACK:
            raise SdnNack(dest, result.data[0] if result.data else 0)

    async def send(self, dest: bytes, msg: Msg, data: bytes = b"") -> None:
        """Fire-and-forget (used for broadcast/group control; no ACK in multicast)."""
        async with self._lock:
            await self._write(self._frame(dest, msg, data))

    async def collect(
        self, msg: Msg, reply: Msg, data: bytes = b"", *, window: float = 1.5, dest: bytes = BROADCAST
    ) -> list[Frame]:
        """Broadcast a GET and gather every reply that arrives within ``window`` seconds."""
        queue: asyncio.Queue[Frame] = asyncio.Queue()
        entry = (lambda f: f.msg == reply, queue)
        async with self._lock:
            self._waiters.append(entry)
            try:
                await self._write(self._frame(dest, msg, data))
                await asyncio.sleep(window)
            finally:
                self._waiters.remove(entry)
        found: dict[bytes, Frame] = {}
        while not queue.empty():
            f = queue.get_nowait()
            found.setdefault(f.src, f)
        return list(found.values())


def _redact(url: str) -> str:
    try:
        import serialx

        return serialx.redact_uri(url)
    except Exception:  # noqa: BLE001
        return url.split("?", 1)[0]

"""Lexicon RS232/IP client that keeps one connection open and listens.

The receiver supports exactly ONE TCP connection and the newest one wins.
It also reports every state change on its own to whoever is connected.
Measured on an RV-9 (December 2026), this client therefore:

- stays connected and passes on what the receiver reports (no polling),
- reads a connection closed by the receiver as "the Lexicon app took over"
  and stays away for APP_PAUSE seconds, so the app is not interrupted,
- reconnects at once when Home Assistant has a command to send.
"""
import asyncio
from collections.abc import Callable, Coroutine
from enum import StrEnum
import logging
import time
from typing import Any, NamedTuple

from .const import (
    APP_PAUSE,
    CONNECT_TIMEOUT,
    IDLE_VERIFY,
    POWER_ATTEMPTS,
    POWER_TIMEOUT,
    PROTOCOL_ANSWER_OK,
    PROTOCOL_CMD_POWER,
    PROTOCOL_CMD_SIMULATE_RC5,
    PROTOCOL_END,
    PROTOCOL_REQUEST,
    PROTOCOL_START,
    PROTOCOL_ZONE1,
    RC5_SYSTEM,
    RECONNECT_DELAYS,
    REPLY_TIMEOUT,
)

_LOGGER = logging.getLogger(__name__)


class LexiconError(Exception):
    """The receiver cannot be reached or the connection was lost."""


class Link(StrEnum):
    """State of the connection, shown as the connection_status attribute."""

    CONNECTING = "Connecting"
    CONNECTED = "OK"
    APP_ACTIVE = "App active"
    UNREACHABLE = "Unreachable"


class Frame(NamedTuple):
    """One message from the receiver."""

    zone: int
    command: int
    answer: int
    data: bytes

    @property
    def ok(self) -> bool:
        """Return True if this is not an error answer."""
        return self.answer == PROTOCOL_ANSWER_OK


class FrameParser:
    """Split the byte stream into frames.

    Frame format: <Start> <Zone> <Cmd> <Answer> <DataLen> <Data...> <End>
    """

    def __init__(self) -> None:
        """Initialize the parser."""
        self._buffer = bytearray()

    def feed(self, chunk: bytes) -> list[Frame]:
        """Add received bytes and return all frames that are now complete."""
        buffer = self._buffer
        buffer += chunk
        frames = []
        while True:
            start = buffer.find(PROTOCOL_START)
            if start != 0:
                # Skip bytes that do not belong to a frame
                del buffer[: start if start > 0 else len(buffer)]
            if len(buffer) < 5 or len(buffer) < (size := 6 + buffer[4]):
                return frames
            if buffer[size - 1] != PROTOCOL_END:
                _LOGGER.debug("Invalid frame: %s", buffer[:size].hex())
                del buffer[0]
                continue
            frames.append(
                Frame(buffer[1], buffer[2], buffer[3], bytes(buffer[5 : size - 1]))
            )
            del buffer[:size]


async def async_test_connection(host: str, port: int) -> bool:
    """Return True if a connection can be opened (used by the config flow)."""
    try:
        async with asyncio.timeout(CONNECT_TIMEOUT):
            _, writer = await asyncio.open_connection(host, port)
    except OSError as err:  # includes TimeoutError
        _LOGGER.warning("Connection test failed: %s", err or "timeout")
        return False
    writer.close()
    return True


class LexiconClient:
    """Keeps the connection to the receiver and exchanges frames."""

    def __init__(
        self,
        host: str,
        port: int,
        on_frame: Callable[[Frame], None],
        on_link: Callable[[Link], None],
    ) -> None:
        """Initialize the client."""
        self.host = host
        self.port = port
        self.link = Link.CONNECTING
        self._on_frame = on_frame
        self._on_link = on_link
        self._writer: asyncio.StreamWriter | None = None
        self._connected = asyncio.Event()
        self._wake = asyncio.Event()  # ends a pause early
        self._reconnect = False  # we closed the connection ourselves
        self._io_lock = asyncio.Lock()  # one request at a time
        self._waiter: tuple[frozenset[int], asyncio.Future[Frame]] | None = None
        self._last_received = 0.0

    # ==================== Connection ====================

    def run(self) -> Coroutine[Any, Any, None]:
        """Return the endless task that keeps the connection."""
        return self._run()

    async def _run(self) -> None:
        failures = 0
        while True:
            try:
                async with asyncio.timeout(CONNECT_TIMEOUT):
                    reader, writer = await asyncio.open_connection(self.host, self.port)
            except OSError as err:  # includes TimeoutError
                link = Link.UNREACHABLE
                delay = RECONNECT_DELAYS[min(failures, len(RECONNECT_DELAYS) - 1)]
                failures += 1
                _LOGGER.debug(
                    "Connection attempt %d failed (%s), next in %ds",
                    failures,
                    err or "timeout",
                    delay,
                )
            else:
                failures = 0
                link, delay = await self._listen(reader, writer)

            # No await between here and the wait, so no wake-up gets lost
            self._wake.clear()
            self._set_link(link)
            if delay:
                try:
                    async with asyncio.timeout(delay):
                        await self._wake.wait()
                except TimeoutError:
                    pass

    async def _listen(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> tuple[Link, float]:
        """Read until the connection ends. Return the new link state and pause."""
        parser = FrameParser()
        self._writer = writer
        self._reconnect = False
        self._last_received = time.monotonic()
        self._connected.set()
        self._set_link(Link.CONNECTED)
        error: OSError | None = None
        try:
            while chunk := await reader.read(1024):
                self._last_received = time.monotonic()
                for frame in parser.feed(chunk):
                    self._handle(frame)
        except OSError as err:
            error = err
        finally:
            self._connected.clear()
            self._writer = None
            writer.close()
            if self._waiter and not self._waiter[1].done():
                self._waiter[1].set_exception(LexiconError("connection lost"))

        if self._reconnect:
            _LOGGER.debug("No answer on the old connection, reconnecting")
            # The receiver needs a moment before it accepts a new connection
            return Link.CONNECTING, 0.05
        if error is None or isinstance(error, ConnectionResetError):
            _LOGGER.debug("Connection taken over by the app, pausing %ds", APP_PAUSE)
            return Link.APP_ACTIVE, APP_PAUSE
        _LOGGER.debug("Connection lost: %s", error)
        return Link.CONNECTING, RECONNECT_DELAYS[0]

    def _set_link(self, link: Link) -> None:
        self.link = link
        self._on_link(link)

    def _handle(self, frame: Frame) -> None:
        _LOGGER.debug("Received %s", frame)
        if frame.zone != PROTOCOL_ZONE1:
            return
        if frame.ok:
            self._on_frame(frame)
        if self._waiter:
            accept, future = self._waiter
            if frame.command in accept and not future.done():
                future.set_result(frame)

    def reconnect(self) -> None:
        """Drop a connection that no longer answers and open a new one."""
        if self._writer:
            self._reconnect = True
            self._connected.clear()
            # abort() also ends a read on a dead connection at once
            self._writer.transport.abort()

    async def ensure_connected(self) -> None:
        """Get a working connection for a command, even while the app is active."""
        if self._connected.is_set():
            if time.monotonic() - self._last_received < IDLE_VERIFY:
                return
            # Quiet for a while: make sure the connection is still alive
            try:
                if await self.query_power() is not None:
                    return
            except LexiconError:
                pass
            self.reconnect()
        self._wake.set()
        try:
            async with asyncio.timeout(CONNECT_TIMEOUT + 2):
                await self._connected.wait()
        except TimeoutError:
            raise LexiconError("receiver not reachable") from None

    # ==================== Requests ====================

    async def query(self, command: int, timeout: float = REPLY_TIMEOUT) -> Frame | None:
        """Ask for a value. Return None if there is no usable answer."""
        frame = await self._request(
            command, bytes([PROTOCOL_REQUEST]), frozenset({command}), timeout
        )
        return frame if frame and frame.ok else None

    async def query_power(self) -> bool | None:
        """Return True if on, False in standby, None if the receiver is silent.

        After changing the source the receiver sends some 15 reports within
        3 seconds and an answer may have to wait for them. As long as anything
        arrives, a missing answer therefore does not mean "off".
        """
        for _ in range(POWER_ATTEMPTS):
            started = time.monotonic()
            if frame := await self.query(PROTOCOL_CMD_POWER, POWER_TIMEOUT):
                return frame.data[:1] == b"\x01"
            if self._last_received < started:
                return None
        return None

    async def set_value(self, command: int, value: int) -> bool:
        """Set a value directly. Return True if the receiver confirmed it."""
        frame = await self._request(command, bytes([value]), frozenset({command}))
        return bool(frame and frame.ok)

    async def send_rc5(self, code: int, *related: int) -> bool:
        """Simulate a key of the remote. Return True if it was confirmed.

        The receiver answers with an echo of the key or, before that, with the
        value the key changes (related).
        """
        frame = await self._request(
            PROTOCOL_CMD_SIMULATE_RC5,
            bytes([RC5_SYSTEM, code]),
            frozenset({PROTOCOL_CMD_SIMULATE_RC5, *related}),
        )
        return bool(frame and frame.ok)

    async def _request(
        self,
        command: int,
        data: bytes,
        accept: frozenset[int],
        timeout: float = REPLY_TIMEOUT,
    ) -> Frame | None:
        """Send one frame and wait for its answer. Return None on timeout."""
        async with self._io_lock:
            if not self._writer or not self._connected.is_set():
                raise LexiconError("not connected")
            future = asyncio.get_running_loop().create_future()
            self._waiter = (accept, future)
            try:
                self._writer.write(
                    bytes([PROTOCOL_START, PROTOCOL_ZONE1, command, len(data)])
                    + data
                    + bytes([PROTOCOL_END])
                )
                async with asyncio.timeout(timeout):
                    return await future
            except TimeoutError:
                _LOGGER.debug("No answer to command 0x%02X", command)
                return None
            finally:
                self._waiter = None

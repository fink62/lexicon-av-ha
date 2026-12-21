"""Simulated RV-9, modelled on the logs of the real receiver (Dec 2026)."""
import asyncio

RC5_SOURCES = {0x62: 0x02, 0x76: 0x01, 0x60: 0x05, 0x3A: 0x09, 0x64: 0x10, 0x48: 0x0C}


class FakeReceiver:
    """One connection only, newest wins, reports changes on its own."""

    def __init__(self) -> None:
        self.on = True
        self.volume = 50
        self.muted = False
        self.source = 0x09
        self.boot_delay = 0.1
        self.silent_in_standby = False
        self.busy: list[tuple[int, ...]] | None = None  # answers held back
        self._dead = None  # connection that no longer gets answers
        self.toggles = 0
        self.rc5: list[int] = []
        self.queries: list[int] = []
        self.connections = 0
        self.port = 0
        self._writer = None
        self._server = None
        self._tasks = set()

    async def start(self) -> None:
        self._server = await asyncio.start_server(
            self._client, "127.0.0.1", self.port
        )
        self.port = self._server.sockets[0].getsockname()[1]

    async def stop(self) -> None:
        if self._server:
            self._server.close()
            self._server = None
        for task in self._tasks:
            task.cancel()
        if self._writer:
            self._writer.close()
            self._writer = None

    def send(self, cc: int, *data: int, answer: int = 0) -> None:
        if self.busy is not None:
            self.busy.append((cc, *data))
        elif self._writer and self._writer is not self._dead:
            self._writer.write(
                bytes([0x21, 1, cc, answer, len(data), *data, 0x0D])
            )

    def freeze_connection(self) -> None:
        """Stop answering on the current connection, as after a power cut."""
        self._dead = self._writer

    def power(self, on: bool) -> None:
        self.on = on
        self.send(0x00, int(on))
        if on:  # as logged: source and mute are reported, the volume is not
            self.send(0x01, 1)
            self.send(0x1D, self.source)
            self.send(0x10, 1)
            self.send(0x11, 6)
            self.send(0x0E, 1)

    def select(self, source: int) -> None:
        self.source = source
        self.send(0x1D, source)
        self.send(0x0A, 7)
        self.send(0x43, 0, 2)
        self.send(0x40, 0, answer=0x85)

    async def report_burst(self, count: int, gap: float) -> None:
        """Send reports for a while; answers have to wait until the end."""
        self.busy = []
        for _ in range(count):
            self._writer.write(bytes.fromhex("2101350001000d"))
            await asyncio.sleep(gap)
        held, self.busy = self.busy, None
        for cc, *data in held:
            self.send(cc, *data)

    def set_volume(self, volume: int) -> None:
        self.volume = volume
        self.send(0x0D, volume)

    async def _client(self, reader, writer) -> None:
        old, self._writer = self._writer, writer
        self.connections += 1
        if old:
            old.close()
        try:
            while True:
                header = await reader.readexactly(4)
                data = (await reader.readexactly(header[3] + 1))[:-1]
                if writer is not self._dead:
                    self._command(header[2], data)
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            writer.close()

    def _command(self, cc: int, data: bytes) -> None:
        if data == b"\xf0":
            self.queries.append(cc)
            if not self.on and self.silent_in_standby:
                return
            values = {
                0x00: (int(self.on),), 0x0D: (self.volume,),
                0x0E: (int(not self.muted),), 0x1D: (self.source,),
                0x43: (0, 2), 0x10: (1,), 0x11: (6,), 0x44: (4,), 0x0F: (0,),
            }
            self.send(cc, *values[cc])
        elif cc == 0x0D:
            self.set_volume(data[0])
        elif cc == 0x08:
            self._key(data[1])
            self.send(0x08, *data)

    def _key(self, key: int) -> None:
        self.rc5.append(key)
        if key == 0x0C:
            self.toggles += 1
            if self.on:
                self.power(False)
            else:
                self._later(self.boot_delay, lambda: self.power(True))
        elif key in (0x10, 0x11):
            self.set_volume(self.volume + (1 if key == 0x10 else -1))
        elif key in (0x1A, 0x78):
            self.muted = key == 0x1A
            self.send(0x0E, int(not self.muted))
        elif key in RC5_SOURCES:
            self._later(0.05, lambda: self.select(RC5_SOURCES[key]))

    def _later(self, delay: float, action) -> None:
        async def run():
            await asyncio.sleep(delay)
            action()

        task = asyncio.create_task(run())
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)


class App:
    """The Lexicon app: takes over the connection when opened."""

    async def open(self, receiver: FakeReceiver) -> None:
        self.reader, self.writer = await asyncio.open_connection(
            "127.0.0.1", receiver.port
        )

    async def kicked_out(self, within: float) -> bool:
        try:
            async with asyncio.timeout(within):
                while await self.reader.read(100):
                    pass
            return True
        except TimeoutError:
            return False

    def close(self) -> None:
        self.writer.close()

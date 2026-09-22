"""Async, long-lived link to a grblHAL controller over USB serial.

Reuses the same protocol grblHAL's own test harness (`core/test/serial_bridge.py`)
validated against real hardware: newline-terminated G-code/`$` lines answered with
`ok`/`error:N`, plus a small set of single-byte realtime commands that the controller
acts on immediately, out of band from the line parser. Unlike that harness (one
short-lived process per test case), this link stays open for the life of the MCP
server and multiplexes three kinds of traffic on one serial port:

  1. line commands (`$$`, `$I`, `G0 X10`, ...), answered by zero or more plain
     response lines followed by a terminating `ok` or `error:N`;
  2. realtime command bytes (`?`, `!`, `~`, ctrl-X, ...), which get no reply of
     their own on this channel;
  3. `<...>` status reports, which arrive asynchronously - either because this link
     asked for one with `?`, or because the controller's own auto-report timer
     (`$481`, `Setting_AutoReportInterval`) is pushing them unprompted.

Only one line command may be in flight at a time (the controller's line parser is
strictly synchronous), enforced here with a lock. Realtime bytes and `?` may be sent
at any time, including while a line command is outstanding.
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

import serial_asyncio

BAUD = 115200  # ignored by native USB CDC, but the API wants one

# Realtime command bytes. Legacy single-char forms for the three long-standing ones
# (universally supported); the extended (0x80-0xBF) form where there is no legacy
# byte. See core/grbl.h.
REALTIME_BYTES = {
    "status": b"?",
    "cycle_start": b"~",
    "feed_hold": b"!",
    "reset": b"\x18",  # CMD_RESET, ctrl-X
    "jog_cancel": b"\x85",  # CMD_JOG_CANCEL
}

_STATUS_RE = re.compile(r"^<([A-Za-z]+)\|(.*)>$")


class GrblLinkError(Exception):
    """The link itself failed (disconnected, timed out, never connected)."""


class GrblCommandError(Exception):
    """A line command was rejected with `error:N`."""

    def __init__(self, line: str, reply: str, output: list[str]):
        super().__init__(f"{line!r} was rejected with {reply}")
        self.line = line
        self.reply = reply
        self.output = output


@dataclass
class GrblStatus:
    state: str
    fields: dict[str, str] = field(default_factory=dict)
    machine_position: list[float] | None = None

    @classmethod
    def parse(cls, line: str) -> "GrblStatus":
        m = _STATUS_RE.match(line)
        if not m:
            raise ValueError(f"not a status report: {line!r}")
        state = m.group(1)
        fields: dict[str, str] = {}
        for part in m.group(2).split("|"):
            if not part:
                continue
            key, _, value = part.partition(":")
            fields[key] = value
        mpos = None
        if "MPos" in fields and fields["MPos"]:
            try:
                mpos = [float(v) for v in fields["MPos"].split(",")]
            except ValueError:
                mpos = None
        return cls(state=state, fields=fields, machine_position=mpos)


class GrblLink:
    """One open connection to one grblHAL controller.

    `on_status`, if given, is awaited (as its own task, so a slow subscriber can never
    stall the reader loop) every time a *new* status report is parsed - whether it was
    requested with `request_status()` or arrived unprompted, pushed by the
    controller's own auto-report timer (`$481`, see `set_auto_report_interval()`).
    That is the hook `resources/subscribe` on `.../state` is built on.
    """

    def __init__(
        self,
        port: str,
        baud: int = BAUD,
        on_status: Callable[[GrblStatus], Awaitable[None]] | None = None,
    ):
        self.port = port
        self.baud = baud
        self._on_status = on_status
        self._reader: asyncio.StreamReader | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._reader_task: asyncio.Task | None = None
        self._cmd_lock = asyncio.Lock()
        self._pending_lines: list[str] = []
        self._reply_queue: asyncio.Queue[tuple[list[str], str]] = asyncio.Queue()
        self._status_waiters: list[asyncio.Future[GrblStatus]] = []
        self.latest_status: GrblStatus | None = None
        self.latest_alarm: str | None = None

    async def connect(self) -> None:
        self._reader, self._writer = await serial_asyncio.open_serial_connection(
            url=self.port, baudrate=self.baud
        )
        self._reader_task = asyncio.create_task(self._reader_loop())

    async def close(self) -> None:
        if self._reader_task is not None:
            self._reader_task.cancel()
        if self._writer is not None:
            self._writer.close()

    async def _reader_loop(self) -> None:
        assert self._reader is not None
        try:
            while True:
                raw = await self._reader.readline()
                if not raw:
                    break
                line = raw.decode(errors="replace").strip("\r\n")
                if not line:
                    continue
                self._handle_line(line)
        except asyncio.CancelledError:
            pass
        except Exception as e:  # link dropped mid-read (unplugged, etc.)
            self._fail_waiters(GrblLinkError(f"serial link failed: {e}"))

    def _handle_line(self, line: str) -> None:
        if line.startswith("<") and line.endswith(">"):
            try:
                status = GrblStatus.parse(line)
            except ValueError:
                self._pending_lines.append(line)
                return
            self.latest_status = status
            waiters, self._status_waiters = self._status_waiters, []
            for fut in waiters:
                if not fut.done():
                    fut.set_result(status)
            if self._on_status is not None:
                asyncio.create_task(self._on_status(status))
            return
        if line.startswith("ALARM:"):
            self.latest_alarm = line
            return
        if line == "ok" or line.startswith("error:"):
            self._reply_queue.put_nowait((self._pending_lines, line))
            self._pending_lines = []
            return
        # Everything else: banner text, `[...]` bracket messages ($I/$SED output),
        # `$n=value` settings dump lines - all belong to whatever line command is
        # currently in flight, collected until its terminating ok/error.
        self._pending_lines.append(line)

    def _fail_waiters(self, exc: Exception) -> None:
        for fut in self._status_waiters:
            if not fut.done():
                fut.set_exception(exc)
        self._status_waiters = []

    async def send_command(self, line: str, timeout: float = 30.0) -> list[str]:
        """Send one line command, wait for its ok/error, return the lines before it."""
        if self._writer is None:
            raise GrblLinkError("not connected")
        payload = (line.rstrip("\r\n") + "\n").encode()
        async with self._cmd_lock:
            self._writer.write(payload)
            await self._writer.drain()
            try:
                output, reply = await asyncio.wait_for(self._reply_queue.get(), timeout)
            except asyncio.TimeoutError as e:
                raise GrblLinkError(f"no reply to {line!r} within {timeout}s") from e
        if reply.startswith("error:"):
            raise GrblCommandError(line.strip(), reply, output)
        return output

    async def send_realtime(self, name: str) -> None:
        """Send a realtime command byte. No reply of its own on this channel."""
        if self._writer is None:
            raise GrblLinkError("not connected")
        try:
            data = REALTIME_BYTES[name]
        except KeyError:
            raise ValueError(
                f"unknown realtime command {name!r}; choose one of {sorted(REALTIME_BYTES)}"
            ) from None
        self._writer.write(data)
        await self._writer.drain()

    async def request_status(self, timeout: float = 3.0) -> GrblStatus:
        """Send `?` and wait for the status report it triggers."""
        if self._writer is None:
            raise GrblLinkError("not connected")
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[GrblStatus] = loop.create_future()
        self._status_waiters.append(fut)
        self._writer.write(REALTIME_BYTES["status"])
        await self._writer.drain()
        try:
            return await asyncio.wait_for(fut, timeout)
        except asyncio.TimeoutError as e:
            raise GrblLinkError(f"no status report within {timeout}s") from e

    async def get_auto_report_interval(self) -> int:
        """Read `$481` (Setting_AutoReportInterval) back from `$$`. 0 = disabled."""
        lines = await self.send_command("$$")
        for line in lines:
            if line.startswith("$481="):
                return int(float(line.partition("=")[2]))
        return 0

    async def set_auto_report_interval(self, ms: int) -> None:
        """Set `$481` (Setting_AutoReportInterval); 0 disables unprompted pushes.

        Confirmed on hardware: this setting is genuinely reboot-required, not just
        marked that way - writing it has NO effect on the running controller, not
        even across a soft reset (ctrl-X). Only `reboot()` (`$REBOOT`, a real
        hardware reboot via the driver's `hal.reboot()`) picks up the new value,
        and that drops this link's serial connection - the controller's USB CDC
        device disconnects and re-enumerates. This method does not call reboot()
        for you; do that deliberately, and reconnect afterward.
        """
        await self.send_command(f"$481={ms}")

    async def reboot(self) -> None:
        """`$REBOOT`: a real hardware reboot via the driver's `hal.reboot()`.

        This is what makes a changed `$481` take effect (see set_auto_report_interval()
        above) - and it drops this link's connection. The controller's USB CDC device
        disconnects and re-enumerates; this link does not reconnect on its own, and
        should be discarded (reconnect with a fresh GrblLink instead). Homing status
        and any unsaved state are lost, exactly as after a power cycle.

        Deliberately does not go through send_command(): the port can vanish before
        (or instead of) an `ok` ever arrives, and there is no reply worth waiting for
        once nothing here will be reused.
        """
        if self._writer is None:
            raise GrblLinkError("not connected")
        self._writer.write(b"$REBOOT\n")
        try:
            await self._writer.drain()
        except Exception:
            pass  # the port may already be gone by the time this flushes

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

This link also reconnects on its own if the controller disconnects - unplugged, a
driver-triggered reset, or a deliberate `reboot()` (see `set_auto_report_interval()`) -
retrying the same port with backoff until it comes back. Confirmed on hardware across
several `$REBOOT` cycles that a Pico re-enumerates as the same COM port on a given PC,
which is what makes "just keep retrying this port" a reasonable strategy rather than a
port-discovery problem.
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

# Reconnect backoff schedule (seconds); the last value repeats for as long as the
# port stays unavailable.
RECONNECT_BACKOFF = (0.5, 1.0, 2.0, 5.0)

_STATUS_RE = re.compile(r"^<([A-Za-z]+)\|(.*)>$")
_DISCONNECTED_REPLY = "__disconnected__"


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
    """One connection to one grblHAL controller - reconnects on its own if it drops.

    `on_status`, if given, is awaited (as its own task, so a slow subscriber can never
    stall the reader loop) every time a *new* status report is parsed - whether it was
    requested with `request_status()` or arrived unprompted, pushed by the
    controller's own auto-report timer (`$481`, see `set_auto_report_interval()`).
    That is the hook `resources/subscribe` on `.../state` is built on.

    `on_connection_change`, if given, is awaited with `True` right after a (re)connect
    and `False` right after a disconnect is detected - meant for surfacing "device
    disconnected" as a resource state change (`MHS-PROPOSAL.md` §3) rather than
    leaving callers to discover it only when their next command times out.
    """

    def __init__(
        self,
        port: str,
        baud: int = BAUD,
        on_status: Callable[[GrblStatus], Awaitable[None]] | None = None,
        on_connection_change: Callable[[bool], Awaitable[None]] | None = None,
    ):
        self.port = port
        self.baud = baud
        self._on_status = on_status
        self._on_connection_change = on_connection_change
        self._reader: asyncio.StreamReader | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._reader_task: asyncio.Task | None = None
        self._supervisor_task: asyncio.Task | None = None
        self._closing = False
        self._cmd_lock = asyncio.Lock()
        self._pending_lines: list[str] = []
        self._reply_queue: asyncio.Queue[tuple[list[str], str]] = asyncio.Queue()
        self._status_waiters: list[asyncio.Future[GrblStatus]] = []
        self.connected = False
        self.latest_status: GrblStatus | None = None
        self.latest_alarm: str | None = None

    async def connect(self) -> None:
        """Open the connection. Raises if this first attempt fails - fail fast at
        startup rather than retrying silently against a port that was never right.
        Once open, a background task takes over reconnecting on any later drop."""
        await self._open_once()
        self._supervisor_task = asyncio.create_task(self._supervise())

    async def close(self) -> None:
        self._closing = True
        if self._supervisor_task is not None:
            self._supervisor_task.cancel()
            try:
                await self._supervisor_task
            except asyncio.CancelledError:
                pass
        if self._reader_task is not None:
            self._reader_task.cancel()
        if self._writer is not None:
            self._writer.close()

    async def _open_once(self) -> None:
        self._reader, self._writer = await serial_asyncio.open_serial_connection(
            url=self.port, baudrate=self.baud
        )
        self._reader_task = asyncio.create_task(self._reader_loop())
        self.connected = True
        if self._on_connection_change is not None:
            asyncio.create_task(self._on_connection_change(True))

    async def _supervise(self) -> None:
        """Own the reader task's whole lifetime: whenever it ends without this link
        having been deliberately closed, treat that as a drop and reconnect."""
        while not self._closing:
            assert self._reader_task is not None
            try:
                await self._reader_task
            except asyncio.CancelledError:
                return  # close() cancelled it deliberately
            if self._closing:
                return
            self._mark_disconnected()
            delay_schedule = iter(RECONNECT_BACKOFF)
            while not self._closing:
                try:
                    await self._open_once()
                    break
                except asyncio.CancelledError:
                    return
                except Exception:
                    # Any failure to reopen (port busy, not yet re-enumerated, ...) -
                    # back off and try again rather than giving up on the link.
                    delay = next(delay_schedule, RECONNECT_BACKOFF[-1])
                    await asyncio.sleep(delay)

    def _mark_disconnected(self) -> None:
        self.connected = False
        self._writer = None
        self._pending_lines = []
        self._fail_waiters(GrblLinkError("disconnected"))
        # Only wake a send_command()/reboot() that is actually waiting right now (the
        # lock is held while one is in flight). A disconnect with no command in flight
        # - an unplug or reset while idle - must NOT enqueue a sentinel here: with
        # nothing to consume it immediately, it would sit in the queue and be wrongly
        # handed to the next, unrelated send_command() as if *that* command had
        # failed. Confirmed this bug on hardware: a command sent right after a
        # reconnect picked up a stale sentinel from the reboot that preceded it (back
        # when reboot() didn't hold the lock).
        if self._cmd_lock.locked():
            self._reply_queue.put_nowait(([], _DISCONNECTED_REPLY))
        if self._on_connection_change is not None:
            asyncio.create_task(self._on_connection_change(False))

    async def _reader_loop(self) -> None:
        assert self._reader is not None
        try:
            while True:
                raw = await self._reader.readline()
                if not raw:
                    break  # EOF: the port went away
                line = raw.decode(errors="replace").strip("\r\n")
                if not line:
                    continue
                self._handle_line(line)
        except asyncio.CancelledError:
            raise  # let the supervisor tell a deliberate close from a real drop
        except Exception:
            pass  # any other read failure (unplugged, etc.) - falls through, same as EOF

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
        if not self.connected or self._writer is None:
            raise GrblLinkError("not connected")
        payload = (line.rstrip("\r\n") + "\n").encode()
        async with self._cmd_lock:
            self._writer.write(payload)
            await self._writer.drain()
            try:
                output, reply = await asyncio.wait_for(self._reply_queue.get(), timeout)
            except asyncio.TimeoutError as e:
                raise GrblLinkError(f"no reply to {line!r} within {timeout}s") from e
        if reply == _DISCONNECTED_REPLY:
            raise GrblLinkError(f"disconnected while waiting for a reply to {line!r}")
        if reply.startswith("error:"):
            raise GrblCommandError(line.strip(), reply, output)
        return output

    async def send_realtime(self, name: str) -> None:
        """Send a realtime command byte. No reply of its own on this channel."""
        if not self.connected or self._writer is None:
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
        if not self.connected or self._writer is None:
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
        hardware reboot via the driver's `hal.reboot()`) picks up the new value.
        This method does not call reboot() for you; do that deliberately afterward.
        """
        await self.send_command(f"$481={ms}")

    async def reboot(self, timeout: float = 10.0) -> None:
        """`$REBOOT`: a real hardware reboot via the driver's `hal.reboot()`.

        This is what makes a changed `$481` take effect (see set_auto_report_interval()
        above). It drops this link's connection - the controller's USB CDC device
        disconnects and re-enumerates - but this link reconnects on its own once it
        comes back (see the class docstring); no need to discard and recreate it.
        Homing status and any unsaved state are lost, exactly as after a power cycle.

        Returns once the disconnect has actually been observed - not once reconnected;
        wait on `connected` for that. Raises GrblCommandError if the controller answers
        `error:N` instead of rebooting (a build without `hal.reboot`, e.g.
        grblHAL/Simulator, replies `error:3`), or GrblLinkError if it neither refuses nor
        disconnects within `timeout`.

        Holds `_cmd_lock` for the whole wait, like send_command(), for two reasons: no
        other line can interleave with a reboot, and any reply the controller does send
        is consumed here rather than left in the reply queue. An earlier version wrote
        `$REBOOT` without the lock and never read a reply, so a controller that answered
        instead of dropping the port had that answer handed to the *next*, unrelated
        command - the same bug class as the stale disconnect sentinel (see
        `_mark_disconnected()`). Found by running scripts/native_autoreport_test.py
        against grblHAL/Simulator. Holding the lock is also what makes
        `_mark_disconnected()` enqueue the sentinel this method waits on.
        """
        if not self.connected or self._writer is None:
            raise GrblLinkError("not connected")
        loop = asyncio.get_running_loop()
        async with self._cmd_lock:
            self._writer.write(b"$REBOOT\n")
            try:
                await self._writer.drain()
            except Exception:
                pass  # the port may already be gone by the time this flushes
            deadline = loop.time() + timeout
            while True:
                remaining = deadline - loop.time()
                if remaining <= 0:
                    raise GrblLinkError(
                        f"controller neither refused nor disconnected within {timeout}s of $REBOOT"
                    )
                try:
                    output, reply = await asyncio.wait_for(self._reply_queue.get(), remaining)
                except asyncio.TimeoutError:
                    continue
                if reply == _DISCONNECTED_REPLY:
                    return
                if reply.startswith("error:"):
                    raise GrblCommandError("$REBOOT", reply, output)
                # "ok": acknowledged before resetting - keep waiting for the actual drop.

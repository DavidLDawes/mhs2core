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

Replies carry nothing that says which line they answer; only their order does. So a
caller that stops waiting (timeout, or the MCP client cancelling the call) doesn't end
its command: the reply is still owed. The link remembers that (`_Command`), discards the
reply when it comes, and sends no other line until then. A reset is the exception: core
drops the interrupted line without ever answering it (`if(ABORTED) break;`, protocol.c)
and prints its welcome banner, which is what ends the wait here.

A stop also has to stop what hasn't been sent yet. A line can be waiting its turn behind
another, or be the next step of an operation that sends several, and grblHAL accepts motion
again right after a reset. So `interruptions` counts resets and disconnects, and a line
belonging to something that began before the latest one is refused (PLAN.md item 32).

This link also reconnects on its own if the controller disconnects - unplugged, a
driver-triggered reset, or a deliberate `reboot()` (see `set_auto_report_interval()`) -
retrying the same port with backoff until it comes back. Confirmed on hardware across
several `$REBOOT` cycles that a Pico re-enumerates as the same COM port on a given PC.
The port is resolved again on every (re)connect (`ports.resolve_port()`), so with
`hwgrep://SER=<usb serial>` a board that comes back on a different port is found again,
and a selector that matches several boards is refused rather than guessed.

The byte transport underneath is a plain pyserial port with a dedicated reader thread
(`_open_transport()`), not `pyserial-asyncio`. On Windows `pyserial-asyncio` polls the
port with `call_later()`, and the event loop's ~15.6 ms timer rounded every command up
to a full tick: ~14-16 ms per line against the Pico's 1.0 ms, capping program streaming
at ~70-100 lines/s (PLAN.md items 22-23). A thread blocked in `read()` wakes as soon as
bytes arrive, on every OS, with no polling.
"""

from __future__ import annotations

import asyncio
import contextlib
import re
import threading
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field

import serial

from .ports import ResolvedPort, resolve_port

BAUD = 115200  # ignored by native USB CDC, but the API wants one

# The reader thread's read() timeout. Not a poll interval: read() returns the moment a
# byte arrives. This only bounds how long close() waits for the thread to notice.
READ_TIMEOUT_S = 0.05
# A write that can't complete in this long means the device isn't accepting data; the
# link treats that as a drop (and reconnects) rather than blocking the event loop.
WRITE_TIMEOUT_S = 2.0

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

# How long after a welcome banner the line in flight may still be answered before it is
# taken to have been killed by a reset.
RESET_GRACE_S = 1.0
# core greets a new USB connection with the same banner, from a task it delays by 200 ms
# (stream_usb_linestate_changed(), core/stream.c). A banner this soon after connecting is
# taken to be that greeting, not a reset, unless this link sent a reset itself.
GREETING_S = 2.0

# Reconnect backoff schedule (seconds); the last value repeats for as long as the
# port stays unavailable.
RECONNECT_BACKOFF = (0.5, 1.0, 2.0, 5.0)

_STATUS_RE = re.compile(r"^<([A-Za-z]+)\|(.*)>$")
# core's report_init_message(), printed after every reset - and as a greeting on every new
# USB connection (see GREETING_S).
_BANNER_RE = re.compile(r"^Grbl(HAL)? \S+ \[")
_DISCONNECTED_REPLY = "__disconnected__"
_RESET_REPLY = "__reset__"


class GrblLinkError(Exception):
    """The link itself failed (disconnected, timed out, never connected)."""


class GrblCommandError(Exception):
    """A line command was rejected with `error:N`."""

    def __init__(self, line: str, reply: str, output: list[str]):
        super().__init__(f"{line!r} was rejected with {reply}")
        self.line = line
        self.reply = reply
        self.output = output


def _read_forever(
    port: serial.SerialBase,
    reader: asyncio.StreamReader,
    loop: asyncio.AbstractEventLoop,
    stop: threading.Event,
) -> None:
    """The reader thread: block in read(), hand each chunk to the event loop.

    An empty read is just the timeout expiring, not end-of-stream. The stream ends
    only when the port fails (unplugged, driver reset, a real reboot) or close() is
    called. Either way this thread closes the port itself - on Windows a handle left
    open keeps the COM port exclusively claimed, so the reconnect's reopen would fail
    with "Access is denied" - and then feeds EOF, which GrblLink's reader loop already
    treats as a drop.
    """
    try:
        while not stop.is_set():
            data = port.read(port.in_waiting or 1)
            if data:
                loop.call_soon_threadsafe(reader.feed_data, data)
    except Exception:
        pass  # the port went away (or close() closed it under us) - same as EOF
    finally:
        try:
            port.close()
        except Exception:
            pass
        try:
            loop.call_soon_threadsafe(reader.feed_eof)
        except RuntimeError:
            pass  # the event loop is already closed; nobody is left to read


class _SerialWriter:
    """The write half GrblLink needs - write(), drain(), close() - over a pyserial
    port whose read half belongs to a `_read_forever()` thread. pyserial supports
    reading on one thread while writing on another (separate overlapped operations
    on Windows, separate syscalls on POSIX)."""

    def __init__(self, port: serial.SerialBase, thread: threading.Thread, stop: threading.Event):
        self._port = port
        self._thread = thread
        self._stop = stop

    def write(self, data: bytes) -> None:
        """Synchronous: a USB CDC write of a command line is microseconds. Bounded by
        WRITE_TIMEOUT_S; a failure closes the port so the reader thread ends the
        stream and GrblLink reconnects, then raises GrblLinkError to the caller."""
        try:
            self._port.write(data)
        except Exception as e:
            self._end_stream()
            raise GrblLinkError(f"write failed: {e}") from e

    async def drain(self) -> None:
        """write() already handed the bytes to the OS; nothing is buffered here."""

    def close(self) -> None:
        """Stop the reader thread and let *it* close the port: it sees the stop flag
        within READ_TIMEOUT_S and closes the port in its `finally`. Closing the port
        from this thread while the reader is inside `read()` can free the handle's
        overlapped-I/O state under it on Windows; a server refusing to start (close,
        then exit straight away) crashed with an access violation once in ~25 runs
        that way. Only if the thread doesn't finish in time is the port closed from
        here, as before."""
        self._stop.set()
        if self._thread is threading.current_thread():
            self._end_stream()
            return
        self._thread.join(timeout=10 * READ_TIMEOUT_S)
        if self._thread.is_alive():
            self._end_stream()  # unblocks a read() that ignores its timeout
            self._thread.join(timeout=1.0)

    def _end_stream(self) -> None:
        self._stop.set()
        try:
            self._port.close()  # unblocks a read() in progress
        except Exception:
            pass


async def _open_transport(url: str, baudrate: int) -> tuple[asyncio.StreamReader, _SerialWriter]:
    """Open `url` (a COM port, /dev/tty*, or any pyserial URL such as `socket://`)
    and start its reader thread. Returns the same (reader, writer) pair shape
    `serial_asyncio.open_serial_connection()` did, so GrblLink's protocol code is
    unchanged. Raises if the port can't be opened, which the reconnect loop retries.

    Real serial ports are opened exclusively: Windows always locks a COM port, but on
    Linux/macOS a second process (another mhs2core, a script) could otherwise open the
    same board and take this link's replies. pyserial URLs (`socket://`, `loop://`)
    have no device to lock."""
    port = await asyncio.to_thread(
        serial.serial_for_url,
        url,
        baudrate=baudrate,
        timeout=READ_TIMEOUT_S,
        write_timeout=WRITE_TIMEOUT_S,
        exclusive="://" not in url,
    )
    loop = asyncio.get_running_loop()
    reader = asyncio.StreamReader()
    stop = threading.Event()
    thread = threading.Thread(
        target=_read_forever, args=(port, reader, loop, stop), name=f"grbl-read {url}", daemon=True
    )
    thread.start()
    return reader, _SerialWriter(port, thread, stop)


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


@dataclass(eq=False)
class _Command:
    """One line on the wire, from being written until nothing more is owed for it."""

    line: str
    replies: asyncio.Queue[tuple[list[str], str]] = field(default_factory=asyncio.Queue)
    answered: bool = False  # replied to, or known never to be (reset, disconnect)
    abandoned: bool = False  # the caller stopped waiting before it was answered
    settled: asyncio.Event = field(default_factory=asyncio.Event)  # answered after that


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
        self._writer: _SerialWriter | None = None
        self._reader_task: asyncio.Task | None = None
        self._supervisor_task: asyncio.Task | None = None
        self._closing = False
        self._cmd_lock = asyncio.Lock()
        self._pending_lines: list[str] = []
        # The line the next ok/error belongs to. Outlives its caller if abandoned.
        self._current: _Command | None = None
        self._reset_timer: asyncio.TimerHandle | None = None
        self._reset_sent = False  # ctrl-X sent, its banner not seen yet
        self.interruptions = 0  # resets and disconnects; see the module docstring
        self._opened_at = 0.0
        self._status_waiters: list[asyncio.Future[GrblStatus]] = []
        self.connected = False
        self.latest_status: GrblStatus | None = None
        self.latest_alarm: str | None = None
        # the port as last resolved: device opened, USB serial (for identity reporting)
        self.resolved: ResolvedPort | None = None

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
        self._cancel_reset_timer()
        if self._writer is not None:
            self._writer.close()

    async def _open_once(self) -> None:
        # resolved every time: raises (and so fails startup, or is retried by the
        # supervisor) when a hwgrep:// selector matches no board or several
        resolved = await asyncio.to_thread(resolve_port, self.port)
        self._reader, self._writer = await _open_transport(url=resolved.device, baudrate=self.baud)
        self.resolved = resolved
        self._reset_sent = False
        self._opened_at = asyncio.get_running_loop().time()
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
        self.interruptions += 1
        self._writer = None
        self._pending_lines = []
        self._fail_waiters(GrblLinkError("disconnected"))
        # Only reaches a command that is actually on the wire. A disconnect with none -
        # an unplug or reset while idle - must leave nothing behind for the next,
        # unrelated command to pick up. That was a real bug, confirmed on hardware, when
        # replies went through one queue shared by all commands.
        self._deliver([], _DISCONNECTED_REPLY)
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
            output, self._pending_lines = self._pending_lines, []
            self._deliver(output, line)
            return
        was_ours = self._reset_sent  # counted when it was sent
        was_reset = bool(_BANNER_RE.match(line)) and self._banner_means_reset()
        if was_reset and not was_ours:
            self.interruptions += 1
        if self._current is not None and not self._current.answered:
            # After a reset the line in flight is never answered - unless it reached the
            # controller just after the reset, and its reply is still coming. So give it
            # a moment, restarted by any further output, instead of failing it at once.
            if was_reset or self._reset_timer is not None:
                self._cancel_reset_timer()
                self._reset_timer = asyncio.get_running_loop().call_later(
                    RESET_GRACE_S, self._on_reset_unanswered
                )
        # Everything else: banner text, `[...]` bracket messages ($I/$SED output),
        # `$n=value` settings dump lines - all belong to whatever line command is
        # currently in flight, collected until its terminating ok/error.
        self._pending_lines.append(line)

    def _deliver(self, output: list[str], reply: str) -> None:
        """Give a reply to the command it belongs to, or drop it if nobody's waiting."""
        self._cancel_reset_timer()
        cmd = self._current
        if cmd is None:
            return
        cmd.answered = True
        cmd.replies.put_nowait((output, reply))
        if cmd.abandoned:
            self._current = None
            cmd.settled.set()

    def _banner_means_reset(self) -> bool:
        """Tell a reset's banner from the greeting on a new USB connection. Getting this
        wrong is not harmless: a slow line running when the greeting arrived was declared
        lost, and its real reply then went to the next command (seen on a Pico 2)."""
        if self._reset_sent:
            self._reset_sent = False
            return True
        return asyncio.get_running_loop().time() - self._opened_at > GREETING_S

    def _cancel_reset_timer(self) -> None:
        if self._reset_timer is not None:
            self._reset_timer.cancel()
            self._reset_timer = None

    def _on_reset_unanswered(self) -> None:
        self._pending_lines = []  # partial output of the line the reset killed
        self._deliver([], _RESET_REPLY)

    @contextlib.asynccontextmanager
    async def _exchange(self, line: str, deadline: float, since: int | None = None) -> AsyncIterator[_Command]:
        """Hold the line channel for one command: write `line`, yield it for its caller to
        await replies on, and on the way out - however that happens, including
        cancellation - keep track of a reply that is still owed. Refuses the line if there
        has been an interruption after `since` (default: from now on)."""
        line = line.rstrip("\r\n")
        if "\n" in line or "\r" in line:
            # Each line gets its own reply, so a second one would go to the next command -
            # and it would skip whatever was checked about the first.
            raise ValueError("one line at a time: the text contains a line break")
        since = self.interruptions if since is None else since
        async with self._cmd_lock:
            await self._wait_for_owed_reply(line, deadline)
            if self.interruptions != since:
                raise GrblLinkError(
                    f"{line!r} was not sent: the controller was reset or disconnected after this began"
                )
            if not self.connected or self._writer is None:
                raise GrblLinkError("not connected")
            cmd = self._current = _Command(line)
            try:
                self._writer.write((line + "\n").encode())
                yield cmd
            finally:
                if cmd.answered:
                    self._current = None
                else:
                    cmd.abandoned = True

    async def _wait_for_owed_reply(self, line: str, deadline: float) -> None:
        owed = self._current
        if owed is None:
            return
        remaining = deadline - asyncio.get_running_loop().time()
        try:
            await asyncio.wait_for(owed.settled.wait(), max(remaining, 0))
        except asyncio.TimeoutError as e:
            raise GrblLinkError(
                f"{line!r} was not sent: the controller still hasn't answered {owed.line!r}. "
                "It is probably still executing it; if it is stuck, a reset (emergency_stop) "
                "clears this"
            ) from e

    def _fail_waiters(self, exc: Exception) -> None:
        for fut in self._status_waiters:
            if not fut.done():
                fut.set_exception(exc)
        self._status_waiters = []

    async def send_command(self, line: str, timeout: float = 30.0, since: int | None = None) -> list[str]:
        """Send one line command, wait for its ok/error, return the lines before it.

        Raises GrblLinkError if there's no reply within `timeout`. That doesn't stop the
        controller, which may well still be executing the line; until it answers, later
        calls wait and then fail without sending anything (see the module docstring).

        An operation that takes several lines passes the `interruptions` it started with as
        `since`, so a stop anywhere in between ends it.
        """
        if not self.connected or self._writer is None:
            raise GrblLinkError("not connected")
        loop = asyncio.get_running_loop()
        async with self._exchange(line, loop.time() + timeout, since) as cmd:
            await self._writer.drain()
            try:
                output, reply = await asyncio.wait_for(cmd.replies.get(), timeout)
            except asyncio.TimeoutError as e:
                raise GrblLinkError(f"no reply to {line!r} within {timeout}s") from e
        if reply == _DISCONNECTED_REPLY:
            raise GrblLinkError(f"disconnected while waiting for a reply to {line!r}")
        if reply == _RESET_REPLY:
            raise GrblLinkError(f"the controller was reset before it answered {line!r}")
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
        if name == "reset":
            self._reset_sent = True
            self.interruptions += 1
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

        Goes through `_exchange()` like send_command(), so no other line can interleave
        with a reboot, and any reply the controller does send is consumed here. An earlier
        version wrote `$REBOOT` without the lock and never read a reply, so a controller
        that answered instead of dropping the port had that answer handed to the *next*,
        unrelated command. Found by running scripts/native_autoreport_test.py against
        grblHAL/Simulator.
        """
        if not self.connected or self._writer is None:
            raise GrblLinkError("not connected")
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        async with self._exchange("$REBOOT", deadline) as cmd:
            try:
                await self._writer.drain()
            except Exception:
                pass  # the port may already be gone by the time this flushes
            while True:
                remaining = deadline - loop.time()
                if remaining <= 0:
                    raise GrblLinkError(
                        f"controller neither refused nor disconnected within {timeout}s of $REBOOT"
                    )
                try:
                    output, reply = await asyncio.wait_for(cmd.replies.get(), remaining)
                except asyncio.TimeoutError:
                    continue
                if reply == _DISCONNECTED_REPLY:
                    return
                if reply.startswith("error:"):
                    raise GrblCommandError("$REBOOT", reply, output)
                # "ok": acknowledged before resetting - keep waiting for the actual drop.

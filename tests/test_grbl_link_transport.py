"""Unit tests for GrblLink's actual multiplexing/reconnect logic, against a fake
serial transport - no hardware, but exercising the real reader loop, `_cmd_lock`,
reply queue, and reconnect/backoff code, not just the pure `GrblStatus.parse()`
tests in test_grbl_link.py.

`grbl_link._open_transport()` is the only thing mocked - everything
downstream of it (GrblLink.connect/_open_once/_reader_loop/_handle_line/
send_command/send_realtime/request_status/_supervise/_mark_disconnected/close) is
the real code, driven with a fake reader/writer that a test controls line by line.
This is the gap PLAN.md item 16 and CLAUDE.md both call out: "a mocked-serial-port
test of the reader loop's demultiplexing... would catch regressions there without
needing the bench board" - including the stale-disconnect-sentinel bug
(a disconnect with nothing in flight) that was previously only ever caught on real
hardware.
"""

import asyncio

import pytest
import pytest_asyncio

from mhs2core.grbl_link import GrblCommandError, GrblLink, GrblLinkError, GrblStatus
from mhs2core.operations import Config, Machine


def on(link) -> Machine:
    machine = Machine(Config())
    machine._link = link
    return machine


class FakeTransport:
    """Stands in for both the asyncio.StreamReader and StreamWriter GrblLink gets
    from _open_transport() - readline()/write()/drain()/close()
    are all it needs from either. A test feeds inbound lines with feed()/feed_eof()
    and inspects outbound bytes via .written."""

    def __init__(self):
        self._inbound: asyncio.Queue[bytes | None] = asyncio.Queue()
        self.written: list[bytes] = []
        self.closed = False
        self._answers: list[list[str]] = []

    def answer_writes(self, *answers: list[str]) -> None:
        """Script the lines sent back for each coming write, in order - a controller
        only ever replies to something, so feed()ing a reply first isn't realistic
        (and GrblLink drops an ok/error that arrives with nothing outstanding)."""
        self._answers.extend(answers)

    def feed(self, line: str) -> None:
        self._inbound.put_nowait((line + "\n").encode())

    def feed_eof(self) -> None:
        """Simulates the port going away: readline() returns b"" (EOF)."""
        self._inbound.put_nowait(None)

    async def readline(self) -> bytes:
        item = await self._inbound.get()
        return b"" if item is None else item

    def write(self, data: bytes) -> None:
        self.written.append(data)
        if self._answers:
            for line in self._answers.pop(0):
                self.feed(line)

    async def drain(self) -> None:
        return None

    def close(self) -> None:
        self.closed = True


class ConnectSequencer:
    """Patched in for grbl_link._open_transport. Each call consumes one
    scripted item off a queue - a FakeTransport (connection succeeds) or an
    Exception instance (connection attempt fails, as _supervise()'s retry loop
    expects to sometimes see)."""

    def __init__(self):
        self._queue: list[FakeTransport | Exception] = []

    def push(self, item: "FakeTransport | Exception") -> None:
        self._queue.append(item)

    async def __call__(self, url: str, baudrate: int):
        if not self._queue:
            raise AssertionError("_open_transport called with nothing scripted")
        item = self._queue.pop(0)
        if isinstance(item, Exception):
            raise item
        return item, item


@pytest.fixture
def sequencer(monkeypatch) -> ConnectSequencer:
    seq = ConnectSequencer()
    monkeypatch.setattr("mhs2core.grbl_link._open_transport", seq)
    return seq


@pytest_asyncio.fixture
async def linked(sequencer):
    """A GrblLink already connect()ed to a single FakeTransport - the common case
    for tests that don't care about reconnection itself."""
    transport = FakeTransport()
    sequencer.push(transport)
    link = GrblLink("FAKE")
    await link.connect()
    yield link, transport
    await link.close()


# --------------------------------------------------------------------- demultiplexing


@pytest.mark.asyncio
async def test_send_command_returns_lines_before_ok(linked):
    link, transport = linked
    task = asyncio.create_task(link.send_command("$$"))
    await asyncio.sleep(0)
    transport.feed("$0=10")
    transport.feed("$1=25")
    transport.feed("ok")
    output = await task
    assert output == ["$0=10", "$1=25"]


@pytest.mark.asyncio
async def test_send_command_raises_grbl_command_error_on_error_reply(linked):
    link, transport = linked
    task = asyncio.create_task(link.send_command("$999=1"))
    await asyncio.sleep(0)
    transport.feed("error:3")
    with pytest.raises(GrblCommandError) as exc_info:
        await task
    assert exc_info.value.line == "$999=1"
    assert exc_info.value.reply == "error:3"


@pytest.mark.asyncio
async def test_pending_lines_reset_between_commands(linked):
    link, transport = linked
    transport.feed("stray banner text")
    task1 = asyncio.create_task(link.send_command("$I"))
    await asyncio.sleep(0)
    transport.feed("[VER:1.1f]")
    transport.feed("ok")
    output1 = await task1
    assert output1 == ["stray banner text", "[VER:1.1f]"]

    task2 = asyncio.create_task(link.send_command("$$"))
    await asyncio.sleep(0)
    transport.feed("ok")
    output2 = await task2
    assert output2 == []  # nothing left over from the previous command


@pytest.mark.asyncio
async def test_send_command_writes_newline_terminated_payload(linked):
    link, transport = linked
    task = asyncio.create_task(link.send_command("G0 X10"))
    await asyncio.sleep(0)
    assert transport.written == [b"G0 X10\n"]
    transport.feed("ok")
    await task


@pytest.mark.asyncio
async def test_send_command_serializes_with_the_cmd_lock(linked):
    """Only one line command may be in flight at a time - the controller's line
    parser is strictly synchronous. A second send_command() must not write its
    payload until the first one's reply has arrived."""
    link, transport = linked
    task1 = asyncio.create_task(link.send_command("CMD1"))
    await asyncio.sleep(0)
    task2 = asyncio.create_task(link.send_command("CMD2"))
    await asyncio.sleep(0)
    assert transport.written == [b"CMD1\n"]  # CMD2 still waiting on the lock

    transport.feed("ok")
    await task1
    await asyncio.sleep(0)
    assert transport.written == [b"CMD1\n", b"CMD2\n"]

    transport.feed("ok")
    await task2


@pytest.mark.asyncio
async def test_malformed_status_shaped_line_falls_through_to_pending_lines(linked):
    """A `<...>`-bracketed line that doesn't match GrblStatus's own regex (no `|`)
    is not a status report - _handle_line()'s except ValueError branch keeps it as
    ordinary command output instead of silently dropping it."""
    link, transport = linked
    task = asyncio.create_task(link.send_command("$I"))
    await asyncio.sleep(0)
    transport.feed("<NotAStatusReport>")
    transport.feed("ok")
    output = await task
    assert output == ["<NotAStatusReport>"]


@pytest.mark.asyncio
async def test_alarm_line_is_not_treated_as_command_output(linked):
    link, transport = linked
    task = asyncio.create_task(link.send_command("G0 X1000"))
    await asyncio.sleep(0)
    transport.feed("ALARM:1")
    transport.feed("error:9")
    with pytest.raises(GrblCommandError) as exc_info:
        await task
    assert exc_info.value.output == []  # ALARM: line didn't get bundled in as output
    assert link.latest_alarm == "ALARM:1"


# ----------------------------------------------------------------------- realtime


@pytest.mark.asyncio
async def test_send_realtime_writes_the_raw_byte(linked):
    link, transport = linked
    await link.send_realtime("feed_hold")
    assert transport.written == [b"!"]


@pytest.mark.asyncio
async def test_send_realtime_rejects_an_unknown_command(linked):
    link, _ = linked
    with pytest.raises(ValueError):
        await link.send_realtime("not_a_real_command")


@pytest.mark.asyncio
async def test_realtime_byte_can_be_sent_while_a_line_command_is_outstanding(linked):
    """Realtime bytes and `?` may be sent at any time, including while a line
    command is outstanding - send_realtime() doesn't go through _cmd_lock."""
    link, transport = linked
    task = asyncio.create_task(link.send_command("G1 X10 F100"))
    await asyncio.sleep(0)
    assert transport.written == [b"G1 X10 F100\n"]

    await link.send_realtime("feed_hold")
    assert transport.written == [b"G1 X10 F100\n", b"!"]

    transport.feed("ok")
    await task


# ------------------------------------------------------------------------- status


@pytest.mark.asyncio
async def test_request_status_resolves_from_the_matching_status_line(linked):
    link, transport = linked
    task = asyncio.create_task(link.request_status())
    await asyncio.sleep(0)
    assert transport.written == [b"?"]
    transport.feed("<Idle|MPos:1.000,2.000,3.000|Bf:100,1023>")
    status = await task
    assert status.state == "Idle"
    assert status.machine_position == [1.0, 2.0, 3.0]
    assert link.latest_status is status


@pytest.mark.asyncio
async def test_request_status_times_out_with_no_reply(linked):
    link, _ = linked
    with pytest.raises(GrblLinkError):
        await link.request_status(timeout=0.05)


@pytest.mark.asyncio
async def test_on_status_hook_fires_for_a_requested_status(sequencer):
    events: list[GrblStatus] = []

    async def on_status(status: GrblStatus) -> None:
        events.append(status)

    transport = FakeTransport()
    sequencer.push(transport)
    link = GrblLink("FAKE", on_status=on_status)
    await link.connect()

    task = asyncio.create_task(link.request_status())
    await asyncio.sleep(0)
    transport.feed("<Idle|MPos:0.000,0.000,0.000>")
    await task
    await asyncio.sleep(0.01)  # on_status runs as its own task - let it run
    assert len(events) == 1
    assert events[0].state == "Idle"
    await link.close()


@pytest.mark.asyncio
async def test_on_status_hook_fires_for_an_unprompted_auto_report_push(sequencer):
    """grblHAL's own $481 auto-report timer pushes <...> reports with nobody
    having called request_status() - on_status must still fire."""
    events: list[GrblStatus] = []

    async def on_status(status: GrblStatus) -> None:
        events.append(status)

    transport = FakeTransport()
    sequencer.push(transport)
    link = GrblLink("FAKE", on_status=on_status)
    await link.connect()

    transport.feed("<Run|MPos:5.000,0.000,0.000|FS:200,0>")
    await asyncio.sleep(0.01)
    assert len(events) == 1
    assert events[0].state == "Run"
    assert link.latest_status.state == "Run"
    await link.close()


# --------------------------------------------------------------------- disconnect


@pytest.mark.asyncio
async def test_eof_marks_the_link_disconnected_and_notifies(sequencer):
    events: list[bool] = []

    async def on_connection_change(connected: bool) -> None:
        events.append(connected)

    transport = FakeTransport()
    sequencer.push(transport)
    # Nothing left to reconnect to - the supervisor's retry loop will just wait on
    # asyncio.sleep(RECONNECT_BACKOFF[0]) forever from the test's point of view;
    # that's fine, we only care about the immediate disconnect notification here.
    link = GrblLink("FAKE", on_connection_change=on_connection_change)
    await link.connect()
    await asyncio.sleep(0.01)
    assert events == [True]

    transport.feed_eof()
    await asyncio.sleep(0.01)
    assert link.connected is False
    assert events == [True, False]
    await link.close()


@pytest.mark.asyncio
async def test_command_in_flight_during_a_disconnect_gets_a_clean_error(sequencer):
    transport = FakeTransport()
    sequencer.push(transport)
    link = GrblLink("FAKE")
    await link.connect()

    task = asyncio.create_task(link.send_command("G0 X1"))
    await asyncio.sleep(0)
    transport.feed_eof()

    with pytest.raises(GrblLinkError):
        await task
    await link.close()


@pytest.mark.asyncio
async def test_disconnect_with_nothing_in_flight_does_not_leave_a_stale_sentinel(sequencer, monkeypatch):
    """Regression test for the real bug PLAN.md documents: _mark_disconnected() used
    to unconditionally enqueue a "disconnected" sentinel reply. A disconnect with no
    command waiting (originally reboot(), which then didn't hold the lock; today an
    unplug or reset while idle) has nobody to consume it, so
    it used to sit in the reply queue and get wrongly handed to the *next*, unrelated
    send_command() after reconnecting - reporting a spurious failure for a command
    that actually succeeded. Replies, the sentinel included, now go only to the
    command they belong to. This test drives exactly that sequence with no hardware.
    """
    monkeypatch.setattr("mhs2core.grbl_link.RECONNECT_BACKOFF", (0.01,))
    transport1 = FakeTransport()
    transport2 = FakeTransport()
    sequencer.push(transport1)
    sequencer.push(transport2)

    link = GrblLink("FAKE")
    await link.connect()

    # Disconnect with nothing in flight - an unplug or reset while idle.
    transport1.feed_eof()

    # Wait for the supervisor to notice the drop and reconnect via transport2 -
    # checked against the specific transport, not just `connected`, since
    # `connected` is already True from the initial connect() and would otherwise
    # false-positive before the drop has even been processed.
    for _ in range(300):
        if link._writer is transport2:
            break
        await asyncio.sleep(0.005)
    assert link._writer is transport2
    assert link.connected is True

    # The real bug: this command used to receive the stale sentinel instead of its
    # own real reply.
    task = asyncio.create_task(link.send_command("G0 X1"))
    await asyncio.sleep(0)
    assert transport2.written == [b"G0 X1\n"]
    transport2.feed("ok")
    output = await task  # would have raised GrblLinkError("disconnected...") if the bug were back
    assert output == []

    await link.close()


@pytest.mark.asyncio
async def test_reconnect_retries_through_failed_attempts_with_backoff(sequencer, monkeypatch):
    monkeypatch.setattr("mhs2core.grbl_link.RECONNECT_BACKOFF", (0.01, 0.01))
    transport1 = FakeTransport()
    transport3 = FakeTransport()
    sequencer.push(transport1)
    sequencer.push(RuntimeError("port busy"))
    sequencer.push(RuntimeError("still not re-enumerated"))
    sequencer.push(transport3)

    link = GrblLink("FAKE")
    await link.connect()
    transport1.feed_eof()

    # Same precise wait as the stale-sentinel test above - `connected` alone would
    # false-positive on the pre-drop state.
    for _ in range(300):
        if link._writer is transport3:
            break
        await asyncio.sleep(0.005)
    assert link._writer is transport3
    assert link.connected is True

    task = asyncio.create_task(link.send_command("$$"))
    await asyncio.sleep(0)
    assert transport3.written == [b"$$\n"]  # talking to the third, successful transport
    transport3.feed("ok")
    await task
    await link.close()


# ------------------------------------------------------------------------- close


@pytest.mark.asyncio
async def test_close_closes_the_writer_and_stops_the_supervisor(linked):
    link, transport = linked
    await link.close()
    assert transport.closed is True
    assert link._supervisor_task.done()


@pytest.mark.asyncio
async def test_close_is_safe_to_call_when_a_status_waiter_is_pending(sequencer):
    """close() doesn't proactively fail a pending request_status() waiter (only
    _mark_disconnected(), triggered by the supervisor noticing a real drop, does
    that via _fail_waiters()) - it's left to time out on its own. Documenting that
    as the actual behavior here, with a short timeout so the test doesn't have to
    wait out the real 3s default to prove close() itself doesn't hang or raise."""
    transport = FakeTransport()
    sequencer.push(transport)
    link = GrblLink("FAKE")
    await link.connect()
    task = asyncio.create_task(link.request_status(timeout=0.05))
    await asyncio.sleep(0)
    await link.close()  # must not hang or raise, even with the waiter still pending
    with pytest.raises(GrblLinkError):
        await task


# -------------------------------------------------------------- auto-report setting


@pytest.mark.asyncio
async def test_get_auto_report_interval_parses_the_dollar_dollar_dump(linked):
    link, transport = linked
    task = asyncio.create_task(link.get_auto_report_interval())
    await asyncio.sleep(0)
    transport.feed("$480=0")
    transport.feed("$481=200")
    transport.feed("ok")
    assert await task == 200


@pytest.mark.asyncio
async def test_get_auto_report_interval_defaults_to_zero_when_absent(linked):
    link, transport = linked
    task = asyncio.create_task(link.get_auto_report_interval())
    await asyncio.sleep(0)
    transport.feed("$480=0")
    transport.feed("ok")
    assert await task == 0


@pytest.mark.asyncio
async def test_set_auto_report_interval_writes_the_setting_line(linked):
    link, transport = linked
    task = asyncio.create_task(link.set_auto_report_interval(200))
    await asyncio.sleep(0)
    assert transport.written == [b"$481=200\n"]
    transport.feed("ok")
    await task


async def _wait_for_writer(link: GrblLink, transport: FakeTransport) -> None:
    """Poll for the reconnect to land on `transport` specifically - see the
    stale-sentinel test above for why `connected` alone can false-positive."""
    for _ in range(300):
        if link._writer is transport:
            return
        await asyncio.sleep(0.005)
    raise AssertionError("never reconnected to the expected transport")


@pytest.mark.asyncio
async def test_reboot_waits_for_an_in_flight_command_first(linked):
    """reboot() takes _cmd_lock like send_command(), so it can't interleave with a
    line command that's still waiting for its reply."""
    link, transport = linked
    cmd_task = asyncio.create_task(link.send_command("G0 X1"))
    await asyncio.sleep(0)
    reboot_task = asyncio.create_task(link.reboot(timeout=0.5))
    await asyncio.sleep(0)
    assert transport.written == [b"G0 X1\n"]  # $REBOOT held back behind the lock

    transport.feed("ok")
    await cmd_task
    await asyncio.sleep(0)
    assert transport.written == [b"G0 X1\n", b"$REBOOT\n"]
    transport.feed_eof()
    await reboot_task


@pytest.mark.asyncio
async def test_reboot_returns_once_the_controller_drops_and_leaves_nothing_stale(sequencer, monkeypatch):
    monkeypatch.setattr("mhs2core.grbl_link.RECONNECT_BACKOFF", (0.01,))
    transport1, transport2 = FakeTransport(), FakeTransport()
    sequencer.push(transport1)
    sequencer.push(transport2)
    link = GrblLink("FAKE")
    await link.connect()

    reboot_task = asyncio.create_task(link.reboot(timeout=1.0))
    await asyncio.sleep(0)
    assert transport1.written == [b"$REBOOT\n"]
    transport1.feed_eof()
    await reboot_task  # returns on the disconnect sentinel, doesn't raise

    await _wait_for_writer(link, transport2)
    task = asyncio.create_task(link.send_command("$X"))
    await asyncio.sleep(0)
    transport2.feed("ok")
    assert await task == []
    await link.close()


@pytest.mark.asyncio
async def test_reboot_ok_before_the_drop_is_not_left_for_the_next_command(sequencer, monkeypatch):
    """A controller that acknowledges $REBOOT with `ok` before resetting: that ok
    must be consumed by reboot() itself, not handed to the next command after
    reconnecting (which would then 'succeed' without its own reply)."""
    monkeypatch.setattr("mhs2core.grbl_link.RECONNECT_BACKOFF", (0.01,))
    transport1, transport2 = FakeTransport(), FakeTransport()
    sequencer.push(transport1)
    sequencer.push(transport2)
    link = GrblLink("FAKE")
    await link.connect()

    reboot_task = asyncio.create_task(link.reboot(timeout=1.0))
    await asyncio.sleep(0)
    transport1.feed("ok")
    await asyncio.sleep(0.01)
    assert not reboot_task.done()  # an ok alone isn't the reboot - still waiting for the drop
    transport1.feed_eof()
    await reboot_task

    await _wait_for_writer(link, transport2)
    task = asyncio.create_task(link.send_command("$$"))
    await asyncio.sleep(0)
    transport2.feed("$481=200")
    transport2.feed("ok")
    assert await task == ["$481=200"]  # its own reply, not the stale ok
    await link.close()


@pytest.mark.asyncio
async def test_reboot_refused_raises_and_does_not_poison_the_next_command(linked):
    """Regression test for the bug grblHAL/Simulator exposed: a build without
    hal.reboot answers `$REBOOT` with error:3 and stays connected. reboot() used to
    write $REBOOT without reading any reply, so that error:3 was handed to the next
    command instead ($481=0 in native_autoreport_test, rejected for no reason)."""
    link, transport = linked
    reboot_task = asyncio.create_task(link.reboot(timeout=1.0))
    await asyncio.sleep(0)
    transport.feed("error:3")
    with pytest.raises(GrblCommandError) as exc_info:
        await reboot_task
    assert exc_info.value.reply == "error:3"
    assert link.connected is True

    task = asyncio.create_task(link.send_command("$481=0"))
    await asyncio.sleep(0)
    transport.feed("ok")
    assert await task == []  # would have raised GrblCommandError(error:3) before the fix


@pytest.mark.asyncio
async def test_reboot_times_out_if_the_controller_neither_refuses_nor_drops(linked):
    link, transport = linked
    with pytest.raises(GrblLinkError):
        await link.reboot(timeout=0.05)
    # Once $REBOOT's own late reply is in, ordinary commands work again.
    transport.feed("error:3")
    transport.answer_writes(["ok"])
    assert await link.send_command("$X", timeout=1) == []


# --------------------------------------- replies owed after the caller stopped waiting

BANNER = "GrblHAL 1.1f ['$' or '$HELP' for help]"


@pytest.mark.asyncio
async def test_late_reply_after_a_timeout_is_not_given_to_the_next_command(linked):
    """Regression test (PLAN.md item 26): `$H` outlasting its timeout left its reply for
    the next command, so a good `G0 X1` was reported as rejected with $H's error:8."""
    link, transport = linked
    with pytest.raises(GrblLinkError, match="no reply"):
        await link.send_command("$H", timeout=0.02)
    transport.feed("[MSG:from the homing cycle]")
    transport.feed("error:8")
    transport.answer_writes(["[its own output]", "ok"])
    assert await link.send_command("G0 X1", timeout=1) == ["[its own output]"]


@pytest.mark.asyncio
async def test_late_reply_after_a_cancelled_call_is_not_given_to_the_next_command(linked):
    """The same bug by another route: an MCP client cancelling a tool call cancels the
    send_command() under it, but the controller still answers the line."""
    link, transport = linked
    task = asyncio.create_task(link.send_command("$H"))
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    transport.feed("error:8")
    transport.answer_writes(["ok"])
    assert await link.send_command("G0 X1", timeout=1) == []


@pytest.mark.asyncio
async def test_cancelling_a_call_still_queued_on_the_lock_owes_nothing(linked):
    link, transport = linked
    first = asyncio.create_task(link.send_command("CMD1"))
    await asyncio.sleep(0)
    queued = asyncio.create_task(link.send_command("CMD2"))
    await asyncio.sleep(0)
    queued.cancel()
    await asyncio.gather(queued, return_exceptions=True)
    transport.feed("ok")
    await first
    transport.answer_writes(["ok"])
    await link.send_command("CMD3", timeout=1)
    assert transport.written == [b"CMD1\n", b"CMD3\n"]


@pytest.mark.asyncio
async def test_nothing_is_sent_while_a_reply_is_still_owed(linked):
    link, transport = linked
    with pytest.raises(GrblLinkError):
        await link.send_command("$H", timeout=0.02)
    with pytest.raises(GrblLinkError, match=r"'G0 X1' was not sent.*'\$H'"):
        await link.send_command("G0 X1", timeout=0.02)
    assert transport.written == [b"$H\n"]

    # One already waiting goes out as soon as the owed reply arrives.
    transport.answer_writes(["ok"])
    waiting = asyncio.create_task(link.send_command("G0 X2", timeout=1))
    await asyncio.sleep(0.01)
    assert transport.written == [b"$H\n"]
    transport.feed("ok")
    await waiting
    assert transport.written == [b"$H\n", b"G0 X2\n"]


@pytest.mark.asyncio
async def test_disconnect_clears_an_owed_reply(sequencer, monkeypatch):
    monkeypatch.setattr("mhs2core.grbl_link.RECONNECT_BACKOFF", (0.01,))
    transport1, transport2 = FakeTransport(), FakeTransport()
    sequencer.push(transport1)
    sequencer.push(transport2)
    link = GrblLink("FAKE")
    await link.connect()
    with pytest.raises(GrblLinkError):
        await link.send_command("$H", timeout=0.02)
    transport1.feed_eof()
    await _wait_for_writer(link, transport2)
    transport2.answer_writes(["ok"])
    assert await link.send_command("G0 X1", timeout=1) == []
    await link.close()


@pytest.mark.asyncio
async def test_reset_ends_the_wait_for_a_reply_that_will_never_come(linked, monkeypatch):
    """core never answers a line a reset interrupted, it only prints its banner. That
    used to hold the link for the whole timeout - after an emergency stop, of all times."""
    monkeypatch.setattr("mhs2core.grbl_link.RESET_GRACE_S", 0.02)
    link, transport = linked
    task = asyncio.create_task(link.send_command("$H", timeout=30))
    await asyncio.sleep(0)
    await link.send_realtime("reset")
    transport.feed("ALARM:6")
    transport.feed(BANNER)
    with pytest.raises(GrblLinkError, match="was reset before it answered"):
        await asyncio.wait_for(task, 1)
    transport.answer_writes(["[MSG:Caution: Unlocked]", "ok"])
    assert await link.send_command("$X", timeout=1) == ["[MSG:Caution: Unlocked]"]


@pytest.mark.asyncio
async def test_a_reset_also_stops_lines_that_were_waiting_their_turn(linked, monkeypatch):
    """Regression test for PLAN.md item 32, seen on a Pico 2: a move queued behind a dwell
    ran after the emergency stop that killed the dwell."""
    monkeypatch.setattr("mhs2core.grbl_link.RESET_GRACE_S", 0.02)
    link, transport = linked
    dwell = asyncio.create_task(link.send_command("G4 P3"))
    await asyncio.sleep(0)
    move = asyncio.create_task(link.send_command("G0 X2"))
    await asyncio.sleep(0)
    await link.send_realtime("reset")
    transport.feed(BANNER)
    results = await asyncio.wait_for(asyncio.gather(dwell, move, return_exceptions=True), 1)
    assert all(isinstance(r, GrblLinkError) for r in results)
    assert b"G0 X2\n" not in transport.written
    transport.answer_writes(["ok"])
    assert await link.send_command("$X", timeout=1) == []  # new work isn't affected


@pytest.mark.asyncio
@pytest.mark.parametrize("how", ["our reset", "its own reset", "disconnect"])
async def test_an_interruption_ends_what_began_before_it(linked, monkeypatch, how):
    monkeypatch.setattr("mhs2core.grbl_link.GREETING_S", 0)
    link, transport = linked
    since = link.interruptions
    if how == "our reset":
        await link.send_realtime("reset")
        transport.feed(BANNER)
    elif how == "its own reset":
        transport.feed(BANNER)
    else:
        link._mark_disconnected()
        link.connected, link._writer = True, transport  # as if reconnected since
    await asyncio.sleep(0.01)
    assert link.interruptions == since + 1  # a reset and its banner count once
    with pytest.raises(GrblLinkError, match="was not sent"):
        await link.send_command("G0 X2", since=since)


@pytest.mark.asyncio
async def test_reset_clears_a_reply_owed_from_before_it(linked, monkeypatch):
    monkeypatch.setattr("mhs2core.grbl_link.RESET_GRACE_S", 0.02)
    link, transport = linked
    with pytest.raises(GrblLinkError):
        await link.send_command("$H", timeout=0.02)
    monkeypatch.setattr("mhs2core.grbl_link.GREETING_S", 0)  # e.g. the board's reset button
    transport.feed(BANNER)
    await asyncio.sleep(0.01)  # a line already waiting when the banner arrives is refused instead
    transport.answer_writes(["ok"])
    assert await link.send_command("$X", timeout=1) == []


@pytest.mark.asyncio
async def test_usb_greeting_is_not_mistaken_for_a_reset(linked, monkeypatch):
    """Regression test for a bug in the first version of the reset handling, found on a
    Pico 2 and not by the simulator: core greets a new USB connection with the same banner
    200 ms in. With a slow line already running, that line was declared lost, and its real
    reply went to the next command."""
    monkeypatch.setattr("mhs2core.grbl_link.RESET_GRACE_S", 0.02)
    link, transport = linked
    task = asyncio.create_task(link.send_command("G4 P3"))
    await asyncio.sleep(0)
    transport.feed(BANNER)
    await asyncio.sleep(0.1)  # well past the grace period, no output, still running
    assert not task.done()
    transport.feed("ok")
    await task


@pytest.mark.asyncio
@pytest.mark.parametrize("banner", [BANNER, "Grbl 1.1f ['$' for help]"])
async def test_line_sent_just_after_a_reset_still_gets_its_reply(linked, monkeypatch, banner):
    """Such a line is outstanding when the banner arrives, but the reset didn't kill it.
    Its output keeps the wait alive past the grace period."""
    monkeypatch.setattr("mhs2core.grbl_link.RESET_GRACE_S", 0.1)
    link, transport = linked
    await link.send_realtime("reset")
    task = asyncio.create_task(link.send_command("$$"))
    await asyncio.sleep(0)
    transport.feed(banner)
    for n in range(4):
        await asyncio.sleep(0.05)
        transport.feed(f"${n}=1")
    transport.feed("ok")
    assert await task == [banner, "$0=1", "$1=1", "$2=1", "$3=1"]
    await asyncio.sleep(0.15)  # the timer mustn't fire into the next command
    transport.answer_writes(["ok"])
    assert await link.send_command("$X", timeout=1) == []


@pytest.mark.asyncio
async def test_reply_with_nothing_outstanding_is_dropped(linked):
    link, transport = linked
    transport.feed("error:8")  # e.g. for a line sent before this server started
    await asyncio.sleep(0.01)
    transport.answer_writes(["ok"])
    assert await link.send_command("$X", timeout=1) == []


@pytest.mark.asyncio
async def test_home_waits_longer_than_an_ordinary_command():
    sent = []

    class Link:
        async def send_command(self, line, timeout=30.0):
            sent.append((line, timeout))

    await on(Link()).home(object(), axes="xy")
    assert sent == [("$HXY", Config().homing_timeout_s)]
    assert Config().homing_timeout_s > 30


# ------------------------------------------------- server startup while not Idle


@pytest.mark.asyncio
async def test_startup_read_retries_while_the_controller_is_not_idle(linked):
    """Regression test: server startup reads $481 with `$$`, which grblHAL rejects with
    error:8 unless Idle. A server started mid-move used to fail to start at all
    (found on the Pico, now also scripts/startup_while_moving_test.py)."""
    from mhs2core.operations import _read_auto_report_interval_when_idle

    link, transport = linked
    transport.answer_writes(["error:8"], ["$481=200", "ok"])  # still moving, then Idle
    assert await _read_auto_report_interval_when_idle(link, timeout=5) == 200
    assert transport.written == [b"$$\n", b"$$\n"]


@pytest.mark.asyncio
async def test_startup_read_raises_other_errors_immediately(linked):
    from mhs2core.operations import _read_auto_report_interval_when_idle

    link, transport = linked
    transport.answer_writes(["error:3"])
    with pytest.raises(GrblCommandError):
        await _read_auto_report_interval_when_idle(link, timeout=5)
    assert transport.written == [b"$$\n"]  # no retry


@pytest.mark.asyncio
async def test_startup_read_gives_up_with_a_clear_error_if_never_idle(linked):
    from mhs2core.operations import _read_auto_report_interval_when_idle

    link, transport = linked
    transport.answer_writes(*[["error:8"]] * 10)
    with pytest.raises(GrblLinkError, match="still not Idle"):
        await _read_auto_report_interval_when_idle(link, timeout=0.3)


# ---------------------------------------- state: timeout vs. real disconnect


@pytest.mark.asyncio
async def test_state_reports_a_status_timeout_as_unresponsive_not_disconnected(linked):
    """Regression test: a `?` with no reply on a live link used to come back as
    "Disconnected", indistinguishable from a dropped connection (PLAN.md item 21)."""
    link, _ = linked
    state = await on(link).state(timeout=0.05)
    assert state["state"] == "Unresponsive"
    assert "no status report" in state["error"]
    assert link.connected is True


@pytest.mark.asyncio
async def test_state_reports_a_drop_during_the_request_as_disconnected(sequencer):
    transport = FakeTransport()
    sequencer.push(transport)
    link = GrblLink("FAKE")
    await link.connect()
    task = asyncio.create_task(on(link).state(timeout=1.0))
    await asyncio.sleep(0)
    transport.feed_eof()
    assert (await task)["state"] == "Disconnected"
    await link.close()


@pytest.mark.asyncio
async def test_state_passes_a_real_status_report_through(linked):
    link, transport = linked
    task = asyncio.create_task(on(link).state())
    await asyncio.sleep(0)
    transport.feed("<Run|MPos:1.000,0.000,0.000|FS:200,0>")
    state = await task
    assert state["state"] == "Run"
    assert state["machine_position"] == [1.0, 0.0, 0.0]


@pytest.mark.asyncio
async def test_a_line_break_inside_a_command_is_refused(linked):
    """Two lines get two replies, so the second would go to the next command."""
    link, transport = linked
    with pytest.raises(ValueError, match="one line at a time"):
        await link.send_command("G0 X1\n$110=9999")
    assert transport.written == []
    transport.answer_writes(["ok"])
    await link.send_command("$X\r\n", timeout=1)
    assert transport.written == [b"$X\n"]

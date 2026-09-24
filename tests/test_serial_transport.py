"""Unit tests for grbl_link's threaded byte transport (_open_transport/_read_forever/
_SerialWriter) - the real threading code, no hardware.

test_grbl_link_transport.py mocks _open_transport() away to test the protocol layer;
these test the transport underneath it: bytes round-trip through the reader thread, a
read timeout is not end-of-stream, close/read failure/write failure each end the stream
(which is what drives GrblLink's reconnect), and the port is always closed - on Windows
a leaked handle keeps the COM port claimed and the reconnect's reopen would fail.
"""

import asyncio
import threading

import pytest
import serial

from mhs2core import grbl_link
from mhs2core.grbl_link import GrblLink, GrblLinkError, _open_transport


class FakeSerialPort:
    """A thread-safe stand-in for a pyserial port, driven from the test side:
    `feed()` bytes as the controller would send them, `fail()` to make the next read
    raise like an unplugged device. Optionally answers each written line with `ok`."""

    def __init__(self, auto_ok: bool = False, fail_writes: bool = False):
        self._buf = bytearray()
        self._cond = threading.Condition()
        self._failed = False
        self.closed = False
        self.written: list[bytes] = []
        self.auto_ok = auto_ok
        self.fail_writes = fail_writes

    # controller side
    def feed(self, data: bytes) -> None:
        with self._cond:
            self._buf += data
            self._cond.notify_all()

    def fail(self) -> None:
        with self._cond:
            self._failed = True
            self._cond.notify_all()

    # pyserial side
    @property
    def in_waiting(self) -> int:
        with self._cond:
            if self.closed or self._failed:
                raise serial.SerialException("device gone")
            return len(self._buf)

    def read(self, n: int = 1) -> bytes:
        with self._cond:
            self._cond.wait_for(lambda: self._buf or self._failed or self.closed, timeout=0.05)
            if self.closed or self._failed:
                raise serial.SerialException("device gone")
            data, self._buf = bytes(self._buf[:n]), self._buf[n:]
            return data

    def write(self, data: bytes) -> int:
        if self.fail_writes:
            raise serial.SerialTimeoutException("write timeout")
        self.written.append(data)
        if self.auto_ok and data.endswith(b"\n"):
            self.feed(b"ok\r\n")
        return len(data)

    def close(self) -> None:
        with self._cond:
            self.closed = True
            self._cond.notify_all()


def patch_ports(monkeypatch, *ports):
    """Make serial.serial_for_url hand out `ports` in order, one per open."""
    queue = list(ports)

    def fake_serial_for_url(url, **kwargs):
        if not queue:
            raise serial.SerialException("no such port")
        return queue.pop(0)

    monkeypatch.setattr(grbl_link.serial, "serial_for_url", fake_serial_for_url)


# ------------------------------------------------ real loopback (pyserial loop://)


@pytest.mark.asyncio
async def test_bytes_round_trip_through_the_reader_thread():
    reader, writer = await _open_transport("loop://", 115200)
    writer.write(b"<Idle|MPos:0.000,0.000,0.000>\r\n")
    line = await asyncio.wait_for(reader.readline(), 2)
    assert line == b"<Idle|MPos:0.000,0.000,0.000>\r\n"
    writer.close()


@pytest.mark.asyncio
async def test_a_read_timeout_is_not_end_of_stream():
    reader, writer = await _open_transport("loop://", 115200)
    await asyncio.sleep(grbl_link.READ_TIMEOUT_S * 5)  # several empty reads
    assert not reader.at_eof()
    writer.write(b"ok\n")
    assert await asyncio.wait_for(reader.readline(), 2) == b"ok\n"
    writer.close()


@pytest.mark.asyncio
async def test_close_ends_the_stream_and_stops_the_thread():
    reader, writer = await _open_transport("loop://", 115200)
    writer.close()
    assert await asyncio.wait_for(reader.readline(), 2) == b""  # EOF
    assert not writer._thread.is_alive()


@pytest.mark.asyncio
async def test_opening_a_missing_port_raises():
    with pytest.raises(serial.SerialException):
        await _open_transport("COM_DOES_NOT_EXIST_9", 115200)


# ------------------------------------------------ failure paths (fake port)


@pytest.mark.asyncio
async def test_a_read_failure_ends_the_stream_and_closes_the_port(monkeypatch):
    port = FakeSerialPort()
    patch_ports(monkeypatch, port)
    reader, writer = await _open_transport("FAKE", 115200)
    port.feed(b"ok\r\n")
    assert await asyncio.wait_for(reader.readline(), 2) == b"ok\r\n"
    port.fail()  # unplugged
    assert await asyncio.wait_for(reader.readline(), 2) == b""
    assert port.closed  # the thread released the handle so a reconnect can reopen it
    writer.close()


@pytest.mark.asyncio
async def test_a_write_failure_raises_and_ends_the_stream(monkeypatch):
    port = FakeSerialPort(fail_writes=True)
    patch_ports(monkeypatch, port)
    reader, writer = await _open_transport("FAKE", 115200)
    with pytest.raises(GrblLinkError, match="write failed"):
        writer.write(b"G0 X1\n")
    assert await asyncio.wait_for(reader.readline(), 2) == b""
    assert port.closed


# ------------------------------------------------ GrblLink over the real transport


@pytest.mark.asyncio
async def test_grbl_link_commands_and_reconnect_over_the_threaded_transport(monkeypatch):
    """End to end through the real reader thread: a command gets its reply, a drop is
    detected and reconnected onto a fresh port, and the old port was closed."""
    monkeypatch.setattr(grbl_link, "RECONNECT_BACKOFF", (0.01,))
    first, second = FakeSerialPort(auto_ok=True), FakeSerialPort(auto_ok=True)
    patch_ports(monkeypatch, first, second)
    events: list[bool] = []

    async def on_change(connected: bool) -> None:
        events.append(connected)

    link = GrblLink("FAKE", on_connection_change=on_change)
    await link.connect()
    assert await link.send_command("G91") == []
    assert first.written == [b"G91\n"]

    first.fail()  # unplugged
    for _ in range(300):
        if link.connected and link._writer is not None and link._writer._port is second:
            break
        await asyncio.sleep(0.01)
    assert link._writer._port is second
    assert first.closed

    assert await link.send_command("G90") == []
    assert second.written == [b"G90\n"]
    await asyncio.sleep(0.02)
    assert events[:3] == [True, False, True]
    await link.close()
    assert second.closed

"""Board identity: MHS_EXPECT_DRIVER's check, the connection facts in capabilities and
its description, and GrblLink opening what a selector resolved to, exclusively."""

import asyncio
from types import SimpleNamespace

import pytest

from mhs2core import grbl_link
from mhs2core.grbl_link import GrblLink
from mhs2core.limits import LimitsConfig
from mhs2core.capabilities import build_capabilities
from mhs2core.operations import Config, Machine, check_driver

INFO_RP2350 = {"VER": "1.1f.20260908:", "DRIVER": "RP2350@150MHz", "NEWOPT": "ENUMS,RT+,ES,REBOOT"}


def test_check_driver_matches_mcu_ignoring_clock_and_case():
    assert check_driver(INFO_RP2350, "RP2350") is None
    assert check_driver(INFO_RP2350, "rp2350") is None


def test_check_driver_mismatch_and_missing():
    assert "expected 'RP2040'" in check_driver(INFO_RP2350, "RP2040")
    assert "no DRIVER" in check_driver({}, "RP2350")


SETTINGS = {100: "250", 101: "250", 102: "250", 110: "500", 111: "500", 112: "500",
            120: "10", 121: "10", 122: "10", 20: "0", 21: "0", 22: "0"}
AUX = {"in": [], "out": []}


def test_capabilities_carry_connection_and_describe_it():
    connection = {"device_id": "cnc-2", "selector": "hwgrep://SER=04A8F0064465D11", "port": "COM7",
                  "usb_serial": "04A8F0064465D11", "expect_driver": "RP2350"}
    caps = build_capabilities("cnc-2", SETTINGS, AUX, [], INFO_RP2350, LimitsConfig(axes={}), connection=connection)
    assert caps["connection"] == connection
    assert caps["description"].startswith("3-axis grblHAL")  # smoke_test.py relies on this
    assert "Connected on COM7, USB serial 04A8F0064465D11." in caps["description"]


def test_capabilities_without_connection_say_nothing_about_it():
    caps = build_capabilities("pico1", SETTINGS, AUX, [], INFO_RP2350, LimitsConfig(axes={}))
    assert caps["connection"] is None
    assert "Connected on" not in caps["description"]


def _fake_ports():
    return [
        SimpleNamespace(device="COM6", serial_number="E6614103E7222E2F", vid=0x2E8A, pid=0x000A,
                        description="USB Serial Device (COM6)", hwid="USB VID:PID=2E8A:000A SER=E6614103E7222E2F"),
        SimpleNamespace(device="COM7", serial_number="04A8F0064465D11", vid=0x2E8A, pid=0x000A,
                        description="USB Serial Device (COM7)", hwid="USB VID:PID=2E8A:000A SER=04A8F0064465D11"),
    ]


@pytest.mark.asyncio
async def test_link_opens_the_resolved_port_exclusively(monkeypatch):
    opened = {}

    def fake_serial_for_url(url, **kwargs):
        opened["url"], opened["kwargs"] = url, kwargs
        raise OSError("stop here: only the open arguments are under test")

    monkeypatch.setattr("mhs2core.ports.list_ports.comports", _fake_ports)
    monkeypatch.setattr(grbl_link.serial, "serial_for_url", fake_serial_for_url)
    link = GrblLink("hwgrep://SER=04A8F0064465D11")
    with pytest.raises(OSError, match="stop here"):
        await link.connect()
    assert opened["url"] == "COM7"
    assert opened["kwargs"]["exclusive"] is True


@pytest.mark.asyncio
async def test_link_refuses_an_ambiguous_selector_at_startup(monkeypatch):
    monkeypatch.setattr("mhs2core.ports.list_ports.comports", _fake_ports)
    with pytest.raises(ValueError, match="matches 2 ports"):
        await GrblLink("hwgrep://2E8A").connect()


@pytest.mark.asyncio
async def test_socket_urls_are_not_opened_exclusively(monkeypatch):
    opened = {}

    def fake_serial_for_url(url, **kwargs):
        opened["kwargs"] = kwargs
        raise OSError("stop")

    monkeypatch.setattr(grbl_link.serial, "serial_for_url", fake_serial_for_url)
    with pytest.raises(OSError):
        await GrblLink("socket://127.0.0.1:23").connect()
    assert opened["kwargs"]["exclusive"] is False


class _FakeLink:
    def __init__(self, replies):
        self.replies = list(replies)
        self.connected = True
        self.closed = False

    async def send_command(self, line):
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply

    async def close(self):
        self.closed = True
        self.connected = False


def machine_on(link, expect_driver=None, limits=LimitsConfig(axes={})) -> Machine:
    machine = Machine(Config(expect_driver=expect_driver))
    machine._link, machine.limits = link, limits
    return machine


@pytest.mark.asyncio
async def test_reconnect_to_an_unexpected_image_closes_the_link():
    link = _FakeLink([["[DRIVER:RP2040@200MHz]"]])
    machine = machine_on(link, expect_driver="RP2350")
    await machine._verify_after_reconnect()
    assert link.closed
    assert "RP2040@200MHz" in machine._closed_because
    state = await machine.state()
    assert state["state"] == "Disconnected" and "RP2040" in state["error"]


@pytest.mark.asyncio
async def test_reconnect_to_the_expected_image_keeps_the_link():
    from mhs2core.grbl_link import GrblCommandError
    # first $I fails (the board is still booting), the retry answers
    link = _FakeLink([GrblCommandError("$I", "error:8", []), ["[DRIVER:RP2350@150MHz]"]])
    machine = machine_on(link, expect_driver="RP2350")
    await machine._verify_after_reconnect()
    assert not link.closed
    assert machine._closed_because is None


X_LIMITS = LimitsConfig.from_dict({"X": {"min": 0, "max": 20, "max_velocity": 200, "max_acceleration": 10}})


@pytest.mark.asyncio
async def test_reconnect_with_a_setting_above_its_ceiling_closes_the_link():
    """E.g. a board that was re-flashed, or reset to defaults, while disconnected."""
    link = _FakeLink([["$110=500.000", "$120=10.000"]])
    machine = machine_on(link, limits=X_LIMITS)
    await machine._verify_after_reconnect()
    assert link.closed and "$110=500" in machine._closed_because


@pytest.mark.asyncio
async def test_reconnect_while_still_moving_waits_instead_of_closing(monkeypatch):
    """Closing the link would take emergency_stop away from a moving machine."""
    from mhs2core.grbl_link import GrblCommandError
    slept = []

    async def no_sleep(seconds):
        slept.append(seconds)

    monkeypatch.setattr(asyncio, "sleep", no_sleep)
    busy = GrblCommandError("$$", "error:8", [])
    link = _FakeLink([busy, busy, ["$110=200.000", "$120=10.000"]])
    machine = machine_on(link, limits=X_LIMITS)
    await machine._verify_after_reconnect()
    assert not link.closed and len(slept) == 2

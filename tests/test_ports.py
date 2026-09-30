"""ports.py: device-id rule, strict hwgrep:// resolution, exclusive-open decision.

Port lists are built by hand in the shape pyserial's list_ports returns, including
two boards sharing the grblHAL VID:PID and a Debug Probe (a different PID).
"""

from types import SimpleNamespace

import pytest

from mhs2core.ports import PortError, grblhal_ports, resolve_port, validate_device_id


def port(device, serial, vid=0x2E8A, pid=0x000A, description="USB Serial Device"):
    hwid = f"USB VID:PID={vid:04X}:{pid:04X} SER={serial}" if serial else "n/a"
    return SimpleNamespace(device=device, serial_number=serial, vid=vid, pid=pid,
                           description=f"{description} ({device})", hwid=hwid)


PICO = port("COM6", "E6614103E7222E2F")
PICO2 = port("COM7", "04A8F0064465D11")
PROBE = port("COM5", "E665B83887469F2F", pid=0x000C)
ATTACHED = [PROBE, PICO, PICO2]


def listing():
    return list(ATTACHED)


@pytest.mark.parametrize("good", ["cnc", "cnc-2", "3d-camera", "pico1", "a", "x" * 63])
def test_valid_device_ids(good):
    assert validate_device_id(good) == good


@pytest.mark.parametrize("bad", ["", "CNC", "3D-Camera", "cnc 2", "-cnc", "cnc-", "cnc_2", "x" * 64, "cnc/2", None])
def test_invalid_device_ids(bad):
    with pytest.raises(ValueError, match="invalid device id"):
        validate_device_id(bad)


def test_hwgrep_by_usb_serial_picks_that_board():
    r = resolve_port("hwgrep://SER=04A8F0064465D11", listing)
    assert (r.device, r.usb_serial) == ("COM7", "04A8F0064465D11")
    assert r.exclusive
    assert r.selector == "hwgrep://SER=04A8F0064465D11"


def test_hwgrep_is_case_insensitive_like_pyserial():
    assert resolve_port("hwgrep://ser=04a8f0064465d11", listing).device == "COM7"


def test_hwgrep_matching_several_boards_is_refused():
    # both grblHAL boards share the VID:PID - pyserial's own hwgrep would silently take the first
    with pytest.raises(PortError, match="matches 2 ports") as e:
        resolve_port("hwgrep://2E8A:000A", listing)
    assert "COM6" in str(e.value) and "COM7" in str(e.value)


def test_hwgrep_matching_nothing_lists_the_grblhal_ports():
    with pytest.raises(PortError, match="no port matches") as e:
        resolve_port("hwgrep://SER=DEADBEEF", listing)
    msg = str(e.value)
    assert "COM6" in msg and "COM7" in msg
    assert "COM5" not in msg  # the Debug Probe isn't a grblHAL candidate


def test_hwgrep_options_and_bad_patterns_are_refused():
    with pytest.raises(PortError, match="not supported"):
        resolve_port("hwgrep://2E8A&n=2", listing)
    with pytest.raises(PortError, match="bad pattern"):
        resolve_port("hwgrep://SER=(", listing)


def test_plain_device_passes_through_and_looks_up_its_serial():
    r = resolve_port("COM6", listing)
    assert (r.device, r.usb_serial, r.exclusive) == ("COM6", "E6614103E7222E2F", True)
    r = resolve_port("COM99", listing)
    assert (r.device, r.usb_serial) == ("COM99", None)


@pytest.mark.parametrize("url", ["socket://127.0.0.1:23", "loop://"])
def test_pyserial_urls_pass_through_and_are_not_exclusive(url):
    def must_not_list():
        raise AssertionError("port list consulted for a URL")
    r = resolve_port(url, must_not_list)
    assert (r.device, r.usb_serial, r.exclusive) == (url, None, False)


def test_grblhal_ports_filters_by_vid_pid():
    assert [p.device for p in grblhal_ports(ATTACHED)] == ["COM6", "COM7"]

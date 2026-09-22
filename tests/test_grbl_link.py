"""Unit tests for the pure parts of grbl_link.py - GrblStatus.parse().

No hardware, no asyncio, no serial connection needed. Fixtures are real status
lines captured from the bench grblHAL/RP2040 controller.
"""

import pytest

from mhs2core.grbl_link import GrblStatus


def test_parse_idle_status_real_output():
    status = GrblStatus.parse("<Idle|MPos:0.000,0.000,0.000|Bf:100,1023|FS:0,0|Ov:100,100,100>")
    assert status.state == "Idle"
    assert status.machine_position == [0.0, 0.0, 0.0]
    assert status.fields["Bf"] == "100,1023"
    assert status.fields["Ov"] == "100,100,100"


def test_parse_run_status_with_nonzero_position():
    status = GrblStatus.parse("<Run|MPos:1.004,0.000,0.000|Bf:98,1023|FS:78,0>")
    assert status.state == "Run"
    assert status.machine_position == [1.004, 0.0, 0.0]


def test_parse_status_with_wco_field():
    status = GrblStatus.parse("<Idle|MPos:0.000,0.000,0.000|Bf:100,1023|FS:0,0|WCO:0.000,0.000,0.000>")
    assert status.fields["WCO"] == "0.000,0.000,0.000"


def test_parse_status_without_mpos_leaves_machine_position_none():
    status = GrblStatus.parse("<Alarm|Bf:100,1023>")
    assert status.machine_position is None


def test_parse_rejects_a_non_status_line():
    with pytest.raises(ValueError):
        GrblStatus.parse("ok")


def test_parse_rejects_a_bracket_message():
    with pytest.raises(ValueError):
        GrblStatus.parse("[VER:1.1f]")

"""Unit tests for server.py's setting-line clamp helpers.

Pure functions, no hardware/MCP transport needed - importing mhs2core.server itself
doesn't touch a serial port (that only happens inside app_lifespan, when the server
actually starts serving). This is the code path that a real bug was found in while
verifying MHS_LIMITS_CONFIG on hardware: run_gcode_line() could write a $110-$117/
$120-$127 setting directly, bypassing the clamp set_setting() had - see PLAN.md
item 18.
"""

from mhs2core.limits import LimitsConfig
from mhs2core.server import (
    ACCELERATION_SETTING_BASE,
    MAX_RATE_SETTING_BASE,
    _axis_for_setting,
    _clamp_setting_line,
)


def make_config() -> LimitsConfig:
    return LimitsConfig.from_dict(
        {"X": {"min": 0, "max": 200, "max_velocity": 200, "max_acceleration": 5}}
    )


def test_axis_for_setting_max_rate_base():
    assert _axis_for_setting(MAX_RATE_SETTING_BASE, 110) == "X"
    assert _axis_for_setting(MAX_RATE_SETTING_BASE, 111) == "Y"


def test_axis_for_setting_acceleration_base():
    assert _axis_for_setting(ACCELERATION_SETTING_BASE, 120) == "X"


def test_axis_for_setting_out_of_range_is_none():
    assert _axis_for_setting(MAX_RATE_SETTING_BASE, 200) is None
    assert _axis_for_setting(MAX_RATE_SETTING_BASE, 109) is None


def test_clamp_setting_line_clamps_max_rate_write():
    config = make_config()
    assert _clamp_setting_line("$110=9999", config) == "$110=200.0"


def test_clamp_setting_line_clamps_acceleration_write():
    config = make_config()
    assert _clamp_setting_line("$120=9999", config) == "$120=5.0"


def test_clamp_setting_line_passes_through_under_ceiling():
    config = make_config()
    assert _clamp_setting_line("$110=50", config) == "$110=50.0"


def test_clamp_setting_line_ignores_unrelated_setting():
    config = make_config()
    assert _clamp_setting_line("$0=5", config) == "$0=5"


def test_clamp_setting_line_ignores_non_setting_line():
    config = make_config()
    assert _clamp_setting_line("G0 X10", config) == "G0 X10"


def test_clamp_setting_line_ignores_axis_with_no_config_entry():
    config = make_config()
    assert _clamp_setting_line("$111=9999", config) == "$111=9999"  # Y max-rate, no entry


def test_clamp_setting_line_ignores_accel_axis_with_no_config_entry():
    config = make_config()
    assert _clamp_setting_line("$121=9999", config) == "$121=9999"  # Y acceleration, no entry


def test_clamp_setting_line_leaves_non_numeric_value_for_the_controller_to_reject():
    config = make_config()
    assert _clamp_setting_line("$110=notanumber", config) == "$110=notanumber"


def test_clamp_setting_line_is_a_no_op_with_no_config_at_all():
    empty = LimitsConfig(axes={})
    assert _clamp_setting_line("$110=9999", empty) == "$110=9999"

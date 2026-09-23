"""Unit tests for limits.LimitsConfig.

No hardware needed - pure functions over plain data, same as test_parsing.py.
"""

import pytest

from mhs2core.limits import AxisLimits, LimitExceeded, LimitsConfig


def make_config() -> LimitsConfig:
    return LimitsConfig.from_dict(
        {
            "X": {"min": 0, "max": 200, "max_velocity": 500, "max_acceleration": 10},
            "y": {"min": -50, "max": 50, "max_velocity": 300, "max_acceleration": 8},
        }
    )


def test_from_dict_uppercases_axis_letters():
    config = make_config()
    assert set(config.axes) == {"X", "Y"}


def test_from_dict_parses_all_fields():
    config = make_config()
    limits = config.axes["Y"]
    assert limits == AxisLimits(axis="Y", min=-50, max=50, max_velocity=300, max_acceleration=8)


def test_from_dict_rejects_missing_field():
    with pytest.raises(ValueError):
        LimitsConfig.from_dict({"X": {"min": 0, "max": 200, "max_velocity": 500}})


def test_axis_limits_rejects_min_not_less_than_max():
    with pytest.raises(ValueError):
        AxisLimits(axis="X", min=10, max=10, max_velocity=500, max_acceleration=10)


def test_axis_limits_rejects_non_positive_max_velocity():
    with pytest.raises(ValueError):
        AxisLimits(axis="X", min=0, max=10, max_velocity=0, max_acceleration=10)


def test_axis_limits_rejects_non_positive_max_acceleration():
    with pytest.raises(ValueError):
        AxisLimits(axis="X", min=0, max=10, max_velocity=500, max_acceleration=-1)


def test_check_position_accepts_within_range():
    config = make_config()
    config.check_position("X", 0)
    config.check_position("X", 200)
    config.check_position("X", 100)


def test_check_position_rejects_below_min():
    config = make_config()
    with pytest.raises(LimitExceeded):
        config.check_position("X", -0.001)


def test_check_position_rejects_above_max():
    config = make_config()
    with pytest.raises(LimitExceeded):
        config.check_position("X", 200.001)


def test_check_position_is_permissive_for_unconfigured_axis():
    config = make_config()
    config.check_position("Z", 1_000_000)  # no entry for Z - no-op


def test_clamp_velocity_passes_through_under_max():
    config = make_config()
    assert config.clamp_velocity("X", 100) == 100


def test_clamp_velocity_caps_at_max():
    config = make_config()
    assert config.clamp_velocity("X", 10_000) == 500


def test_clamp_velocity_is_permissive_for_unconfigured_axis():
    config = make_config()
    assert config.clamp_velocity("Z", 10_000) == 10_000


def test_clamp_acceleration_passes_through_under_max():
    config = make_config()
    assert config.clamp_acceleration("Y", 5) == 5


def test_clamp_acceleration_caps_at_max():
    config = make_config()
    assert config.clamp_acceleration("Y", 100) == 8


def test_clamp_acceleration_is_permissive_for_unconfigured_axis():
    config = make_config()
    assert config.clamp_acceleration("Z", 100) == 100


def test_empty_config_is_fully_permissive():
    config = LimitsConfig(axes={})
    config.check_position("X", 1_000_000)
    assert config.clamp_velocity("X", 1_000_000) == 1_000_000
    assert config.clamp_acceleration("X", 1_000_000) == 1_000_000

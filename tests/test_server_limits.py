"""Unit tests for how server.py applies MHS_LIMITS_CONFIG: the setting-line clamp, the
check of the controller's own settings, and _motion_words()'s position check.

No hardware/MCP transport needed - importing mhs2core.server itself
doesn't touch a serial port (that only happens inside app_lifespan, when the server
actually starts serving). This is the code path that a real bug was found in while
verifying MHS_LIMITS_CONFIG on hardware: run_gcode_line() could write a $110-$117/
$120-$127 setting directly, bypassing the clamp set_setting() had - see PLAN.md
item 18.
"""

import pytest

from mhs2core.grbl_link import GrblStatus
from mhs2core.limits import LimitExceeded, LimitsConfig
from mhs2core.server import (
    ACCELERATION_SETTING_BASE,
    MAX_RATE_SETTING_BASE,
    _axis_for_setting,
    _clamp_setting_line,
    _motion_words,
    limits_problem,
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


@pytest.mark.parametrize(
    "line",
    ["$ 110=9999", "$110 = 9999", "$110=9999;x", "$110=9999(x)", "$110.0=9999", "$+110=9999", "$0110=9999", " $110=+9999"],
)
def test_clamp_setting_line_reads_the_line_the_way_core_does(line):
    """Every one of these sets $110 on grblHAL (checked on the simulator)."""
    assert _clamp_setting_line(line, make_config()) == "$110=200.0"


@pytest.mark.parametrize("line", ["$RST=$", "$rst=*", "$RST=&", "$13=1", "$ 13 = 1"])
def test_settings_that_would_undo_the_limits_are_refused(line):
    with pytest.raises(LimitExceeded):
        _clamp_setting_line(line, make_config())
    assert _clamp_setting_line(line, LimitsConfig(axes={})) == line


@pytest.mark.parametrize("line", ["$RST=#", "$13=0", "$J=G91 X1 F100", "$H", "$110", "(a=b)"])
def test_harmless_dollar_lines_pass(line):
    assert _clamp_setting_line(line, make_config()) == line


def test_limits_problem():
    config = make_config()
    assert limits_problem({110: "200.000", 120: "5.000", 13: "0"}, config) is None
    assert limits_problem({110: "500.000", 13: "1"}, LimitsConfig(axes={})) is None
    assert "$110=500 is above X's ceiling of 200" in limits_problem({110: "500.000", 120: "5"}, config)
    assert "$120=10" in limits_problem({110: "200", 120: "10.000"}, config)
    assert "inches" in limits_problem({110: "200", 120: "5", 13: "1"}, config)
    assert limits_problem({111: "9999"}, config) is None  # Y has no ceiling


class FakeController:
    """Answers what _motion_words() asks, in the format captured from the simulator."""

    def __init__(self, position=(0.0, 0.0, 0.0), states=("Idle",), modes="G0 G54 G17 G21 G90 G94 G50",
                 g54="0.000,0.000,0.000", g55="100.000,0.000,0.000", g92="0.000,0.000,0.000", tlo="0.000,0.000,0.000",
                 position_at_rest=None):
        self.position, self.states, self.sent = position, list(states), []
        self.position_at_rest = position_at_rest
        self.replies = {
            "$G": [f"[GC:{modes}]"],
            "$#": [f"[G54:{g54}]", f"[G55:{g55}]", f"[G92:{g92}]", f"[TLO:{tlo}]"],
            "G4 P0": [],
        }

    async def send_command(self, line):
        self.sent.append(line)
        if line == "G4 P0" and self.position_at_rest:
            self.position = self.position_at_rest
        return self.replies[line]

    async def request_status(self):
        state = self.states.pop(0) if len(self.states) > 1 else self.states[0]
        return GrblStatus(state=state, machine_position=list(self.position))


async def words(value, relative=False, axis="X", limits=None, **controller):
    return await _motion_words(FakeController(**controller), limits or make_config(), axis, value, relative)


@pytest.mark.asyncio
async def test_what_is_sent_is_the_checked_machine_position():
    assert await words(15) == "G21 G90 G53 X15.0000"
    assert await words(15, g54="3.000,0.000,0.000", g92="10.000,0.000,0.000", tlo="1.000,0.000,0.000") == (
        "G21 G90 G53 X29.0000"
    )
    assert await words(15, modes="G1 G55 G17 G20 G91") == "G21 G90 G53 X115.0000"
    assert await words(-5, relative=True, position=(10.0, 0.0, 0.0)) == "G21 G90 G53 X5.0000"


@pytest.mark.asyncio
async def test_a_work_offset_cannot_take_the_machine_past_the_limit():
    with pytest.raises(LimitExceeded):
        await words(195, g92="10.000,0.000,0.000")
    with pytest.raises(LimitExceeded):
        await words(5, g54="-10.000,0.000,0.000")
    assert await words(205, g54="-10.000,0.000,0.000") == "G21 G90 G53 X195.0000"


@pytest.mark.asyncio
async def test_rounding_noise_at_the_limit_is_not_a_violation():
    assert await words(200.00000001) == "G21 G90 G53 X200.0000"
    with pytest.raises(LimitExceeded):
        await words(200.001)


@pytest.mark.asyncio
@pytest.mark.parametrize("axis", ["X", "Y"])
async def test_frames_that_cannot_be_checked_are_refused_for_every_axis(axis):
    with pytest.raises(ValueError, match="G50"):
        await words(5, axis=axis, modes="G0 G54 G17 G21 G90 G51:X")
    with pytest.raises(ValueError, match="rotated"):  # format from core's source: not in this build
        await words(5, axis=axis, g54="0.000,0.000,0.000:30.00")
    assert await words(5, axis=axis, g54="0.000,0.000,0.000:0.00")


@pytest.mark.asyncio
async def test_relative_move_needs_the_machine_at_rest():
    """While moving, the reported position is not where a relative move would start."""
    with pytest.raises(ValueError, match="state Run, not Idle"):
        await words(5, relative=True, states=("Run",))
    # accepted but not started: still Idle at the old position until G4 P0 has waited for it
    with pytest.raises(LimitExceeded):
        await words(15, relative=True, position=(0.0, 0.0, 0.0), position_at_rest=(190.0, 0.0, 0.0))
    assert await words(5, states=("Run",)) == "G21 G90 G53 X5.0000"  # absolute targets don't


@pytest.mark.asyncio
async def test_axes_without_limits_stay_in_work_coordinates_and_mm():
    assert await words(5, axis="Y", relative=True, states=("Run",)) == "G21 G91 Y5.0000"
    link = FakeController()
    assert await _motion_words(link, LimitsConfig(axes={}), "X", 1e-05 + 5, False) == "G21 G90 X5.0000"
    assert link.sent == []  # no limits, no extra round trips


@pytest.mark.asyncio
async def test_an_unreadable_offset_is_an_error_not_a_guess():
    link = FakeController()
    link.replies["$#"] = ["[G55:0.000,0.000,0.000]"]
    with pytest.raises(ValueError, match="did not report"):
        await _motion_words(link, make_config(), "X", 5, False)
    with pytest.raises(ValueError, match="which axis"):
        await words(5, tlo="2.000")


# ------------------------------------------------------------ programs


class ProgramLink:
    def __init__(self, fail=None):
        self.sent, self.fail = [], fail

    async def send_command(self, line, **kwargs):
        if self.fail:
            raise self.fail
        self.sent.append(line)
        return []


def program_context(link):
    from types import SimpleNamespace

    lifespan = SimpleNamespace(link=link, limits=make_config())
    request = SimpleNamespace(lifespan_context=lifespan, session=object(), meta=None)
    return SimpleNamespace(request_context=request, request_id=1)


async def finished(job_id):
    import asyncio

    from mhs2core import server

    for _ in range(100):
        if server._jobs[job_id].state != "running":
            break
        await asyncio.sleep(0)
    return server._jobs[job_id]


@pytest.mark.asyncio
async def test_a_program_with_a_refused_line_does_not_start():
    from mhs2core import server

    link, before = ProgramLink(), len(server._jobs)
    with pytest.raises(LimitExceeded):
        await server.run_gcode_program(program_context(link), program="G4 P0\n$RST=$\nG4 P0")
    assert link.sent == [] and len(server._jobs) == before


@pytest.mark.asyncio
async def test_a_program_cannot_raise_a_ceiling():
    from mhs2core import server

    link = ProgramLink()
    started = await server.run_gcode_program(program_context(link), program="$110=9999\nG4 P0")
    assert (await finished(started["job_id"])).state == "completed"
    assert link.sent == ["$110=200.0", "G4 P0"]


@pytest.mark.asyncio
async def test_an_unexpected_error_fails_the_job_instead_of_leaving_it_running():
    from mhs2core import server

    started = await server.run_gcode_program(program_context(ProgramLink(ValueError("odd"))), program="G4 P0")
    job = await finished(started["job_id"])
    assert (job.state, job.error, job.lines_sent) == ("failed", "odd", 0)

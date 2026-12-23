"""Unit tests for operations.py: how MHS_LIMITS_CONFIG is applied, who may command the
machine, programs, status updates, and startup.

No hardware and no MCP needed. The setting-line clamp is where a real bug was found while
verifying MHS_LIMITS_CONFIG on hardware: run_gcode_line() could write a $110-$117/
$120-$127 setting directly, bypassing the clamp set_setting() had - see PLAN.md item 18.
"""

import asyncio
import json
import subprocess
import sys

import pytest

from mhs2core import operations
from mhs2core.capabilities import ACCELERATION_SETTING_BASE, MAX_RATE_SETTING_BASE
from mhs2core.grbl_link import GrblLinkError, GrblStatus
from mhs2core.limits import LimitExceeded, LimitsConfig
from mhs2core.operations import (
    GATED_OPERATIONS,
    Config,
    Machine,
    _axis_for_setting,
    _clamp_setting_line,
    _motion_words,
    limits_problem,
)
from mhs2core.ownership import ControlClaimed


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


class RecordingLink:
    """Accepts everything and remembers it."""

    connected = True
    interruptions = 0
    resolved = None
    port = "FAKE"

    def __init__(self, fail=None, replies=None):
        self.sent, self.fail, self.replies, self.closed = [], fail, replies or {}, False

    async def connect(self):
        pass

    async def close(self):
        self.closed, self.connected = True, False

    async def send_command(self, line, since=None, **kwargs):
        if self.fail:
            raise self.fail
        if since is not None and since != self.interruptions:
            raise GrblLinkError(f"{line!r} was not sent")
        self.sent.append(line)
        return self.replies.get(line, [])

    async def send_realtime(self, cmd):
        self.interruptions += cmd == "reset"
        self.sent.append(cmd)

    async def request_status(self, timeout=3.0):
        self.sent.append("?")
        return GrblStatus(state="Idle", machine_position=[0.0, 0.0, 0.0])

    async def get_auto_report_interval(self):
        return 0


def machine_on(link, limits=None, **config) -> Machine:
    machine = Machine(Config(**config))
    machine._link, machine.limits = link, limits or LimitsConfig(axes={})
    return machine


async def finished(machine, job_id):
    for _ in range(100):
        if machine.job(job_id)["state"] != "running":
            break
        await asyncio.sleep(0)
    return machine.job(job_id)


@pytest.mark.asyncio
async def test_a_program_with_a_refused_line_does_not_start():
    link = RecordingLink()
    machine = machine_on(link, make_config())
    with pytest.raises(LimitExceeded):
        await machine.run_gcode_program("me", program="G4 P0\n$RST=$\nG4 P0")
    assert link.sent == [] and machine._jobs == {}


@pytest.mark.asyncio
async def test_a_program_cannot_raise_a_ceiling():
    link = RecordingLink()
    machine = machine_on(link, make_config())
    started = await machine.run_gcode_program("me", program="$110=9999\nG4 P0")
    assert (await finished(machine, started["job_id"]))["state"] == "completed"
    assert link.sent == ["$110=200.0", "G4 P0"]


@pytest.mark.asyncio
async def test_an_unexpected_error_fails_the_job_instead_of_leaving_it_running():
    machine = machine_on(RecordingLink(fail=ValueError("odd")))
    started = await machine.run_gcode_program("me", program="G4 P0")
    job = await finished(machine, started["job_id"])
    assert (job["state"], job["error"], job["lines_sent"]) == ("failed", "odd", 0)


@pytest.mark.asyncio
async def test_a_long_program_needs_confirming():
    link = RecordingLink()
    machine = machine_on(link, confirm_line_threshold=2)
    program = "G4 P0\n" * 3
    preview = await machine.run_gcode_program("me", program=program)
    assert preview["status"] == "confirmation_required" and link.sent == [] and machine._jobs == {}
    started = await machine.run_gcode_program("me", program=program, confirm=True)
    assert (await finished(machine, started["job_id"]))["lines_sent"] == 3


@pytest.mark.asyncio
async def test_a_failing_progress_callback_does_not_stop_the_program():
    calls = []

    async def on_progress(sent, total):
        calls.append((sent, total))
        if sent == 2:
            raise ConnectionError("client gone")

    machine = machine_on(RecordingLink())
    started = await machine.run_gcode_program("me", program="G4 P0\n" * 4, on_progress=on_progress)
    assert (await finished(machine, started["job_id"]))["state"] == "completed"
    assert calls == [(1, 4), (2, 4)]


@pytest.mark.asyncio
async def test_an_emergency_stop_between_two_lines_ends_the_program():
    """Seen on a Pico 2: it carried on, moved the axis and said "completed" (item 32)."""
    link = RecordingLink()
    machine = machine_on(link)

    async def stop_after_the_first_line(sent, total):
        if sent == 1:
            await machine.emergency_stop()

    started = await machine.run_gcode_program("me", "G21\nG0 X2", on_progress=stop_after_the_first_line)
    job = await finished(machine, started["job_id"])
    assert (job["state"], link.sent) == ("failed", ["G21", "reset"])


@pytest.mark.asyncio
@pytest.mark.parametrize("move", [("move_axis", "X", 5.0, "relative"), ("move_axis", "X", 5.0), ("jog", "X", 5.0, 100.0)])
async def test_an_emergency_stop_while_a_move_is_being_checked_ends_it(move):
    link = RecordingLink(replies={"$G": ["[GC:G0 G54 G21 G90 G50]"], "$#": ["[G54:0,0,0]", "[G92:0,0,0]", "[TLO:0,0,0]"]})
    machine = machine_on(link, make_config())
    answer = link.send_command

    async def stop_during_the_check(line, **kwargs):
        if line == "$#":
            await machine.emergency_stop()
        return await answer(line, **kwargs)

    link.send_command = stop_during_the_check
    with pytest.raises(GrblLinkError, match="was not sent"):
        await getattr(machine, move[0])("me", *move[1:])


@pytest.mark.asyncio
@pytest.mark.parametrize("value", [float("nan"), float("inf")])
async def test_a_target_that_is_not_a_number_is_refused(value):
    link = RecordingLink(replies={"$G": ["[GC:G0 G54 G21 G90 G50]"], "$#": ["[G54:0,0,0]", "[G92:0,0,0]", "[TLO:0,0,0]"]})
    for limits in (make_config(), None):
        with pytest.raises(ValueError, match="not a position"):
            await machine_on(link, limits).move_axis("me", "X", value)
    assert not any("G0" in line for line in link.sent)


@pytest.mark.asyncio
async def test_a_cancelled_job_sends_nothing_more():
    link = RecordingLink()
    machine = machine_on(link)
    started = await machine.run_gcode_program("me", program="G4 P0\n" * 4)
    assert machine.cancel_job(started["job_id"]) == "cancelled"
    await asyncio.sleep(0.01)
    assert link.sent == []


# ------------------------------------------------------------- control

COMMANDING = {
    "run_gcode_line": ("G4 P0",),
    "set_setting": (0, "5"),
    "run_gcode_program": ("G4 P0",),
    "move_axis": ("X", 1.0),
    "jog": ("X", 1.0, 100.0),
    "home": (),
    "enable_native_auto_report": (200,),
}


@pytest.mark.asyncio
async def test_commanding_operations_are_refused_while_someone_else_has_control():
    assert GATED_OPERATIONS == set(COMMANDING)
    link = RecordingLink()
    machine = machine_on(link)
    machine.acquire_control("other")
    for name, args in COMMANDING.items():
        with pytest.raises(ControlClaimed):
            await getattr(machine, name)("me", *args)
    assert link.sent == []
    machine.release_control("other")
    await machine.run_gcode_line("me", "G4 P0")
    assert link.sent == ["G4 P0"]


@pytest.mark.asyncio
async def test_stopping_never_needs_control():
    link = RecordingLink()
    machine = machine_on(link)
    machine.acquire_control("other")
    started = await machine.run_gcode_program("other", program="G4 P0\n" * 3)
    assert machine.cancel_job(started["job_id"]) == "cancelled"
    await machine.send_realtime_command("feed_hold")
    await machine.emergency_stop()
    assert link.sent == ["feed_hold", "reset"]


# ------------------------------------------------------ status updates


@pytest.mark.asyncio
async def test_polling_runs_only_while_wanted_and_not_pushed():
    link = RecordingLink()
    machine = machine_on(link, state_poll_ms=0)
    machine.watch_state(True)
    await asyncio.sleep(0.01)
    assert link.sent
    machine.watch_state(False)
    await asyncio.sleep(0.01)
    link.sent.clear()
    await asyncio.sleep(0.01)
    assert link.sent == [] and machine._poll_task is None
    machine._native_reports = True
    machine.watch_state(True)
    assert machine._poll_task is None


# ------------------------------------------------------------- startup


def test_config_from_env():
    assert Config.from_env({}) == Config()
    config = Config.from_env(
        {"MHS_SERIAL_PORT": "COM7", "MHS_EXPECT_DRIVER": "", "MHS_STATE_POLL_MS": "50", "MHS_CLAIM_TIMEOUT_S": "1.5"}
    )
    assert (config.serial_port, config.expect_driver) == ("COM7", None)
    assert (config.state_poll_ms, config.claim_timeout_s) == (50, 1.5)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "config, reason",
    [({"expect_driver": "RP2040"}, "expected 'RP2040'"), ({"limits": True}, "above X's ceiling")],
)
async def test_a_refused_start_closes_the_link(monkeypatch, tmp_path, config, reason):
    link = RecordingLink(replies={"$I": ["[DRIVER:RP2350@150MHz]"], "$$": ["$110=500.000", "$120=5.000"]})
    monkeypatch.setattr(operations, "GrblLink", lambda *args, **kwargs: link)
    if config.pop("limits", False):
        path = tmp_path / "limits.json"
        path.write_text(json.dumps({"X": {"min": 0, "max": 20, "max_velocity": 200, "max_acceleration": 5}}))
        config["limits_path"] = str(path)
    machine = Machine(Config(serial_port="FAKE", **config))
    with pytest.raises(RuntimeError, match=reason):
        await machine.start()
    assert link.closed


def test_no_front_end_is_imported():
    code = (
        "import sys, mhs2core.operations; "
        "sys.exit(any(m.split('.')[0] == 'mcp' or m == 'mhs2core.server' for m in sys.modules))"
    )
    assert subprocess.run([sys.executable, "-c", code]).returncode == 0

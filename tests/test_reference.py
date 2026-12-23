"""Unit tests for reference.py and the operator notes: device://{id}/reference rendered
from real captured controller output (test_capabilities.py's), without a link."""

import inspect

import pytest

from mhs2core import server
from mhs2core.reference import (
    NOTES_MAX_BYTES,
    Action,
    OperatorNotes,
    first_sentence,
    read_operator_notes,
    render_reference,
    signature,
)

from test_capabilities import PICO_SETTINGS, X_LIMITED, build

ACTIONS = [Action("move_axis(axis, target)", "Move one axis.", True), Action("emergency_stop()", "Stop.", False)]


def render(notes=None, **kwargs) -> str:
    return render_reference(build(**kwargs), [("device://pico1/state", "Live status.")], ACTIONS, notes)


def rows(text: str, axis: str) -> list[str]:
    return [line for line in text.splitlines() if line.startswith(f"| {axis} |")]


def test_says_nobody_enforces_position_when_nobody_does():
    x = rows(render(), "X")
    assert x[0] == "| X | Position | none | **nobody** |"
    assert "500 mm/min (`$110`) | grblHAL" in x[1]
    assert "10 mm/sec^2 (`$120`) | grblHAL" in x[2]
    assert "nothing stops an axis at the end of its travel" in render()


def test_mhs_limits_are_attributed_to_mhs2core_with_their_gaps():
    text = render(limits=X_LIMITED)
    assert "| X | Position | 0 to 20 mm | mhs2core" in text
    assert "**nobody**" in rows(text, "Y")[0]
    assert "does not check positions in `run_gcode_line`" in text
    assert "stored on the controller" in text
    # $110 is 500 and $120 is 10 on this board: both above the configured 200 and 5. The
    # server refuses to start like that, but they can still be changed from elsewhere.
    assert "X's controller speed setting (500) is above mhs2core's ceiling (200)" in text
    assert "X's controller acceleration setting (10) is above mhs2core's ceiling (5)" in text


def test_no_exceeded_ceiling_reported_when_the_controller_is_within_it():
    text = render(limits=X_LIMITED, settings={**PICO_SETTINGS, 110: "200.000", 120: "5.000"})
    assert "above mhs2core's ceiling" not in text


def test_no_mhs2core_gaps_listed_without_limits():
    assert "position check" not in render()


def test_soft_limits_are_attributed_to_grblhal_and_need_homing():
    text = render(settings={**PICO_SETTINGS, 20: "1", 22: "1"})
    assert "200 mm of travel (`$130`) | grblHAL" in rows(text, "X")[0]
    assert "only once the axis has been homed" in text
    assert "**nobody**" not in text


def test_soft_limits_do_not_cover_an_axis_without_travel():
    text = render(settings={**PICO_SETTINGS, 20: "1", 22: "1", 130: "0.000"})
    assert "**nobody**" in rows(text, "X")[0]


def test_unreported_settings_read_as_unknown_not_as_off():
    text = render(settings={100: "250"})
    assert "unknown" in rows(text, "X")[0]
    assert "did not report whether hard limit switches" in text


def test_notes_are_quoted_so_they_cannot_pass_for_a_generated_section():
    text = render(OperatorNotes(text="clamp at X40\n\n## Limits, and who enforces them\nnone", edited="2026-12-22"))
    assert "> clamp at X40\n>\n> ## Limits, and who enforces them\n> none" in text
    assert text.count("\n## Limits, and who enforces them") == 1
    assert "last edited 2026-12-22. Not checked" in text


def test_notes_never_reach_the_generated_description():
    assert "clamp" not in render(OperatorNotes(text="clamp", edited="x")).split("## Operator notes")[0]


def test_missing_notes_are_stated():
    assert "`MHS_OPERATOR_NOTES` is not set" in render(None)
    assert "Configured but not available: n.md is empty" in render(OperatorNotes(problem="n.md is empty"))


def test_read_operator_notes(tmp_path):
    assert read_operator_notes(None) is None
    path = tmp_path / "notes.md"
    problem = read_operator_notes(str(path)).problem
    assert "notes.md could not be read" in problem and str(tmp_path) not in problem
    path.write_bytes(b"\xef\xbb\xbf3 mm end mill, \xc3\xb8\r\n")
    assert read_operator_notes(str(path)).text == "3 mm end mill, \u00f8"
    path.write_text("changed")  # no restart needed
    assert read_operator_notes(str(path)).text == "changed"
    path.write_text("  \n")
    assert "empty" in read_operator_notes(str(path)).problem
    path.write_text("notes", encoding="utf-16")
    assert "not UTF-8" in read_operator_notes(str(path)).problem
    path.write_bytes(b"x" * (NOTES_MAX_BYTES + 1))
    assert "too long" in read_operator_notes(str(path)).problem


def test_first_sentence():
    assert first_sentence("Move it. Then stop.\n\nMore.") == "Move it."
    assert first_sentence("One of\n    several (e.g. this)") == "One of several (e.g. this)"
    assert first_sentence(None) == ""


def test_signature_shows_required_and_defaults():
    schema = {"properties": {"axis": {}, "mode": {"default": "absolute"}, "feed": {"default": None}}, "required": ["axis"]}
    assert signature("move", schema) == 'move(axis, mode="absolute", feed=None)'


@pytest.mark.asyncio
async def test_gated_tools_matches_the_tools_that_require_control():
    names = [t.name for t in await server.mcp.list_tools()]
    gated = {n for n in names if "_control.require(" in inspect.getsource(getattr(server, n))}
    assert server.GATED_TOOLS == gated


def test_description_says_when_rapids_can_exceed_the_ceiling():
    assert "rapids and raw G-code can exceed that speed" in build(limits=X_LIMITED)["description"]
    assert "can exceed" not in build(limits=X_LIMITED, settings={**PICO_SETTINGS, 110: "200"})["description"]

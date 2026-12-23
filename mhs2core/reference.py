"""device://{id}/reference: one Markdown document saying what this device can be read for,
what can be set, what it can do, which limits apply and *who* enforces each one.

A thin rendering of facts gathered elsewhere: server.py's _build_capabilities(), and the
resources and tools it has registered. Anthropic/Arm's MHS drivers generate a "reference
file" with the same purpose, but its format isn't published (MHS-PUBLIC.md), so this layout
is this project's own and will change when it is. Keep facts out of here: a new one
belongs in _build_capabilities() first.

The one part that isn't generated is the operator's notes (`MHS_OPERATOR_NOTES`): free text
nobody has checked. It is quoted line by line, so nothing in it can pass for a generated
section, and is never mixed into `description`.

No I/O except read_operator_notes(). Unit-tested (tests/test_reference.py).
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

NOTES_MAX_BYTES = 16 * 1024  # every client that reads the reference reads all of it


@dataclass(frozen=True)
class OperatorNotes:
    """What came of reading MHS_OPERATOR_NOTES. Exactly one of `text`/`problem` is set."""

    text: str | None = None
    edited: str | None = None  # the file's modification date: how stale the notes may be
    problem: str | None = None


@dataclass(frozen=True)
class Action:
    """One MCP tool, as the reference lists it."""

    signature: str
    summary: str
    gated: bool  # refused while another session holds acquire_control()


def read_operator_notes(path: str | None) -> OperatorNotes | None:
    """The operator's notes, read afresh so an edit shows up without a restart. None if not
    configured. A file that can't be used is reported, never raised or passed over: it may
    hold a warning, so a reader has to know it is missing. Messages leave out the full
    path, which clients have no use for."""
    if not path:
        return None
    file = Path(path)
    try:
        with file.open("rb") as f:
            raw = f.read(NOTES_MAX_BYTES + 1)
            edited = datetime.fromtimestamp(file.stat().st_mtime).strftime("%Y-%m-%d")
    except OSError as e:
        return OperatorNotes(problem=f"{file.name} could not be read ({e.strerror or type(e).__name__})")
    if len(raw) > NOTES_MAX_BYTES:
        return OperatorNotes(problem=f"{file.name} is over {NOTES_MAX_BYTES} bytes, too long to include")
    try:
        text = raw.decode("utf-8-sig").strip()  # Notepad may add a BOM
    except UnicodeDecodeError:
        return OperatorNotes(problem=f"{file.name} is not UTF-8 text")
    if not text:
        return OperatorNotes(problem=f"{file.name} is empty")
    return OperatorNotes(text=text, edited=edited)


def first_sentence(docstring: str | None) -> str:
    paragraph = " ".join((docstring or "").strip().split("\n\n")[0].split())
    return re.split(r"(?<=[.!?]) (?=[A-Z])", paragraph, maxsplit=1)[0]


def signature(name: str, schema: dict) -> str:
    """`move_axis(axis, target, mode="absolute")`, from a tool's JSON input schema."""
    required = set(schema.get("required", ()))
    args = []
    for arg, spec in schema.get("properties", {}).items():
        if arg in required:
            args.append(arg)
        else:
            default = spec.get("default")
            args.append(f'{arg}="{default}"' if isinstance(default, str) else f"{arg}={default}")
    return f"{name}({', '.join(args)})"


def _num(value: float | None) -> str:
    return "unknown" if value is None else f"{value:g}"


def _limit_rows(caps: dict) -> list[str]:
    units, soft = caps["units"], caps["safety"]["soft_limits_enabled"]
    rows = []
    for i, axis in enumerate(caps["axes"]):
        name, mhs = axis["name"], axis["mhs_limits"]

        def row(kind: str, value: str, who: str) -> None:
            rows.append(f"| {name} | {kind} | {value} | {who} |")

        if mhs:
            row("Position", f"{_num(mhs['min'])} to {_num(mhs['max'])} {units['travel']}",
                "mhs2core: refuses `move_axis` and `jog` targets outside it, with the gaps below")
        # core skips an axis with no $130 travel (tmp_set_soft_limits(), settings.c)
        if soft and axis["max_travel"]:
            row("Position", f"{_num(axis['max_travel'])} {units['travel']} of travel (`${130 + i}`)",
                "grblHAL: stops with an alarm, but only once the axis has been homed")
        elif soft is None:
            row("Position", "unknown", "unknown: grblHAL did not report `$20`")
        elif not mhs:
            row("Position", "none", "**nobody**")
        for kind, unit, actual, ceiling, n in (
            ("Speed", units["rate"], axis["max_rate"], mhs and mhs["max_velocity"], 110 + i),
            ("Acceleration", units["acceleration"], axis["acceleration"], mhs and mhs["max_acceleration"], 120 + i),
        ):
            row(kind, f"{_num(actual)} {unit} (`${n}`)", "grblHAL: caps every move")
            if ceiling:
                feed = "the `feed_rate` of `move_axis` and `jog`, and " if kind == "Speed" else ""
                row(kind, f"{_num(ceiling)} {unit}", f"mhs2core: caps {feed}new values written to `${n}`")
    return rows


def _limit_gaps(caps: dict) -> list[str]:
    """What the table alone would let a reader wrongly assume."""
    gaps = []
    limited = [a for a in caps["axes"] if a["mhs_limits"]]
    if limited:
        gaps.append(
            "mhs2core does not check positions in `run_gcode_line` or `run_gcode_program`."
        )
        gaps.append(
            "mhs2core's position check takes an absolute `move_axis` target as a machine position in "
            "mm. With a work offset (`G54`-`G59`, `G92`) or inches (`G20`) active, the machine can go "
            "outside the range. In inches the same goes for relative moves and `jog`."
        )
    for axis in limited:
        for kind, actual, ceiling in (
            ("speed", axis["max_rate"], axis["mhs_limits"]["max_velocity"]),
            ("acceleration", axis["acceleration"], axis["mhs_limits"]["max_acceleration"]),
        ):
            if actual is not None and actual > ceiling:
                which = "rapids and raw G-code" if kind == "speed" else "every move"
                gaps.append(
                    f"{axis['name']}'s controller {kind} setting ({_num(actual)}) is above mhs2core's ceiling "
                    f"({_num(ceiling)}), so {which} can exceed the ceiling."
                )
    hard = caps["safety"]["hard_limits_enabled"]
    gaps.append({
        True: "Hard limit switches are on (`$21`): grblHAL stops with an alarm when one trips.",
        False: "Hard limit switches are off (`$21`): nothing stops an axis at the end of its travel.",
        None: "grblHAL did not report whether hard limit switches are on (`$21`).",
    }[hard])
    if caps["safety"]["homing_enabled"] is False:
        gaps.append(
            "Homing is off (`$22`), so positions count from wherever the machine was at power-up "
            "or reset. A position limit is only as good as that starting point."
        )
    gaps.append(
        "`emergency_stop` is a command over USB, not a safety circuit. It doesn't cut power, and "
        "doesn't replace a physical E-stop."
    )
    return gaps


def _notes_section(notes: OperatorNotes | None) -> list[str]:
    if notes is None:
        return ["None (`MHS_OPERATOR_NOTES` is not set). Ask the operator what is fitted and in the way."]
    if notes.problem:
        return [f"**Configured but not available: {notes.problem}.** They may contain warnings; ask the "
                "operator before moving anything."]
    quoted = [f"> {line}".rstrip() for line in notes.text.splitlines()]
    return [f"Written by the operator, last edited {notes.edited}. Not checked by mhs2core or the "
            "controller, and possibly out of date. They describe the setup; they don't change any limit "
            "in this document.", "", *quoted]


def _outputs(caps: dict) -> list[str]:
    lines = []
    for s in caps["spindles"]:
        rpm = "" if s["rpm_max"] is None else f", {_num(s['rpm_min'])} to {_num(s['rpm_max'])} rpm"
        lines.append(f"- Spindle {s['id']} ({s['name']}{rpm}){'' if s['enabled'] else ', not enabled'}")
    coolant = [name for name, present in caps["coolant"].items() if present]
    if coolant:
        lines.append(f"- Coolant: {', '.join(coolant)}")
    if caps["aux_digital_out"]:
        ports = ", ".join(p["label"] or str(p["index"]) for p in caps["aux_digital_out"])
        lines.append(f"- Aux digital outputs: {ports}")
    return lines


def render_reference(
    caps: dict,
    resources: list[tuple[str, str]],
    actions: list[Action],
    notes: OperatorNotes | None,
) -> str:
    """The document. `caps` is _build_capabilities()'s result; `resources` is
    (uri, summary) pairs."""
    out = [
        f"# {caps['device_id']}: device reference",
        "",
        "Generated by mhs2core from the controller's own answers and this server's configuration. "
        "The layout is mhs2core's own, not the Model Hardware Standard's.",
        "",
        "## Device",
        "",
        caps["description"],
        "",
        "## Operator notes (unverified)",
        "",
        *_notes_section(notes),
        "",
        "## Limits, and who enforces them",
        "",
        "| Axis | Limit | Value | Enforced by |",
        "|---|---|---|---|",
        *_limit_rows(caps),
        "",
        *(f"- {gap}" for gap in _limit_gaps(caps)),
        "",
        "## What can be read",
        "",
        *(f"- `{uri}`: {summary}" for uri, summary in resources),
        "",
        "## What can be set",
        "",
        "- grblHAL settings, with `set_setting`. Current values are in `settings`, and each one's "
        "meaning in `settings/{n}/description`. Apart from the speed and acceleration ceilings "
        "above, mhs2core doesn't check them.",
    ]
    outputs = _outputs(caps)
    if outputs:
        out += ["", "Outputs, controlled with G-code (`run_gcode_line`, `run_gcode_program`):", "", *outputs]
    out += [
        "",
        "## What it can do",
        "",
        "Refused while another session holds `acquire_control`:",
        "",
        *(f"- `{a.signature}`: {a.summary}" for a in actions if a.gated),
        "",
        "Always available:",
        "",
        *(f"- `{a.signature}`: {a.summary}" for a in actions if not a.gated),
        "",
    ]
    return "\n".join(out)

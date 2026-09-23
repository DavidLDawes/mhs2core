"""Parsers for the handful of grblHAL response shapes MHS reads today.

Each function takes the list of lines `GrblLink.send_command()` collected before a
command's terminating `ok` (see grbl_link.py) and turns them into plain data.
"""

from __future__ import annotations

import re

_BRACKET_RE = re.compile(r"^\[([A-Za-z0-9_]+):(.*)\]$")
_SETTING_RE = re.compile(r"^\$(\d+)=(.*)$")


def parse_bracket_lines(lines: list[str]) -> dict[str, str]:
    """`[TAG:content]` lines, as `$I` and most other query commands emit - e.g.

        [VER:1.1f.20260620:]
        [OPT:VNMS,15,255,3,7,2,64,3,2]

    Repeated tags keep only the last one; that hasn't come up in practice for `$I`.
    """
    out: dict[str, str] = {}
    for line in lines:
        m = _BRACKET_RE.match(line)
        if m:
            out[m.group(1)] = m.group(2)
    return out


def parse_settings_dump(lines: list[str]) -> dict[int, str]:
    """`$n=value` lines, as `$$` emits one per setting."""
    out: dict[int, str] = {}
    for line in lines:
        m = _SETTING_RE.match(line)
        if m:
            out[int(m.group(1))] = m.group(2)
    return out


def parse_setting_description(lines: list[str]) -> str | None:
    """`[SETTINGDESCR:n|description text]`, as `$SED=n` emits."""
    tags = parse_bracket_lines(lines)
    descr = tags.get("SETTINGDESCR")
    if descr is None:
        return None
    _, _, text = descr.partition("|")
    return text


_AUX_FUNCTION_RE = re.compile(r"^Aux (in|out) (\d+)$")


def parse_aux_ports(lines: list[str]) -> dict[str, list[dict]]:
    """Aux digital in/out ports from `$PINS` - e.g. `[PIN:22,Aux in 0,P0]`,
    `[PIN:12,Aux out 0,P0]`. `label` is the port's own name (e.g. "P0"), if set -
    what M62/M64/M67-style port numbers refer to, not the pin's own function name.

    Does NOT include per-port capability bits (e.g. the `async` flag core/crossbar.h
    documents, added to mark a port unsafe for motion-synced output) - `$PINS`
    doesn't expose those over the wire. See PLAN.md item 14.
    """
    aux_in: list[dict] = []
    aux_out: list[dict] = []
    for line in lines:
        m = _BRACKET_RE.match(line)
        if not m or m.group(1) != "PIN":
            continue
        fields = m.group(2).split(",")
        if len(fields) < 2:
            continue
        fm = _AUX_FUNCTION_RE.match(fields[1])
        if not fm:
            continue
        direction, index = fm.groups()
        entry = {"index": int(index), "label": fields[2] if len(fields) > 2 else None}
        (aux_in if direction == "in" else aux_out).append(entry)
    aux_in.sort(key=lambda e: e["index"])
    aux_out.sort(key=lambda e: e["index"])
    return {"in": aux_in, "out": aux_out}


_SPINDLE_CAP_LETTERS = {
    "S": "at_speed",
    "D": "direction",
    "L": "laser",
    "A": "laser_pulse",
    "P": "pid",
    "I": "pwm_invert",
    "N": "pwm_linearization",
    "R": "rpm_range_locked",
    "V": "variable",
    "E": "get_data",
}


def parse_spindles(lines: list[str]) -> list[dict]:
    """`[SPINDLE:id|num|hal_type|caps|name|rpm_min,rpm_max]` lines, as `$SPINDLESH`
    (the machine-readable form of `$SPINDLES`) emits one per registered spindle -
    e.g. `[SPINDLE:0|0|0|*DIRV|PWM|0.0,1000.0]`. `caps` is a run of single-letter
    flags (an optional leading `*` marking the currently active spindle on a
    single-spindle build is ignored, not a capability); rpm range is omitted
    entirely by the controller when it doesn't apply (e.g. a relay on/off spindle).
    """
    spindles: list[dict] = []
    for line in lines:
        if not (line.startswith("[SPINDLE:") and line.endswith("]")):
            continue
        parts = line[len("[SPINDLE:") : -1].split("|")
        if len(parts) < 5:
            continue
        sid, num, _hal_type, caps, name = parts[:5]
        rpm_min = rpm_max = None
        if len(parts) > 5 and "," in parts[5]:
            lo, _, hi = parts[5].partition(",")
            try:
                rpm_min, rpm_max = float(lo), float(hi)
            except ValueError:
                pass
        spindles.append(
            {
                "id": int(sid),
                "enabled": num != "-",
                "capabilities": sorted({_SPINDLE_CAP_LETTERS[c] for c in caps if c in _SPINDLE_CAP_LETTERS}),
                "name": name,
                "rpm_min": rpm_min,
                "rpm_max": rpm_max,
            }
        )
    return spindles


def parse_coolant_capabilities(info_tags: dict[str, str]) -> dict[str, bool]:
    """Flood/mist coolant support, inferred from `$I`'s `[OPT:...]` tag - e.g.
    `OPT:VNMSL,100,1024,3,0` (the letters are a run with no delimiter; only the
    first comma-separated field is letters at all). Flood (M8) is baseline grbl/
    grblHAL, assumed present whenever the board supports coolant control at all;
    mist (M7) is the optional extension the `M` letter documents.
    """
    letters = info_tags.get("OPT", "").split(",")[0]
    return {"flood": True, "mist": "M" in letters}


def parse_newopt_flags(info_tags: dict[str, str]) -> set[str]:
    """`$I`'s `[NEWOPT:...]` tag as a set of flags - e.g. the bench Pico's
    `ENUMS,RT+,ES,REBOOT,TC,SED,RTC`. Only presence matters to this project so far:
    `REBOOT` is listed only when the driver sets `hal.reboot` (core/report.c), so it's
    what tells a Pico that can apply `$481` via `$REBOOT` apart from grblHAL/Simulator,
    whose `$REBOOT` answers `error:3`."""
    return {flag for flag in info_tags.get("NEWOPT", "").split(",") if flag}


def _parse_code_catalog(lines: list[str], tag: str) -> dict[int, str]:
    """Shared shape behind `[ALARMCODE:id||description]` (`$EA`) and
    `[ERRORCODE:id||description]` (`$EE`) - a code catalog, one entry per line, the
    middle `|`-field always empty in the non-grbl-formatted form this project uses.
    """
    out: dict[int, str] = {}
    for line in lines:
        m = _BRACKET_RE.match(line)
        if not m or m.group(1) != tag:
            continue
        code_str, _, rest = m.group(2).partition("|")
        _, _, description = rest.partition("|")
        try:
            out[int(code_str)] = description
        except ValueError:
            continue
    return out


def parse_alarm_catalog(lines: list[str]) -> dict[int, str]:
    """`[ALARMCODE:id||description]` lines, as `$EA` emits one per alarm code this
    firmware build supports."""
    return _parse_code_catalog(lines, "ALARMCODE")


def parse_error_catalog(lines: list[str]) -> dict[int, str]:
    """`[ERRORCODE:id||description]` lines, as `$EE` emits one per status/error code
    this firmware build supports. Code 0 ("ok", not really an error) has an empty
    description on the wire - kept as an empty string, not dropped."""
    return _parse_code_catalog(lines, "ERRORCODE")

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

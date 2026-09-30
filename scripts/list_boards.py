#!/usr/bin/env python3
"""List the grblHAL boards attached to this PC and check them against the bench registry.

    python scripts/list_boards.py [--registry PATH]

For every port with grblHAL's USB VID:PID (2E8A:000A; a Debug Probe and boards in
BOOTSEL mode have other PIDs and are skipped) it opens the port exclusively, asks `$I`,
and prints the port, USB serial, `[DRIVER:...]`, `[BOARD:...]` and the registry id the
serial belongs to. A port that is in use - an mhs2core server is connected to it - is
reported as such and left alone: sending it `$I` would put an extra `ok` into that
server's stream.

Problems (exit status 1):
  - a board whose driver doesn't match the registry's chip: the wrong image is flashed;
  - an RP2350 A2 board (registry chip_rev) with a limit pull-up disable bit set in `$18`:
    that turns on the internal pull-down erratum E9 is about (PICO2-PLAN 1.1).
Also reported (not failures): boards not in the registry, and registry boards not attached.

Registry: Controller/bench/boards.json, or MHS_BOARDS / --registry.
"""

from __future__ import annotations

import argparse
import re
import sys
import time
from pathlib import Path

import serial

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from mhs2core import registry  # noqa: E402
from mhs2core.parsing import parse_bracket_lines  # noqa: E402
from mhs2core.ports import grblhal_ports  # noqa: E402

REPLY_TIMEOUT_S = 2.0


def ask(port: serial.Serial, line: bytes) -> list[str]:
    """Send one line and collect the reply up to its ok/error."""
    port.reset_input_buffer()
    port.write(line + b"\n")
    buf = b""
    deadline = time.monotonic() + REPLY_TIMEOUT_S
    while time.monotonic() < deadline:
        buf += port.read(port.in_waiting or 1)
        lines = buf.decode(errors="replace").splitlines()
        if any(l.strip() == "ok" or l.startswith("error:") for l in lines):
            return [l.strip() for l in lines]
    raise TimeoutError(f"no reply to {line!r}")


def probe(device: str) -> dict:
    try:
        port = serial.Serial(device, timeout=0.05, exclusive=True)
    except serial.SerialException as e:
        busy = "denied" in str(e).lower() or "busy" in str(e).lower() or "lock" in str(e).lower()
        return {"error": "in use (a server is probably connected)" if busy else f"can't open: {e}"}
    with port:
        time.sleep(0.2)
        info = parse_bracket_lines(ask(port, b"$I"))
        s18 = next((l for l in ask(port, b"$18") if l.startswith("$18=")), None)
    return {
        "driver": info.get("DRIVER"),
        "board": info.get("BOARD"),
        "limit_pullup_disable": int(float(s18.split("=", 1)[1])) if s18 else None,
    }


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--registry", help="path to boards.json (default: MHS_BOARDS or ../bench/boards.json)")
    args = ap.parse_args()

    try:
        devices = registry.load(args.registry)
    except registry.RegistryError as e:
        print(f"registry: {e}", file=sys.stderr)
        devices = []
    by_serial = {d.usb_serial: d for d in devices if d.usb_serial}

    problems = 0
    seen = set()
    ports = grblhal_ports()
    if not ports:
        print("no grblHAL boards (USB 2E8A:000A) attached")
    for p in sorted(ports, key=lambda p: p.device):
        entry = by_serial.get(p.serial_number)
        seen.add(p.serial_number)
        facts = probe(p.device)
        label = entry.id if entry else "NOT IN REGISTRY"
        if "error" in facts:
            print(f"{p.device:8} SER={p.serial_number:18} {label:12} {facts['error']}")
            continue
        print(f"{p.device:8} SER={p.serial_number:18} {label:12} DRIVER={facts['driver']}"
              f"{'  BOARD=' + facts['board'] if facts['board'] else ''}")
        if entry:
            expected = entry.expected_driver
            actual = (facts["driver"] or "").split("@")[0].upper()
            if expected and actual != expected:
                print(f"  PROBLEM: registry says {entry.chip} ({expected}), board reports {facts['driver']}: "
                      "wrong image flashed, or the registry entry is wrong")
                problems += 1
            if entry.chip_rev == "A2" and facts["limit_pullup_disable"]:
                print(f"  PROBLEM: RP2350 A2 with $18={facts['limit_pullup_disable']}: disabling limit pull-ups "
                      "turns on the pull-down erratum E9 is about - keep $18=0 (PICO2-PLAN 1.1)")
                problems += 1

    for d in devices:
        if d.kind == "grblhal" and d.usb_serial not in seen:
            note = "usb_serial not recorded" if not d.usb_serial else f"SER={d.usb_serial} not attached"
            print(f"{'-':8} {d.id:23} {note}")

    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())

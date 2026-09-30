#!/usr/bin/env python3
"""Print MCP client config for the devices in the bench registry: one server per device.

    python scripts/mcp_config.py [--registry PATH]
        [--revo-python PATH --revo-bridge PATH [--revo-bridge-path DIR] --scan-dir DIR]

Output is the `mcpServers` object Claude Code's `.mcp.json` (and other MCP clients) use.
Each grblHAL board becomes an mhs2core server selected by USB serial
(`hwgrep://SER=...`), with `MHS_DEVICE_ID`, `MHS_EXPECT_DRIVER` (from the registry chip)
and `MHS_LIMITS_CONFIG` (when the entry has limits). A Revopoint camera becomes an
mhs2revo server when the --revo-* and --scan-dir arguments say where things are;
otherwise it is left out, with a note on stderr.

A device without a recorded usb_serial is left out (it can't be selected safely);
run scripts/list_boards.py to find serials. Nothing is written: redirect the output
and merge it into your client config by hand.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from mhs2core import registry  # noqa: E402


def build(devices, python: str, revo: dict | None) -> tuple[dict, list[str]]:
    servers, notes = {}, []
    for d in devices:
        if not d.usb_serial:
            notes.append(f"{d.id}: left out, no usb_serial recorded")
            continue
        if d.kind == "grblhal":
            env = {
                "MHS_SERIAL_PORT": f"hwgrep://SER={d.usb_serial}",
                "MHS_DEVICE_ID": d.id,
            }
            if d.expected_driver:
                env["MHS_EXPECT_DRIVER"] = d.expected_driver
            if d.limits:
                env["MHS_LIMITS_CONFIG"] = str(d.limits)
            servers[d.id] = {"command": python, "args": ["-m", "mhs2core.server"], "env": env}
        elif d.kind == "revopoint":
            if not revo:
                notes.append(f"{d.id}: left out, pass --revo-python/--revo-bridge/--scan-dir to include it")
                continue
            env = {
                "MHS_REVO_BRIDGE": revo["bridge"],
                "MHS_SCAN_DIR": revo["scan_dir"],
                "MHS_DEVICE_ID": d.id,
                "MHS_CAMERA_SERIAL": d.usb_serial,
            }
            if revo.get("bridge_path"):
                env["MHS_REVO_BRIDGE_PATH"] = revo["bridge_path"]
            servers[d.id] = {"command": revo["python"], "args": ["-m", "mhs2revo.server"], "env": env}
    return {"mcpServers": servers}, notes


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--registry")
    ap.add_argument("--python", default=sys.executable, help="python with mhs2core installed (default: this one)")
    ap.add_argument("--revo-python")
    ap.add_argument("--revo-bridge")
    ap.add_argument("--revo-bridge-path")
    ap.add_argument("--scan-dir")
    args = ap.parse_args()

    devices = registry.load(args.registry)
    revo = None
    if args.revo_python and args.revo_bridge and args.scan_dir:
        revo = {"python": args.revo_python, "bridge": args.revo_bridge,
                "bridge_path": args.revo_bridge_path, "scan_dir": args.scan_dir}
    config, notes = build(devices, args.python, revo)
    for note in notes:
        print(note, file=sys.stderr)
    print(json.dumps(config, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())

"""The bench registry: which devices are attached, by USB serial.

The file lives in the umbrella repo, `Controller/bench/boards.json` (format in
`Controller/bench/README.md`), because tools in several repos read it. It is found via
`MHS_BOARDS`, or at `../bench/boards.json` next to this checkout (the side-by-side
layout in Controller/README.md). Read by `scripts/list_boards.py` and
`scripts/mcp_config.py`; the server itself is configured by environment variables and
never reads it.

Pure apart from reading the file: `parse()` takes an already-loaded dict and is
unit-tested directly.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path

from .ports import validate_device_id

FORMAT = 1
KINDS = ("grblhal", "revopoint")

# the MCU name grblHAL reports in $I's [DRIVER:...], per registry chip
DRIVER_BY_CHIP = {"rp2040": "RP2040", "rp2350": "RP2350"}


class RegistryError(ValueError):
    pass


@dataclass(frozen=True)
class Device:
    id: str
    kind: str
    role: str | None
    usb_serial: str | None
    board: str | None = None
    chip: str | None = None
    chip_rev: str | None = None
    limits: Path | None = None       # absolute, resolved against the registry's folder
    model: str | None = None

    @property
    def expected_driver(self) -> str | None:
        return DRIVER_BY_CHIP.get(self.chip or "")


def default_path() -> Path:
    env = os.environ.get("MHS_BOARDS")
    if env:
        return Path(env)
    return Path(__file__).resolve().parent.parent.parent / "bench" / "boards.json"


def load(path: str | os.PathLike | None = None) -> list[Device]:
    p = Path(path) if path else default_path()
    if not p.is_file():
        raise RegistryError(f"no bench registry at {p} (set MHS_BOARDS)")
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
    except json.JSONDecodeError as e:
        raise RegistryError(f"{p}: not valid JSON: {e}") from None
    return parse(raw, base=p.parent)


def parse(raw: dict, base: Path) -> list[Device]:
    if not isinstance(raw, dict) or raw.get("format") != FORMAT:
        raise RegistryError(f"expected {{\"format\": {FORMAT}, \"devices\": [...]}}")
    devices = []
    seen: set[str] = set()
    serials: dict[str, str] = {}
    for entry in raw.get("devices", []):
        try:
            device_id = validate_device_id(entry.get("id"))
        except ValueError as e:
            raise RegistryError(str(e)) from None
        if device_id in seen:
            raise RegistryError(f"device id {device_id!r} appears twice")
        seen.add(device_id)
        kind = entry.get("kind")
        if kind not in KINDS:
            raise RegistryError(f"{device_id}: kind must be one of {KINDS}, not {kind!r}")
        serial = entry.get("usb_serial")
        if serial:
            if serial in serials:
                raise RegistryError(f"{device_id} and {serials[serial]} have the same usb_serial {serial}")
            serials[serial] = device_id
        chip = entry.get("chip")
        if kind == "grblhal" and chip not in DRIVER_BY_CHIP:
            raise RegistryError(f"{device_id}: chip must be one of {sorted(DRIVER_BY_CHIP)}, not {chip!r}")
        limits = entry.get("limits")
        devices.append(Device(
            id=device_id, kind=kind, role=entry.get("role"), usb_serial=serial,
            board=entry.get("board"), chip=chip, chip_rev=entry.get("chip_rev"),
            limits=(base / limits).resolve() if limits else None, model=entry.get("model"),
        ))
    return devices

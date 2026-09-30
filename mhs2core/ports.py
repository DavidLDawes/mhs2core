"""Which serial port is which board, and what a device may be called.

Several grblHAL boards can be attached at once, any mix of Pico and Pico 2, and they
all enumerate with the same USB VID:PID (2E8A:000A). COM numbers (and Linux's
/dev/ttyACM* order) are not a reliable way to tell them apart; the USB serial number
(the chip's unique ID) is. pyserial already has a URL for that,
`hwgrep://<regex>`, which opens the first port whose name, description or hwid
matches. But "first" is exactly the problem: a loose pattern such as `2E8A` matches
every board and silently picks one. `resolve_port()` resolves `hwgrep://` itself
and refuses zero or several matches, listing the candidates.

It is called on every (re)connect, not once at startup, so a board that comes back
on a different port after an unplug or `$REBOOT` is found again.

Also here: the device-id rule (ids appear in `device://<id>/...` URIs; see
Controller/bench/README.md) and whether a port should be opened exclusively.

No MCP, no asyncio: plain functions over pyserial's port list, which tests pass in.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass

from serial.tools import list_ports

# DNS-label style: lowercase letters, digits and '-', not starting or ending with '-'.
# Uppercase is refused because URI host names are case-insensitive (a client may send
# "3d-camera" for "3D-Camera"), and spaces because pydantic's AnyUrl rejects them.
DEVICE_ID_RE = re.compile(r"^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$")

# What grblHAL's RP2040/RP2350 driver enumerates as (the Pico SDK's CDC VID:PID).
GRBLHAL_VID = 0x2E8A
GRBLHAL_PID = 0x000A

HWGREP = "hwgrep://"


class PortError(ValueError):
    """The port selector matched no port, or more than one."""


def validate_device_id(device_id: str) -> str:
    if not isinstance(device_id, str) or not DEVICE_ID_RE.match(device_id):
        raise ValueError(
            f"invalid device id {device_id!r}: use lowercase letters, digits and '-' "
            "(not at the start or end), e.g. 'cnc', 'cnc-2', '3d-camera'"
        )
    return device_id


@dataclass(frozen=True)
class ResolvedPort:
    selector: str               # what was configured (MHS_SERIAL_PORT)
    device: str                 # what gets opened: COM7, /dev/ttyACM0, socket://..., loop://
    usb_serial: str | None      # the board's USB serial number, when it is a USB port
    description: str | None

    @property
    def exclusive(self) -> bool:
        """Open real serial ports exclusively. Windows always does; on Linux/macOS
        two processes could otherwise share one board and take each other's replies.
        Not for pyserial URLs (socket://, loop://, ...), which have no device to lock."""
        return "://" not in self.device


def _describe(ports: Iterable) -> str:
    rows = [f"{p.device} (SER={p.serial_number}, {p.description})" for p in ports]
    return "; ".join(rows) if rows else "none"


def grblhal_ports(comports: Iterable | None = None) -> list:
    """Attached ports that look like grblHAL on a Pico / Pico 2 (by VID:PID only;
    confirming it is grblHAL needs `$I`)."""
    ports = list_ports.comports() if comports is None else comports
    return [p for p in ports if p.vid == GRBLHAL_VID and p.pid == GRBLHAL_PID]


def resolve_port(selector: str, comports: Callable[[], Iterable] | None = None) -> ResolvedPort:
    """Turn MHS_SERIAL_PORT into the port to open.

    `hwgrep://<regex>` must match exactly one attached port (case-insensitive, against
    the port name, description and hwid, as pyserial's own hwgrep does); pyserial's
    `&n=`/`&skip_busy` options are not supported, since picking among several matches is
    what this refuses to do. Anything else (a COM port, /dev/tty*, socket://, loop://)
    passes through; for a plain device name the USB serial is looked up if the port is
    attached, for identity reporting only.
    """
    list_all = comports or list_ports.comports

    if selector.startswith(HWGREP):
        pattern = selector[len(HWGREP):]
        if "&" in pattern:
            raise PortError(f"{selector!r}: hwgrep options (&n=, &skip_busy) are not supported - "
                            "make the pattern match exactly one port, e.g. hwgrep://SER=<usb serial>")
        try:
            regex = re.compile(pattern, re.IGNORECASE)
        except re.error as e:
            raise PortError(f"{selector!r}: bad pattern: {e}") from None
        ports = list(list_all())
        matches = [p for p in ports
                   if regex.search(p.device) or regex.search(p.description or "") or regex.search(p.hwid or "")]
        if not matches:
            raise PortError(f"no port matches {selector!r}; grblHAL-looking ports attached: "
                            f"{_describe(grblhal_ports(ports))}")
        if len(matches) > 1:
            raise PortError(f"{selector!r} matches {len(matches)} ports: {_describe(matches)} - "
                            "use hwgrep://SER=<usb serial> to pick one board")
        p = matches[0]
        return ResolvedPort(selector, p.device, p.serial_number, p.description)

    if "://" in selector:
        return ResolvedPort(selector, selector, None, None)

    match = next((p for p in list_all() if p.device == selector), None)
    return ResolvedPort(selector, selector,
                        match.serial_number if match else None,
                        match.description if match else None)

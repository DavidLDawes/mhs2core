"""What this machine is and can do, as plain dicts and one generated paragraph.

Pure functions from already-read controller output (`$$`, `$PINS`, `$SPINDLESH`, `$I`), so
they're unit-tested against captured output without a link. operations.py does the reading.
Also home to grblHAL's per-axis setting numbers, which both modules need.
"""

from __future__ import annotations

from .limits import LimitsConfig
from .parsing import parse_coolant_capabilities, parse_newopt_flags

# Standard grblHAL axis letter order; $100..$107 (steps-per-mm) tell us how many of
# these N_AXIS actually has. See core/CLAUDE.md ("N_AXIS (3-8) and the A_AXIS...W_AXIS
# symbols") and core/config.h.
AXIS_LETTERS = ["X", "Y", "Z", "A", "B", "C", "U", "V"]

# grblHAL's own per-axis setting numbering (core/config.h): $100+i steps-per-mm,
# $110+i max rate, $120+i acceleration, $130+i max travel, for axis index i into
# AXIS_LETTERS above. operations.py uses the first two to know which axis a max-rate or
# acceleration write belongs to, so it can clamp it against MHS_LIMITS_CONFIG.
MAX_RATE_SETTING_BASE = 110
ACCELERATION_SETTING_BASE = 120
MAX_TRAVEL_SETTING_BASE = 130

# core/settings.h: Setting_SoftLimitsEnable / Setting_HardLimitsEnable /
# Setting_HomingEnable. $21 and $22 are bitfields whose bit 0 is the enable bit.
SETTING_REPORT_INCHES = 13
SETTING_SOFT_LIMITS_ENABLE = 20
SETTING_HARD_LIMITS_ENABLE = 21
SETTING_HOMING_ENABLE = 22


def setting_float(settings: dict[int, str], n: int) -> float | None:
    try:
        return float(settings[n])
    except (KeyError, ValueError):
        return None


def setting_bit0(settings: dict[int, str], n: int) -> bool | None:
    """Bit 0 of an integer setting - the enable bit of `$21` (hard limits) and `$22`
    (homing), both bitfields in grblHAL (core/settings.c); `$20` is a plain bool,
    which reads the same way."""
    value = setting_float(settings, n)
    return None if value is None else bool(int(value) & 1)


def build_capabilities(
    device_id: str,
    settings: dict[int, str],
    aux_ports: dict[str, list[dict]],
    spindles: list[dict],
    info_tags: dict[str, str],
    limits: LimitsConfig,
    connection: dict | None = None,
) -> dict:
    """The capability manifest from already-read controller output - pure, so it
    can be unit-tested against real captured `$$`/`$I` output without a link."""
    axes = []
    for i, letter in enumerate(AXIS_LETTERS):
        if (100 + i) not in settings:
            continue
        configured = limits.axes.get(letter)
        axes.append(
            {
                "name": letter,
                "class": "linear_axis",
                "max_travel": setting_float(settings, MAX_TRAVEL_SETTING_BASE + i),
                "max_rate": setting_float(settings, MAX_RATE_SETTING_BASE + i),
                "acceleration": setting_float(settings, ACCELERATION_SETTING_BASE + i),
                "mhs_limits": None
                if configured is None
                else {
                    "min": configured.min,
                    "max": configured.max,
                    "max_velocity": configured.max_velocity,
                    "max_acceleration": configured.max_acceleration,
                },
            }
        )
    caps = {
        "device_id": device_id,
        "firmware": info_tags.get("VER", "").rstrip(":") or None,
        "driver": info_tags.get("DRIVER"),
        "units": {"travel": "mm", "rate": "mm/min", "acceleration": "mm/sec^2"},
        "axes": axes,
        "safety": {
            "homing_enabled": setting_bit0(settings, SETTING_HOMING_ENABLE),
            "hard_limits_enabled": setting_bit0(settings, SETTING_HARD_LIMITS_ENABLE),
            "soft_limits_enabled": setting_bit0(settings, SETTING_SOFT_LIMITS_ENABLE),
            "mhs_limits_configured": bool(limits.axes),
        },
        "reboot_supported": "REBOOT" in parse_newopt_flags(info_tags),
        "aux_digital_in": aux_ports["in"],
        "aux_digital_out": aux_ports["out"],
        "spindles": spindles,
        "coolant": parse_coolant_capabilities(info_tags),
        "connection": connection,
    }
    caps["description"] = _describe_machine(caps)
    return caps


def _format_number(value: float) -> str:
    return f"{value:g}"


def _describe_machine(caps: dict) -> str:
    """One plain-language paragraph about this specific machine, generated from the
    same facts get_capabilities() reports - never hand-written prose, which could go
    stale or overclaim. Says what is *off* as plainly as what is on: whether a
    coordinate means anything physical, and what (if anything) stops a bad move."""
    axes = caps["axes"]
    safety = caps["safety"]
    names = ", ".join(axis["name"] for axis in axes)
    driver = f" on {caps['driver']}" if caps.get("driver") else ""
    firmware = f" {caps['firmware']}" if caps.get("firmware") else ""
    sentences = [f"{len(axes)}-axis grblHAL{firmware} controller{driver} ({names})."]

    connection = caps.get("connection") or {}
    if connection.get("port"):
        serial_no = f", USB serial {connection['usb_serial']}" if connection.get("usb_serial") else ""
        sentences.append(f"Connected on {connection['port']}{serial_no}.")

    homing = safety["homing_enabled"]
    if homing is False:
        sentences.append(
            "Homing is disabled ($22), so machine positions count from wherever the "
            "machine was at power-up or reset, not from a physical reference point."
        )
    elif homing:
        sentences.append("Homing is enabled ($22).")

    def on_off(value: bool | None) -> str:
        return "unknown" if value is None else ("on" if value else "off")

    sentences.append(
        f"Firmware protection: hard limit switches {on_off(safety['hard_limits_enabled'])} ($21), "
        f"soft limits {on_off(safety['soft_limits_enabled'])} ($20)."
    )

    restricted = [axis for axis in axes if axis["mhs_limits"]]
    if not restricted and not safety["mhs_limits_configured"]:
        sentences.append(
            "mhs2core is not enforcing any position or speed limits (MHS_LIMITS_CONFIG is not set)."
        )
    elif not restricted:
        sentences.append(
            "MHS_LIMITS_CONFIG covers none of these axes, so mhs2core is not enforcing any "
            "position or speed limits on them."
        )
    else:
        parts = []
        for axis in restricted:
            lim = axis["mhs_limits"]
            parts.append(
                f"{axis['name']} in [{_format_number(lim['min'])}, {_format_number(lim['max'])}] mm "
                f"at <= {_format_number(lim['max_velocity'])} mm/min"
            )
        sentence = "mhs2core enforces " + "; ".join(parts)
        free = [axis["name"] for axis in axes if not axis["mhs_limits"]]
        if free:
            sentence += f"; {', '.join(free)} {'is' if len(free) == 1 else 'are'} unrestricted by mhs2core"
        sentences.append(sentence + ".")
        faster = [
            axis["name"]
            for axis in restricted
            if axis["max_rate"] is not None and axis["max_rate"] > axis["mhs_limits"]["max_velocity"]
        ]
        if faster:
            sentences.append(  # startup refuses this, but it can be changed from elsewhere
                f"The controller's own max rate is higher for {', '.join(faster)}, so rapids and "
                "raw G-code can exceed that speed."
            )

    rates = [axis["max_rate"] for axis in axes if axis["max_rate"] is not None]
    if rates and len(rates) == len(axes):
        if len(set(rates)) == 1:
            sentences.append(f"Controller max rate is {_format_number(rates[0])} mm/min per axis ($110+).")
        else:
            per_axis = ", ".join(f"{a['name']} {_format_number(a['max_rate'])}" for a in axes)
            sentences.append(f"Controller max rates ($110+): {per_axis} mm/min.")

    if caps["reboot_supported"]:
        sentences.append("It can reboot on request, so enable_native_auto_report can apply $481.")
    else:
        sentences.append(
            "It cannot reboot on request (no REBOOT in $I's NEWOPT), so "
            "enable_native_auto_report can't apply $481 here."
        )
    return " ".join(sentences)

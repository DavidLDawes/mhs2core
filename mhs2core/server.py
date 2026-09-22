"""MHS: an MCP server exposing one grblHAL controller over USB serial.

Scope, deliberately: exactly what MHS-PROPOSAL.md's "Suggested starting point" lists -
info, capabilities, settings, state (polled for now - see below), run_gcode_line,
move_axis, home, send_realtime_command, emergency_stop - against the single
grblHAL/RP2040 controller on the bench. Not a multi-device registry, not a generalized
capability-manifest schema; both are explicitly deferred (proposal §4, uncertainties 1
and 2) until this slice is proven against real hardware.

Run it with the serial port set:

    MHS_SERIAL_PORT=COM6 python -m mhs2core.server

`MHS_DEVICE_ID` (default "pico1") is the `{device_id}` this server answers to in every
resource URI; a request for any other id is rejected rather than silently ignored.
"""

from __future__ import annotations

import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass

from mcp.server.fastmcp import Context, FastMCP

from .grbl_link import GrblCommandError, GrblLink, REALTIME_BYTES
from .parsing import parse_bracket_lines, parse_setting_description, parse_settings_dump

DEVICE_ID = os.environ.get("MHS_DEVICE_ID", "pico1")

# Standard grblHAL axis letter order; $100..$107 (steps-per-mm) tell us how many of
# these N_AXIS actually has. See core/CLAUDE.md ("N_AXIS (3-8) and the A_AXIS...W_AXIS
# symbols") and core/config.h.
AXIS_LETTERS = ["X", "Y", "Z", "A", "B", "C", "U", "V"]


@dataclass
class AppContext:
    link: GrblLink


@asynccontextmanager
async def app_lifespan(server: FastMCP) -> AsyncIterator[AppContext]:
    port = os.environ.get("MHS_SERIAL_PORT")
    if not port:
        raise RuntimeError(
            "MHS_SERIAL_PORT is not set - point it at the controller's USB serial "
            "port (e.g. COM6, /dev/ttyACM0) before starting mhs2core"
        )
    link = GrblLink(port)
    await link.connect()
    try:
        yield AppContext(link=link)
    finally:
        await link.close()


mcp = FastMCP("mhs2core", lifespan=app_lifespan)


def _link(ctx: Context) -> GrblLink:
    return ctx.request_context.lifespan_context.link


def _check_device(device_id: str) -> None:
    if device_id != DEVICE_ID:
        raise ValueError(f"unknown device {device_id!r}; this server answers to {DEVICE_ID!r}")


# --------------------------------------------------------------------------- resources

@mcp.resource("device://{device_id}/info")
async def get_info(device_id: str, ctx: Context) -> dict:
    """Identity: firmware/driver version and build options, from `$I`."""
    _check_device(device_id)
    lines = await _link(ctx).send_command("$I")
    return parse_bracket_lines(lines)


@mcp.resource("device://{device_id}/capabilities")
async def get_capabilities(device_id: str, ctx: Context) -> dict:
    """Minimal v0 capability manifest: axis count/names, inferred from `$$`.

    Deliberately thin - MHS-PROPOSAL.md §4 (uncertainty 2) explicitly chose scoping
    this tightly to the hardware on hand over guessing at a general schema up front.
    Axis count comes from how many of $100..$107 (per-axis steps-per-mm) are present,
    which is the same convention core/CLAUDE.md documents for N_AXIS.
    """
    _check_device(device_id)
    settings = parse_settings_dump(await _link(ctx).send_command("$$"))
    axes = [AXIS_LETTERS[i] for i in range(len(AXIS_LETTERS)) if (100 + i) in settings]
    return {
        "device_id": device_id,
        "axes": [{"name": letter, "class": "linear_axis"} for letter in axes],
    }


@mcp.resource("device://{device_id}/settings")
async def get_settings(device_id: str, ctx: Context) -> dict:
    """Full settings table, read-only - from `$$`."""
    _check_device(device_id)
    settings = parse_settings_dump(await _link(ctx).send_command("$$"))
    return {str(n): v for n, v in sorted(settings.items())}


@mcp.resource("device://{device_id}/settings/{n}/description")
async def get_setting_description(device_id: str, n: int, ctx: Context) -> str:
    """Human-readable description of one setting, from `$SED=<n>`."""
    _check_device(device_id)
    lines = await _link(ctx).send_command(f"$SED={n}")
    descr = parse_setting_description(lines)
    if descr is None:
        raise ValueError(f"no description returned for setting {n}")
    return descr


@mcp.resource("device://{device_id}/state")
async def get_state(device_id: str, ctx: Context) -> dict:
    """Live status: machine state, position, overrides - from `?`.

    Polled on each read for now, not yet pushed via resources/subscribe - see
    MHS-PROPOSAL.md §2's note on grblHAL's auto-report mechanism for the intended
    design; wiring that through is a near-term follow-up, not done in this slice.
    """
    _check_device(device_id)
    status = await _link(ctx).request_status()
    return {
        "state": status.state,
        "machine_position": status.machine_position,
        "fields": status.fields,
    }


# ------------------------------------------------------------------------------- tools

@mcp.tool()
async def run_gcode_line(line: str, ctx: Context) -> str:
    """Send exactly one G-code or `$`-command line and wait for ok/error."""
    await _link(ctx).send_command(line)
    return "ok"


@mcp.tool()
async def move_axis(
    axis: str,
    target: float,
    ctx: Context,
    mode: str = "absolute",
    feed_rate: float | None = None,
) -> str:
    """Move one axis. `mode` is "absolute" or "relative".

    A rapid (G0) move if `feed_rate` is omitted, otherwise a feed move (G1) at that
    rate. Sends G90/G91 first so the result doesn't depend on whatever distance mode
    was last left in.
    """
    axis = axis.upper()
    if axis not in AXIS_LETTERS:
        raise ValueError(f"unknown axis {axis!r}; expected one of {AXIS_LETTERS}")
    if mode not in ("absolute", "relative"):
        raise ValueError('mode must be "absolute" or "relative"')
    distance_mode = "G90" if mode == "absolute" else "G91"
    if feed_rate is None:
        line = f"{distance_mode} G0 {axis}{target}"
    else:
        line = f"{distance_mode} G1 {axis}{target} F{feed_rate}"
    await _link(ctx).send_command(line)
    return "ok"


@mcp.tool()
async def home(ctx: Context, axes: str | None = None) -> str:
    """Run the homing cycle. `axes` (e.g. "X" or "XY") homes only those, if given.

    Selective-axis homing (`$H<axes>`) is a grblHAL extension over plain `$H` and its
    availability depends on the board's homing configuration - not guaranteed on
    every setup.
    """
    line = "$H" if axes is None else f"$H{axes.upper()}"
    await _link(ctx).send_command(line)
    return "ok"


@mcp.tool()
async def send_realtime_command(cmd: str, ctx: Context) -> str:
    """Send an out-of-band realtime command: one of feed_hold, cycle_start, reset,
    jog_cancel, status. Acts immediately, bypassing the line parser and any queued
    command."""
    if cmd not in REALTIME_BYTES:
        raise ValueError(f"unknown realtime command {cmd!r}; choose one of {sorted(REALTIME_BYTES)}")
    await _link(ctx).send_realtime(cmd)
    return "sent"


@mcp.tool()
async def emergency_stop(ctx: Context) -> str:
    """Stop the machine now.

    Sends grblHAL's reset/abort realtime command (ctrl-X) - the strongest stop
    available over this USB-serial link. This halts the stepper ISR and returns the
    controller to Idle/Alarm; it is NOT a substitute for a physical E-stop circuit,
    and does not itself cut power to a spindle or other actuator wired independently
    of grblHAL's own outputs. Always pair this tool with a real, hardware E-stop
    for anything that can actually hurt someone.
    """
    await _link(ctx).send_realtime("reset")
    return "sent"


def main() -> None:
    mcp.run()


if __name__ == "__main__":
    main()

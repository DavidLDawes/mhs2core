"""MHS: an MCP server exposing one grblHAL controller over USB serial.

Scope, deliberately: exactly what MHS-PROPOSAL.md's "Suggested starting point" lists -
info, capabilities, settings, state (subscribable - see below), run_gcode_line,
move_axis, home, send_realtime_command, emergency_stop - against the single
grblHAL/RP2040 controller on the bench. Not a multi-device registry, not a generalized
capability-manifest schema; both are explicitly deferred (proposal §4, uncertainties 1
and 2) until this slice is proven against real hardware.

Run it with the serial port set:

    MHS_SERIAL_PORT=COM6 python -m mhs2core.server

`MHS_DEVICE_ID` (default "pico1") is the `{device_id}` this server answers to in every
resource URI; a request for any other id is rejected rather than silently ignored.

## `.../state` and `resources/subscribe`

`device://{id}/state` is the one resource that changes on its own, and it supports
`resources/subscribe`: a client that subscribes gets `notifications/resources/updated`
whenever the controller's status changes, instead of having to poll `read_resource`
itself.

grblHAL has a native push mechanism for this - `$481` (Setting_AutoReportInterval) makes
the controller stream unprompted `<...>` status reports on a timer. This server uses it
automatically when it's already turned on. But `$481` is genuinely reboot-required -
confirmed on hardware, writing it has no effect until a real reboot (`$REBOOT`, via the
driver's `hal.reboot()`), which drops the USB CDC connection and re-enumerates the
device. Flipping it on as a side effect of a client merely subscribing would silently
reboot the machine (losing homed status) and require this server to reconnect - real
USB-reliability work (MHS-PROPOSAL.md §3's second bullet) this slice doesn't take on.

So: if `$481` is already non-zero (set ahead of time, e.g. in `my_machine.h`'s
`DEFAULT_AUTOREPORT_INTERVAL`, or manually via `$481=<ms>` + `$REBOOT`), subscribing
here is free - it just starts relaying the controller's own pushes. Otherwise, this
server falls back to polling `?` itself (`MHS_STATE_POLL_MS`, default 250) for as long
as at least one client is subscribed, and delivers the same notification either way.
Both paths feed through the identical GrblLink.on_status hook.
"""

from __future__ import annotations

import asyncio
import logging
import os
import secrets
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field

from mcp.server.fastmcp import Context, FastMCP
from pydantic import AnyUrl

from .grbl_link import GrblLink, GrblLinkError, GrblStatus, REALTIME_BYTES
from .ownership import ControlRegistry
from .parsing import parse_bracket_lines, parse_setting_description, parse_settings_dump

logger = logging.getLogger("mhs2core")

DEVICE_ID = os.environ.get("MHS_DEVICE_ID", "pico1")
STATE_URI = f"device://{DEVICE_ID}/state"
STATE_POLL_MS = int(os.environ.get("MHS_STATE_POLL_MS", "250"))
CLAIM_TIMEOUT_S = float(os.environ.get("MHS_CLAIM_TIMEOUT_S", "300"))

# Who may currently call the motion/reboot-commanding tools - see ownership.py.
_control = ControlRegistry(timeout_s=CLAIM_TIMEOUT_S)

# Standard grblHAL axis letter order; $100..$107 (steps-per-mm) tell us how many of
# these N_AXIS actually has. See core/CLAUDE.md ("N_AXIS (3-8) and the A_AXIS...W_AXIS
# symbols") and core/config.h.
AXIS_LETTERS = ["X", "Y", "Z", "A", "B", "C", "U", "V"]

# Sessions subscribed to each resource URI. Only STATE_URI ever has subscribers in this
# slice. Module-level, like `mcp` itself below: over stdio there is exactly one client
# per server process anyway, but this stays correct if that ever changes (SSE/HTTP,
# proposal §4 uncertainty 5).
_subscribers: dict[str, set] = {}
_poll_task: asyncio.Task | None = None


@dataclass
class AppContext:
    link: GrblLink
    hw_auto_report_active: bool = field(default=False)


@asynccontextmanager
async def app_lifespan(server: FastMCP) -> AsyncIterator[AppContext]:
    port = os.environ.get("MHS_SERIAL_PORT")
    if not port:
        raise RuntimeError(
            "MHS_SERIAL_PORT is not set - point it at the controller's USB serial "
            "port (e.g. COM6, /dev/ttyACM0) before starting mhs2core"
        )
    link = GrblLink(
        port,
        on_status=_notify_state_subscribers,
        on_connection_change=_on_connection_change,
    )
    await link.connect()
    interval = await link.get_auto_report_interval()
    app_ctx = AppContext(link=link, hw_auto_report_active=interval > 0)
    if app_ctx.hw_auto_report_active:
        logger.info("$481=%d already set - using grblHAL's own auto-report push", interval)
    try:
        yield app_ctx
    finally:
        global _poll_task
        if _poll_task is not None:
            _poll_task.cancel()
            _poll_task = None
        await link.close()


mcp = FastMCP("mhs2core", lifespan=app_lifespan)

# mcp 1.x's low-level Server.get_capabilities() hardcodes resources.subscribe=False
# regardless of whether a subscribe_resource() handler is registered underneath -
# confirmed by reading its source (mcp.server.lowlevel.server). Without this patch a
# spec-following client would never even try resources/subscribe, since the server
# claims not to support it. Patched here rather than upstream since this project is
# pinned to the 1.x line specifically for its stable FastMCP API (see README).
_orig_get_capabilities = mcp._mcp_server.get_capabilities


def _get_capabilities_with_subscribe(notification_options, experimental_capabilities):
    caps = _orig_get_capabilities(notification_options, experimental_capabilities)
    if caps.resources is not None:
        caps.resources.subscribe = True
    return caps


mcp._mcp_server.get_capabilities = _get_capabilities_with_subscribe


async def _notify_state_subscribers(status: GrblStatus) -> None:
    """GrblLink.on_status hook: fan a new status report out to every subscriber."""
    sessions = list(_subscribers.get(STATE_URI, ()))
    dead = []
    for session in sessions:
        try:
            await session.send_resource_updated(AnyUrl(STATE_URI))
        except Exception:
            dead.append(session)  # client gone without unsubscribing; prune it
    for session in dead:
        _subscribers.get(STATE_URI, set()).discard(session)


async def _on_connection_change(connected: bool) -> None:
    """GrblLink.on_connection_change hook.

    Only the disconnect side needs to do anything here: once GrblLink reconnects,
    the existing polling loop (which already tolerates a "not connected" error from
    request_status() and just retries) or grblHAL's own auto-report push (which
    resumes on its own after a reboot, since $481 is persisted in NVS) each deliver a
    fresh status the normal way. This just makes the gap itself visible rather than
    silent - MHS-PROPOSAL.md §3 called out surfacing "device disconnected" as a
    resource state change specifically, instead of a subscriber just seeing nothing
    and not knowing why.
    """
    if connected:
        logger.info("reconnected to %s", DEVICE_ID)
    else:
        logger.warning("disconnected from %s", DEVICE_ID)
        await _notify_state_subscribers(GrblStatus(state="Disconnected"))


async def _poll_state_loop(link: GrblLink) -> None:
    """Fallback for when grblHAL's own auto-report isn't already turned on.

    Requesting a status report feeds the same GrblLink.on_status hook a native push
    would, so subscribers can't tell the difference except in timing/cadence.
    """
    while True:
        try:
            await link.request_status()
        except Exception as e:
            logger.warning("state poll failed: %s", e)
        await asyncio.sleep(STATE_POLL_MS / 1000)


def _ensure_polling(app_ctx: AppContext) -> None:
    global _poll_task
    if app_ctx.hw_auto_report_active:
        return
    if _poll_task is None or _poll_task.done():
        _poll_task = asyncio.create_task(_poll_state_loop(app_ctx.link))


def _maybe_stop_polling() -> None:
    global _poll_task
    if not _subscribers.get(STATE_URI) and _poll_task is not None:
        _poll_task.cancel()
        _poll_task = None


@mcp._mcp_server.subscribe_resource()
async def _on_subscribe(uri: AnyUrl) -> None:
    uri_str = str(uri)
    if uri_str != STATE_URI:
        raise ValueError(f"{uri_str} does not support subscription in this build; only {STATE_URI} does")
    session = mcp._mcp_server.request_context.session
    app_ctx = mcp._mcp_server.request_context.lifespan_context
    _subscribers.setdefault(uri_str, set()).add(session)
    _ensure_polling(app_ctx)


@mcp._mcp_server.unsubscribe_resource()
async def _on_unsubscribe(uri: AnyUrl) -> None:
    uri_str = str(uri)
    session = mcp._mcp_server.request_context.session
    _subscribers.get(uri_str, set()).discard(session)
    _maybe_stop_polling()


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

    Supports resources/subscribe - see this module's docstring for how pushes are
    sourced (grblHAL's own auto-report if already on, this server's own polling
    fallback otherwise). A plain read_resource call always polls fresh, regardless -
    except while disconnected, when there is nothing to poll; reports a synthetic
    "Disconnected" state instead of raising, so a client sees why rather than an
    opaque error.
    """
    _check_device(device_id)
    link = _link(ctx)
    if not link.connected:
        return {"state": "Disconnected", "machine_position": None, "fields": {}}
    try:
        status = await link.request_status()
    except GrblLinkError:
        return {"state": "Disconnected", "machine_position": None, "fields": {}}
    return {
        "state": status.state,
        "machine_position": status.machine_position,
        "fields": status.fields,
    }


# ------------------------------------------------------------------------------- tools

@mcp.tool()
async def acquire_control(ctx: Context) -> str:
    """Claim exclusive use of the motion/reboot-commanding tools for this session:
    run_gcode_line, move_axis, home, enable_native_auto_report. While held, other
    sessions' calls to those are rejected. Idempotent for the session that already
    holds it (returns the same token rather than erroring); raises if another
    session holds it. A claim with no gated call from its session for
    MHS_CLAIM_TIMEOUT_S (default 300s) expires on its own.

    Does NOT gate send_realtime_command or emergency_stop - every session can always
    use those, regardless of who holds this claim. A safety control should never
    depend on having claimed the machine first.
    """
    return _control.acquire(ctx.request_context.session, secrets.token_hex(8))


@mcp.tool()
async def release_control(ctx: Context) -> str:
    """Release this session's claim from acquire_control(), if it holds one.
    Harmless (not an error) if this session doesn't currently hold it - a session
    can't release someone else's claim this way."""
    return "released" if _control.release(ctx.request_context.session) else "not held by this session"


@mcp.tool()
async def run_gcode_line(line: str, ctx: Context) -> str:
    """Send exactly one G-code or `$`-command line and wait for ok/error."""
    _control.require(ctx.request_context.session)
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
    _control.require(ctx.request_context.session)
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
    _control.require(ctx.request_context.session)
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


@mcp.tool()
async def enable_native_auto_report(ms: int, ctx: Context) -> str:
    """Turn grblHAL's own `$481` auto-report push on (ms > 0) or off (ms = 0).

    `$481` is genuinely reboot-required (see grbl_link.py's set_auto_report_interval()
    docstring), so this sets it, sends a real hardware reboot to apply it, and waits
    for this server's link to reconnect (it does so automatically) before returning -
    expect this call to take several seconds. Homing status and any unsaved state are
    lost, exactly as after a power cycle. Once applied, .../state subscribers get
    grblHAL's own push directly instead of this server polling `?` on their behalf.
    """
    _control.require(ctx.request_context.session)
    app_ctx = ctx.request_context.lifespan_context
    link = app_ctx.link
    await link.set_auto_report_interval(ms)
    await link.reboot()
    loop = asyncio.get_running_loop()
    deadline = loop.time() + 20
    while not link.connected and loop.time() < deadline:
        await asyncio.sleep(0.2)
    if not link.connected:
        raise GrblLinkError("did not reconnect within 20s after $REBOOT")
    app_ctx.hw_auto_report_active = ms > 0
    global _poll_task
    if app_ctx.hw_auto_report_active:
        if _poll_task is not None:
            _poll_task.cancel()
            _poll_task = None
    else:
        _ensure_polling(app_ctx)  # ms=0: fall back to polling if still subscribed
    return f"$481={ms} applied and reconnected"


def main() -> None:
    mcp.run()


if __name__ == "__main__":
    main()

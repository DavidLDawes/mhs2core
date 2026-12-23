"""MHS: an MCP server exposing one grblHAL controller over USB serial.

Covers all of MHS-PROPOSAL.md's "suggested starting point" (§5) plus everything built on
top of it since: `alarms`/`errors`, `set_setting`, `jog`, `run_gcode_program` (+
`jobs/{job_id}` and progress), the acquire/release ownership model (`ownership.py`), the
confirm-required safety model, and per-axis position/velocity/acceleration limits
(`limits.py`, `MHS_LIMITS_CONFIG`) - see MHS-PROPOSAL.md §6 for the full map from proposal
to what actually shipped, and PLAN.md for the current status table. Still scoped,
deliberately, to the single grblHAL/RP2040 controller on the bench: not a multi-device
registry, not a generalized cross-hardware capability-manifest schema, and no thermal/
robot-arm tool classes - proposal §4 uncertainties 2 and 6, still open, not yet needed.

Run it with the serial port set:

    MHS_SERIAL_PORT=COM6 python -m mhs2core.server

`MHS_DEVICE_ID` (default "pico1") is the `{device_id}` this server answers to in every
resource URI; a request for any other id is rejected rather than silently ignored. It
must be lowercase letters, digits and '-' (`ports.validate_device_id()`); the server
refuses to start otherwise.

## Several boards: one server per board

Run one mhs2core per board, each with its own `MHS_DEVICE_ID`. Select a board by its
USB serial, not its COM number: `MHS_SERIAL_PORT=hwgrep://SER=<usb serial>`. The port is
resolved on every (re)connect and a selector matching no board or several is refused
(`ports.resolve_port()`); real serial ports are opened exclusively, so two servers can't
share one board. `MHS_EXPECT_DRIVER` (optional, e.g. `RP2350`) is checked against `$I`'s
`[DRIVER:...]` at startup - a mismatch refuses to start - and again after every
reconnect, since re-flashing a board causes one: then the link is closed and
`.../state` says why, rather than driving a board running an unexpected image.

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
Both paths feed through the identical `on_state` hook.

## What isn't here

Everything that reaches the controller, and every rule about it (limits, confirmation, who
holds control, startup checks), is in `operations.py`, shared by every front end. This
module turns MCP requests into calls on its `Machine` and keeps the MCP side: resource
URIs, subscriptions, progress notifications, and the docstrings agents read.
"""

from __future__ import annotations

import logging
import os
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from mcp.server.fastmcp import Context, FastMCP
from pydantic import AnyUrl

from .grbl_link import GrblStatus
from .operations import GATED_OPERATIONS, Config, Machine
from .reference import Action, first_sentence, signature

logger = logging.getLogger("mhs2core")

CONFIG = Config.from_env()
DEVICE_ID = CONFIG.device_id
STATE_URI = f"device://{DEVICE_ID}/state"

# Sessions subscribed to each resource URI. Only STATE_URI ever has subscribers in this
# slice. Module-level, like `mcp` itself below: over stdio there is exactly one client
# per server process anyway, but this stays correct if that ever changes (SSE/HTTP,
# proposal §4 uncertainty 5).
_subscribers: dict[str, set] = {}

_exit_if_startup_fails = False  # set by main(): only a server process may be ended


@asynccontextmanager
async def _lifespan(server: FastMCP) -> AsyncIterator[Machine]:
    """One Machine for the server's lifetime, ending the process if it can't start. Raising
    isn't enough: by then the SDK has a thread blocked reading stdin, so the process stayed
    alive for as long as the client kept the pipe open, with the reason never shown."""
    machine = Machine(CONFIG, on_state=_notify_state_subscribers)
    try:
        await machine.start()
    except Exception as e:
        logger.error("startup failed: %s", e)
        if _exit_if_startup_fails:
            sys.stderr.flush()
            os._exit(1)
        raise
    try:
        yield machine
    finally:
        await machine.close()


mcp = FastMCP("mhs2core", lifespan=_lifespan)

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
    """Machine's on_state hook: fan a new status report out to every subscriber."""
    sessions = list(_subscribers.get(STATE_URI, ()))
    dead = []
    for session in sessions:
        try:
            await session.send_resource_updated(AnyUrl(STATE_URI))
        except Exception:
            dead.append(session)  # client gone without unsubscribing; prune it
    for session in dead:
        _subscribers.get(STATE_URI, set()).discard(session)


@mcp._mcp_server.subscribe_resource()
async def _on_subscribe(uri: AnyUrl) -> None:
    uri_str = str(uri)
    if uri_str != STATE_URI:
        raise ValueError(f"{uri_str} does not support subscription in this build; only {STATE_URI} does")
    request_context = mcp._mcp_server.request_context
    _subscribers.setdefault(uri_str, set()).add(request_context.session)
    request_context.lifespan_context.watch_state(True)


@mcp._mcp_server.unsubscribe_resource()
async def _on_unsubscribe(uri: AnyUrl) -> None:
    request_context = mcp._mcp_server.request_context
    _subscribers.get(str(uri), set()).discard(request_context.session)
    request_context.lifespan_context.watch_state(bool(_subscribers.get(STATE_URI)))


def _machine(ctx: Context) -> Machine:
    return ctx.request_context.lifespan_context


def _caller(ctx: Context) -> object:
    """Who is asking, for operations that need control: the session."""
    return ctx.request_context.session


def _check_device(device_id: str) -> None:
    if device_id != DEVICE_ID:
        raise ValueError(f"unknown device {device_id!r}; this server answers to {DEVICE_ID!r}")


# --------------------------------------------------------------------------- resources

@mcp.resource("device://{device_id}/info")
async def get_info(device_id: str, ctx: Context) -> dict:
    """Identity: firmware/driver version and build options, from `$I`."""
    _check_device(device_id)
    return await _machine(ctx).info()


@mcp.resource("device://{device_id}/capabilities")
async def get_capabilities(device_id: str, ctx: Context) -> dict:
    """Capability manifest: axes, aux digital ports, spindles, coolant.

    Still deliberately grounded in exactly what the ASCII protocol exposes, per
    MHS-PROPOSAL.md §4 (uncertainty 2), rather than a speculative general schema -
    everything here comes from `$$`, `$PINS`, `$SPINDLESH`, and `$I`'s `OPT` tag.

    One real gap, discovered while building this: core's per-aux-port `async`
    capability bit (crossbar.h's `pin_cap_t.async`, added to mark a port unsafe for
    motion-synced M62/M63/M67 output) is NOT exposed over the wire - `$PINS` reports
    a port's function and label, not its capability bits. A client can't currently
    tell an async-flagged port apart from an ordinary one except by trying to bind
    M62 to it and getting rejected. Surfacing it here would need a core change (a
    new bracket tag, or extending `[PIN:...]`'s format) - out of scope for this
    Python-only project; noted here so it isn't silently forgotten.

    Axis count comes from how many of `$100`..`$107` (per-axis steps-per-mm) are
    present, the same convention core/CLAUDE.md documents for N_AXIS. Aux analog
    ports aren't enumerated yet - `$PINS` reports them the same way as digital, but
    this hasn't been extended to parse that case.

    Also carries what an agent should know about *this* machine before moving it:
    per-axis controller ceilings (`$110`/`$120`/`$130`) and any `MHS_LIMITS_CONFIG`
    limits, whether homing/hard/soft limits are on (`$22`/`$21`/`$20`), whether the
    controller can reboot on request (`REBOOT` in `$I`'s `NEWOPT` - see
    enable_native_auto_report), and `description`: one plain-language paragraph
    generated from those same facts, never hand-written - see capabilities.py.
    """
    _check_device(device_id)
    return await _machine(ctx).capabilities()


@mcp.resource("device://{device_id}/reference", mime_type="text/markdown")
async def get_reference(device_id: str, ctx: Context) -> str:
    """Start here: one document on what this device can be read for, set to and told to do,
    which limits apply and who enforces them, and the operator's notes on the setup.

    Rendered by reference.py from the same facts as .../capabilities, plus the resources
    and tools registered here. The notes come from the file MHS_OPERATOR_NOTES names, read
    afresh each time. Like .../capabilities, it needs `$$`, which grblHAL refuses with
    error:8 while the machine is moving: read it before starting a job.
    """
    _check_device(device_id)
    resources = [
        (t.uriTemplate.replace("{device_id}", device_id), first_sentence(t.description))
        for t in await mcp.list_resource_templates()
    ]
    actions = [
        Action(signature(t.name, t.inputSchema), first_sentence(t.description), t.name in GATED_OPERATIONS)
        for t in await mcp.list_tools()
    ]
    return await _machine(ctx).reference(resources, actions)


@mcp.resource("device://{device_id}/settings")
async def get_settings(device_id: str, ctx: Context) -> dict:
    """Full settings table, read-only - from `$$`."""
    _check_device(device_id)
    return await _machine(ctx).settings()


@mcp.resource("device://{device_id}/settings/{n}/description")
async def get_setting_description(device_id: str, n: int, ctx: Context) -> str:
    """Human-readable description of one setting, from `$SED=<n>`."""
    _check_device(device_id)
    return await _machine(ctx).setting_description(n)


@mcp.resource("device://{device_id}/alarms")
async def get_alarms(device_id: str, ctx: Context) -> dict:
    """Alarm code catalog this firmware build supports, from `$EA` - `{code: description}`."""
    _check_device(device_id)
    return await _machine(ctx).alarms()


@mcp.resource("device://{device_id}/errors")
async def get_errors(device_id: str, ctx: Context) -> dict:
    """Error/status code catalog this firmware build supports, from `$EE` -
    `{code: description}`. Code 0 ("ok") has an empty description on the wire."""
    _check_device(device_id)
    return await _machine(ctx).errors()


@mcp.resource("device://{device_id}/state")
async def get_state(device_id: str, ctx: Context) -> dict:
    """Live status: machine state, position, overrides - from `?`.

    Supports resources/subscribe - see this module's docstring for how pushes are
    sourced (grblHAL's own auto-report if already on, this server's own polling
    fallback otherwise). A plain read_resource call always polls fresh, regardless -
    except while disconnected, when there is nothing to poll; reports a synthetic
    "Disconnected" state instead of raising, so a client sees why rather than an
    opaque error.

    Two synthetic states, deliberately distinct: "Disconnected" means the link is
    actually down; "Unresponsive" means the link is up but no status report came
    back in time (`error` says what happened). They used to both read "Disconnected",
    which made a slow reply look exactly like a dropped connection - found when
    grblHAL/Simulator was sometimes slow to answer `?` (PLAN.md item 21). Neither
    tells you the machine's real state: a client waiting for Idle should keep
    waiting through "Unresponsive", not treat it as "stopped".
    """
    _check_device(device_id)
    return await _machine(ctx).state()


@mcp.resource("device://{device_id}/jobs/{job_id}")
async def get_job(device_id: str, job_id: str, ctx: Context) -> dict:
    """Status of a run_gcode_program() run: state, progress, and the error if it
    failed. Does not itself change as the job runs - re-read it, or use
    run_gcode_program's progressToken for push updates while connected."""
    _check_device(device_id)
    return _machine(ctx).job(job_id)


# ------------------------------------------------------------------------------- tools

@mcp.tool()
async def acquire_control(ctx: Context) -> str:
    """Claim exclusive use of the motion/reboot-commanding tools for this session:
    run_gcode_line, set_setting, run_gcode_program, move_axis, home, jog,
    enable_native_auto_report. While held, other
    sessions' calls to those are rejected. Idempotent for the session that already
    holds it (returns the same token rather than erroring); raises if another
    session holds it. A claim with no gated call from its session for
    MHS_CLAIM_TIMEOUT_S (default 300s) expires on its own.

    Does NOT gate send_realtime_command or emergency_stop - every session can always
    use those, regardless of who holds this claim. A safety control should never
    depend on having claimed the machine first.
    """
    return _machine(ctx).acquire_control(_caller(ctx))


@mcp.tool()
async def release_control(ctx: Context) -> str:
    """Release this session's claim from acquire_control(), if it holds one.
    Harmless (not an error) if this session doesn't currently hold it - a session
    can't release someone else's claim this way."""
    return "released" if _machine(ctx).release_control(_caller(ctx)) else "not held by this session"


@mcp.tool()
async def run_gcode_line(line: str, ctx: Context) -> str:
    """Send exactly one G-code or `$`-command line and wait for ok/error.

    Unlike move_axis()/jog(), a raw line here is NOT checked against
    MHS_LIMITS_CONFIG's per-axis [min, max] - doing that would mean parsing
    arbitrary G-code (modal state, multi-axis words, arcs), out of scope for this
    project. Velocity and acceleration stay bounded regardless of how a move is
    sent, though: a `$110`-`$117`/`$120`-`$127` write is clamped to the configured
    ceiling the same way set_setting() clamps it (this is exactly that write, just
    spelled as a plain line instead of set_setting()'s structured form - the ceiling
    can't be bypassed by choosing one tool over the other), and grblHAL's planner
    itself caps every move - rapid or fed, however it was issued - at whatever those
    settings currently say. Position is the one gap; a caller that needs enforced
    position limits should prefer move_axis()/jog() for anything that could land
    outside them.
    """
    await _machine(ctx).run_gcode_line(_caller(ctx), line)
    return "ok"


@mcp.tool()
async def set_setting(setting_id: int, value: str, ctx: Context) -> str:
    """Write one `$`-setting: `$<setting_id>=<value>`.

    Equivalent to run_gcode_line(f"${setting_id}={value}") - a structured alternative
    for a caller that already has a setting id and value rather than a line to build.
    See device://{id}/settings for current values and .../settings/{n}/description
    for what a given setting means before writing it.

    If `setting_id` is a per-axis max-rate (`$110`-`$117`) or acceleration
    (`$120`-`$127`) setting with an entry in MHS_LIMITS_CONFIG, `value` is silently
    clamped down to that axis's configured max_velocity/max_acceleration rather than
    rejected - see operations.py's docstring ("Per-axis limits") for why: it's what
    keeps a rapid (G0) move, which has no F word of its own for move_axis()/jog() to
    clamp, within the same ceiling.
    """
    await _machine(ctx).set_setting(_caller(ctx), setting_id, value)
    return "ok"


@mcp.tool()
async def run_gcode_program(
    ctx: Context,
    program: str | None = None,
    file: str | None = None,
    confirm: bool = False,
) -> dict:
    """Stream a whole G-code program, one line at a time. Returns immediately with a
    job handle - does NOT wait for the program to finish (it can run for hours).

    Give exactly one of `program` (the text, one block per line) or `file` (a file
    name the server reads itself, so a large program never has to pass through the
    client). `file` is resolved inside MHS_PROGRAM_DIR only - anything that resolves
    outside it (`..`, an absolute path elsewhere, a symlink out) is refused - and is
    disabled entirely unless MHS_PROGRAM_DIR is set. Files over MHS_PROGRAM_MAX_BYTES
    (default 10 MB) are refused.

    Track progress with device://{id}/jobs/{job_id} (poll it), or pass a
    `progressToken` on this call for live `notifications/progress` pushes while
    connected - either way reports lines sent out of the total. A rejected line
    (error:N) stops the job (state "failed", the error recorded); cancel_job() stops
    it deliberately without waiting for a line to fail.

    Programs over MHS_CONFIRM_LINE_THRESHOLD lines (default 20) need confirming
    first: call once without `confirm` to get a preview (line count, first/last few
    lines) - nothing runs yet - then call again with `confirm=True` to actually
    start it. This is deliberately a two-step tool pattern rather than MCP
    elicitation: elicitation isn't consistently supported across MCP clients yet
    (MHS-PROPOSAL.md §4 uncertainty 4), and a plain confirm flag works the same way
    regardless of what's calling this. MHS-PROPOSAL.md §4 uncertainty 3 asked whether
    MHS should enforce confirmation itself (defense in depth) or leave it to the
    calling agent - this is that decision, made concretely: MHS enforces it.

    Lines stream through the same send_command() path as run_gcode_line(), so the
    same MHS_LIMITS_CONFIG gap applies: position isn't checked line by line (that
    would need parsing arbitrary G-code), but velocity/acceleration stay bounded -
    each line is passed through the same $110-$117/$120-$127 clamp run_gcode_line()
    and set_setting() use, so a $-setting write buried in a program can't bypass the
    configured ceiling either. That happens before the first line is sent: a program
    containing a line refused while limits are configured ($RST, $13=1) doesn't start.
    """
    return await _machine(ctx).run_gcode_program(
        _caller(ctx), program=program, file=file, confirm=confirm, on_progress=_progress_notifier(ctx)
    )


def _progress_notifier(ctx: Context):
    """Progress pushes for a job that outlives this call, or None if the client didn't ask.

    Context.report_progress() reads the live request context, which is gone once the tool
    call has returned; so take what it would have used now, and send with that."""
    request_context, request_id = ctx.request_context, ctx.request_id
    session = request_context.session
    progress_token = request_context.meta.progressToken if request_context.meta else None
    if progress_token is None:
        return None

    async def notify(sent: int, total: int) -> None:
        await session.send_progress_notification(
            progress_token=progress_token, progress=sent, total=total, related_request_id=request_id
        )

    return notify


@mcp.tool()
async def cancel_job(job_id: str, ctx: Context) -> str:
    """Stop streaming a running run_gcode_program() job - returns its state.

    Not gated by acquire_control(): stopping a job should never be harder than
    starting one, same reasoning as emergency_stop(). Only stops *sending further
    lines*; does not stop motion already under way - pair with
    send_realtime_command(cmd="feed_hold") or emergency_stop() for that.
    """
    return _machine(ctx).cancel_job(job_id)


@mcp.tool()
async def move_axis(
    axis: str,
    target: float,
    ctx: Context,
    mode: str = "absolute",
    feed_rate: float | None = None,
) -> str:
    """Move one axis, in mm. `mode` is "absolute" or "relative".

    An absolute `target` is a position in the active work coordinate system (G54-G59,
    G92 and tool offsets apply). A rapid (G0) move if `feed_rate` (mm/min) is omitted,
    otherwise a feed move (G1) at that rate.

    The result doesn't depend on whatever units or distance mode were last left in. Like
    any G-code, it changes them: the controller is in G21 (mm) afterwards, and in G90 or G91.

    With MHS_LIMITS_CONFIG, the resulting *machine* position is checked before anything
    is sent: outside the configured [min, max] for this axis, the move is rejected
    outright. A relative move on a limited axis needs the machine Idle. Nothing moves
    while scaling (G51) or a rotated coordinate system is active. A `feed_rate` above
    the configured max_velocity is clamped down to it rather than rejected. See
    operations.py's docstring ("Per-axis limits").
    """
    await _machine(ctx).move_axis(_caller(ctx), axis, target, mode=mode, feed_rate=feed_rate)
    return "ok"


@mcp.tool()
async def home(ctx: Context, axes: str | None = None) -> str:
    """Run the homing cycle. `axes` (e.g. "X" or "XY") homes only those, if given.

    Selective-axis homing (`$H<axes>`) is a grblHAL extension over plain `$H` and its
    availability depends on the board's homing configuration - not guaranteed on
    every setup.

    Returns once homing has finished: grblHAL answers `$H` only then, so this can take
    minutes on a large or slow machine (up to MHS_HOMING_TIMEOUT_S, default 300). Giving
    up or cancelling this call does NOT stop the machine; only emergency_stop does
    (core: homing can't be interrupted by anything but a reset).
    """
    await _machine(ctx).home(_caller(ctx), axes)
    return "ok"


@mcp.tool()
async def jog(axis: str, distance: float, feed_rate: float, ctx: Context) -> str:
    """Jog one axis by `distance` mm (relative, signed) at `feed_rate` mm/min.

    Uses grblHAL's dedicated jog mode (`$J=`), not a plain G1 move via move_axis:
    interruptible mid-move with send_realtime_command(cmd="jog_cancel") without
    needing a feed hold + reset, and grblHAL treats it as manual motion rather than
    program motion (relevant to some state/override handling that move_axis's G1
    doesn't get).

    Returning "ok" means the jog was *accepted*, not that it has physically
    finished - the machine reports state "Jog" until the move completes. Confirmed
    on hardware: a regular G-code line or `$`-setting write sent immediately after
    this returns can be rejected (error:9, Status_SystemGClock - "G-code locked out
    during alarm or jog state") if it arrives before the state transition back to
    Idle. Check device://{id}/state (or just wait) before issuing one of those right
    after a jog if the distance/feed rate might leave the move still in flight.

    The resulting machine position is checked against MHS_LIMITS_CONFIG before anything
    is sent - outside the configured [min, max] for this axis, the jog is rejected
    outright. On a limited axis the machine has to be Idle, so jogs can't be queued up
    there. `feed_rate` above the
    configured max_velocity is clamped down to it rather than rejected. See
    operations.py's docstring ("Per-axis limits").
    """
    await _machine(ctx).jog(_caller(ctx), axis, distance, feed_rate)
    return "ok"


@mcp.tool()
async def send_realtime_command(cmd: str, ctx: Context) -> str:
    """Send an out-of-band realtime command: one of feed_hold, cycle_start, reset,
    jog_cancel, status. Acts immediately, bypassing the line parser and any queued
    command."""
    await _machine(ctx).send_realtime_command(cmd)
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
    await _machine(ctx).emergency_stop()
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

    Checks first that the controller can reboot on request (`REBOOT` in `$I`'s
    `NEWOPT`, which core only lists when the driver sets `hal.reboot`) and refuses
    without writing anything if not - e.g. grblHAL/Simulator. If `$REBOOT` is refused
    anyway (`error:N`), this still raises rather than claiming success: `$481` has then
    been written but won't take effect until a real reboot or power cycle, and this
    server keeps using whichever push path it was using before. An earlier version
    reported "applied and reconnected" in that case, because it only checked
    `connected` - which had never gone False - rather than waiting for the drop.
    """
    await _machine(ctx).enable_native_auto_report(_caller(ctx), ms)
    return f"$481={ms} applied and reconnected"


def main() -> None:
    global _exit_if_startup_fails
    _exit_if_startup_fails = True
    mcp.run()


if __name__ == "__main__":
    main()

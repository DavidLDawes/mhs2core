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
Both paths feed through the identical GrblLink.on_status hook.

## Per-axis limits (`MHS_LIMITS_CONFIG`)

`MHS_LIMITS_CONFIG`, if set, points at a JSON file giving each axis a position range
and velocity/acceleration ceiling (see `mhs2core/limits.py`) - enforced here, before
anything reaches the controller, independent of grblHAL's own `$20`/`$130`-`$132`
soft-limit machinery. `move_axis`/`jog` reject a target outside an axis's `[min, max]`
outright (nothing is sent); a `feed_rate` above its `max_velocity` is clamped down to
it instead. The range is in *machine* coordinates, in mm: `move_axis` still takes work
coordinates, but works out the machine position, checks that, and sends that same number
(G53). See _motion_words() for what it refuses because it can't be checked.

Rapids (G0) have no `F` word. grblHAL caps them, like every move, at `$110`-`$117` (max
rate) and `$120`-`$127` (acceleration), so the ceilings hold only if those settings are
within them. Startup refuses if one is above its ceiling, as does every reconnect, rather
than rewriting the board's settings unasked; writes to them are clamped, and `$RST`
(back to defaults) is refused. An axis absent from the config is unrestricted;
`MHS_LIMITS_CONFIG` unset means no axis is restricted at all - a warning is logged at
startup either way so that's never silent.

Not covered: positions in raw G-code (`run_gcode_line`, `run_gcode_program`), and
anything already stored on the controller and run from there (`$F=`, macros).
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import secrets
import sys
from pathlib import Path
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field

from mcp.server.fastmcp import Context, FastMCP
from pydantic import AnyUrl

from .grbl_link import GrblCommandError, GrblLink, GrblLinkError, GrblStatus, REALTIME_BYTES
from .limits import LimitExceeded, LimitsConfig
from .ownership import ControlRegistry
from .ports import validate_device_id
from .reference import Action, first_sentence, read_operator_notes, render_reference, signature
from .parsing import (
    parse_alarm_catalog,
    parse_aux_ports,
    parse_bracket_lines,
    parse_coolant_capabilities,
    parse_error_catalog,
    parse_newopt_flags,
    parse_setting_description,
    parse_settings_dump,
    parse_spindles,
    parse_work_frame,
)

logger = logging.getLogger("mhs2core")

DEVICE_ID = os.environ.get("MHS_DEVICE_ID", "pico1")
STATE_URI = f"device://{DEVICE_ID}/state"
STATE_POLL_MS = int(os.environ.get("MHS_STATE_POLL_MS", "250"))
CLAIM_TIMEOUT_S = float(os.environ.get("MHS_CLAIM_TIMEOUT_S", "300"))
CONFIRM_LINE_THRESHOLD = int(os.environ.get("MHS_CONFIRM_LINE_THRESHOLD", "20"))
STARTUP_IDLE_WAIT_S = float(os.environ.get("MHS_STARTUP_IDLE_WAIT_S", "30"))
HOMING_TIMEOUT_S = float(os.environ.get("MHS_HOMING_TIMEOUT_S", "300"))
PROGRAM_DIR = os.environ.get("MHS_PROGRAM_DIR")  # unset: run_gcode_program(file=) disabled
PROGRAM_MAX_BYTES = int(os.environ.get("MHS_PROGRAM_MAX_BYTES", str(10 * 1024 * 1024)))
LIMITS_CONFIG_PATH = os.environ.get("MHS_LIMITS_CONFIG")
OPERATOR_NOTES_PATH = os.environ.get("MHS_OPERATOR_NOTES")  # free text for .../reference
EXPECT_DRIVER = os.environ.get("MHS_EXPECT_DRIVER") or None  # e.g. "RP2350"
IDENTITY_RETRIES = 3

# Who may currently call the motion/reboot-commanding tools - see ownership.py.
_control = ControlRegistry(timeout_s=CLAIM_TIMEOUT_S)

# The tools that call _control.require(), for .../reference to list. A test checks this
# against the tools' code, so it can't drift.
GATED_TOOLS = frozenset({
    "run_gcode_line", "set_setting", "run_gcode_program", "move_axis", "home", "jog",
    "enable_native_auto_report",
})

# Standard grblHAL axis letter order; $100..$107 (steps-per-mm) tell us how many of
# these N_AXIS actually has. See core/CLAUDE.md ("N_AXIS (3-8) and the A_AXIS...W_AXIS
# symbols") and core/config.h.
AXIS_LETTERS = ["X", "Y", "Z", "A", "B", "C", "U", "V"]

# grblHAL's own per-axis setting numbering (core/config.h): $100+i steps-per-mm,
# $110+i max rate, $120+i acceleration, $130+i max travel, for axis index i into
# AXIS_LETTERS above. set_setting() uses these two to know which axis a max-rate or
# acceleration write belongs to, so it can clamp it against MHS_LIMITS_CONFIG - see
# this module's docstring ("Per-axis limits").
MAX_RATE_SETTING_BASE = 110
ACCELERATION_SETTING_BASE = 120
MAX_TRAVEL_SETTING_BASE = 130

# core/settings.h: Setting_SoftLimitsEnable / Setting_HardLimitsEnable /
# Setting_HomingEnable. $21 and $22 are bitfields whose bit 0 is the enable bit.
SETTING_REPORT_INCHES = 13
SETTING_SOFT_LIMITS_ENABLE = 20
SETTING_HARD_LIMITS_ENABLE = 21
SETTING_HOMING_ENABLE = 22

# How core reads a setting id or value (read_float()): a leading number, the rest ignored.
_LEADING_NUMBER_RE = re.compile(r"[+-]?(\d+\.?\d*|\.\d+)")

# Sessions subscribed to each resource URI. Only STATE_URI ever has subscribers in this
# slice. Module-level, like `mcp` itself below: over stdio there is exactly one client
# per server process anyway, but this stays correct if that ever changes (SSE/HTTP,
# proposal §4 uncertainty 5).
_subscribers: dict[str, set] = {}
_poll_task: asyncio.Task | None = None

# The link, for the post-reconnect identity check (GrblLink's connection hook has no
# request context), and why the link was closed if that check failed.
_active_link: GrblLink | None = None
_active_limits = LimitsConfig(axes={})
_identity_error: str | None = None


@dataclass
class AppContext:
    link: GrblLink
    hw_auto_report_active: bool = field(default=False)
    limits: LimitsConfig = field(default_factory=lambda: LimitsConfig(axes={}))


@dataclass
class Job:
    """A run_gcode_program() run - device://{id}/jobs/{job_id}'s backing state."""

    id: str
    lines: list[str]
    state: str = "running"  # running | completed | failed | cancelled
    lines_sent: int = 0
    error: str | None = None


# All jobs ever started, by id. Never pruned in this slice - fine for a bench
# session, not for a long-lived deployment; see PLAN.md.
_jobs: dict[str, Job] = {}


async def _read_auto_report_interval_when_idle(link: GrblLink, timeout: float) -> int:
    """Startup's `$481` read, tolerating a controller that isn't Idle yet.

    grblHAL rejects `$` commands with error:8 unless the controller is Idle
    (core/errors.c), and a server can easily start while the machine is still moving -
    a client restarting it while the planner buffer drains, or a previous script that
    exited mid-move. This used to make the whole server fail to start; now it retries
    for up to `timeout` seconds (MHS_STARTUP_IDLE_WAIT_S, default 30), then fails with a
    message that says why. Any other error is raised immediately, as before.
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    logged = False
    while True:
        try:
            return await link.get_auto_report_interval()
        except GrblCommandError as e:
            if e.reply != "error:8":
                raise
            if loop.time() >= deadline:
                raise GrblLinkError(
                    f"controller still not Idle after {timeout:g}s (startup `$$` kept "
                    "getting error:8) - is a job running or the machine in feed hold?"
                ) from e
            if not logged:
                logger.info("controller not Idle yet (error:8 on startup $$) - waiting for it")
                logged = True
            await asyncio.sleep(0.25)


@asynccontextmanager
async def app_lifespan(server: FastMCP) -> AsyncIterator[AppContext]:
    global _active_link, _active_limits, _identity_error
    validate_device_id(DEVICE_ID)
    port = os.environ.get("MHS_SERIAL_PORT")
    if not port:
        raise RuntimeError(
            "MHS_SERIAL_PORT is not set - point it at the controller's USB serial "
            "port (e.g. COM6, /dev/ttyACM0) before starting mhs2core"
        )
    if LIMITS_CONFIG_PATH:
        with open(LIMITS_CONFIG_PATH) as f:
            limits = LimitsConfig.from_dict(json.load(f))
        logger.info(
            "loaded axis limits from %s: %s", LIMITS_CONFIG_PATH, sorted(limits.axes)
        )
    else:
        limits = LimitsConfig(axes={})
        logger.warning(
            "MHS_LIMITS_CONFIG is not set - no per-axis position/velocity/"
            "acceleration limits are enforced; move_axis/jog/set_setting will "
            "send whatever a caller asks for"
        )
    notes = read_operator_notes(OPERATOR_NOTES_PATH)
    if notes is not None and notes.problem:
        logger.warning("MHS_OPERATOR_NOTES: %s", notes.problem)
    link = GrblLink(
        port,
        on_status=_notify_state_subscribers,
        on_connection_change=_on_connection_change,
    )
    await link.connect()
    if link.resolved is not None:
        logger.info(
            "%s: %s -> %s (USB serial %s)", DEVICE_ID, port, link.resolved.device, link.resolved.usb_serial
        )
    if EXPECT_DRIVER:
        problem = check_driver(parse_bracket_lines(await link.send_command("$I")), EXPECT_DRIVER)
        if problem:
            await link.close()
            raise RuntimeError(f"{DEVICE_ID}: {problem} - refusing to start")
    interval = await _read_auto_report_interval_when_idle(link, STARTUP_IDLE_WAIT_S)
    if limits.axes:
        problem = limits_problem(parse_settings_dump(await link.send_command("$$")), limits)
        if problem:
            await link.close()
            raise RuntimeError(f"{DEVICE_ID}: {problem} - refusing to start")
    # Only now, so the hook for the first connection doesn't repeat the checks above.
    _identity_error = None
    _active_link, _active_limits = link, limits
    app_ctx = AppContext(link=link, hw_auto_report_active=interval > 0, limits=limits)
    if app_ctx.hw_auto_report_active:
        logger.info("$481=%d already set - using grblHAL's own auto-report push", interval)
    try:
        yield app_ctx
    finally:
        global _poll_task
        if _poll_task is not None:
            _poll_task.cancel()
            _poll_task = None
        _active_link = None
        await link.close()


_exit_if_startup_fails = False  # set by main(): only a server process may be ended


@asynccontextmanager
async def _lifespan(server: FastMCP) -> AsyncIterator[AppContext]:
    """app_lifespan(), ending the process if startup fails. Raising isn't enough: by then
    the SDK has a thread blocked reading stdin, so the process stayed alive for as long as
    the client kept the pipe open, with the reason never shown."""
    startup = app_lifespan(server)
    try:
        app_ctx = await startup.__aenter__()
    except Exception as e:
        logger.error("startup failed: %s", e)
        if _exit_if_startup_fails:
            sys.stderr.flush()
            os._exit(1)
        raise
    try:
        yield app_ctx
    finally:
        await startup.__aexit__(None, None, None)


def limits_problem(settings: dict[int, str], limits: LimitsConfig) -> str | None:
    """None if the controller's settings let MHS_LIMITS_CONFIG hold, otherwise what doesn't.
    grblHAL itself caps every move, rapids included, at `$110+`/`$120+`; so those have to be
    at or below the ceilings, and mhs2core won't rewrite the board's settings on its own.
    `$13` has to be off because positions are reported, and compared, in mm. Pure."""
    problems = []
    for axis, configured in limits.axes.items():
        if axis not in AXIS_LETTERS:
            continue
        index = AXIS_LETTERS.index(axis)
        for base, ceiling in (
            (MAX_RATE_SETTING_BASE, configured.max_velocity),
            (ACCELERATION_SETTING_BASE, configured.max_acceleration),
        ):
            value = _setting_float(settings, base + index)
            if value is not None and value > ceiling:
                problems.append(f"${base + index}={value:g} is above {axis}'s ceiling of {ceiling:g}")
    if limits.axes and _setting_float(settings, SETTING_REPORT_INCHES):
        problems.append("$13 is on, so positions are reported in inches")
    if not problems:
        return None
    return (
        f"the controller's settings don't fit MHS_LIMITS_CONFIG: {'; '.join(problems)}. Change them on "
        "the controller (for example with set_setting, starting mhs2core once without "
        "MHS_LIMITS_CONFIG) or change the config"
    )


def check_driver(info_tags: dict[str, str], expected: str) -> str | None:
    """None if `$I`'s `[DRIVER:...]` names the expected MCU (e.g. "RP2350" matches
    "RP2350@150MHz", case-insensitively), otherwise what's wrong. Pure; unit-tested."""
    driver = info_tags.get("DRIVER")
    if not driver:
        return f"$I reports no DRIVER, expected {expected!r}"
    if driver.split("@")[0].strip().upper() != expected.strip().upper():
        return f"board reports DRIVER {driver!r}, expected {expected!r} (wrong image, or the wrong board?)"
    return None


async def _verify_after_reconnect(link: GrblLink, limits: LimitsConfig) -> None:
    """After a reconnect, repeat startup's checks: a board that was re-flashed comes back
    through exactly this path, possibly with default settings. If one fails, close the
    link (it will not reconnect) and record why, so .../state reports it and nothing is
    sent to it."""
    problem = await _driver_problem(link) if EXPECT_DRIVER else None
    if problem is None and limits.axes:
        problem = await _limits_problem_when_idle(link, limits)
    if problem:
        global _identity_error
        _identity_error = f"{problem} - link closed after reconnect"
        logger.error("%s: %s", DEVICE_ID, _identity_error)
        await link.close()
        await _notify_state_subscribers(GrblStatus(state="Disconnected"))


async def _limits_problem_when_idle(link: GrblLink, limits: LimitsConfig) -> str | None:
    """limits_problem() on a link that just reconnected. grblHAL refuses `$$` while moving;
    then this waits, however long that takes, rather than closing the link and with it the
    only way to send an emergency stop."""
    while link.connected:
        try:
            return limits_problem(parse_settings_dump(await link.send_command("$$")), limits)
        except (GrblCommandError, GrblLinkError) as e:
            logger.info("can't check the controller's settings against MHS_LIMITS_CONFIG yet: %s", e)
            await asyncio.sleep(1)
    return None  # dropped again; the next reconnect checks again


async def _driver_problem(link: GrblLink) -> str | None:
    for attempt in range(IDENTITY_RETRIES):
        try:
            info = parse_bracket_lines(await link.send_command("$I"))
            break
        except (GrblCommandError, GrblLinkError):
            if attempt == IDENTITY_RETRIES - 1 or not link.connected:
                return None  # dropped again; the next reconnect checks again
            await asyncio.sleep(0.5)
    return check_driver(info, EXPECT_DRIVER)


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
        if _active_link is not None and (EXPECT_DRIVER or _active_limits.axes):
            asyncio.create_task(_verify_after_reconnect(_active_link, _active_limits))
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


async def _run_job(job: Job, link: GrblLink, session, progress_token, request_id) -> None:
    """Stream a job's lines one at a time, in the background - run_gcode_program()
    starts this as a task and returns immediately rather than awaiting it (a real
    program can run for hours; an MCP tool call isn't meant to sit open that long).

    `session`/`progress_token`/`request_id` are captured from the *original* tool
    call's Context before it returns - Context.report_progress() reads exactly
    these three off the live request context, so calling session.send_progress_
    notification() with them directly from here, after that request has already
    completed, reaches the same client the same way. If the client's gone
    (disconnected, or never asked for progress - progress_token is None then), that
    only stops notifications; the job itself keeps streaming.

    The lines were already checked against MHS_LIMITS_CONFIG by run_gcode_program().
    Whatever goes wrong here ends the job as "failed": nobody awaits this task, so an
    exception that got out would leave the job "running" forever.
    """
    for line in job.lines:
        if job.state == "cancelled":
            return
        try:
            await link.send_command(line)
        except Exception as e:
            job.state = "failed"
            job.error = str(e)
            return
        job.lines_sent += 1
        if progress_token is not None:
            try:
                await session.send_progress_notification(
                    progress_token=progress_token,
                    progress=job.lines_sent,
                    total=len(job.lines),
                    related_request_id=request_id,
                )
            except Exception:
                progress_token = None  # client's gone; stop trying, keep streaming
    job.state = "completed"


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


def _limits(ctx: Context) -> LimitsConfig:
    return ctx.request_context.lifespan_context.limits


def _mm(value: float) -> float:
    """Rounded to what goes on the wire, so what is checked is exactly what is sent."""
    return round(float(value), 4)


def _word(axis: str, value: float) -> str:
    """An axis word in plain decimals: core doesn't read exponents (`X1e-05`)."""
    return f"{axis}{_mm(value):.4f}"


async def _motion_words(link: GrblLink, limits: LimitsConfig, axis: str, value: float, relative: bool) -> str:
    """The words that move `axis` to (or by) `value` mm, whatever units, distance mode or
    work offset are active, having checked the result against MHS_LIMITS_CONFIG.

    For an axis with limits, this works out the target in machine coordinates, checks it
    and sends that same number with G53. So a wrong idea of the offset, or one changed a
    moment later, can't take the machine out of range.
    """
    if not limits.axes:
        return f"G21 {'G91' if relative else 'G90'} {_word(axis, value)}"
    frame = parse_work_frame(await link.send_command("$G"), await link.send_command("$#"))
    if frame.scaling:
        raise ValueError("G51 scaling is active, so the limits can't be checked - cancel it with G50")
    if frame.rotation:  # moves other axes than the one named
        raise ValueError("the active coordinate system is rotated, so the limits can't be checked")
    if axis not in limits.axes:
        return f"G21 {'G91' if relative else 'G90'} {_word(axis, value)}"
    index = AXIS_LETTERS.index(axis)
    if relative:
        start = await _position_at_rest(link)
    else:
        start = frame.offsets
    if index >= len(start):
        raise ValueError(f"no current position or offset available for axis {axis!r}; cannot check its limits")
    target = _mm(start[index] + value)
    limits.check_position(axis, target)
    return f"G21 G90 G53 {_word(axis, target)}"


async def _position_at_rest(link: GrblLink) -> list[float]:
    """Where a relative move would start from. That is the end of the last queued move, which
    grblHAL doesn't report: while moving it only reports the position right now. So the
    machine has to be Idle, and G4 P0 makes sure nothing accepted is still about to start."""
    status = await link.request_status()
    if status.state == "Idle":
        await link.send_command("G4 P0")
        status = await link.request_status()
    if status.state != "Idle":
        raise ValueError(
            f"the machine is in state {status.state}, not Idle, so where a relative move would end can't "
            "be checked against the configured limits - wait for Idle, or use an absolute target"
        )
    if status.machine_position is None:
        raise ValueError("the controller reports no machine position ($10); cannot check a relative move")
    return status.machine_position


def _axis_for_setting(base: int, setting_id: int) -> str | None:
    """Which axis letter a per-axis `$`-setting belongs to, given its numbering
    base (MAX_RATE_SETTING_BASE or ACCELERATION_SETTING_BASE) - or None if
    `setting_id` isn't one of those settings at all."""
    index = setting_id - base
    if 0 <= index < len(AXIS_LETTERS):
        return AXIS_LETTERS[index]
    return None


def _clamp_setting_line(line: str, limits: LimitsConfig) -> str:
    """If `line` is a `$<n>=<value>` write to a per-axis max-rate ($110-$117) or
    acceleration ($120-$127) setting with a configured ceiling, return the line
    with its value clamped down to that ceiling; otherwise return `line` unchanged.
    Raises LimitExceeded for the `$` commands that would undo the limits another way.

    Shared by every path that can put a raw line on the wire - run_gcode_line(),
    run_gcode_program(), and set_setting() itself - so MHS_LIMITS_CONFIG's velocity/
    acceleration ceiling can't be bypassed just by writing the setting as a plain
    G-code-style line instead of going through set_setting()'s structured form.

    Reads the line the way core does (system_execute_line(), read_float()): spaces before
    the `=` don't count, and anything after a leading number is ignored. An exact match on
    `$110=<number>` let `$ 110=9999` and `$110=9999;x` through (PLAN.md item 31).
    """
    name, equals, value = line.strip().partition("=")
    if not limits.axes or not equals or not name.startswith("$"):
        return line
    name = name[1:].replace(" ", "").upper()
    if name == "RST" and not value.startswith("#"):  # `$RST=#` only clears offsets
        raise LimitExceeded(
            "$RST would put the controller's settings back to defaults, which may be above "
            "MHS_LIMITS_CONFIG's ceilings - refused while limits are configured"
        )
    number, setting = _LEADING_NUMBER_RE.match(value.lstrip()), _LEADING_NUMBER_RE.match(name)
    if number is None or setting is None or not float(setting[0]).is_integer():
        return line  # let the controller's own parser reject it
    setting_id, wanted = int(float(setting[0])), float(number[0])
    if setting_id == SETTING_REPORT_INCHES and wanted:
        raise LimitExceeded(
            "$13 would make the controller report positions in inches, and MHS_LIMITS_CONFIG is "
            "checked in mm - refused while limits are configured"
        )
    axis = _axis_for_setting(MAX_RATE_SETTING_BASE, setting_id)
    clamp = limits.clamp_velocity
    if axis is None:
        axis = _axis_for_setting(ACCELERATION_SETTING_BASE, setting_id)
        clamp = limits.clamp_acceleration
    if axis is None or axis not in limits.axes:
        return line  # not a per-axis rate/accel setting, or no ceiling configured for it
    return f"${setting_id}={clamp(axis, wanted)}"


def _check_device(device_id: str) -> None:
    if device_id != DEVICE_ID:
        raise ValueError(f"unknown device {device_id!r}; this server answers to {DEVICE_ID!r}")


# --------------------------------------------------------------------------- resources

@mcp.resource("device://{device_id}/info")
async def get_info(device_id: str, ctx: Context) -> dict:
    """Identity: firmware/driver version and build options, from `$I`."""
    _check_device(device_id)
    link = _link(ctx)
    info = parse_bracket_lines(await link.send_command("$I"))
    info["connection"] = _connection_info(link)
    return info


def _connection_info(link: GrblLink) -> dict:
    """Which physical board this server is on: the configured selector, the port it
    resolved to, and the board's USB serial (the chip's unique ID)."""
    resolved = link.resolved
    return {
        "device_id": DEVICE_ID,
        "selector": link.port,
        "port": resolved.device if resolved else None,
        "usb_serial": resolved.usb_serial if resolved else None,
        "expect_driver": EXPECT_DRIVER,
    }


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
    generated from those same facts, never hand-written - see _describe_machine().
    """
    _check_device(device_id)
    return await _read_capabilities(device_id, ctx)


async def _read_capabilities(device_id: str, ctx: Context) -> dict:
    link = _link(ctx)
    settings = parse_settings_dump(await link.send_command("$$"))
    aux_ports = parse_aux_ports(await link.send_command("$PINS"))
    spindles = parse_spindles(await link.send_command("$SPINDLESH"))
    info_tags = parse_bracket_lines(await link.send_command("$I"))
    return _build_capabilities(
        device_id, settings, aux_ports, spindles, info_tags, _limits(ctx), connection=_connection_info(link)
    )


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
    caps = await _read_capabilities(device_id, ctx)
    resources = [
        (t.uriTemplate.replace("{device_id}", device_id), first_sentence(t.description))
        for t in await mcp.list_resource_templates()
    ]
    actions = [
        Action(signature(t.name, t.inputSchema), first_sentence(t.description), t.name in GATED_TOOLS)
        for t in await mcp.list_tools()
    ]
    return render_reference(caps, resources, actions, read_operator_notes(OPERATOR_NOTES_PATH))


def _setting_float(settings: dict[int, str], n: int) -> float | None:
    try:
        return float(settings[n])
    except (KeyError, ValueError):
        return None


def _setting_bit0(settings: dict[int, str], n: int) -> bool | None:
    """Bit 0 of an integer setting - the enable bit of `$21` (hard limits) and `$22`
    (homing), both bitfields in grblHAL (core/settings.c); `$20` is a plain bool,
    which reads the same way."""
    value = _setting_float(settings, n)
    return None if value is None else bool(int(value) & 1)


def _build_capabilities(
    device_id: str,
    settings: dict[int, str],
    aux_ports: dict[str, list[dict]],
    spindles: list[dict],
    info_tags: dict[str, str],
    limits: LimitsConfig,
    connection: dict | None = None,
) -> dict:
    """get_capabilities()'s result from already-read controller output - pure, so it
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
                "max_travel": _setting_float(settings, MAX_TRAVEL_SETTING_BASE + i),
                "max_rate": _setting_float(settings, MAX_RATE_SETTING_BASE + i),
                "acceleration": _setting_float(settings, ACCELERATION_SETTING_BASE + i),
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
            "homing_enabled": _setting_bit0(settings, SETTING_HOMING_ENABLE),
            "hard_limits_enabled": _setting_bit0(settings, SETTING_HARD_LIMITS_ENABLE),
            "soft_limits_enabled": _setting_bit0(settings, SETTING_SOFT_LIMITS_ENABLE),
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


@mcp.resource("device://{device_id}/alarms")
async def get_alarms(device_id: str, ctx: Context) -> dict:
    """Alarm code catalog this firmware build supports, from `$EA` - `{code: description}`."""
    _check_device(device_id)
    catalog = parse_alarm_catalog(await _link(ctx).send_command("$EA"))
    return {str(code): description for code, description in sorted(catalog.items())}


@mcp.resource("device://{device_id}/errors")
async def get_errors(device_id: str, ctx: Context) -> dict:
    """Error/status code catalog this firmware build supports, from `$EE` -
    `{code: description}`. Code 0 ("ok") has an empty description on the wire."""
    _check_device(device_id)
    catalog = parse_error_catalog(await _link(ctx).send_command("$EE"))
    return {str(code): description for code, description in sorted(catalog.items())}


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
    return await _read_state(_link(ctx))


async def _read_state(link: GrblLink, timeout: float = 3.0) -> dict:
    """get_state()'s body, taking the link directly so it can be unit-tested against
    a fake transport."""
    if not link.connected:
        state = {"state": "Disconnected", "machine_position": None, "fields": {}}
        if _identity_error:
            state["error"] = _identity_error
        return state
    try:
        status = await link.request_status(timeout=timeout)
    except GrblLinkError as e:
        if not link.connected:  # the link dropped while this request was waiting
            return {"state": "Disconnected", "machine_position": None, "fields": {}}
        return {"state": "Unresponsive", "machine_position": None, "fields": {}, "error": str(e)}
    return {
        "state": status.state,
        "machine_position": status.machine_position,
        "fields": status.fields,
    }


@mcp.resource("device://{device_id}/jobs/{job_id}")
async def get_job(device_id: str, job_id: str, ctx: Context) -> dict:
    """Status of a run_gcode_program() run: state, progress, and the error if it
    failed. Does not itself change as the job runs - re-read it, or use
    run_gcode_program's progressToken for push updates while connected."""
    _check_device(device_id)
    job = _jobs.get(job_id)
    if job is None:
        raise ValueError(f"no such job {job_id!r}")
    return {
        "job_id": job.id,
        "state": job.state,
        "lines_total": len(job.lines),
        "lines_sent": job.lines_sent,
        "error": job.error,
    }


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
    return _control.acquire(ctx.request_context.session, secrets.token_hex(8))


@mcp.tool()
async def release_control(ctx: Context) -> str:
    """Release this session's claim from acquire_control(), if it holds one.
    Harmless (not an error) if this session doesn't currently hold it - a session
    can't release someone else's claim this way."""
    return "released" if _control.release(ctx.request_context.session) else "not held by this session"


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
    _control.require(ctx.request_context.session)
    line = _clamp_setting_line(line, _limits(ctx))
    await _link(ctx).send_command(line)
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
    rejected - see this module's docstring ("Per-axis limits") for why: it's what
    keeps a rapid (G0) move, which has no F word of its own for move_axis()/jog() to
    clamp, within the same ceiling.
    """
    _control.require(ctx.request_context.session)
    line = _clamp_setting_line(f"${setting_id}={value}", _limits(ctx))
    await _link(ctx).send_command(line)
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
    _control.require(ctx.request_context.session)
    if (program is None) == (file is None):
        raise ValueError("give exactly one of `program` (text) or `file` (a name in MHS_PROGRAM_DIR)")
    if file is not None:
        program = _read_program_file(file, PROGRAM_DIR, PROGRAM_MAX_BYTES)
    lines = [line for line in program.splitlines() if line.strip()]
    if not lines:
        raise ValueError("program has no non-blank lines")
    # All of it before any of it is sent: a refused line must not stop a program halfway.
    lines = [_clamp_setting_line(line, _limits(ctx)) for line in lines]
    if len(lines) > CONFIRM_LINE_THRESHOLD and not confirm:
        return {
            "status": "confirmation_required",
            "file": file,
            "lines": len(lines),
            "preview_head": lines[:3],
            "preview_tail": lines[-3:] if len(lines) > 6 else [],
            "message": (
                f"{len(lines)} lines, over the {CONFIRM_LINE_THRESHOLD}-line confirmation "
                "threshold. Call run_gcode_program again with confirm=True to run it - "
                "nothing has been sent to the controller yet."
            ),
        }
    job = Job(id=secrets.token_hex(8), lines=lines)
    _jobs[job.id] = job
    request_context = ctx.request_context
    progress_token = request_context.meta.progressToken if request_context.meta else None
    asyncio.create_task(
        _run_job(job, _link(ctx), request_context.session, progress_token, ctx.request_id)
    )
    return {"job_id": job.id, "file": file, "lines": len(lines), "status": "started"}


def _read_program_file(name: str, root: str | None, max_bytes: int) -> str:
    """run_gcode_program(file=...)'s read, confined to `root` (MHS_PROGRAM_DIR).

    The tool is driven by an agent, so without the confinement it would be a way to
    read any file on this PC. Resolving both paths (following symlinks) and requiring
    the result to sit under the root rejects `..`, absolute paths elsewhere, and
    symlinks that point out. Refuses rather than truncates an oversized file.
    """
    if not root:
        raise ValueError("file= is disabled - set MHS_PROGRAM_DIR to the directory programs may be read from")
    base = Path(root).resolve(strict=True)
    try:
        path = (base / name).resolve(strict=True)
    except FileNotFoundError:
        raise ValueError(f"no such program file {name!r} in MHS_PROGRAM_DIR") from None
    if not path.is_relative_to(base):
        raise ValueError(f"{name!r} resolves outside MHS_PROGRAM_DIR - refused")
    if not path.is_file():
        raise ValueError(f"{name!r} is not a regular file")
    size = path.stat().st_size
    if size > max_bytes:
        raise ValueError(f"{name!r} is {size} bytes, over MHS_PROGRAM_MAX_BYTES ({max_bytes})")
    try:
        return path.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        raise ValueError(f"{name!r} is not UTF-8/ASCII text - not a G-code file?") from None


@mcp.tool()
async def cancel_job(job_id: str, ctx: Context) -> str:
    """Stop streaming a running run_gcode_program() job - returns its state.

    Not gated by acquire_control(): stopping a job should never be harder than
    starting one, same reasoning as emergency_stop(). Only stops *sending further
    lines*; does not stop motion already under way - pair with
    send_realtime_command(cmd="feed_hold") or emergency_stop() for that.
    """
    job = _jobs.get(job_id)
    if job is None:
        raise ValueError(f"no such job {job_id!r}")
    if job.state == "running":
        job.state = "cancelled"
    return job.state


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
    the configured max_velocity is clamped down to it rather than rejected. See this
    module's docstring ("Per-axis limits").
    """
    _control.require(ctx.request_context.session)
    axis = axis.upper()
    if axis not in AXIS_LETTERS:
        raise ValueError(f"unknown axis {axis!r}; expected one of {AXIS_LETTERS}")
    if mode not in ("absolute", "relative"):
        raise ValueError('mode must be "absolute" or "relative"')
    link = _link(ctx)
    limits = _limits(ctx)
    words = await _motion_words(link, limits, axis, target, relative=mode == "relative")
    if feed_rate is None:
        line = f"G0 {words}"
    else:
        line = f"G1 {words} {_word('F', limits.clamp_velocity(axis, feed_rate))}"
    await link.send_command(line)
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
    _control.require(ctx.request_context.session)
    line = "$H" if axes is None else f"$H{axes.upper()}"
    await _link(ctx).send_command(line, timeout=HOMING_TIMEOUT_S)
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
    configured max_velocity is clamped down to it rather than rejected. See this
    module's docstring ("Per-axis limits").
    """
    _control.require(ctx.request_context.session)
    axis = axis.upper()
    if axis not in AXIS_LETTERS:
        raise ValueError(f"unknown axis {axis!r}; expected one of {AXIS_LETTERS}")
    link = _link(ctx)
    limits = _limits(ctx)
    words = await _motion_words(link, limits, axis, distance, relative=True)
    await link.send_command(f"$J={words} {_word('F', limits.clamp_velocity(axis, feed_rate))}")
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

    Checks first that the controller can reboot on request (`REBOOT` in `$I`'s
    `NEWOPT`, which core only lists when the driver sets `hal.reboot`) and refuses
    without writing anything if not - e.g. grblHAL/Simulator. If `$REBOOT` is refused
    anyway (`error:N`), this still raises rather than claiming success: `$481` has then
    been written but won't take effect until a real reboot or power cycle, and this
    server keeps using whichever push path it was using before. An earlier version
    reported "applied and reconnected" in that case, because it only checked
    `connected` - which had never gone False - rather than waiting for the drop.
    """
    _control.require(ctx.request_context.session)
    app_ctx = ctx.request_context.lifespan_context
    link = app_ctx.link
    info_tags = parse_bracket_lines(await link.send_command("$I"))
    if "REBOOT" not in parse_newopt_flags(info_tags):
        raise RuntimeError(
            "this controller can't reboot on request (no REBOOT in $I's NEWOPT), so a "
            "$481 change couldn't take effect - nothing was written"
        )
    await link.set_auto_report_interval(ms)
    try:
        await link.reboot()  # returns only once the disconnect has actually been seen
    except GrblCommandError as e:
        raise RuntimeError(
            f"$481={ms} was written, but the controller rejected $REBOOT ({e.reply}) - "
            "it will only take effect after a real reboot or power cycle"
        ) from e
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
    global _exit_if_startup_fails
    _exit_if_startup_fails = True
    mcp.run()


if __name__ == "__main__":
    main()

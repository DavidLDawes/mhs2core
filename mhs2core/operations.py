"""Everything mhs2core will do to its controller, with the safeguards built in.

`Machine` is one controller plus the rules for using it: who may command it
(`ownership.py`), the per-axis limits, the confirmation step for long programs, and the
checks at startup and after every reconnect. A front end (server.py, for MCP) turns its
own kind of request into a `Machine` call and does nothing else to the controller, so a
second front end can't miss a check the first one makes. That is how item 18's bug
happened: one of two paths to the same setting had no clamp.

Rules that keep it that way:

- Nothing here may import MCP, or anything else that belongs to one front end.
- A front end never touches the link. `Machine` keeps it private; if something is
  missing, add an operation here.
- An operation that commands motion or changes the controller is marked `@gated` and
  takes `caller` first: any object that stays the same for one client, compared by
  identity (for MCP, the session). Stopping and reading are never gated.

Still one grblHAL controller per process, and grblHAL-shaped on purpose: this is a second
way in to the same device, not an abstraction over kinds of device (PLAN.md, "Device
abstraction").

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

## Status updates

`on_state` is called with every status report. grblHAL can push those itself
(`$481`, Setting_AutoReportInterval), and that is used whenever it's already on. It only
takes effect after a real reboot (confirmed on hardware), so it's never turned on as a
side effect: otherwise watch_state(True) polls `?` instead. Both arrive the same way.
"""

from __future__ import annotations

import asyncio
import functools
import json
import logging
import math
import os
import re
import secrets
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from pathlib import Path

from .capabilities import (
    ACCELERATION_SETTING_BASE,
    AXIS_LETTERS,
    MAX_RATE_SETTING_BASE,
    SETTING_REPORT_INCHES,
    build_capabilities,
    setting_float,
)
from .grbl_link import GrblCommandError, GrblLink, GrblLinkError, GrblStatus, REALTIME_BYTES
from .limits import LimitExceeded, LimitsConfig
from .ownership import ControlRegistry
from .parsing import (
    parse_alarm_catalog,
    parse_aux_ports,
    parse_bracket_lines,
    parse_error_catalog,
    parse_newopt_flags,
    parse_setting_description,
    parse_settings_dump,
    parse_spindles,
    parse_work_frame,
)
from .ports import validate_device_id
from .reference import Action, read_operator_notes, render_reference

logger = logging.getLogger("mhs2core")

IDENTITY_RETRIES = 3

# How core reads a setting id or value (read_float()): a leading number, the rest ignored.
_LEADING_NUMBER_RE = re.compile(r"[+-]?(\d+\.?\d*|\.\d+)")


@dataclass(frozen=True)
class Config:
    """One controller's configuration. from_env() is what every front end should use."""

    serial_port: str | None = None
    device_id: str = "pico1"
    expect_driver: str | None = None  # e.g. "RP2350"
    limits_path: str | None = None
    operator_notes_path: str | None = None  # free text for the reference document
    program_dir: str | None = None  # unset: run_gcode_program(file=) disabled
    program_max_bytes: int = 10 * 1024 * 1024
    confirm_line_threshold: int = 20
    claim_timeout_s: float = 300.0
    state_poll_ms: int = 250
    startup_idle_wait_s: float = 30.0
    homing_timeout_s: float = 300.0

    @classmethod
    def from_env(cls, env: Mapping[str, str] = os.environ) -> Config:
        return cls(
            serial_port=env.get("MHS_SERIAL_PORT"),
            device_id=env.get("MHS_DEVICE_ID", cls.device_id),
            expect_driver=env.get("MHS_EXPECT_DRIVER") or None,
            limits_path=env.get("MHS_LIMITS_CONFIG"),
            operator_notes_path=env.get("MHS_OPERATOR_NOTES"),
            program_dir=env.get("MHS_PROGRAM_DIR"),
            program_max_bytes=int(env.get("MHS_PROGRAM_MAX_BYTES", cls.program_max_bytes)),
            confirm_line_threshold=int(env.get("MHS_CONFIRM_LINE_THRESHOLD", cls.confirm_line_threshold)),
            claim_timeout_s=float(env.get("MHS_CLAIM_TIMEOUT_S", cls.claim_timeout_s)),
            state_poll_ms=int(env.get("MHS_STATE_POLL_MS", cls.state_poll_ms)),
            startup_idle_wait_s=float(env.get("MHS_STARTUP_IDLE_WAIT_S", cls.startup_idle_wait_s)),
            homing_timeout_s=float(env.get("MHS_HOMING_TIMEOUT_S", cls.homing_timeout_s)),
        )


@dataclass
class Job:
    """A run_gcode_program() run."""

    id: str
    lines: list[str]
    state: str = "running"  # running | completed | failed | cancelled
    lines_sent: int = 0
    error: str | None = None


_gated: set[str] = set()


def gated(operation):
    """Mark a Machine operation as needing control: refused while another caller holds the
    claim. Also what fills GATED_OPERATIONS, so the reference document can't list it wrong."""
    _gated.add(operation.__name__)

    @functools.wraps(operation)
    async def checked(self: Machine, caller: object, *args, **kwargs):
        self._control.require(caller)
        return await operation(self, caller, *args, **kwargs)

    return checked


class Machine:
    def __init__(self, config: Config, on_state: Callable[[GrblStatus], Awaitable[None]] | None = None):
        self.config = config
        self.limits = LimitsConfig(axes={})
        self._on_state = on_state
        self._link: GrblLink | None = None
        self._control = ControlRegistry(timeout_s=config.claim_timeout_s)
        self._started = False  # startup's checks have passed
        self._closed_because: str | None = None  # a check failed after a reconnect
        self._native_reports = False  # grblHAL pushes status itself ($481)
        self._state_wanted = False
        self._poll_task: asyncio.Task | None = None
        # All jobs ever started, by id. Never pruned - fine for a bench session, not for
        # a long-lived deployment; see PLAN.md.
        self._jobs: dict[str, Job] = {}
        self._tasks: set[asyncio.Task] = set()  # asyncio itself only keeps weak references

    # ------------------------------------------------------------------ lifecycle

    async def start(self) -> None:
        """Connect, and refuse (raising, with the link closed) if this isn't the expected
        board or its settings don't fit the limits."""
        config = self.config
        validate_device_id(config.device_id)
        if not config.serial_port:
            raise RuntimeError(
                "MHS_SERIAL_PORT is not set - point it at the controller's USB serial "
                "port (e.g. COM6, /dev/ttyACM0) before starting mhs2core"
            )
        if config.limits_path:
            with open(config.limits_path) as f:
                self.limits = LimitsConfig.from_dict(json.load(f))
            logger.info("loaded axis limits from %s: %s", config.limits_path, sorted(self.limits.axes))
        else:
            logger.warning(
                "MHS_LIMITS_CONFIG is not set - no per-axis position/velocity/"
                "acceleration limits are enforced; move_axis/jog/set_setting will "
                "send whatever a caller asks for"
            )
        notes = read_operator_notes(config.operator_notes_path)
        if notes is not None and notes.problem:
            logger.warning("MHS_OPERATOR_NOTES: %s", notes.problem)
        self._link = GrblLink(
            config.serial_port,
            on_status=self._report_state,
            on_connection_change=self._on_connection_change,
        )
        await self._link.connect()
        try:
            await self._check_at_startup(self._link)
        except BaseException:
            await self._link.close()
            raise
        self._started = True

    async def _check_at_startup(self, link: GrblLink) -> None:
        config = self.config
        if link.resolved is not None:
            logger.info(
                "%s: %s -> %s (USB serial %s)",
                config.device_id, config.serial_port, link.resolved.device, link.resolved.usb_serial,
            )
        if config.expect_driver:
            problem = check_driver(parse_bracket_lines(await link.send_command("$I")), config.expect_driver)
            if problem:
                raise RuntimeError(f"{config.device_id}: {problem} - refusing to start")
        interval = await _read_auto_report_interval_when_idle(link, config.startup_idle_wait_s)
        if self.limits.axes:
            problem = limits_problem(parse_settings_dump(await link.send_command("$$")), self.limits)
            if problem:
                raise RuntimeError(f"{config.device_id}: {problem} - refusing to start")
        self._native_reports = interval > 0
        if self._native_reports:
            logger.info("$481=%d already set - using grblHAL's own auto-report push", interval)

    async def close(self) -> None:
        self._started = False
        self.watch_state(False)
        if self._link is not None:
            await self._link.close()

    def _spawn(self, coroutine) -> asyncio.Task:
        task = asyncio.create_task(coroutine)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    async def _on_connection_change(self, connected: bool) -> None:
        """GrblLink.on_connection_change hook.

        A reconnect needs no fresh status sent from here: polling, or grblHAL's own push,
        resumes by itself. A disconnect is reported as a state of its own, so a watcher
        doesn't just see nothing and wonder why.
        """
        if connected:
            logger.info("reconnected to %s", self.config.device_id)
            # Not for the first connection: start() is about to make the same checks.
            if self._started and (self.config.expect_driver or self.limits.axes):
                self._spawn(self._verify_after_reconnect())
        else:
            logger.warning("disconnected from %s", self.config.device_id)
            await self._report_state(GrblStatus(state="Disconnected"))

    async def _verify_after_reconnect(self) -> None:
        """After a reconnect, repeat startup's checks: a board that was re-flashed comes back
        through exactly this path, possibly with default settings. If one fails, close the
        link (it will not reconnect) and record why, so state() reports it and nothing is
        sent to it."""
        link, expected = self._link, self.config.expect_driver
        problem = await _driver_problem(link, expected) if expected else None
        if problem is None and self.limits.axes:
            problem = await _limits_problem_when_idle(link, self.limits)
        if problem:
            self._closed_because = f"{problem} - link closed after reconnect"
            logger.error("%s: %s", self.config.device_id, self._closed_because)
            await link.close()
            await self._report_state(GrblStatus(state="Disconnected"))

    # ------------------------------------------------------------- status updates

    async def _report_state(self, status: GrblStatus) -> None:
        if self._on_state is not None:
            await self._on_state(status)

    def watch_state(self, wanted: bool) -> None:
        """Whether anyone needs on_state called on changes; see this module's docstring."""
        self._state_wanted = wanted
        self._update_polling()

    def _update_polling(self) -> None:
        if self._state_wanted and not self._native_reports:
            if self._poll_task is None or self._poll_task.done():
                self._poll_task = asyncio.create_task(self._poll_state())
        elif self._poll_task is not None:
            self._poll_task.cancel()
            self._poll_task = None

    async def _poll_state(self) -> None:
        while True:
            try:
                await self._link.request_status()  # the reply reaches on_state like a push
            except Exception as e:
                logger.warning("state poll failed: %s", e)
            await asyncio.sleep(self.config.state_poll_ms / 1000)

    # -------------------------------------------------------------------- reading

    async def info(self) -> dict:
        info = parse_bracket_lines(await self._link.send_command("$I"))
        info["connection"] = self._connection_info()
        return info

    def _connection_info(self) -> dict:
        """Which physical board this is: the configured selector, the port it resolved
        to, and the board's USB serial (the chip's unique ID)."""
        resolved = self._link.resolved
        return {
            "device_id": self.config.device_id,
            "selector": self._link.port,
            "port": resolved.device if resolved else None,
            "usb_serial": resolved.usb_serial if resolved else None,
            "expect_driver": self.config.expect_driver,
        }

    async def capabilities(self) -> dict:
        link = self._link
        settings = parse_settings_dump(await link.send_command("$$"))
        aux_ports = parse_aux_ports(await link.send_command("$PINS"))
        spindles = parse_spindles(await link.send_command("$SPINDLESH"))
        info_tags = parse_bracket_lines(await link.send_command("$I"))
        return build_capabilities(
            self.config.device_id, settings, aux_ports, spindles, info_tags, self.limits,
            connection=self._connection_info(),
        )

    async def reference(self, resources: list[tuple[str, str]], actions: list[Action]) -> str:
        """The reference document. Its lists of what can be read and done come from the
        front end, which is what names them."""
        notes = read_operator_notes(self.config.operator_notes_path)
        return render_reference(await self.capabilities(), resources, actions, notes)

    async def settings(self) -> dict[str, str]:
        settings = parse_settings_dump(await self._link.send_command("$$"))
        return {str(n): v for n, v in sorted(settings.items())}

    async def setting_description(self, n: int) -> str:
        description = parse_setting_description(await self._link.send_command(f"$SED={n}"))
        if description is None:
            raise ValueError(f"no description returned for setting {n}")
        return description

    async def alarms(self) -> dict[str, str]:
        catalog = parse_alarm_catalog(await self._link.send_command("$EA"))
        return {str(code): description for code, description in sorted(catalog.items())}

    async def errors(self) -> dict[str, str]:
        catalog = parse_error_catalog(await self._link.send_command("$EE"))
        return {str(code): description for code, description in sorted(catalog.items())}

    async def state(self, timeout: float = 3.0) -> dict:
        """Never raises for a missing answer: "Disconnected" means the link is down,
        "Unresponsive" that it's up but no report came back in time. Neither says what the
        machine is doing."""
        link = self._link
        if not link.connected:
            state = {"state": "Disconnected", "machine_position": None, "fields": {}}
            if self._closed_because:
                state["error"] = self._closed_because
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

    def job(self, job_id: str) -> dict:
        job = self._find_job(job_id)
        return {
            "job_id": job.id,
            "state": job.state,
            "lines_total": len(job.lines),
            "lines_sent": job.lines_sent,
            "error": job.error,
        }

    def _find_job(self, job_id: str) -> Job:
        job = self._jobs.get(job_id)
        if job is None:
            raise ValueError(f"no such job {job_id!r}")
        return job

    # -------------------------------------------------------- control and stopping

    def acquire_control(self, caller: object) -> str:
        return self._control.acquire(caller, secrets.token_hex(8))

    def release_control(self, caller: object) -> bool:
        return self._control.release(caller)

    def cancel_job(self, job_id: str) -> str:
        """Stop sending a job's lines. Motion already accepted carries on."""
        job = self._find_job(job_id)
        if job.state == "running":
            job.state = "cancelled"
        return job.state

    async def send_realtime_command(self, cmd: str) -> None:
        if cmd not in REALTIME_BYTES:
            raise ValueError(f"unknown realtime command {cmd!r}; choose one of {sorted(REALTIME_BYTES)}")
        await self._link.send_realtime(cmd)

    async def emergency_stop(self) -> None:
        """grblHAL's reset/abort byte: the strongest stop this link has, and not a
        substitute for a physical E-stop."""
        await self._link.send_realtime("reset")

    # ----------------------------------------------------------------- commanding

    @gated
    async def run_gcode_line(self, caller: object, line: str) -> None:
        """One raw line. Its position isn't checked; see this module's docstring."""
        await self._link.send_command(_clamp_setting_line(line, self.limits))

    @gated
    async def set_setting(self, caller: object, setting_id: int, value: str) -> None:
        await self._link.send_command(_clamp_setting_line(f"${setting_id}={value}", self.limits))

    @gated
    async def run_gcode_program(
        self,
        caller: object,
        program: str | None = None,
        file: str | None = None,
        confirm: bool = False,
        on_progress: Callable[[int, int], Awaitable[None]] | None = None,
        on_end: Callable[[dict], Awaitable[None]] | None = None,
    ) -> dict:
        """Start streaming a program and return at once, or return a preview if it's long
        and not confirmed. `on_progress(sent, total)` is called after each line; if it
        raises it isn't called again, and the program carries on. `on_end(job)` is called
        once, with what job() would say."""
        config = self.config
        if (program is None) == (file is None):
            raise ValueError("give exactly one of `program` (text) or `file` (a name in MHS_PROGRAM_DIR)")
        if file is not None:
            program = _read_program_file(file, config.program_dir, config.program_max_bytes)
        lines = [line for line in program.splitlines() if line.strip()]
        if not lines:
            raise ValueError("program has no non-blank lines")
        # All of it before any of it is sent: a refused line must not stop a program halfway.
        lines = [_clamp_setting_line(line, self.limits) for line in lines]
        if len(lines) > config.confirm_line_threshold and not confirm:
            return {
                "status": "confirmation_required",
                "file": file,
                "lines": len(lines),
                "preview_head": lines[:3],
                "preview_tail": lines[-3:] if len(lines) > 6 else [],
                "message": (
                    f"{len(lines)} lines, over the {config.confirm_line_threshold}-line confirmation "
                    "threshold. Call run_gcode_program again with confirm=True to run it - "
                    "nothing has been sent to the controller yet."
                ),
            }
        job = Job(id=secrets.token_hex(8), lines=lines)
        self._jobs[job.id] = job
        self._spawn(self._run_job(job, on_progress, on_end, self._link.interruptions))
        return {"job_id": job.id, "file": file, "lines": len(lines), "status": "started"}

    async def _run_job(self, job: Job, on_progress, on_end, since: int) -> None:
        await self._stream_job(job, on_progress, since)
        if on_end is not None:
            await on_end(self.job(job.id))

    async def _stream_job(
        self, job: Job, on_progress: Callable[[int, int], Awaitable[None]] | None, since: int
    ) -> None:
        """Stream a job's lines, already checked against the limits, one at a time.

        Whatever goes wrong here ends the job as "failed": nobody awaits this task, so an
        exception that got out would leave the job "running" forever.
        """
        for line in job.lines:
            if job.state == "cancelled":
                return
            try:
                await self._link.send_command(line, since=since)
            except Exception as e:
                job.state = "failed"
                job.error = str(e)
                return
            job.lines_sent += 1
            if on_progress is not None:
                try:
                    await on_progress(job.lines_sent, len(job.lines))
                except Exception:
                    on_progress = None  # client's gone; stop trying, keep streaming
        job.state = "completed"

    @gated
    async def move_axis(
        self, caller: object, axis: str, target: float, mode: str = "absolute", feed_rate: float | None = None
    ) -> None:
        axis = _known_axis(axis)
        if mode not in ("absolute", "relative"):
            raise ValueError('mode must be "absolute" or "relative"')
        since = self._link.interruptions
        words = await _motion_words(self._link, self.limits, axis, target, relative=mode == "relative")
        if feed_rate is None:
            line = f"G0 {words}"
        else:
            line = f"G1 {words} {_word('F', self.limits.clamp_velocity(axis, feed_rate))}"
        await self._link.send_command(line, since=since)

    @gated
    async def jog(self, caller: object, axis: str, distance: float, feed_rate: float) -> None:
        axis = _known_axis(axis)
        since = self._link.interruptions
        words = await _motion_words(self._link, self.limits, axis, distance, relative=True)
        line = f"$J={words} {_word('F', self.limits.clamp_velocity(axis, feed_rate))}"
        await self._link.send_command(line, since=since)

    @gated
    async def home(self, caller: object, axes: str | None = None) -> None:
        """Returns once homing has finished, which can take minutes. Giving up on it
        doesn't stop the machine; only emergency_stop() does."""
        line = "$H" if axes is None else f"$H{axes.upper()}"
        await self._link.send_command(line, timeout=self.config.homing_timeout_s)

    @gated
    async def enable_native_auto_report(self, caller: object, ms: int) -> None:
        """Set `$481` and reboot the controller to apply it. Raises, saying what was
        written, unless the reboot was actually seen and the link came back."""
        link = self._link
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
        self._native_reports = ms > 0
        self._update_polling()


# The operations that need control, by name.
GATED_OPERATIONS = frozenset(_gated)


def _known_axis(axis: str) -> str:
    axis = axis.upper()
    if axis not in AXIS_LETTERS:
        raise ValueError(f"unknown axis {axis!r}; expected one of {AXIS_LETTERS}")
    return axis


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
            value = setting_float(settings, base + index)
            if value is not None and value > ceiling:
                problems.append(f"${base + index}={value:g} is above {axis}'s ceiling of {ceiling:g}")
    if limits.axes and setting_float(settings, SETTING_REPORT_INCHES):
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


async def _driver_problem(link: GrblLink, expected: str) -> str | None:
    for attempt in range(IDENTITY_RETRIES):
        try:
            info = parse_bracket_lines(await link.send_command("$I"))
            break
        except (GrblCommandError, GrblLinkError):
            if attempt == IDENTITY_RETRIES - 1 or not link.connected:
                return None  # dropped again; the next reconnect checks again
            await asyncio.sleep(0.5)
    return check_driver(info, expected)


def _mm(value: float) -> float:
    """Rounded to what goes on the wire, so what is checked is exactly what is sent."""
    value = float(value)
    if not math.isfinite(value):  # every comparison with NaN is false, so it would pass any limit
        raise ValueError(f"{value} is not a position, distance or rate")
    return round(value, 4)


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

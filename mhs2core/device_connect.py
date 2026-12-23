"""Experimental second front end: this controller as an Arm Device Connect device.

    pip install "mhs2core[device-connect]"        (Python 3.11 or newer)
    MHS_SERIAL_PORT=COM6 python -m mhs2core.device_connect

Device Connect is the public component Arm says the Model Hardware Standard builds on. That
doesn't make this an MHS driver: the standard isn't published (MHS-PUBLIC.md).

It runs *instead of* the MCP server, since only one process can hold the serial port, and
takes the same `MHS_*` configuration. Every rule about what may be sent is in operations.py,
shared with the MCP server; this module only translates. Agents reach it through Arm's own
MCP bridge, and scripts through Arm's client library (README, "Device Connect").

## A stop must never wait

Device Connect's runtime handles one call at a time per device: it awaits each before it
looks at the next. A stop therefore waited behind whatever was running: 5.5 s in the first
test (MHS-PUBLIC.md). Two things here prevent that, and both are needed:

- `_Runtime` handles every call as its own task.
- No call takes long. Clients queue too: Arm's bridge has at most four requests waiting for
  an answer, and a stop would be the fifth. So anything that needs an answer from the
  controller goes through `_run()`, which gives it `QUICK_S` and then returns a job id
  while the work carries on. Meanwhile other calls that need the controller are refused at
  once, never queued. Don't await the controller anywhere else.

scripts/device_connect_test.py measures it.

## Who can reach it

Only programs on this computer, any of them: a message router listens on 127.0.0.1
(`MHS_DC_PORT`, default 7447) without authentication. Device Connect's own default is to
announce itself to the whole local network. Its environment variables are ignored here,
because several of them would do that, or lead elsewhere. Anything wider needs its
authenticated setup, which this project hasn't tried.

- **Broadcasts are not accepted.** They can carry a time to run at (`fire_at`), so a move
  could start after a stop that came later than the request.
- **Control goes by token, not by who is calling.** The caller id in a message is whatever
  the sender wrote. acquire_control() returns a token to pass with later calls.
- Arguments are checked here, since Device Connect passes them on unchecked, and ranges are
  put in the descriptions, since the generated schema leaves them out.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import secrets
import socket
import sys
from collections.abc import Coroutine
from dataclasses import dataclass
from typing import Any

from pydantic import validate_call

try:
    import zenoh
    from device_connect_edge import DeviceRuntime
    from device_connect_edge.drivers import DeviceDriver, emit, rpc
    from device_connect_edge.types import DeviceIdentity, FunctionDef
except ImportError as e:
    raise ImportError(
        "the Device Connect front end needs an optional dependency: "
        'pip install "mhs2core[device-connect]" (Python 3.11 or newer)'
    ) from e

from .grbl_link import GrblStatus
from .operations import GATED_OPERATIONS, Config, Machine
from .reference import Action, first_sentence, signature

logger = logging.getLogger("mhs2core")

DEFAULT_PORT = 7447  # Zenoh's own
# The longest any call waits for the controller. A line takes about 1 ms on a Pico and a
# checked move about ten, so there nearly everything still answers directly.
QUICK_S = 0.1
JOBS_KEPT = 100
_IGNORED_ENVIRONMENT = ("DEVICE_CONNECT_", "MESSAGING_", "NATS_", "ZENOH_")


@dataclass
class _Job:
    id: str
    name: str
    task: asyncio.Task


def _description(method) -> str:
    """The docstring up to its arguments. Device Connect would take only the first line."""
    return " ".join(method.__doc__.split("Args:")[0].split())


def _function(**labels: str):
    """@rpc, with the arguments checked against the annotations first."""
    return lambda method: rpc(description=_description(method), labels=labels)(validate_call(method))


def _event(method):
    return emit(description=_description(method))(method)


_read = _function(direction="read")
_command = _function(direction="write", safety="critical")


class GrblDriver(DeviceDriver):
    """A motion controller running grblHAL (CNC, stages and similar). Read get_reference
    first: it says what this machine is, which limits apply and who enforces them."""

    device_type = "motion_controller"

    def __init__(self, config: Config) -> None:
        super().__init__()
        self._machine = Machine(config, on_state=self._on_state)
        self._info: dict = {}
        self._online = False
        self._last_state: str | None = None
        self._working: _Job | None = None
        self._jobs: dict[str, _Job] = {}
        self._claim: tuple[str, object] | None = None  # token, and who it stands for
        self._anyone = object()

    async def start(self) -> None:
        """Connect to the controller, or raise. Before going online, so that nothing is
        announced for a board that failed the startup checks."""
        await self._machine.start()
        try:
            self._info = await self._machine.info()
        except BaseException:
            await self._machine.close()
            raise
        self._machine.watch_state(True)

    async def close(self) -> None:
        if self._working is not None:
            self._working.task.cancel()
        await self._machine.close()

    async def connect(self) -> None:  # called by the runtime, once it is online
        self._online = True

    async def disconnect(self) -> None:
        self._online = False

    # ------------------------------------------------------------- what is announced

    @property
    def identity(self) -> DeviceIdentity:
        return DeviceIdentity(
            device_type=self.device_type,
            manufacturer="grblHAL",
            model=self._info.get("BOARD") or self._info.get("DRIVER"),
            firmware_version=self._info.get("VER"),
            serial_number=self._info.get("connection", {}).get("usb_serial"),
            description=" ".join((type(self).__doc__ or "").split()),
        )

    @property
    def functions(self) -> list[FunctionDef]:
        """What the class declares, plus this machine's limits where they matter to a caller."""
        limits = self._machine.limits.axes
        if not limits:
            return super().functions
        positions = "; ".join(f"{a} {x.min:g} to {x.max:g}" for a, x in sorted(limits.items()))
        rates = "; ".join(f"{a} {x.max_velocity:g}" for a, x in sorted(limits.items()))
        text = f" Limits, in machine coordinates: {positions} mm. Rate ceilings: {rates} mm/min."
        return [
            f.model_copy(update={"description": f.description + text}) if f.name in ("move_axis", "jog") else f
            for f in super().functions
        ]

    # -------------------------------------------------------------- jobs and callers

    def _refuse_while_working(self, name: str) -> None:
        job = self._working
        if job is not None and not job.task.done():
            raise RuntimeError(
                f"{name} was not started: the controller hasn't answered {job.name} yet"
                f"{f' (job {job.id})' if job.id in self._jobs else ''}. Make one call at a time, and call "
                "this again once that one is done. get_state, get_job, cancel_job, send_realtime_command "
                "and emergency_stop work at any time"
            )

    async def _run(self, name: str, work: Coroutine[Any, Any, Any]) -> dict:
        """Do something that needs the controller's answer, waiting at most QUICK_S for it.
        See this module's docstring for why."""
        try:
            self._refuse_while_working(name)
        except RuntimeError:
            work.close()
            raise
        task = asyncio.create_task(work)
        job = self._working = _Job(secrets.token_hex(8), name, task)
        await asyncio.wait({task}, timeout=QUICK_S)
        if task.done():
            return {"state": "completed", "result": task.result()}
        self._jobs[job.id] = job
        while len(self._jobs) > JOBS_KEPT:
            del self._jobs[next(iter(self._jobs))]
        asyncio.create_task(self._announce_when_done(job))
        return {"state": "running", "job_id": job.id}

    async def _announce_when_done(self, job: _Job) -> None:
        await asyncio.wait({job.task})
        await self._announce_job(self._job_status(job))

    async def _announce_job(self, status: dict) -> None:
        if self._online:
            await self.job_finished(job_id=status["job_id"], state=status["state"], error=status["error"])

    def _job_status(self, job: _Job) -> dict:
        status = {"job_id": job.id, "name": job.name, "state": "running", "result": None, "error": None}
        if job.task.cancelled():
            status.update(state="cancelled")
        elif job.task.done():
            error = job.task.exception()
            if error is None:
                status.update(state="completed", result=job.task.result())
            else:
                status.update(state="failed", error=str(error))
        return status

    def _caller(self, control_token: str | None) -> object:
        if control_token is None:
            return self._anyone
        if self._claim is None or control_token != self._claim[0]:
            raise ValueError("this control_token is not valid (any more); call acquire_control for a new one")
        return self._claim[1]

    # ------------------------------------------------------------------------ events

    async def _on_state(self, status: GrblStatus) -> None:
        if status.state == self._last_state:
            return
        self._last_state = status.state
        if self._online:
            await self.state_changed(state=status.state)

    @_event
    async def state_changed(self, state: str) -> None:
        """The machine went into another state, e.g. Idle, Run, Jog, Hold, Alarm, Home or
        Disconnected. Checked a few times a second, so a short one can be missed."""

    @_event
    async def job_finished(self, job_id: str, state: str, error: str | None = None) -> None:
        """A job ended: completed, failed or cancelled. Completed means that the controller
        accepted everything, not that it has stopped moving; get_state says Idle then."""

    # ----------------------------------------------------------------------- reading

    @_read
    async def get_reference(self) -> dict:
        """Start here: one document on what this device can do, which limits apply and who
        enforces them, and the operator's notes. Refused while the machine is moving."""
        functions = [(f, signature(f.name, f.parameters or {}), first_sentence(f.description)) for f in self.functions]
        reads = [(sig, text) for f, sig, text in functions if (f.labels or {}).get("direction") == "read"]
        actions = [
            Action(sig, text, f.name in GATED_OPERATIONS)
            for f, sig, text in functions
            if (f.labels or {}).get("direction") != "read"
        ]
        return await self._run("get_reference", self._machine.reference(reads, actions))

    @_read
    async def get_info(self) -> dict:
        """Firmware and driver version, build options, and which board this is."""
        return await self._run("get_info", self._machine.info())

    @_read
    async def get_capabilities(self) -> dict:
        """Axes with their rates and limits, outputs, spindles and safety settings, as data.
        Refused while the machine is moving."""
        return await self._run("get_capabilities", self._machine.capabilities())

    @_read
    async def get_settings(self) -> dict:
        """All grblHAL settings by number. Refused while the machine is moving."""
        return await self._run("get_settings", self._machine.settings())

    @_read
    async def get_setting_description(self, setting_id: int) -> dict:
        """What one grblHAL setting means.

        Args:
            setting_id: The number, e.g. 110 for $110
        """
        return await self._run("get_setting_description", self._machine.setting_description(setting_id))

    @_read
    async def get_alarms(self) -> dict:
        """What each alarm code means."""
        return await self._run("get_alarms", self._machine.alarms())

    @_read
    async def get_errors(self) -> dict:
        """What each error code means."""
        return await self._run("get_errors", self._machine.errors())

    @_read
    async def get_state(self) -> dict:
        """What the machine is doing now: state, position in machine coordinates, overrides.
        "Unresponsive" and "Disconnected" don't say whether it has stopped."""
        return await self._machine.state(timeout=QUICK_S)

    @_read
    async def get_job(self, job_id: str) -> dict:
        """How a job is doing: running, completed, failed or cancelled, with its result or
        error. Completed means accepted by the controller, which may still be moving.

        Args:
            job_id: As returned by the call that started it
        """
        job = self._jobs.get(job_id)
        return self._machine.job(job_id) if job is None else self._job_status(job)

    # ---------------------------------------------------------- control and stopping

    @_command
    async def acquire_control(self, control_token: str | None = None) -> dict:
        """Reserve the machine. Until release_control, or MHS_CLAIM_TIMEOUT_S (default 300 s)
        without a command, commands without the returned token are refused. Stopping never is.

        Args:
            control_token: Only to renew a reservation you already have
        """
        caller = object() if control_token is None else self._caller(control_token)
        token = self._machine.acquire_control(caller)
        self._claim = (token, caller)
        return {"control_token": token}

    @_command
    async def release_control(self, control_token: str) -> dict:
        """End your reservation from acquire_control.

        Args:
            control_token: As returned by acquire_control
        """
        released = self._machine.release_control(self._caller(control_token))
        self._claim = None
        return {"released": released}

    @_command
    async def emergency_stop(self) -> dict:
        """Stop the machine now, from anyone. Everything queued, and any running program, is
        dropped. This is a command over USB, NOT a substitute for a physical E-stop, and it
        doesn't cut power. The controller may need unlocking afterwards ($X)."""
        await self._machine.emergency_stop()
        return {"sent": True}

    @_command
    async def send_realtime_command(self, cmd: str) -> dict:
        """Act at once, past anything queued, from anyone.

        Args:
            cmd: One of feed_hold (pause), cycle_start (resume), jog_cancel, reset, status
        """
        await self._machine.send_realtime_command(cmd)
        return {"sent": True}

    @_command
    async def cancel_job(self, job_id: str) -> dict:
        """Stop sending a program's lines, from anyone. What was already sent still runs, and a
        job that isn't a program can't be cancelled: use emergency_stop for either.

        Args:
            job_id: As returned by run_gcode_program
        """
        if job_id in self._jobs:
            raise ValueError("only programs can be cancelled; use emergency_stop to stop the machine")
        return {"state": self._machine.cancel_job(job_id)}

    # -------------------------------------------------------------------- commanding

    @_command
    async def move_axis(
        self,
        axis: str,
        target: float,
        mode: str = "absolute",
        feed_rate: float | None = None,
        control_token: str | None = None,
    ) -> dict:
        """Move one axis. Answers when the move is accepted, not when it's done.

        Args:
            axis: X, Y, Z, or another axis get_capabilities lists
            target: In mm: a position in work coordinates, or a distance if mode is relative
            mode: absolute or relative
            feed_rate: In mm/min; as fast as the machine allows if left out
            control_token: From acquire_control, if you called it
        """
        caller = self._caller(control_token)
        return await self._run("move_axis", self._machine.move_axis(caller, axis, target, mode=mode, feed_rate=feed_rate))

    @_command
    async def jog(self, axis: str, distance: float, feed_rate: float, control_token: str | None = None) -> dict:
        """Move one axis by a distance, in a way that send_realtime_command(jog_cancel) can
        end cleanly. Answers when it's accepted, not when it's done.

        Args:
            axis: X, Y, Z, or another axis get_capabilities lists
            distance: In mm, positive or negative
            feed_rate: In mm/min
            control_token: From acquire_control, if you called it
        """
        caller = self._caller(control_token)
        return await self._run("jog", self._machine.jog(caller, axis, distance, feed_rate))

    @_command
    async def home(self, axes: str | None = None, control_token: str | None = None) -> dict:
        """Find the home position, if the machine has homing. Can take minutes, as a job.

        Args:
            axes: For example X or XY, where the board supports it; all if left out
            control_token: From acquire_control, if you called it
        """
        return await self._run("home", self._machine.home(self._caller(control_token), axes))

    @_command
    async def run_gcode_line(self, line: str, control_token: str | None = None) -> dict:
        """Send one line of G-code or one $ command. Positions in it are NOT checked against
        the configured limits; move_axis and jog are.

        Args:
            line: One line, without a line break
            control_token: From acquire_control, if you called it
        """
        return await self._run("run_gcode_line", self._machine.run_gcode_line(self._caller(control_token), line))

    @_command
    async def set_setting(self, setting_id: int, value: str, control_token: str | None = None) -> dict:
        """Change one grblHAL setting. A maximum rate or acceleration above the configured
        ceiling is lowered to it.

        Args:
            setting_id: The number, e.g. 110 for $110
            value: The new value, as text
            control_token: From acquire_control, if you called it
        """
        caller = self._caller(control_token)
        return await self._run("set_setting", self._machine.set_setting(caller, setting_id, value))

    @_command
    async def run_gcode_program(
        self,
        program: str | None = None,
        file: str | None = None,
        confirm: bool = False,
        control_token: str | None = None,
    ) -> dict:
        """Run a G-code program as a job. Give exactly one of program and file. A long one
        isn't started but previewed first; call again with confirm to run it. Positions in it
        are NOT checked against the configured limits.

        Args:
            program: The text, one block per line
            file: A file name inside MHS_PROGRAM_DIR on the device's computer
            confirm: true to run a program over the confirmation threshold
            control_token: From acquire_control, if you called it
        """
        caller = self._caller(control_token)
        self._refuse_while_working("run_gcode_program")
        return await self._machine.run_gcode_program(
            caller, program=program, file=file, confirm=confirm, on_end=self._announce_job
        )

    @_command
    async def enable_native_auto_report(self, ms: int, control_token: str | None = None) -> dict:
        """Have the controller report its state by itself. Reboots it, which loses its position
        and homing, and takes several seconds, as a job.

        Args:
            ms: Interval in milliseconds; 0 turns it off
            control_token: From acquire_control, if you called it
        """
        caller = self._caller(control_token)
        return await self._run("enable_native_auto_report", self._machine.enable_native_auto_report(caller, ms))


class _Runtime(DeviceRuntime):
    """Overrides two private methods of the pinned version, for the reasons in the module
    docstring. tests/test_device_connect.py checks both over a real connection, so an upgrade
    that changes them doesn't go unnoticed."""

    async def _cmd_subscription(self) -> None:
        """Subscribe as usual, but with a handler that doesn't keep the next call waiting."""
        messaging = self.messaging
        subscribe = messaging.subscribe

        async def subscribe_without_waiting(subject, callback, **kwargs):
            async def start(data, reply_subject):
                self._track_task(asyncio.create_task(callback(data, reply_subject)))

            return await subscribe(subject, callback=start, **kwargs)

        messaging.subscribe = subscribe_without_waiting
        try:
            await super()._cmd_subscription()
        finally:
            del messaging.subscribe  # back to the class's own

    async def _broadcast_subscription(self) -> None:
        """Broadcasts are not accepted."""


def open_router(port: int) -> zenoh.Session:
    """The message router the device and its clients meet at, reachable only from this computer."""
    try:
        socket.create_connection(("127.0.0.1", port), timeout=0.5).close()
    except OSError:
        pass
    else:  # Zenoh itself wouldn't notice: on Windows both would listen
        raise RuntimeError(f"port {port} is already in use (another board?); set MHS_DC_PORT to a free one")
    settings = {
        "mode": "router",
        "listen": {"endpoints": [f"tcp/127.0.0.1:{port}"], "exit_on_failure": True, "timeout_ms": 0},
        "scouting": {"multicast": {"enabled": False}, "gossip": {"enabled": False}},
    }
    return zenoh.open(zenoh.Config.from_json5(json.dumps(settings)))


def make_runtime(driver: GrblDriver, device_id: str, port: int) -> DeviceRuntime:
    for name in [n for n in os.environ if n.startswith(_IGNORED_ENVIRONMENT)]:
        logger.warning("ignoring %s: this front end only serves this computer", name)
        del os.environ[name]
    # The only way to say that there is no Device Connect registry server to sign up with.
    os.environ["DEVICE_CONNECT_DISCOVERY_MODE"] = "d2d"
    return _Runtime(
        driver=driver,
        device_id=device_id,
        messaging_backend="zenoh",
        messaging_urls=[f"tcp/127.0.0.1:{port}"],
        allow_insecure=False,
    )


async def serve(config: Config, port: int) -> None:
    driver = GrblDriver(config)
    await driver.start()
    try:
        router = open_router(port)
        try:
            logger.info("%s is a Device Connect device at tcp/127.0.0.1:%d", config.device_id, port)
            await make_runtime(driver, config.device_id, port).run()
        finally:
            router.close()
    finally:
        await driver.close()


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    # It logs the arguments and results of calls, control tokens included. Failures are
    # logged by the runtime as well.
    logging.getLogger("device_connect.drivers").setLevel(logging.ERROR)
    try:
        asyncio.run(serve(Config.from_env(), int(os.environ.get("MHS_DC_PORT", DEFAULT_PORT))))
    except KeyboardInterrupt:
        pass
    except Exception as e:
        logger.error("startup failed: %s", e)
        sys.exit(1)


if __name__ == "__main__":
    main()

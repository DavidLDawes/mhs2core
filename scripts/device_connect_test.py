#!/usr/bin/env python3
"""Verify the Device Connect front end the way an agent uses it: through Arm's MCP bridge.

    pip install -e ".[device-connect]" "device-connect-agent-tools[mcp]==0.2.5"
    python scripts/device_connect_test.py <serial-port-or-socket-url>

MOVES X, within 0-20 mm of machine position. X must start inside that range.

What matters most is the stop. Device Connect handles one call at a time per device, so a
stop could wait behind a slow one (PLAN.md item 29). This measures it, from the call to the
answer and to the end of the work, while the machine is idle, holding a dwell, running a
program, and answering a burst of other calls. Each has to answer within STOP_LIMIT_S.

On a busy PC every call is slow, so the limit rises to BUSY_FACTOR times what a plain call takes,
one the device refuses without asking the controller. The median stop is compared with the median
plain call, and the slowest with the slowest. The medians are what catch a stop that waits its
turn: it is slow every time, while a busy PC is slow now and then. On the simulator, with up to
three times more work than the PC had cores for, the median stop behind a burst took 0.8-1.9
times the median plain call; with Device Connect's own one-at-a-time handling put back, 2.7-13.3.

Also: limits and control apply here as they do over MCP; a long call becomes a job whose end
is announced; nothing queued runs after a stop; a broadcast with a time to run at moves
nothing; a second instance on the same port refuses to start; control tokens stay out of
the log. Works on the Pico and on grblHAL/Simulator in real-time mode (`-t 1`).
"""

import asyncio
import json
import os
import socket
import statistics
import sys
import tempfile
import time
from collections.abc import Awaitable, Callable
from pathlib import Path

from device_connect_edge.messaging import create_client
from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client

DEVICE = "pico1"
STOP_LIMIT_S = 0.25
BUSY_FACTOR = 2.25
# High rates, so that any board's own settings fit; this is about the position range.
LIMITS = {"X": {"min": 0, "max": 20, "max_velocity": 1e6, "max_acceleration": 1e6}}


class Refused(Exception):
    pass


class Device:
    """The device's functions, called through the bridge."""

    def __init__(self, session: ClientSession):
        self.session = session

    async def tool(self, name: str, **arguments) -> dict:
        return json.loads((await self.session.call_tool(name, arguments)).content[0].text)

    async def call(self, function: str, **arguments) -> dict:
        answer = await self.tool(
            "invoke_device", device_id=DEVICE, function=function, arguments=json.dumps(arguments)
        )
        if not answer["success"]:
            raise Refused(answer["error"])
        return answer["result"]

    async def finish(self, answer: dict, timeout: float = 20) -> dict:
        """The final status of what may have become a job."""
        deadline = time.monotonic() + timeout
        while answer["state"] == "running" and time.monotonic() < deadline:
            await asyncio.sleep(0.02)
            answer = await self.call("get_job", job_id=answer["job_id"])
        return answer

    async def done(self, function: str, **arguments) -> bool:
        """Call it and wait for the end: even a short line can take over QUICK_S."""
        return (await self.finish(await self.call(function, **arguments)))["state"] == "completed"

    async def refused(self, reason: str, function: str, **arguments) -> bool:
        try:
            answer = await self.finish(await self.call(function, **arguments))
        except Refused as e:
            error = str(e)
        else:
            error = answer.get("error") or ""
        if reason not in error:
            print(f"  {function}{arguments}: expected {reason!r}, got {error!r}")
        return reason in error

    async def wait_idle(self, timeout: float = 30) -> float:
        """X, once the machine has been Idle in the same place three times running. Unlocks it
        if a stop left an alarm."""
        deadline, last, streak = time.monotonic() + timeout, None, 0
        while time.monotonic() < deadline:
            state = await self.call("get_state")
            if state["state"] == "Alarm":
                await self.finish(await self.call("run_gcode_line", line="$X"))
            here = (state["machine_position"] or [None])[0]
            streak = streak + 1 if state["state"] == "Idle" and here == last else 0
            last = here
            if streak >= 3:
                return here
            await asyncio.sleep(0.05)
        raise TimeoutError(f"not Idle after {timeout:g} s: {state}")

    async def moving(self, timeout: float = 10) -> bool:
        """Wait until the machine says it is moving. On a busy PC one status reply can be late."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if (await self.call("get_state"))["state"] == "Run":
                return True
            await asyncio.sleep(0.05)
        return False


async def timed(call: Awaitable) -> float:
    start = time.monotonic()
    try:
        await call
    except Refused:
        pass
    return time.monotonic() - start


async def behind_a_burst(device: Device, call: Callable[[], Awaitable], others: Callable[[], Awaitable]) -> float:
    """How long `call` takes when 20 `others` were made just before it."""
    burst = [asyncio.create_task(others()) for _ in range(20)]
    await asyncio.sleep(0)
    seconds = await timed(call())
    await asyncio.gather(*burst, return_exceptions=True)
    return seconds


async def stop_checks(device: Device, results: dict[str, bool]) -> None:
    def stop() -> Awaitable:
        return device.call("emergency_stop")

    def plain() -> Awaitable:
        """A call that is refused without asking the controller."""
        return device.call("get_job", job_id="none")

    times: dict[str, list[float]] = {"idle": [], "dwell": [], "program": [], "burst": []}
    plain_alone: list[float] = []
    plain_burst: list[float] = []
    ended: list[float] = []
    was_moving = work_failed = stayed_put = True
    # More moves than the planner holds, so it is still being sent when the stop comes.
    program = "\n".join(["G21 G91"] + ["G1 X0.5 F300", "G1 X-0.5"] * 300 + ["G90"])
    for _ in range(5):
        plain_alone += [await timed(plain()) for _ in range(10)]
        times["idle"].append(await timed(stop()))
        await device.wait_idle()

        dwell = await device.call("run_gcode_line", line="G4 P20")
        await asyncio.sleep(0.2)
        start = time.monotonic()
        times["dwell"].append(await timed(stop()))
        work_failed &= (await device.finish(dwell, timeout=10))["state"] == "failed"
        ended.append(time.monotonic() - start)
        await device.wait_idle()

        job = await device.call("run_gcode_program", program=program, confirm=True)
        await asyncio.sleep(0.4)
        was_moving &= await device.moving()
        times["program"].append(await timed(stop()))
        work_failed &= (await device.finish({"state": "running", **job}, timeout=10))["state"] == "failed"
        at_stop = await device.wait_idle()
        await asyncio.sleep(0.3)
        stayed_put &= at_stop == await device.wait_idle()

        plain_burst += [await behind_a_burst(device, plain, plain) for _ in range(2)]
        times["burst"].append(await behind_a_burst(device, stop, lambda: device.call("get_info")))
        await device.wait_idle()
        plain_burst.append(await behind_a_burst(device, plain, plain))
        await device.finish(await device.call("move_axis", axis="X", target=5.0))
        await device.wait_idle()
    for name, values in times.items():
        plain_calls = plain_burst if name == "burst" else plain_alone
        ok, line = True, f"  stop while {name}:"
        # The slowest can be a chance delay, which a plain call of either kind can have too.
        for what, stops, reference in (
            ("median", statistics.median(values), statistics.median(plain_calls)),
            ("worst", max(values), max(plain_alone + plain_burst)),
        ):
            limit = max(STOP_LIMIT_S, BUSY_FACTOR * reference)
            ok &= stops < limit
            line += f" {what} {stops * 1000:.0f} ms (plain call {reference * 1000:.0f}, limit {limit * 1000:.0f})"
        print(line)
        results[f"stop_while_{name}_is_prompt"] = ok
    print(f"  a dwell killed by a stop is reported after {max(ended):.1f} s at most")
    results["was_moving_when_stopped"] = was_moving
    results["stopped_work_fails"] = work_failed
    results["nothing_moves_after_a_stop"] = stayed_put


async def checks(device: Device, port: int, results: dict[str, bool]) -> str:
    """Returns the control token used, to look for in the log."""
    fleet = await device.tool("get_device_functions", device_id=DEVICE)
    results["announced_with_limits"] = "X 0 to 20 mm" in json.dumps(fleet)
    reference = await device.finish(await device.call("get_reference"))
    results["reference"] = "who enforces them" in reference["result"] and "`move_axis(" in reference["result"]

    await device.finish(await device.call("move_axis", axis="X", target=5.0))
    results["move_lands"] = abs(await device.wait_idle() - 5) < 0.01
    results["move_past_limit_refused"] = await device.refused("outside the configured limit", "move_axis", axis="X", target=25.0)
    results["jog_past_limit_refused"] = await device.refused(
        "outside the configured limit", "jog", axis="X", distance=-6.0, feed_rate=100.0
    )
    results["bad_arguments_refused"] = (
        await device.refused("valid number", "move_axis", axis="X", target="far")
        and await device.refused("not a position", "move_axis", axis="X", target=float("nan"))
        and await device.refused("nexpected", "move_axis", axis="X", target=5.0, speed=1)
    )
    results["nothing_moved_when_refused"] = abs(await device.wait_idle() - 5) < 0.01

    token = (await device.call("acquire_control"))["control_token"]
    results["control"] = (
        await device.refused("claimed", "run_gcode_line", line="G21")
        and await device.refused("claimed", "acquire_control")
        and await device.refused("not valid", "run_gcode_line", line="G21", control_token="wrong")
        and await device.done("run_gcode_line", line="G21", control_token=token)
        and (await device.call("send_realtime_command", cmd="status"))["sent"]
    )
    released = (await device.call("release_control", control_token=token))["released"]
    results["control_released"] = released and await device.done("run_gcode_line", line="G21")

    dwell = await device.call("run_gcode_line", line="G4 P1")
    results["long_line_is_a_job"] = dwell["state"] == "running"
    results["others_refused_meanwhile"] = await device.refused("hasn't answered", "get_info")
    event = await device.tool(
        "wait_for_event", device_id=DEVICE, timeout_seconds=5, event_name="job_finished",
        match_params=json.dumps({"job_id": dwell["job_id"]}),
    )
    results["job_end_is_announced"] = event.get("params", {}).get("state") == "completed"

    await stop_checks(device, results)

    client = create_client("zenoh")
    await client.connect(servers=[f"tcp/127.0.0.1:{port}"])
    for extra in ({}, {"fire_at": time.time() + 0.5}):
        broadcast = {"correlation_id": "t1", "function": "move_axis", "params": {"axis": "X", "target": 9.0}, **extra}
        await client.publish("device-connect.default.broadcast", json.dumps(broadcast).encode())
    await asyncio.sleep(1)
    results["broadcast_moves_nothing"] = abs(await device.wait_idle() - 5) < 0.01
    await client.close()
    await device.finish(await device.call("move_axis", axis="X", target=0.0))
    await device.wait_idle()
    return token


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


async def start_device(env: dict[str, str], log) -> asyncio.subprocess.Process:
    return await asyncio.create_subprocess_exec(
        sys.executable, "-m", "mhs2core.device_connect", env={**os.environ, **env}, stdout=log, stderr=log
    )


async def main() -> int:
    if len(sys.argv) != 2:
        sys.stderr.write("usage: device_connect_test.py <serial-port>\n")
        return 2
    results: dict[str, bool] = {}
    port = free_port()
    with tempfile.TemporaryDirectory() as tmp:
        limits, log_path = Path(tmp, "limits.json"), Path(tmp, "device.log")
        limits.write_text(json.dumps(LIMITS))
        env = {
            "MHS_SERIAL_PORT": sys.argv[1], "MHS_DEVICE_ID": DEVICE, "MHS_LIMITS_CONFIG": str(limits),
            "MHS_DC_PORT": str(port), "PYTHONUNBUFFERED": "1",
            "MESSAGING_URLS": "tcp/192.0.2.1:7447",  # has to be ignored; nothing is at this address
        }
        with log_path.open("wb") as log:
            process = await start_device(env, log)
            try:
                for _ in range(300):
                    if process.returncode is not None or b"skipping registry" in log_path.read_bytes():
                        break
                    await asyncio.sleep(0.1)
                bridge = StdioServerParameters(
                    command=sys.executable, args=["-m", "device_connect_agent_tools.mcp"],
                    env={**os.environ, "MESSAGING_URLS": f"tcp/127.0.0.1:{port}", "DEVICE_CONNECT_DISCOVERY_MODE": "d2d"},
                )
                with Path(tmp, "bridge.log").open("w") as bridge_log:
                    async with stdio_client(bridge, errlog=bridge_log) as streams, ClientSession(*streams) as session:
                        await session.initialize()
                        token = await checks(Device(session), port, results)
                results["token_not_logged"] = token.encode() not in log_path.read_bytes()
                second = await start_device(env, asyncio.subprocess.DEVNULL)
                try:
                    results["second_instance_refused"] = await asyncio.wait_for(second.wait(), 30) != 0
                except asyncio.TimeoutError:
                    second.kill()
                    results["second_instance_refused"] = False
            except Exception as e:
                print(f"stopped by {type(e).__name__}: {e}")
                results["ran_to_the_end"] = False
            finally:
                if process.returncode is None:
                    process.kill()
                await process.wait()
                await asyncio.sleep(1)  # a venv's python.exe on Windows is a launcher; its child ends just after
        if not all(results.values()):
            print("device log:\n" + log_path.read_text(errors="replace")[-4000:])
    for name, ok in results.items():
        print(f"{'PASS' if ok else 'FAIL'}  {name}")
    return 0 if results and all(results.values()) else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))

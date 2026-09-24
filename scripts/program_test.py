#!/usr/bin/env python3
"""Verify alarms/errors, set_setting, jog, and run_gcode_program against real hardware.

    python scripts/program_test.py <serial-port>

Progress notifications are checked via the session-level message_handler (not
ClientSession.call_tool's progress_callback) - run_gcode_program's tool call returns
immediately, before the job finishes, so progress arrives from a background task
*after* the original request is already complete; a callback tied to that request's
own lifecycle may not see notifications sent after it returned, but nothing about
this transport ties raw notification delivery to it either, so message_handler does.
"""

import asyncio
import json
import shutil
import sys
import tempfile
import time
from pathlib import Path

from pydantic import AnyUrl

from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client
from mcp.types import ProgressNotification, ServerNotification

FILE_PROGRAM_LINES = 4  # square.nc, written below


async def wait_for_job(session: ClientSession, job_id: str, timeout: float) -> dict:
    import json

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        result = await session.read_resource(AnyUrl(f"device://pico1/jobs/{job_id}"))
        job = json.loads(result.contents[0].text)
        if job["state"] != "running":
            return job
        await asyncio.sleep(0.1)
    raise TimeoutError(f"job {job_id} still running after {timeout}s")


async def wait_idle(session: ClientSession, timeout: float, x: float | None = None) -> None:
    """jog()'s `ok` means accepted, not physically finished - the machine can still
    briefly report Jog state after it returns, during which a regular G-code or
    setting-write command is rejected (error:9, Status_SystemGClock). Discovered
    while building this test: a command sent immediately after jog() intermittently
    failed until this wait was added. See jog()'s docstring."""
    import json

    # Settled = three non-moving reads in a row with the same position, and - when the
    # caller knows where the axis should end up - X at that target. Stability alone
    # isn't enough: if the move starts late (a loaded CI runner can delay the
    # simulator's motion thread), three reads of the *old* Idle position satisfy it
    # before motion has begun. Seen twice in CI as limits_test reading X mid-move.
    deadline, streak, last = time.monotonic() + timeout, 0, None
    while time.monotonic() < deadline:
        result = await session.read_resource(AnyUrl("device://pico1/state"))
        state = json.loads(result.contents[0].text)
        key = (state["state"], tuple(state["machine_position"] or ()))
        if state["state"] in ("Run", "Jog", "Home", "Unresponsive"):
            streak = 0
        else:
            streak = streak + 1 if key == last else 1
            at_target = x is None or (state["machine_position"] and abs(state["machine_position"][0] - x) < 0.01)
            if streak >= 3 and at_target:
                return
        last = key
        await asyncio.sleep(0.05)
    raise TimeoutError(f"still not idle after {timeout}s")


async def main() -> int:
    if len(sys.argv) != 2:
        sys.stderr.write("usage: program_test.py <serial-port>\n")
        return 2
    port = sys.argv[1]

    # A throwaway MHS_PROGRAM_DIR for run_gcode_program(file=), with a file just outside
    # it that the server must refuse to read.
    work = Path(tempfile.mkdtemp())
    program_dir = work / "programs"
    program_dir.mkdir()
    file_program = ["G91", "G1 X0.01 F300", "G1 X-0.01 F300", "G90"]
    (program_dir / "square.nc").write_text("\n".join(file_program) + "\n", encoding="utf-8")
    (work / "outside.nc").write_text("G0 X100\n", encoding="utf-8")

    progress_events: list[tuple[float, float | None]] = []

    async def on_message(message) -> None:
        if isinstance(message, ServerNotification) and isinstance(message.root, ProgressNotification):
            p = message.root.params
            progress_events.append((p.progress, p.total))

    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "mhs2core.server"],
        env={"MHS_SERIAL_PORT": port, "MHS_DEVICE_ID": "pico1", "MHS_PROGRAM_DIR": str(program_dir)},
    )

    results = {}

    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write, message_handler=on_message) as session:
            await session.initialize()

            result = await session.read_resource(AnyUrl("device://pico1/alarms"))
            import json

            alarms = json.loads(result.contents[0].text)
            print(f"alarms catalog: {len(alarms)} entries")
            results["alarms_nonempty"] = len(alarms) > 0

            result = await session.read_resource(AnyUrl("device://pico1/errors"))
            errors = json.loads(result.contents[0].text)
            print(f"errors catalog: {len(errors)} entries")
            results["errors_nonempty"] = len(errors) > 0

            await session.call_tool("acquire_control", {})

            result = await session.read_resource(AnyUrl("device://pico1/state"))
            start_x = json.loads(result.contents[0].text)["machine_position"][0]
            result = await session.call_tool("jog", {"axis": "X", "distance": 1.0, "feed_rate": 200})
            results["jog_out_ok"] = not result.isError
            await wait_idle(session, 20, x=start_x + 1.0)
            result = await session.call_tool("jog", {"axis": "X", "distance": -1.0, "feed_rate": 200})
            results["jog_back_ok"] = not result.isError
            await wait_idle(session, 20, x=start_x)
            print("jog out/back ->", "ok" if results["jog_out_ok"] and results["jog_back_ok"] else "FAIL")

            result = await session.read_resource(AnyUrl("device://pico1/settings"))
            settings = json.loads(result.contents[0].text)
            original_p0 = settings["0"]
            # grblHAL normalizes a Format_Decimal setting's stored value (echoes "9" back
            # as "9.0") - compare numerically, not as strings, and use "9" specifically
            # rather than a value that happens to already look normalized.
            probe_value = "9" if float(original_p0) != 9.0 else "8"
            result = await session.call_tool("set_setting", {"setting_id": 0, "value": probe_value})
            results["set_setting_ok"] = not result.isError
            result = await session.read_resource(AnyUrl("device://pico1/settings"))
            settings = json.loads(result.contents[0].text)
            results["set_setting_verified"] = float(settings["0"]) == float(probe_value)
            await session.call_tool("set_setting", {"setting_id": 0, "value": original_p0})
            result = await session.read_resource(AnyUrl("device://pico1/settings"))
            settings = json.loads(result.contents[0].text)
            results["set_setting_restored"] = float(settings["0"]) == float(original_p0)
            print(f"set_setting round trip ($0: {original_p0} -> {probe_value} -> {settings['0']})")

            program = "\n".join(["G91"] + ["G1 X0.01 F300", "G1 X-0.01 F300"] * 4)
            result = await session.call_tool(
                "run_gcode_program", {"program": program}, meta={"progressToken": "job1"}
            )
            job_info = json.loads(result.content[0].text)
            print("run_gcode_program ->", job_info)
            job = await wait_for_job(session, job_info["job_id"], 15)
            print("completed job:", job)
            results["job_completed"] = job["state"] == "completed" and job["lines_sent"] == job["lines_total"]
            results["progress_notifications_received"] = len(progress_events) > 0

            # run_gcode_program(file=): read server-side from MHS_PROGRAM_DIR.
            result = await session.call_tool("run_gcode_program", {"file": "square.nc"})
            file_info = json.loads(result.content[0].text)
            print("run_gcode_program(file=square.nc) ->", file_info)
            file_job = await wait_for_job(session, file_info["job_id"], 15)
            results["file_job_completed"] = (
                file_job["state"] == "completed" and file_job["lines_sent"] == FILE_PROGRAM_LINES
            )
            result = await session.call_tool("run_gcode_program", {"file": "../outside.nc"})
            print("run_gcode_program(file=../outside.nc) ->", result.content[0].text)
            results["file_escape_refused"] = result.isError and "outside MHS_PROGRAM_DIR" in result.content[0].text
            print(f"progress notifications received: {len(progress_events)}")

            # 41 lines - over MHS_CONFIRM_LINE_THRESHOLD, so confirm=True is required or
            # run_gcode_program only returns a preview (no job_id). Missing this was a real
            # stale-script bug, caught by running this script against grblHAL/Simulator.
            long_program = "\n".join(["G91"] + ["G4 P0.3", "G1 X0.01 F100", "G4 P0.3", "G1 X-0.01 F100"] * 10)
            result = await session.call_tool("run_gcode_program", {"program": long_program, "confirm": True})
            job_info2 = json.loads(result.content[0].text)
            await asyncio.sleep(0.3)
            cancel_result = await session.call_tool("cancel_job", {"job_id": job_info2["job_id"]})
            print("cancel_job ->", cancel_result.content[0].text)
            await asyncio.sleep(1.0)  # let the in-flight send_command() finish, loop exit
            job2 = await wait_for_job(session, job_info2["job_id"], 5)
            print("cancelled job:", job2)
            results["job_cancelled"] = job2["state"] == "cancelled" and job2["lines_sent"] < job2["lines_total"]

            await session.call_tool("release_control", {})

            # Let any moves from the cancelled job finish before the process exits.
            await asyncio.sleep(2.0)

    shutil.rmtree(work, ignore_errors=True)
    for name, ok in results.items():
        print(f"  {'ok' if ok else 'FAIL'}  {name}")
    all_ok = all(results.values())
    print("PASS" if all_ok else "FAIL")
    return 0 if all_ok else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))

#!/usr/bin/env python3
"""Verify run_gcode_program's confirm-required flow against real hardware.

    python scripts/confirm_test.py <serial-port>

A program over MHS_CONFIRM_LINE_THRESHOLD (default 20) lines, called without
confirm=True, must return a preview and touch nothing on the controller; the same
call with confirm=True must actually run it. Checks both, plus that a *short*
program (at/under the threshold) needs no confirmation at all.
"""

import asyncio
import json
import sys
import time
from pydantic import AnyUrl

from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client


async def wait_for_job(session: ClientSession, job_id: str, timeout: float) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        result = await session.read_resource(AnyUrl(f"device://pico1/jobs/{job_id}"))
        job = json.loads(result.contents[0].text)
        if job["state"] != "running":
            return job
        await asyncio.sleep(0.1)
    raise TimeoutError(f"job {job_id} still running after {timeout}s")


async def main() -> int:
    if len(sys.argv) != 2:
        sys.stderr.write("usage: confirm_test.py <serial-port>\n")
        return 2
    port = sys.argv[1]

    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "mhs2core.server"],
        env={"MHS_SERIAL_PORT": port, "MHS_DEVICE_ID": "pico1"},
    )

    results = {}

    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            await session.call_tool("acquire_control", {})

            state_before = json.loads((await session.read_resource(AnyUrl("device://pico1/state"))).contents[0].text)
            print("state before:", state_before["state"], state_before["machine_position"])

            long_program = "\n".join(["G91"] + ["G1 X0.01 F300", "G1 X-0.01 F300"] * 15)  # 31 lines
            result = await session.call_tool("run_gcode_program", {"program": long_program})
            info = json.loads(result.content[0].text)
            print("without confirm ->", info)
            results["asked_for_confirmation"] = info.get("status") == "confirmation_required"
            results["preview_has_lines"] = info.get("lines") == 31

            await asyncio.sleep(0.5)
            state_after_preview = await session.read_resource(AnyUrl("device://pico1/state"))
            state_after_preview = json.loads(state_after_preview.contents[0].text)
            print("state after unconfirmed call:", state_after_preview["state"])
            # compared with where it started, not with 0,0,0: an earlier script (program_test
            # cancels a job part-way) can leave the machine anywhere
            results["nothing_ran_without_confirm"] = (
                state_after_preview["machine_position"] == state_before["machine_position"]
            )

            result = await session.call_tool(
                "run_gcode_program", {"program": long_program, "confirm": True}
            )
            info2 = json.loads(result.content[0].text)
            print("with confirm=True ->", info2)
            results["confirmed_run_started"] = info2.get("status") == "started"
            if info2.get("job_id"):
                job = await wait_for_job(session, info2["job_id"], 20)
                print("confirmed job result:", job)
                results["confirmed_job_completed"] = job["state"] == "completed"

            short_program = "\n".join(["G91"] + ["G1 X0.01 F300", "G1 X-0.01 F300"] * 3)  # 7 lines
            result = await session.call_tool("run_gcode_program", {"program": short_program})
            info3 = json.loads(result.content[0].text)
            print("short program (no confirm needed) ->", info3)
            results["short_program_no_confirmation_needed"] = info3.get("status") == "started"
            if info3.get("job_id"):
                job3 = await wait_for_job(session, info3["job_id"], 10)
                results["short_job_completed"] = job3["state"] == "completed"

            await session.call_tool("release_control", {})

    for name, ok in results.items():
        print(f"  {'ok' if ok else 'FAIL'}  {name}")
    all_ok = all(results.values())
    print("PASS" if all_ok else "FAIL")
    return 0 if all_ok else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))

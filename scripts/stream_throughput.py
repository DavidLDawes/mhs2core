#!/usr/bin/env python3
"""Measure whether run_gcode_program's one-line-at-a-time streaming keeps grblHAL's
planner fed.

    python scripts/stream_throughput.py <serial-port-or-socket-url>

A measurement, not a pass/fail test. For each segment length it streams a dense
back-and-forth program of short G1 moves at the machine's max rate through the real
server (run_gcode_program, confirm=True), samples `.../state` throughout, and reports:

  - planner blocks free (`Bf`'s first number; the Pico's planner holds 400). A fed
    planner stays low; if streaming can't keep up, it climbs toward 400 while the
    machine is still running, which means starved;
  - job wall time vs. the motion time the program implies. A big gap means the
    stream, not the motion, was the bottleneck.

`ok` means a line was *planned*, not executed, so waiting for each `ok` only starves
the planner if lines are planned more slowly than they're consumed. This measures
whether that happens. Ends where it started (the program returns to its origin).
"""

import asyncio
import json
import statistics
import sys
import time

from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client

FEED = 500.0  # mm/min - this machine's $110 max rate
PLANNER_SIZE = 400  # the Pico's planner blocks (from $I OPT / Bf at idle)
CASES = [  # (segment length mm, segments)
    (0.1, 800),
    (0.02, 1500),
    (0.005, 2000),
]


def program(seg: float, n: int) -> str:
    half = n // 2
    lines = ["G91", f"G1 X{seg} F{FEED:g}"] + [f"X{seg}"] * (half - 1) + [f"X-{seg}"] * half + ["G90"]
    return "\n".join(lines)


async def state(session: ClientSession) -> dict:
    return json.loads((await session.read_resource("device://pico1/state")).contents[0].text)


async def run_case(session: ClientSession, seg: float, n: int) -> dict:
    motion_s = n * seg / (FEED / 60.0)
    result = await session.call_tool(
        "run_gcode_program", {"program": program(seg, n), "confirm": True}
    )
    job_id = json.loads(result.content[0].text)["job_id"]
    t0 = time.monotonic()

    samples = []  # (t, state, planner_free, lines_sent)
    job = {"state": "running"}
    while True:
        st = await state(session)
        job = json.loads((await session.read_resource(f"device://pico1/jobs/{job_id}")).contents[0].text)
        bf = st.get("fields", {}).get("Bf")
        if bf:
            samples.append((time.monotonic() - t0, st["state"], int(bf.split(",")[0]), job["lines_sent"]))
        if job["state"] != "running" and st["state"] == "Idle":
            break
        if time.monotonic() - t0 > motion_s * 4 + 30:
            break
        await asyncio.sleep(0.05)
    wall = time.monotonic() - t0

    # Steady state: while still streaming, after the planner has had a moment to fill.
    streaming = [s for s in samples if s[3] < n and s[0] > 1.0]
    free = [s[2] for s in streaming]
    starved = [s for s in streaming if s[1] == "Run" and s[2] >= PLANNER_SIZE - 5]
    return {
        "segment_mm": seg,
        "lines": n,
        "segment_ms": round(seg / (FEED / 60.0) * 1000, 2),
        "motion_s": round(motion_s, 1),
        "wall_s": round(wall, 1),
        "job": job["state"],
        "samples_while_streaming": len(streaming),
        "planner_free_median": statistics.median(free) if free else None,
        "planner_free_max": max(free) if free else None,
        "near_empty_samples": len(starved),
    }


async def main() -> int:
    if len(sys.argv) != 2:
        sys.stderr.write("usage: stream_throughput.py <serial-port-or-socket-url>\n")
        return 2
    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "mhs2core.server"],
        env={"MHS_SERIAL_PORT": sys.argv[1], "MHS_DEVICE_ID": "pico1"},
    )
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            await session.call_tool("acquire_control", {})
            print("idle state:", (await state(session))["fields"].get("Bf"))
            for seg, n in CASES:
                print(json.dumps(await run_case(session, seg, n)))
            await session.call_tool("release_control", {})
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))

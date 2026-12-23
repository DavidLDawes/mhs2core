#!/usr/bin/env python3
"""Verify that an emergency stop also stops what was still waiting to be sent.

    python scripts/stop_test.py <serial-port-or-socket-url>

Regression check for PLAN.md item 32: with a move queued behind a dwell, the stop killed the
dwell and then the move ran, because grblHAL accepts motion again right after a reset.
Queues moves of X by 1 mm behind a dwell, stops, and checks that X hasn't moved and that
every queued call failed; then that a new move works, there and back.

If this fails, X moves up to 3 mm. Works on the Pico and on grblHAL/Simulator in real-time
mode (`-t 1`).
"""

import asyncio
import json
import sys
import time

from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client


async def line(session: ClientSession, gcode: str) -> bool:
    return not (await session.call_tool("run_gcode_line", {"line": gcode})).isError


async def x_when_idle(session: ClientSession, timeout: float = 20) -> float:
    """X, once the machine has been Idle in the same place three times running."""
    deadline, last, streak = time.monotonic() + timeout, None, 0
    while time.monotonic() < deadline:
        state = json.loads((await session.read_resource("device://pico1/state")).contents[0].text)
        if state["state"] == "Alarm":
            await line(session, "$X")
        x = (state["machine_position"] or [None])[0]
        streak = streak + 1 if state["state"] == "Idle" and x == last else 0
        last = x
        if streak >= 3:
            return x
        await asyncio.sleep(0.1)
    raise TimeoutError(f"not Idle after {timeout:g} s: {state}")


async def main() -> int:
    if len(sys.argv) != 2:
        sys.stderr.write("usage: stop_test.py <serial-port>\n")
        return 2
    params = StdioServerParameters(
        command=sys.executable, args=["-m", "mhs2core.server"],
        env={"MHS_SERIAL_PORT": sys.argv[1], "MHS_DEVICE_ID": "pico1"},
    )
    results: dict[str, bool] = {}
    async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
        await session.initialize()
        start = await x_when_idle(session)
        calls = [asyncio.create_task(line(session, "G4 P20"))]
        await asyncio.sleep(0.3)
        calls += [asyncio.create_task(line(session, "G21 G91 G0 X1")) for _ in range(3)]
        await asyncio.sleep(0.3)
        await session.call_tool("emergency_stop", {})
        results["everything_queued_failed"] = not any(await asyncio.gather(*calls))
        await asyncio.sleep(1)
        results["nothing_moved"] = await x_when_idle(session) == start
        moved = await line(session, "G21 G91 G0 X1")
        results["new_moves_work"] = moved and abs(await x_when_idle(session) - start - 1) < 0.01
        await line(session, "G21 G91 G0 X-1")
        await line(session, "G90")
        await x_when_idle(session)
    for name, ok in results.items():
        print(f"{'PASS' if ok else 'FAIL'}  {name}")
    return 0 if all(results.values()) else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))

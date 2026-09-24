#!/usr/bin/env python3
"""Verify the server starts cleanly while the controller is still moving.

    python scripts/startup_while_moving_test.py <serial-port-or-socket-url>

Regression check for a real bug: the server reads `$481` with `$$` during startup, and
grblHAL rejects `$` commands with error:8 unless the controller is Idle. So a server
started while the machine was mid-move (e.g. a client restarting it while the planner
buffer drains) failed to start at all. Found when smoke_test.py exited mid-move and the
next script's server couldn't start.

Sends a ~3 s move over a raw connection (no server involved), closes it, starts the
server straight away, and checks the MCP session initializes and reads state. Then it
waits for Idle and moves back, so the machine ends where it started. Works against the
Pico and against grblHAL/Simulator in real-time mode (`-t 1`).
"""

import asyncio
import json
import sys
import time

import serial
from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client

MOVE = "G91 G1 X10 F200"  # 10 mm at 200 mm/min: ~3 s of motion
MOVE_BACK_MM = -10.0


def start_move_raw(port: str) -> str:
    """Queue the move over a plain connection and wait only for its `ok` (accepted,
    not finished), then disconnect - leaving the controller in Run for the server."""
    link = serial.serial_for_url(port, baudrate=115200, timeout=0.2)
    time.sleep(0.3)
    link.reset_input_buffer()
    link.write((MOVE + "\n").encode())
    seen, deadline = b"", time.monotonic() + 5
    while b"ok" not in seen and b"error" not in seen and time.monotonic() < deadline:
        seen += link.read(4096)
    print("raw reply to the move:", seen.decode(errors="replace").strip().splitlines()[-3:])
    link.write(b"?")
    time.sleep(0.2)
    status = link.read(4096).decode(errors="replace")
    link.close()
    return status


async def wait_idle(session: ClientSession, timeout: float, x: float | None = None) -> dict:
    # Settled = three non-moving reads in a row with the same position, and - when the
    # caller knows where the axis should end up - X at that target. Stability alone
    # isn't enough: if the move starts late (a loaded CI runner can delay the
    # simulator's motion thread), three reads of the *old* Idle position satisfy it
    # before motion has begun. Seen twice in CI as limits_test reading X mid-move.
    deadline, streak, last = time.monotonic() + timeout, 0, None
    while True:
        state = json.loads((await session.read_resource("device://pico1/state")).contents[0].text)
        key = (state["state"], tuple(state["machine_position"] or ()))
        if state["state"] in ("Run", "Jog", "Home", "Unresponsive"):
            streak = 0
        else:
            streak = streak + 1 if key == last else 1
        at_target = x is None or (state["machine_position"] and abs(state["machine_position"][0] - x) < 0.01)
        if (streak >= 3 and at_target) or time.monotonic() > deadline:
            return state
        last = key
        await asyncio.sleep(0.05)


async def main() -> int:
    if len(sys.argv) != 2:
        sys.stderr.write("usage: startup_while_moving_test.py <serial-port-or-socket-url>\n")
        return 2
    port = sys.argv[1]
    results = {}

    status = start_move_raw(port)
    print("controller status right before server start:", status.strip().splitlines()[-1:] or status)
    results["was_moving_at_start"] = "<Run" in status

    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "mhs2core.server"],
        env={"MHS_SERIAL_PORT": port, "MHS_DEVICE_ID": "pico1"},
    )
    try:
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                results["server_started"] = True
                state = json.loads((await session.read_resource("device://pico1/state")).contents[0].text)
                print("state after server start:", state["state"])

                state = await wait_idle(session, 30)
                print("settled:", state["state"])
                settled_x = state["machine_position"][0]
                results["settled_idle"] = state["state"] == "Idle"

                result = await session.call_tool(
                    "move_axis", {"axis": "X", "target": MOVE_BACK_MM, "mode": "relative", "feed_rate": 500}
                )
                results["moved_back"] = not result.isError
                state = await wait_idle(session, 30, x=settled_x + MOVE_BACK_MM)
                print("after moving back:", state["state"], state.get("machine_position"))
                results["back_idle"] = state["state"] == "Idle"
    except Exception as e:  # the pre-fix failure: the server dies during startup
        print("server failed to start:", repr(e)[:300])
        results.setdefault("server_started", False)

    for name, ok in results.items():
        print(f"  {'ok' if ok else 'FAIL'}  {name}")
    all_ok = all(results.values())
    print("PASS" if all_ok else "FAIL")
    return 0 if all_ok else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))

#!/usr/bin/env python3
"""Verify that a command whose caller stopped waiting doesn't disturb the next one.

    python scripts/late_reply_test.py <serial-port-or-socket-url>

Regression check for PLAN.md item 26. The controller answers lines in order and says
nothing about which line an answer belongs to, so a reply nobody waited for used to be
taken as the *next* command's. Three ways to stop waiting, each followed straight away by
an `info` read, which is only right if it got its own reply:

  1. the MCP client cancels the call (what Esc does in Claude Code);
  2. an emergency stop kills the line: core then never answers it, so the call must fail
     promptly instead of holding the link until its timeout;
  3. the call times out (30 s) while the controller is still working on the line.

Uses only dwells (G4), so nothing moves. Takes about 45 s. Works on the Pico and on
grblHAL/Simulator in real-time mode (`-t 1`).
"""

import asyncio
import json
import sys
import time

from mcp import ClientSession, types
from mcp.client.stdio import StdioServerParameters, stdio_client


async def read(session: ClientSession, what: str) -> dict:
    return json.loads((await session.read_resource(f"device://pico1/{what}")).contents[0].text)


async def line(session: ClientSession, gcode: str) -> tuple[bool, str, float]:
    """(succeeded, text, seconds taken)"""
    start = time.monotonic()
    result = await session.call_tool("run_gcode_line", {"line": gcode})
    return not result.isError, result.content[0].text, time.monotonic() - start


async def info_ok(session: ClientSession, expected: dict) -> bool:
    try:
        got = await read(session, "info")
    except Exception as e:
        print("  info failed:", e)
        return False
    if got != expected:
        print("  info differs:", got)
    return got == expected


async def ensure_idle(session: ClientSession, timeout: float = 10.0) -> str:
    """Unlock if a reset left an alarm, and wait for Idle."""
    deadline = time.monotonic() + timeout
    while True:
        state = (await read(session, "state"))["state"]
        if state == "Idle" or time.monotonic() > deadline:
            return state
        if state == "Alarm":
            await line(session, "$X")
        await asyncio.sleep(0.1)


async def main() -> int:
    if len(sys.argv) != 2:
        sys.stderr.write("usage: late_reply_test.py <serial-port-or-socket-url>\n")
        return 2
    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "mhs2core.server"],
        env={"MHS_SERIAL_PORT": sys.argv[1], "MHS_DEVICE_ID": "pico1"},
    )
    results: dict[str, bool] = {}
    async with stdio_client(params) as (r, w), ClientSession(r, w) as session:
        await session.initialize()
        results["idle_at_start"] = await ensure_idle(session) == "Idle"
        info = await read(session, "info")

        print("1. cancel a call while the controller is busy with it")
        request_id = session._request_id  # the id the next request will get
        call = asyncio.create_task(line(session, "G4 P3"))
        await asyncio.sleep(0.5)
        await session.send_notification(
            types.ClientNotification(
                types.CancelledNotification(
                    method="notifications/cancelled",
                    params=types.CancelledNotificationParams(requestId=request_id),
                )
            )
        )
        try:
            print("  cancelled call:", await call)
        except Exception as e:
            print("  cancelled call:", e)
        start = time.monotonic()
        results["info_right_after_cancel"] = await info_ok(session, info)
        waited = time.monotonic() - start
        print(f"  info took {waited:.1f}s")
        # It had to sit out the rest of the dwell, or this proved nothing.
        results["info_waited_for_the_owed_reply"] = waited > 1

        print("2. emergency stop during a 20 s dwell")
        call = asyncio.create_task(line(session, "G4 P20"))
        await asyncio.sleep(0.5)
        await session.call_tool("emergency_stop", {})
        ok, text, took = await call
        print(f"  dwell ended after {took:.1f}s: {text}")
        results["reset_fails_the_call_promptly"] = not ok and "was reset" in text and took < 5
        results["idle_after_reset"] = await ensure_idle(session) == "Idle"
        results["info_right_after_reset"] = await info_ok(session, info)

        print("3. a 33 s dwell outlasting the 30 s timeout")
        ok, text, took = await line(session, "G4 P33")
        print(f"  gave up after {took:.1f}s: {text}")
        results["long_line_times_out"] = not ok and "no reply" in text
        results["info_right_after_timeout"] = await info_ok(session, info)
        results["idle_at_end"] = await ensure_idle(session) == "Idle"

    for name, passed in results.items():
        print("PASS" if passed else "FAIL", name)
    return 0 if all(results.values()) else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))

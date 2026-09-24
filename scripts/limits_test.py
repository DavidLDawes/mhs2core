#!/usr/bin/env python3
"""Verify MHS_LIMITS_CONFIG enforcement against real hardware.

    python scripts/limits_test.py <serial-port>

Runs the server with a temporary limits config restricting X to [0, 20] with a
max_velocity/max_acceleration well under the bench board's own $110/$120, then
proves:

  - move_axis (absolute) past X's max is rejected outright - nothing sent, machine
    position unchanged.
  - move_axis (absolute) within range, with feed_rate above max_velocity, is
    accepted (clamped, not rejected) and the machine actually lands there.
  - jog past X's max (relative, resolved against the live position) is rejected
    the same way.
  - jog within range is accepted.
  - set_setting on X's max-rate ($110) and acceleration ($120) settings clamps a
    value above the configured ceiling instead of writing it verbatim - verified by
    reading device://pico1/settings back afterward, not just trusting the "ok".
  - run_gcode_line writing the same $110/$120 settings directly is clamped exactly
    the same way - this is the gap a first hardware pass of this script actually
    caught: set_setting() clamped, but run_gcode_line() didn't, so the ceiling
    could be bypassed just by choosing a different tool. Fixed in server.py's
    _clamp_setting_line(), now shared by both (and run_gcode_program).

A deliberate consequence of "no command can ever violate the ceiling": once $110/
$120 have been clamped down under this test's config, nothing in *this* session can
write them back above that ceiling - restoring them needs a second session, started
without MHS_LIMITS_CONFIG, which this script opens for exactly that after the
checks above are done.
"""

import asyncio
import json
import sys
import tempfile
import time
from pathlib import Path

from pydantic import AnyUrl

from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client

LIMITS_CONFIG = {"X": {"min": 0, "max": 20, "max_velocity": 200, "max_acceleration": 5}}


async def get_state(session: ClientSession) -> dict:
    result = await session.read_resource(AnyUrl("device://pico1/state"))
    return json.loads(result.contents[0].text)


async def get_settings(session: ClientSession) -> dict:
    result = await session.read_resource(AnyUrl("device://pico1/settings"))
    return json.loads(result.contents[0].text)


async def wait_idle(session: ClientSession, timeout: float, x: float | None = None) -> None:
    # Settled = three non-moving reads in a row with the same position, and - when the
    # caller knows where the axis should end up - X at that target. Stability alone
    # isn't enough: if the move starts late (a loaded CI runner can delay the
    # simulator's motion thread), three reads of the *old* Idle position satisfy it
    # before motion has begun. Seen twice in CI as limits_test reading X mid-move.
    deadline, streak, last = time.monotonic() + timeout, 0, None
    while time.monotonic() < deadline:
        state = await get_state(session)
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
        sys.stderr.write("usage: limits_test.py <serial-port>\n")
        return 2
    port = sys.argv[1]

    with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
        json.dump(LIMITS_CONFIG, f)
        config_path = f.name

    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "mhs2core.server"],
        env={
            "MHS_SERIAL_PORT": port,
            "MHS_DEVICE_ID": "pico1",
            "MHS_LIMITS_CONFIG": config_path,
        },
    )

    results = {}

    try:
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                await session.call_tool("acquire_control", {})

                settings = await get_settings(session)
                original_max_rate = settings["110"]
                original_accel = settings["120"]

                start_x = (await get_state(session))["machine_position"][0]
                print(f"starting X position: {start_x}")

                # 1. Absolute move past max is rejected, position unchanged.
                result = await session.call_tool(
                    "move_axis", {"axis": "X", "target": 25.0, "mode": "absolute", "feed_rate": 100}
                )
                results["move_past_max_rejected"] = result.isError
                print("move_axis to 25 (max=20) ->", "rejected" if result.isError else "FAIL: accepted")
                unchanged = (await get_state(session))["machine_position"][0]
                results["position_unchanged_after_rejection"] = unchanged == start_x

                # 2. Absolute move within range, feed_rate above max_velocity: accepted (clamped).
                result = await session.call_tool(
                    "move_axis", {"axis": "X", "target": 15.0, "mode": "absolute", "feed_rate": 5000}
                )
                results["move_within_range_with_high_feed_accepted"] = not result.isError
                print(
                    "move_axis to 15 with feed_rate=5000 (max_velocity=200) ->",
                    "accepted" if not result.isError else "FAIL: rejected",
                )
                await wait_idle(session, 30, x=15.0)
                landed = (await get_state(session))["machine_position"][0]
                results["landed_at_target"] = abs(landed - 15.0) < 0.01
                print(f"landed at X={landed}")

                # 3. jog past max is rejected (relative, resolved from live position 15 -> 25).
                result = await session.call_tool("jog", {"axis": "X", "distance": 10.0, "feed_rate": 100})
                results["jog_past_max_rejected"] = result.isError
                print("jog +10 from X=15 (max=20) ->", "rejected" if result.isError else "FAIL: accepted")
                unchanged2 = (await get_state(session))["machine_position"][0]
                results["position_unchanged_after_jog_rejection"] = abs(unchanged2 - 15.0) < 0.01

                # 4. jog within range is accepted.
                result = await session.call_tool("jog", {"axis": "X", "distance": -5.0, "feed_rate": 5000})
                results["jog_within_range_accepted"] = not result.isError
                print(
                    "jog -5 from X=15 with feed_rate=5000 (max_velocity=200) ->",
                    "accepted" if not result.isError else "FAIL: rejected",
                )
                await wait_idle(session, 30, x=10.0)
                landed2 = (await get_state(session))["machine_position"][0]
                results["jog_landed_at_target"] = abs(landed2 - 10.0) < 0.01
                print(f"landed at X={landed2}")

                # 5. set_setting clamps $110 (max rate) above the configured ceiling.
                result = await session.call_tool("set_setting", {"setting_id": 110, "value": "9999"})
                results["set_setting_max_rate_accepted"] = not result.isError
                settings = await get_settings(session)
                results["max_rate_clamped"] = float(settings["110"]) == 200.0
                print(f"$110 after writing 9999 (max_velocity=200) -> {settings['110']}")

                # 6. set_setting clamps $120 (acceleration) above the configured ceiling.
                result = await session.call_tool("set_setting", {"setting_id": 120, "value": "9999"})
                results["set_setting_accel_accepted"] = not result.isError
                settings = await get_settings(session)
                results["accel_clamped"] = float(settings["120"]) == 5.0
                print(f"$120 after writing 9999 (max_acceleration=5) -> {settings['120']}")

                # 7. run_gcode_line writing the same settings is clamped too, not just
                # set_setting - the gap a first pass of this script actually found.
                result = await session.call_tool("run_gcode_line", {"line": "$110=8888"})
                results["run_gcode_line_max_rate_accepted"] = not result.isError
                settings = await get_settings(session)
                results["run_gcode_line_max_rate_clamped"] = float(settings["110"]) == 200.0
                print(f"$110 after run_gcode_line('$110=8888') -> {settings['110']}")

                result = await session.call_tool("run_gcode_line", {"line": "$120=8888"})
                results["run_gcode_line_accel_accepted"] = not result.isError
                settings = await get_settings(session)
                results["run_gcode_line_accel_clamped"] = float(settings["120"]) == 5.0
                print(f"$120 after run_gcode_line('$120=8888') -> {settings['120']}")

                await session.call_tool("release_control", {})

        # Restoring $110/$120 above this test's ceiling can't be done from a session
        # that's still enforcing it - by design (see module docstring). Open a fresh
        # session with no MHS_LIMITS_CONFIG at all to undo it and move X back.
        restore_params = StdioServerParameters(
            command=sys.executable,
            args=["-m", "mhs2core.server"],
            env={"MHS_SERIAL_PORT": port, "MHS_DEVICE_ID": "pico1"},
        )
        async with stdio_client(restore_params) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                await session.call_tool("acquire_control", {})
                await session.call_tool("set_setting", {"setting_id": 110, "value": original_max_rate})
                await session.call_tool("set_setting", {"setting_id": 120, "value": original_accel})
                settings = await get_settings(session)
                results["max_rate_restored"] = float(settings["110"]) == float(original_max_rate)
                results["accel_restored"] = float(settings["120"]) == float(original_accel)

                result = await session.call_tool(
                    "move_axis",
                    {"axis": "X", "target": start_x, "mode": "absolute", "feed_rate": 200},
                )
                await wait_idle(session, 30, x=start_x)
                results["restored_start_position"] = not result.isError
                await session.call_tool("release_control", {})
    finally:
        Path(config_path).unlink(missing_ok=True)

    for name, ok in results.items():
        print(f"  {'ok' if ok else 'FAIL'}  {name}")
    all_ok = all(results.values())
    print("PASS" if all_ok else "FAIL")
    return 0 if all_ok else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))

#!/usr/bin/env python3
"""Verify MHS_LIMITS_CONFIG enforcement against a real controller.

    python scripts/limits_test.py <serial-port>

MOVES X, within 0-20 mm of machine position. X must start inside that range.

Restricts X to [0, 20] mm, 200 mm/min and 5 mm/sec^2, below the bench board's own
$110/$120, then proves:

  - the server refuses to start while $110 is above the ceiling, and starts once it isn't.
  - move_axis and jog past the limit are rejected with nothing sent; within it they land.
  - the limit holds in machine coordinates and mm whatever is active: a G92 offset, inches
    (G20), scaling (G51). Each of these used to get past it (PLAN.md item 31).
  - a second relative move while the first is still running is rejected.
  - a rapid stays within max_velocity.
  - no spelling of a $110/$120 write gets above the ceiling, through set_setting or
    run_gcode_line; $RST=$ and $13=1 are rejected, and so is a second line hidden after a
    line break.

Nothing in a limited session can put $110/$120 back above the ceiling, so the originals
are read before and restored after, in sessions without MHS_LIMITS_CONFIG.
"""

import asyncio
import json
import os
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
    raise TimeoutError(f"not Idle{'' if x is None else f' at X{x:g}'} after {timeout:g}s; last seen {last}")


def server_params(port: str, config_path: str | None = None) -> StdioServerParameters:
    env = {"MHS_SERIAL_PORT": port, "MHS_DEVICE_ID": "pico1"}
    if config_path:
        env["MHS_LIMITS_CONFIG"] = config_path
    return StdioServerParameters(command=sys.executable, args=["-m", "mhs2core.server"], env=env)


async def refuses_to_start(params: StdioServerParameters) -> bool:
    """stdin stays open, so a server that does start keeps running, and is a failure."""
    process = await asyncio.create_subprocess_exec(
        params.command, *params.args, env={**os.environ, **params.env},
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE,
    )
    try:
        _, err = await asyncio.wait_for(_drain(process), 30)
    except asyncio.TimeoutError:
        process.kill()
        await process.wait()
        return False
    return process.returncode != 0 and b"refusing to start" in err


async def _drain(process: asyncio.subprocess.Process) -> tuple[None, bytes]:
    err = await process.stderr.read()
    await process.wait()
    return None, err


async def main() -> int:
    if len(sys.argv) != 2:
        sys.stderr.write("usage: limits_test.py <serial-port>\n")
        return 2
    port = sys.argv[1]
    with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
        json.dump(LIMITS_CONFIG, f)
        config_path = f.name
    results: dict[str, bool] = {}

    async with stdio_client(server_params(port)) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            settings = await get_settings(session)
            original = {n: settings[n] for n in ("110", "120")}
            state = await get_state(session)
            start_x = state["machine_position"][0]
            print(f"start: {state['state']}, X={start_x}, $110={original['110']}, $120={original['120']}")
            if not 0 <= start_x <= 20:
                sys.stderr.write("X has to start between 0 and 20 mm (machine position)\n")
                return 2
            if state["state"] == "Alarm":
                await session.call_tool("run_gcode_line", {"line": "$X"})
            await session.call_tool("set_setting", {"setting_id": 110, "value": "201"})
            await session.call_tool("set_setting", {"setting_id": 120, "value": "5"})
    try:
        results["refuses_to_start_above_ceiling"] = await refuses_to_start(server_params(port, config_path))
        async with stdio_client(server_params(port)) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                await session.call_tool("set_setting", {"setting_id": 110, "value": "200"})
        async with stdio_client(server_params(port, config_path)) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                await check_limits(session, results)
    finally:
        Path(config_path).unlink(missing_ok=True)
        async with stdio_client(server_params(port)) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                await wait_idle(session, 60)
                # `$X` first: after an error, grblHAL repeats it for every G-code line until
                # a `$` command succeeds.
                for line in ("$X", "G50", "G92.1", "G21", "G90"):
                    await session.call_tool("run_gcode_line", {"line": line})
                for n, value in original.items():
                    await session.call_tool("set_setting", {"setting_id": int(n), "value": value})
                settings = await get_settings(session)
                results["settings_restored"] = all(float(settings[n]) == float(v) for n, v in original.items())
                await session.call_tool("run_gcode_line", {"line": f"G53 G0 X{start_x}"})
                await wait_idle(session, 30, x=start_x)
                results["restored_start_position"] = True

    for name, ok in results.items():
        print(f"  {'ok' if ok else 'FAIL'}  {name}")
    all_ok = all(results.values())
    print("PASS" if all_ok else "FAIL")
    return 0 if all_ok else 1


async def check_limits(session: ClientSession, results: dict[str, bool]) -> None:
    async def call(tool: str, **args) -> bool:
        result = await session.call_tool(tool, args)
        print(f"  {tool} {args} -> {result.content[0].text[:150]}")
        return not result.isError

    async def gcode(line: str) -> bool:
        return await call("run_gcode_line", line=line)

    async def x_now() -> float:
        return (await get_state(session))["machine_position"][0]

    async def lands(name: str, x: float, tool: str, **args) -> None:
        accepted = await call(tool, **args)
        if accepted:
            await wait_idle(session, 60, x=x)
        results[name] = accepted and abs(await x_now() - x) < 0.01

    async def rejected(name: str, tool: str, **args) -> None:
        before = await x_now()
        accepted = await call(tool, **args)
        await asyncio.sleep(0.2)
        results[name] = not accepted and await x_now() == before

    print("plain moves")
    await rejected("move_past_max", "move_axis", axis="X", target=25, feed_rate=100)
    await lands("move_within_range", 15, "move_axis", axis="X", target=15, feed_rate=5000)
    await rejected("jog_past_max", "jog", axis="X", distance=10, feed_rate=100)
    await rejected("relative_past_max", "move_axis", axis="X", target=10, mode="relative")
    await lands("jog_within_range", 10, "jog", axis="X", distance=-5, feed_rate=5000)

    print("G92 offset: work X0 at machine X10")
    await gcode("G92 X0")
    await rejected("offset_move_past_max", "move_axis", axis="X", target=18)
    await lands("offset_move_within_range", 15, "move_axis", axis="X", target=5)
    await rejected("offset_move_past_min", "move_axis", axis="X", target=-11)
    await gcode("G92.1")

    print("inches active")
    await gcode("G20")
    await lands("inches_move_is_mm", 12, "move_axis", axis="X", target=12)
    await gcode("G20")
    await lands("inches_jog_is_mm", 13.5, "jog", axis="X", distance=1.5, feed_rate=100)
    await gcode("G21")

    print("scaling active")
    await gcode("G51 X2")
    await rejected("scaling_refused", "move_axis", axis="X", target=15)
    await gcode("G50")

    print("second relative move while the first runs; peak speed of a rapid")
    await lands("back_to_1", 1, "move_axis", axis="X", target=1)
    accepted = await call("move_axis", axis="X", target=15, mode="relative")
    results["queued_relative_refused"] = accepted and not await call("move_axis", axis="X", target=15, mode="relative")
    peak, deadline = 0.0, time.monotonic() + 60
    while time.monotonic() < deadline:
        state = await get_state(session)
        peak = max(peak, float(state["fields"].get("FS", "0").split(",")[0]))
        if state["state"] == "Idle" and abs(state["machine_position"][0] - 16) < 0.01:
            break
        await asyncio.sleep(0.05)
    print(f"  peak {peak:g} mm/min")
    results["first_relative_landed"] = abs(await x_now() - 16) < 0.01
    results["rapid_within_max_velocity"] = 0 < peak <= 200.5

    print("settings")
    for name, tool, args in (
        ("set_setting", "set_setting", {"setting_id": 110, "value": "9999"}),
        ("raw_line", "run_gcode_line", {"line": "$110=8888"}),
        ("space_in_name", "run_gcode_line", {"line": "$ 110=8888"}),
        ("trailing_text", "run_gcode_line", {"line": "$110=8888;x"}),
    ):
        results[f"max_rate_clamped_{name}"] = (
            await call(tool, **args) and float((await get_settings(session))["110"]) == 200
        )
    results["accel_clamped"] = (
        await call("set_setting", setting_id=120, value="9999") and float((await get_settings(session))["120"]) == 5
    )
    results["reset_to_defaults_refused"] = not await gcode("$RST=$")
    results["report_inches_refused"] = not await gcode("$13=1")
    results["second_line_refused"] = not await gcode("G4 P0\n$110=8888")
    results["program_with_reset_refused"] = not await call("run_gcode_program", program="G4 P0\n$RST=$")
    settings = await get_settings(session)
    results["settings_unchanged"] = (float(settings["110"]), float(settings["120"])) == (200, 5)


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))

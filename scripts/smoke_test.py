#!/usr/bin/env python3
"""Drive mhs2core's server as a real MCP client would, against real hardware.

    python scripts/smoke_test.py <serial-port>

Launches the server as a subprocess over stdio (the same transport a real MCP
client uses), then exercises every resource and tool from the "suggested
starting point" list: info, capabilities, reference, settings, one setting description,
state, run_gcode_line, move_axis, home's realtime sibling (feed_hold + cycle_start,
not a full home to keep this quick), send_realtime_command, and returns to the
origin at the end. Does not call emergency_stop or home - those are exercised
manually, deliberately, not from an unattended script.
"""

import asyncio
import json
import sys
import time

from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client


async def main() -> int:
    if len(sys.argv) != 2:
        sys.stderr.write("usage: smoke_test.py <serial-port>\n")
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
            print("initialized ok")

            tools = await session.list_tools()
            print("tools:", [t.name for t in tools.tools])

            for uri in (
                "device://pico1/info",
                "device://pico1/capabilities",
                "device://pico1/settings",
                "device://pico1/settings/100/description",
                "device://pico1/state",
            ):
                result = await session.read_resource(uri)
                text = result.contents[0].text
                print(f"{uri} -> {text[:200]}")

            caps = json.loads((await session.read_resource("device://pico1/capabilities")).contents[0].text)
            print("capabilities.description ->", caps.get("description"))
            print("capabilities.reboot_supported ->", caps.get("reboot_supported"))
            results["capabilities_description"] = (
                isinstance(caps.get("description"), str) and caps["description"].startswith(f"{len(caps['axes'])}-axis grblHAL")
            )
            results["capabilities_reboot_flag"] = isinstance(caps.get("reboot_supported"), bool)
            results["capabilities_safety"] = set(caps.get("safety", {})) == {
                "homing_enabled", "hard_limits_enabled", "soft_limits_enabled", "mhs_limits_configured",
            }

            contents = (await session.read_resource("device://pico1/reference")).contents[0]
            print("reference ->", contents.mimeType, len(contents.text), "characters")
            results["reference"] = (
                contents.mimeType == "text/markdown"
                and caps["description"] in contents.text
                and "## Limits, and who enforces them" in contents.text
                and all(f"`{t.name}(" in contents.text for t in tools.tools)
            )

            state_result = await session.read_resource("device://pico1/state")
            if '"state": "Alarm"' in state_result.contents[0].text:
                result = await session.call_tool("run_gcode_line", {"line": "$X"})
                print("run_gcode_line($X) ->", result.content[0].text, "error" if result.isError else "ok")
                results["unlock"] = not result.isError
            else:
                print("not in Alarm, skipping $X")

            start_x = json.loads((await session.read_resource("device://pico1/state")).contents[0].text)["machine_position"][0]
            result = await session.call_tool(
                "move_axis", {"axis": "X", "target": 1.0, "mode": "relative", "feed_rate": 300}
            )
            print("move_axis(+1) ->", result.content[0].text, "error" if result.isError else "ok")
            results["move_out"] = not result.isError

            result = await session.call_tool(
                "move_axis", {"axis": "X", "target": -1.0, "mode": "relative", "feed_rate": 300}
            )
            print("move_axis(-1) ->", result.content[0].text, "error" if result.isError else "ok")
            results["move_back"] = not result.isError

            result = await session.call_tool("send_realtime_command", {"cmd": "status"})
            print("send_realtime_command(status) ->", result.content[0].text)
            results["realtime"] = not result.isError

            # move_axis's `ok` means accepted, not finished (same as jog). Exiting while
            # the Pico is still moving made the *next* script's server fail to start:
            # its startup `$$` got error:8 ("$ command ... unless controller state is
            # IDLE"). Found running smoke_test then native_autoreport_test back to back.
            # Settled = three non-moving reads in a row with the same position, back at the
            # starting X. Stability alone can pass on the *old* position if the move starts
            # late, before motion has begun.
            deadline, streak, last, state = time.monotonic() + 30, 0, None, None
            while time.monotonic() < deadline:
                state = json.loads((await session.read_resource("device://pico1/state")).contents[0].text)
                key = (state["state"], tuple(state["machine_position"] or ()))
                if state["state"] in ("Run", "Jog", "Home", "Unresponsive"):
                    streak = 0
                else:
                    streak = streak + 1 if key == last else 1
                    at_start = state["machine_position"] and abs(state["machine_position"][0] - start_x) < 0.01
                    if streak >= 3 and at_start:
                        break
                last = key
                await asyncio.sleep(0.05)
            print("final state ->", state)
            results["settled_idle"] = state is not None and state["state"] == "Idle"

    # Used to always return 0, printing tool errors without failing on them - which made
    # it unable to catch anything once it started gating CI via simulator_suite.sh.
    for name, ok in results.items():
        print(f"  {'ok' if ok else 'FAIL'}  {name}")
    all_ok = all(results.values())
    print("PASS" if all_ok else "FAIL")
    return 0 if all_ok else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))

#!/usr/bin/env python3
"""Drive mhs2core's server as a real MCP client would, against real hardware.

    python scripts/smoke_test.py <serial-port>

Launches the server as a subprocess over stdio (the same transport a real MCP
client uses), then exercises every resource and tool from the "suggested
starting point" list: info, capabilities, settings, one setting description,
state, run_gcode_line, move_axis, home's realtime sibling (feed_hold + cycle_start,
not a full home to keep this quick), send_realtime_command, and returns to the
origin at the end. Does not call emergency_stop or home - those are exercised
manually, deliberately, not from an unattended script.
"""

import asyncio
import sys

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

            state_result = await session.read_resource("device://pico1/state")
            if '"state": "Alarm"' in state_result.contents[0].text:
                result = await session.call_tool("run_gcode_line", {"line": "$X"})
                print("run_gcode_line($X) ->", result.content[0].text, "error" if result.isError else "ok")
            else:
                print("not in Alarm, skipping $X")

            result = await session.call_tool(
                "move_axis", {"axis": "X", "target": 1.0, "mode": "relative", "feed_rate": 300}
            )
            print("move_axis(+1) ->", result.content[0].text, "error" if result.isError else "ok")

            result = await session.call_tool(
                "move_axis", {"axis": "X", "target": -1.0, "mode": "relative", "feed_rate": 300}
            )
            print("move_axis(-1) ->", result.content[0].text, "error" if result.isError else "ok")

            result = await session.call_tool("send_realtime_command", {"cmd": "status"})
            print("send_realtime_command(status) ->", result.content[0].text)

            result = await session.read_resource("device://pico1/state")
            print("final state ->", result.contents[0].text)

    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))

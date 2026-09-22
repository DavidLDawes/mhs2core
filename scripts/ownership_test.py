#!/usr/bin/env python3
"""Verify acquire_control/release_control against real hardware, single-session.

    python scripts/ownership_test.py <serial-port>

stdio transport is one server process per client, so a genuine two-session
contention test isn't possible here - that's covered by tests/test_ownership.py's
unit tests instead (mocked sessions), which is the only way to exercise the
rejection path at all. This script instead proves the real, end-to-end plumbing
works from one session's point of view: acquiring succeeds, a gated tool
(move_axis) works while holding the claim, releasing succeeds, and the gated tool
still works afterward (nobody holds the claim). Also confirms the ungated tool
(send_realtime_command) works regardless.
"""

import asyncio
import sys

from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client


async def main() -> int:
    if len(sys.argv) != 2:
        sys.stderr.write("usage: ownership_test.py <serial-port>\n")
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

            result = await session.call_tool("acquire_control", {})
            token = result.content[0].text
            print("acquire_control ->", token, "error" if result.isError else "ok")
            results["acquire_ok"] = not result.isError

            result = await session.call_tool("acquire_control", {})
            print("acquire_control again (idempotent) ->", result.content[0].text)
            results["acquire_idempotent"] = result.content[0].text == token

            result = await session.call_tool(
                "move_axis", {"axis": "X", "target": 1.0, "mode": "relative", "feed_rate": 200}
            )
            print("move_axis while holding claim ->", "error" if result.isError else "ok")
            results["move_while_held"] = not result.isError

            result = await session.call_tool(
                "move_axis", {"axis": "X", "target": -1.0, "mode": "relative", "feed_rate": 200}
            )
            results["move_back_while_held"] = not result.isError

            result = await session.call_tool("send_realtime_command", {"cmd": "status"})
            print("send_realtime_command (ungated) ->", "error" if result.isError else "ok")
            results["ungated_tool_ok"] = not result.isError

            result = await session.call_tool("release_control", {})
            print("release_control ->", result.content[0].text)
            results["release_ok"] = result.content[0].text == "released"

            result = await session.call_tool("release_control", {})
            print("release_control again (already released) ->", result.content[0].text)
            results["release_again_harmless"] = result.content[0].text == "not held by this session"

            result = await session.call_tool(
                "move_axis", {"axis": "X", "target": 0.5, "mode": "relative", "feed_rate": 200}
            )
            print("move_axis with no claim held ->", "error" if result.isError else "ok")
            results["move_after_release_ok"] = not result.isError

            result = await session.call_tool(
                "move_axis", {"axis": "X", "target": -0.5, "mode": "relative", "feed_rate": 200}
            )
            results["move_back_after_release_ok"] = not result.isError

    for name, ok in results.items():
        print(f"  {'ok' if ok else 'FAIL'}  {name}")
    all_ok = all(results.values())
    print("PASS" if all_ok else "FAIL")
    return 0 if all_ok else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))

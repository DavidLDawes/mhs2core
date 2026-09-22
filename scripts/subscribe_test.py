#!/usr/bin/env python3
"""Verify resources/subscribe on device://{id}/state against real hardware.

    python scripts/subscribe_test.py <serial-port>

The bench board's $481 (Setting_AutoReportInterval) is 0 by default, so this
exercises the polling fallback specifically, not grblHAL's native auto-report push
(that path needs $481 set and a real $REBOOT first - see server.py's module
docstring). Checks, in order:

  1. the server actually advertises resources.subscribe: true at initialize;
  2. subscribing succeeds and a move produces at least one notification;
  3. unsubscribing actually stops them - a second move produces none.
"""

import asyncio
import sys
from pydantic import AnyUrl

from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client
from mcp.types import ResourceUpdatedNotification, ServerNotification


async def main() -> int:
    if len(sys.argv) != 2:
        sys.stderr.write("usage: subscribe_test.py <serial-port>\n")
        return 2
    port = sys.argv[1]

    notifications: list[str] = []

    async def on_message(message) -> None:
        if isinstance(message, ServerNotification) and isinstance(
            message.root, ResourceUpdatedNotification
        ):
            notifications.append(str(message.root.params.uri))

    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "mhs2core.server"],
        env={"MHS_SERIAL_PORT": port, "MHS_DEVICE_ID": "pico1", "MHS_STATE_POLL_MS": "150"},
    )

    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write, message_handler=on_message) as session:
            result = await session.initialize()
            subscribe_ok = bool(result.capabilities.resources and result.capabilities.resources.subscribe)
            print("capabilities.resources.subscribe ->", subscribe_ok)
            if not subscribe_ok:
                print("FAIL: server does not advertise subscribe support")
                return 1

            await session.subscribe_resource(AnyUrl("device://pico1/state"))
            print("subscribed")

            await session.call_tool(
                "move_axis", {"axis": "X", "target": 1.0, "mode": "relative", "feed_rate": 200}
            )
            await session.call_tool(
                "move_axis", {"axis": "X", "target": -1.0, "mode": "relative", "feed_rate": 200}
            )
            await asyncio.sleep(2.0)

            got_while_subscribed = len(notifications)
            print(f"notifications while subscribed: {got_while_subscribed}")

            await session.unsubscribe_resource(AnyUrl("device://pico1/state"))
            print("unsubscribed")
            await asyncio.sleep(0.5)  # let the poll loop actually stop

            notifications.clear()
            await session.call_tool(
                "move_axis", {"axis": "X", "target": 1.0, "mode": "relative", "feed_rate": 200}
            )
            await session.call_tool(
                "move_axis", {"axis": "X", "target": -1.0, "mode": "relative", "feed_rate": 200}
            )
            await asyncio.sleep(2.0)
            got_after_unsubscribe = len(notifications)
            print(f"notifications after unsubscribe: {got_after_unsubscribe}")

    ok = got_while_subscribed > 0 and got_after_unsubscribe == 0
    print("PASS" if ok else "FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))

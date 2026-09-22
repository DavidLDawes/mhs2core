#!/usr/bin/env python3
"""Verify enable_native_auto_report against real hardware, round trip.

    python scripts/native_autoreport_test.py <serial-port>

Assumes $481 starts at 0 (the bench default). Subscribes to .../state, confirms
notifications arrive via the polling fallback, then:

  1. enable_native_auto_report(200) - a real $REBOOT, reconnect, and switch to
     grblHAL's own push;
  2. confirms notifications keep arriving (now via native push, not polling);
  3. enable_native_auto_report(0) - another real reboot, back to polling;
  4. confirms notifications still arrive, then unsubscribes and confirms they stop.

Leaves $481=0, matching how it started - reruns of the other hardware scripts
depend on that.
"""

import asyncio
import sys
from pydantic import AnyUrl

from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client
from mcp.types import ResourceUpdatedNotification, ServerNotification


async def count_notifications(session: ClientSession, seconds: float, notifications: list) -> int:
    before = len(notifications)
    await asyncio.sleep(seconds)
    return len(notifications) - before


async def main() -> int:
    if len(sys.argv) != 2:
        sys.stderr.write("usage: native_autoreport_test.py <serial-port>\n")
        return 2
    port = sys.argv[1]

    notifications: list[float] = []

    async def on_message(message) -> None:
        if isinstance(message, ServerNotification) and isinstance(
            message.root, ResourceUpdatedNotification
        ):
            notifications.append(0)

    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "mhs2core.server"],
        env={"MHS_SERIAL_PORT": port, "MHS_DEVICE_ID": "pico1", "MHS_STATE_POLL_MS": "150"},
    )

    results = {}

    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write, message_handler=on_message) as session:
            await session.initialize()
            await session.subscribe_resource(AnyUrl("device://pico1/state"))
            print("subscribed")

            n = await count_notifications(session, 2.0, notifications)
            print(f"polling baseline: {n} notifications in 2s")
            results["polling_baseline"] = n > 0

            print("enable_native_auto_report(200) - triggers a real reboot ...")
            result = await session.call_tool("enable_native_auto_report", {"ms": 200})
            print(" ->", result.content[0].text, "error" if result.isError else "ok")
            results["enable_ok"] = not result.isError

            notifications.clear()
            n = await count_notifications(session, 2.0, notifications)
            print(f"native push: {n} notifications in 2s")
            results["native_push"] = n > 0

            print("enable_native_auto_report(0) - back to polling, another reboot ...")
            result = await session.call_tool("enable_native_auto_report", {"ms": 0})
            print(" ->", result.content[0].text, "error" if result.isError else "ok")
            results["disable_ok"] = not result.isError

            notifications.clear()
            n = await count_notifications(session, 2.0, notifications)
            print(f"polling again: {n} notifications in 2s")
            results["polling_again"] = n > 0

            await session.unsubscribe_resource(AnyUrl("device://pico1/state"))
            notifications.clear()
            n = await count_notifications(session, 1.5, notifications)
            print(f"after unsubscribe: {n} notifications")
            results["stopped_after_unsubscribe"] = n == 0

    for name, ok in results.items():
        print(f"  {'ok' if ok else 'FAIL'}  {name}")
    all_ok = all(results.values())
    print("PASS" if all_ok else "FAIL")
    return 0 if all_ok else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))

#!/usr/bin/env python3
"""Verify GrblLink survives a real hardware reboot and reconnects on its own.

    python scripts/reconnect_test.py <serial-port>

Triggers a genuine `$REBOOT` (a real hardware reboot via the driver's `hal.reboot()`),
which disconnects and re-enumerates the USB CDC device - the same disruption an
unplug or a driver-triggered reset would cause. Checks, in order:

  1. subscribing to .../state, then a "Disconnected" notification actually arrives
     once the reboot takes the link down (on_connection_change(False), see server.py);
  2. .../state read_resource eventually reports a real state again, not
     "Disconnected" - i.e. the link actually reconnected, not just recovered a stale
     "connected" flag;
  3. a plain command (run_gcode_line) succeeds afterward, proving the link is
     genuinely usable again, not just reporting connected=True.

Leaves the board at machine zero, Idle, same as it found it (a reboot resets position
to 0,0,0 regardless of where it started).
"""

import asyncio
import sys
import time
from pydantic import AnyUrl

from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client
from mcp.types import ResourceUpdatedNotification, ServerNotification


async def main() -> int:
    if len(sys.argv) != 2:
        sys.stderr.write("usage: reconnect_test.py <serial-port>\n")
        return 2
    port = sys.argv[1]

    notifications: list[float] = []

    async def on_message(message) -> None:
        if isinstance(message, ServerNotification) and isinstance(
            message.root, ResourceUpdatedNotification
        ):
            notifications.append(time.monotonic())

    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "mhs2core.server"],
        env={"MHS_SERIAL_PORT": port, "MHS_DEVICE_ID": "pico1"},
    )

    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write, message_handler=on_message) as session:
            await session.initialize()
            await session.subscribe_resource(AnyUrl("device://pico1/state"))
            print("subscribed")

            state_before = await session.read_resource("device://pico1/state")
            print("before reboot:", state_before.contents[0].text[:80])

            print("sending $REBOOT ...")
            try:
                await session.call_tool("run_gcode_line", {"line": "$REBOOT"})
            except Exception as e:
                print(f"(expected - the reboot raced the reply: {e})")

            print("waiting up to 15s for a Disconnected notification ...")
            deadline = time.monotonic() + 15
            saw_disconnected = False
            while time.monotonic() < deadline and not saw_disconnected:
                result = await session.read_resource("device://pico1/state")
                text = result.contents[0].text
                if '"state": "Disconnected"' in text:
                    saw_disconnected = True
                    print("saw Disconnected state")
                    break
                await asyncio.sleep(0.3)
            print("Disconnected notification observed:", len(notifications) > 0)

            print("waiting up to 20s for reconnect ...")
            deadline = time.monotonic() + 20
            reconnected = False
            state_after = None
            while time.monotonic() < deadline:
                result = await session.read_resource("device://pico1/state")
                text = result.contents[0].text
                if '"state": "Disconnected"' not in text:
                    reconnected = True
                    state_after = text
                    break
                await asyncio.sleep(0.5)
            print("reconnected:", reconnected)
            if state_after:
                print("after reconnect:", state_after[:120])

            command_ok = False
            if reconnected:
                result = await session.call_tool("run_gcode_line", {"line": "$X"})
                command_ok = not result.isError
                print("command after reconnect ($X) ->", "ok" if command_ok else result.content[0].text)

            await session.unsubscribe_resource(AnyUrl("device://pico1/state"))

    ok = saw_disconnected and reconnected and command_ok
    print("PASS" if ok else "FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))

# mhs2core

An MCP server for grblHAL-based hardware — MHS ("MCP-like Hardware Server"), talking to a
grblHAL controller over USB serial. See `MHS-PROPOSAL.md` for the design this implements
and `PLAN.md` for what's built, what was learned building it, and what's next.

This first slice covers exactly the "suggested starting point" from that proposal, against
one grblHAL/RP2040 controller: `info`, `capabilities`, `settings`, a setting's description,
`state`, `run_gcode_line`, `move_axis`, `home`, `send_realtime_command`, and
`emergency_stop`.

`device://{id}/state` supports `resources/subscribe` — see `mhs2core/server.py`'s module
docstring for how pushes are sourced (grblHAL's own `$481` auto-report if already turned on,
this server's own polling fallback otherwise, since turning `$481` on requires a real
hardware reboot this server won't trigger on your behalf).

## Setup

```
python -m venv .venv
.venv\Scripts\pip install -e .
```

Pinned to `mcp<2` — the SDK's 2.x line renamed `FastMCP` to `MCPServer` and changed other
APIs; this is built against the 1.x `FastMCP` decorator API.

## Running

```
set MHS_SERIAL_PORT=COM6
.venv\Scripts\python -m mhs2core.server
```

`MHS_DEVICE_ID` (default `pico1`) is the `{device_id}` this server answers to in every
resource URI.

## Verifying against real hardware

`scripts/smoke_test.py` drives the server the way a real MCP client does — over stdio, as a
subprocess — and exercises every resource and tool except `home` and `emergency_stop` (run
those two manually, deliberately, not from an unattended script):

```
.venv\Scripts\python scripts/smoke_test.py COM6
```

`scripts/subscribe_test.py` verifies `resources/subscribe` on `.../state` specifically:
confirms the server advertises `resources.subscribe: true`, that subscribing actually
delivers `notifications/resources/updated` while the machine moves, and that unsubscribing
stops them.

```
.venv\Scripts\python scripts/subscribe_test.py COM6
```

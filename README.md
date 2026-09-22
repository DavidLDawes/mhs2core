# mhs2core

An MCP server for grblHAL-based hardware — MHS ("MCP-like Hardware Server"), talking to a
grblHAL controller over USB serial. See `MHS-PROPOSAL.md` for the design this implements.

This first slice covers exactly the "suggested starting point" from that proposal, against
one grblHAL/RP2040 controller: `info`, `capabilities`, `settings`, a setting's description,
`state` (polled, not yet push-subscribed), `run_gcode_line`, `move_axis`, `home`,
`send_realtime_command`, and `emergency_stop`.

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

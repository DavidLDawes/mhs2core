# mhs2core

An MCP server for grblHAL-based hardware — MHS ("MCP-like Hardware Server"), talking to a
grblHAL controller over USB serial. See `MHS-PROPOSAL.md` for the design this implements
and `PLAN.md` for what's built, what was learned building it, and what's next.

Covers everything in `MHS-PROPOSAL.md`'s design against one grblHAL/RP2040 controller:

- **Resources**: `info`, `capabilities` (axes, aux ports, spindles, coolant),
  `settings`, a setting's description, `alarms`, `errors`, `state` (subscribable, see
  below), `jobs/{job_id}`.
- **Tools**: `run_gcode_line`, `set_setting`, `run_gcode_program` (+ `cancel_job`),
  `move_axis`, `home`, `jog`, `send_realtime_command`, `emergency_stop`,
  `enable_native_auto_report`, `acquire_control`/`release_control`.

Only one MCP session may use the tools that command motion, write configuration, or a
disruptive reboot at a time - `run_gcode_line`, `set_setting`, `run_gcode_program`,
`move_axis`, `home`, `jog`, `enable_native_auto_report` - once someone calls
`acquire_control()`; other sessions' calls to those are rejected until it's released or
expires from inactivity (`MHS_CLAIM_TIMEOUT_S`, default 300s). `send_realtime_command`,
`emergency_stop`, and `cancel_job` are never gated - every session can always use those.
See `mhs2core/ownership.py`.

`run_gcode_program` needs confirming first if it's over `MHS_CONFIRM_LINE_THRESHOLD`
lines (default 20): called without `confirm=True` it returns a preview and runs nothing;
called again with `confirm=True` it actually streams the program. A deliberate choice
over MCP elicitation - see `PLAN.md` item 15.

`device://{id}/state` supports `resources/subscribe` — see `mhs2core/server.py`'s module
docstring for how pushes are sourced (grblHAL's own `$481` auto-report if already turned on,
this server's own polling fallback otherwise). The `enable_native_auto_report(ms)` tool turns
`$481` on (or off) deliberately - it sets the setting, triggers the real hardware reboot
`$481` needs to take effect, and waits for the reconnect.

The underlying serial link (`GrblLink`) reconnects on its own if the controller disconnects
for any reason - unplugged, a driver-triggered reset, or that reboot - with backoff, and
surfaces the gap to `.../state` subscribers as a `"Disconnected"` state rather than just
going quiet.

## Setup

```
python -m venv .venv
.venv\Scripts\pip install -e ".[dev]"
```

(Drop `[dev]` if you only want to run the server, not the test suite - it just adds
`pytest`/`pytest-asyncio`.)

Pinned to `mcp<2` — the SDK's 2.x line renamed `FastMCP` to `MCPServer` and changed other
APIs; this is built against the 1.x `FastMCP` decorator API.

## Running

```
set MHS_SERIAL_PORT=COM6
.venv\Scripts\python -m mhs2core.server
```

or, since `pip install -e .` also installs a console script:

```
set MHS_SERIAL_PORT=COM6
.venv\Scripts\mhs2core
```

`MHS_DEVICE_ID` (default `pico1`) is the `{device_id}` this server answers to in every
resource URI.

## Tests

```
.venv\Scripts\pytest -v
```

Unit tests only - no hardware needed, and this is what `.github/workflows/test.yml` runs
on every push and PR. See "Verifying against real hardware" below for the rest.

## Verifying against real hardware

`scripts/smoke_test.py` drives the server the way a real MCP client does — over stdio, as a
subprocess — and exercises the original core set (`info`, `capabilities`, `settings`,
a setting's description, `state`, `run_gcode_line`, `move_axis`, `send_realtime_command`).
`home` and `emergency_stop` are run manually, deliberately, not from an unattended script;
the newer tools/resources each have their own dedicated script below:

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

`scripts/reconnect_test.py` and `scripts/native_autoreport_test.py` verify the reconnection
behavior specifically - both trigger a real `$REBOOT` and confirm the link recovers on its
own:

```
.venv\Scripts\python scripts/reconnect_test.py COM6
.venv\Scripts\python scripts/native_autoreport_test.py COM6
```

`scripts/ownership_test.py` verifies `acquire_control`/`release_control` end to end from
one session's point of view (stdio transport can't produce a genuine two-session contention
test - `tests/test_ownership.py`'s unit tests cover that instead, with mocked sessions):

```
.venv\Scripts\python scripts/ownership_test.py COM6
```

`scripts/program_test.py` verifies `alarms`/`errors`, `set_setting`, `jog`, and
`run_gcode_program` (including `notifications/progress` and `cancel_job`):

```
.venv\Scripts\python scripts/program_test.py COM6
```

`scripts/confirm_test.py` verifies `run_gcode_program`'s confirm-required flow
specifically - an over-threshold program without `confirm` touches nothing, the same
call with `confirm=True` runs it, and a short program needs no confirmation:

```
.venv\Scripts\python scripts/confirm_test.py COM6
```

# mhs2core

An MCP server for grblHAL-based hardware — MHS ("MCP-like Hardware Server"), talking to a
grblHAL controller over USB serial. This is an independent project, not an implementation of
Anthropic and Arm's Model Hardware Standard, whose spec isn't public yet; `MHS-PUBLIC.md`
tracks that and how this project compares. See `MHS-PROPOSAL.md` for the design this implements
(and its own §6 for how the finished build maps back onto that design) and `PLAN.md` for
what's built, what was learned building it, and what's next.

## Build and test locally

```bash
python -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\activate
pip install -e ".[dev]"
pytest -v                          # 160+ unit tests, no hardware needed
```

To run the hardware scripts against a simulated controller instead of a board, build the
[grblHAL Simulator fork](https://github.com/DavidLDawes/Simulator) and point the suite at it
(Linux/macOS):

```bash
git clone --recurse-submodules https://github.com/DavidLDawes/Simulator grblhal-simulator
cmake -S grblhal-simulator -B grblhal-simulator/build
cmake --build grblhal-simulator/build --target grblHAL_sim -j
bash scripts/simulator_suite.sh grblhal-simulator/build/grblHAL_sim
```

## CI

GitHub Actions ([`.github/workflows/test.yml`](.github/workflows/test.yml)) runs on every push
to `main` and every pull request, as two parallel jobs:

- **test**: installs the package on Python 3.12 and runs the unit suite with pytest.
- **simulator**: checks out the grblHAL Simulator fork at a pinned commit, builds it with
  CMake, then runs the hardware scripts (smoke, ownership, subscriptions, program streaming,
  confirmation, limits, startup-while-moving, late replies, stopping and Device Connect) against it through
  `scripts/simulator_suite.sh`. Real grblHAL firmware logic is exercised on every change
  with no board attached; the few behaviors only real hardware has (reboot and reconnect,
  aux pins, real timing) are still checked on the bench.

Covers everything in `MHS-PROPOSAL.md`'s design against one grblHAL/RP2040 controller, plus
one thing beyond it - per-axis position/velocity/acceleration limits, below:

- **Resources**: `info`, `capabilities` (axes with controller ceilings and any
  `MHS_LIMITS_CONFIG` limits, homing/hard/soft-limit status, whether it can reboot, aux
  ports, spindles, coolant, and a plain-language `description` of this machine generated
  from those facts), `reference` (start here: one readable document, see below), `settings`, a setting's description, `alarms`, `errors`, `state` (subscribable, see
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
over MCP elicitation - see `PLAN.md` item 15. It takes either the program's text
(`program`) or a file name the server reads itself (`file`), so a large program doesn't
have to pass through the client. `file` only works inside `MHS_PROGRAM_DIR` (below) and
is refused anywhere else.

`MHS_LIMITS_CONFIG`, if set, points at a JSON file giving each axis a position range and
velocity/acceleration ceiling (see `limits.example.json`, `mhs2core/limits.py`) - checked
before anything reaches the controller. `move_axis`/`jog` reject a target outside an
axis's `[min, max]` outright; a `feed_rate` above its `max_velocity` is clamped down to it
instead. A `$110`-`$117`/`$120`-`$127` (max rate/acceleration) write is clamped the same
way regardless of which tool sends it - `set_setting`, `run_gcode_line`, and
`run_gcode_program` all route through the same clamp, which is what keeps a rapid (G0)
move within the ceiling too (G0 has no `F` word of its own - its rate comes from
`$110`-`$117` directly) and what stops the ceiling from being bypassed by writing the
setting as a plain line instead of calling `set_setting`. An axis absent from the config
is unrestricted; unset entirely, nothing is restricted - see `mhs2core/operations.py`'s module
docstring.

The range is in machine coordinates, in mm. `move_axis` takes work coordinates, so an active
`G54`-`G59`, `G92` or tool offset is added before checking. On an axis with limits, relative moves
and jogs need the machine Idle, and nothing moves while `G51` scaling is active, because those
can't be checked. Not covered: positions in raw G-code (`run_gcode_line`, `run_gcode_program`),
and programs or macros stored on the controller.

The server **refuses to start** if a controller setting is already above its ceiling
(`$110`-`$117`, `$120`-`$127`) or `$13` (report in inches) is on, and says which. To lower one,
start once without `MHS_LIMITS_CONFIG` and use `set_setting`. While limits are configured,
`$RST` (back to defaults) is refused.

`device://{id}/reference` puts all of this in one Markdown document for an agent or a person:
the machine's description, each limit and who enforces it (mhs2core, grblHAL or nobody), what
can be read and set, and every tool. It also carries your own notes, if `MHS_OPERATOR_NOTES`
names a text file: tool fitted, clamp positions, what's on the bed. The notes are labelled as
unverified and don't enforce anything. Edits show up on the next read, without a restart. Any
connected client can read them, so keep private details out.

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
resource URI. `MHS_LIMITS_CONFIG` (unset by default - no limits enforced), if set, points
at a JSON file of per-axis position/velocity/acceleration limits; see `limits.example.json`
and the "per-axis limits" note above. If the controller is still moving when the server
starts, startup waits up to `MHS_STARTUP_IDLE_WAIT_S` (default 30) seconds for it to go
Idle, instead of failing.

`MHS_HOMING_TIMEOUT_S` (default 300) is how long `home` waits for the homing cycle to
finish. If any command outlasts its wait or is cancelled, the machine keeps going, and
nothing else is sent until the controller answers or is reset.

### Several boards

One server per board. Select each board by its USB serial rather than its COM number
(Linux's `/dev/ttyACM*` order can change across reboots, and every grblHAL Pico shares
one VID:PID):

```
set MHS_SERIAL_PORT=hwgrep://SER=04A8F0064465D11
set MHS_DEVICE_ID=cnc-2
set MHS_EXPECT_DRIVER=RP2350
.venv\Scripts\mhs2core
```

- `MHS_SERIAL_PORT=hwgrep://<regex>` must match exactly one port. Matching none or
  several is refused, listing the candidates. The port is resolved again on every
  reconnect.
- Real serial ports are opened exclusively, so two servers can't share one board.
- `MHS_DEVICE_ID` must be lowercase letters, digits and `-` (`cnc`, `cnc-2`, `3d-camera`).
- `MHS_EXPECT_DRIVER` (optional) is checked against `$I`'s `[DRIVER:...]` at startup and
  after every reconnect, which catches a board flashed with the wrong image.

The bench registry (`Controller/bench/boards.json`, or `MHS_BOARDS`) lists which board is
which:

- `python scripts/list_boards.py` shows the attached grblHAL boards (port, USB serial,
  driver, registry id). It skips ports a server is using, and flags a wrong image or an
  RP2350 A2 with `$18` pull-downs on.
- `python scripts/mcp_config.py` prints the `mcpServers` config: one server per board
  with a recorded serial, and the camera too, given `--revo-*` and `--scan-dir`.

`MHS_PROGRAM_DIR` (unset by default, which disables the option) is the one directory
`run_gcode_program(file=...)` may read from. File names are resolved inside it, and
anything that resolves outside it (`..`, an absolute path elsewhere, a symlink pointing
out) is refused, so an agent can't use the tool to read other files on the PC.
`MHS_PROGRAM_MAX_BYTES` (default 10 MB) caps the file size.

## Device Connect (experimental)

A second way in, for programs that use Arm's [Device Connect](https://github.com/arm/device-connect),
the public component Arm says its Model Hardware Standard builds on. This doesn't make mhs2core an
MHS driver: that standard isn't published (see `MHS-PUBLIC.md`). It needs Python 3.11 or newer:

```
.venv\Scripts\pip install -e ".[device-connect]"
set MHS_SERIAL_PORT=COM6
.venv\Scripts\mhs2core-device-connect
```

It runs **instead of** the MCP server, because only one program can hold the serial port. It takes
the same `MHS_*` settings and applies the same limits, confirmation and control rules. The functions
have the names of the MCP tools, and `get_...` for the resources.

Agents reach it through Arm's MCP bridge (`pip install "device-connect-agent-tools[mcp]==0.2.5"`, then
`python -m device_connect_agent_tools.mcp` as the MCP server). Scripts can call it directly, with the
safeguards still in force:

```python
from device_connect_agent_tools import connect, disconnect, invoke

connect()
print(invoke("device(pico1).function(move_axis)", {"axis": "X", "target": 1.0}))
disconnect()
```

Both need `MESSAGING_URLS=tcp/127.0.0.1:7447` and `DEVICE_CONNECT_DISCOVERY_MODE=d2d` in their environment.

- **Only this computer can reach it**, but any program on it can: there is no login. Use one port per
  board (`MHS_DC_PORT`, default 7447).
- **A call that takes over 0.1 s returns a `job_id`**, and `job_finished` announces the end. Until then,
  other calls that need the controller are refused. Reading the state and stopping always work.
- **`acquire_control` returns a token** to pass as `control_token`.
- Broadcasts are not accepted, because they can schedule a move for later.

`scripts/device_connect_test.py` checks all this and measures how fast a stop gets through.

## Manual bench work

To call tools and read resources by hand, run the server under the
[MCP Inspector](https://github.com/modelcontextprotocol/inspector), which needs Node.js:

```
npx @modelcontextprotocol/inspector .venv\Scripts\mhs2core.exe -e MHS_SERIAL_PORT=COM6
```

This opens a web UI that goes through the real server, so the claim on control,
`run_gcode_program`'s confirmation step and `MHS_LIMITS_CONFIG` all still apply. That's
the reason to use it rather than a script talking to the controller directly. For
one-off calls without a browser, add `--cli` and a method:

```
npx @modelcontextprotocol/inspector --cli .venv\Scripts\mhs2core.exe -e MHS_SERIAL_PORT=COM6 --method resources/read --uri device://pico1/capabilities
```

Two details, both found by testing with Inspector 2.8.0:
- The server command must come **right after** `--cli` (or first, for the web UI), before
  `-e`. Otherwise the Inspector reports "No servers found in config file".
- Use the `mhs2core` console script, not `python -m mhs2core.server`. The Inspector
  takes the `-m` for itself, and the connection times out.

The `mcp dev` command that ships with the `mcp` package doesn't work here. It imports
`server.py` by file path, which breaks the package's relative imports.

For raw firmware access below mhs2core, use a plain serial terminal on the port. That
bypasses every mhs2core safeguard by design.

## Tests

```
.venv\Scripts\pytest -v
```

Unit tests only - no hardware needed, and this is what `.github/workflows/test.yml` runs
on every push and PR. This includes `GrblLink`'s own multiplexing/reconnect logic
(`tests/test_grbl_link_transport.py`), tested against a mocked serial transport rather
than needing a real port. See "Verifying against real hardware" below for what still
needs the bench board - confirming the real firmware's behavior, not this project's own
code.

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

`scripts/limits_test.py` verifies `MHS_LIMITS_CONFIG` enforcement, with a temporary config
restricting X. **It moves X between 0 and 20 mm** (machine position), and X has to start in that
range. It checks that:

- the server refuses to start while `$110` is above its ceiling;
- out-of-range moves and jogs are rejected and in-range ones land, also with a `G92` offset or
  inches active; scaling, and a relative move while another is running, are refused;
- a rapid stays within the velocity ceiling;
- `$110`/`$120` writes are clamped however they are spelled (checked by reading them back), and
  `$RST=$`, `$13=1` and a line break inside a command are refused.

Then it restores the original settings and position, in a session without `MHS_LIMITS_CONFIG`:

```
.venv\Scripts\python scripts/limits_test.py COM6
```

`scripts/startup_while_moving_test.py` verifies the server starts cleanly while the
controller is still moving. It sends a ~3 s move over a raw connection, starts the server
straight away, then moves back:

```
.venv\Scripts\python scripts/startup_while_moving_test.py COM6
```

`scripts/late_reply_test.py` verifies that a command nobody waited for (cancelled, timed out,
or killed by an emergency stop) doesn't disturb the next one. It only uses dwells, so nothing
moves, and takes about 45 s:

```
.venv\Scripts\python scripts/late_reply_test.py COM6
```

`scripts/stop_test.py` verifies that an emergency stop also stops what was still waiting to be sent.
It moves X by 1 mm and back:

```
.venv\Scripts\python scripts/stop_test.py COM6
```

`scripts/device_connect_test.py` drives the Device Connect front end through Arm's MCP bridge. It moves X
within 0-20 mm of machine position, and X has to start in that range:

```
.venv\Scripts\pip install -e ".[device-connect]" "device-connect-agent-tools[mcp]==0.2.5"
.venv\Scripts\python scripts/device_connect_test.py COM6
```

## Running the hardware scripts against grblHAL/Simulator

[grblHAL/Simulator](https://github.com/grblHAL/Simulator) compiles the real grblHAL core
into a host program and can serve it over TCP. Every script above accepts a
`socket://host:port` URL in place of a serial port, and `scripts/simulator_suite.sh` runs
the ten that don't depend on board-specific behavior (`smoke`, `ownership`, `subscribe`,
`program`, `confirm`, `limits`, `startup_while_moving`,
`late_reply`, `stop`, `device_connect`) against it. The last one needs the packages above. Each script gets its own
fresh simulator. CI runs this on every push and PR against a pinned commit of the
[DavidLDawes/Simulator](https://github.com/DavidLDawes/Simulator) fork, which carries fixes
upstream doesn't have yet: lost status replies, a startup segfault, and a UART race (see
`.github/workflows/test.yml` and `PLAN.md` items 21 and 24). To run
it yourself on Linux/macOS, or in Docker on Windows:

```
git clone --recurse-submodules https://github.com/DavidLDawes/Simulator.git
cmake -S Simulator -B Simulator/build && cmake --build Simulator/build --target grblHAL_sim
bash scripts/simulator_suite.sh Simulator/build/grblHAL_sim
```

Passing against the simulator doesn't replace the bench board.
`reconnect_test.py` and `native_autoreport_test.py` only pass on real hardware, because
the simulator can't reboot. `$PINS`/aux ports and real timing also differ. See
`PLAN.md` item 19.

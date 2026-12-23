# CLAUDE.md

Guidance for Claude Code when working in this repository.

## What this repository is

`mhs2core` is an MCP server for grblHAL-based hardware ("MHS" - see `MHS-PROPOSAL.md` for
the design). It runs on a PC and talks to a grblHAL controller (currently: an RP2040 Pico
running grblHAL/RP2040) over USB serial, exposing the controller as MCP resources and
tools. It is a standalone Python project - not a submodule or dependent build of the
`grblHAL/core` or `grblHAL/RP2040` repos, though it reuses the send-and-wait line protocol
`core/test/serial_bridge.py` validated there, and its comments reference core source files
by path when explaining *why* the protocol behaves a certain way.

`PLAN.md` is the living status/roadmap document - check it before starting new work, and
update it (status table + the relevant section) when you finish something or learn
something non-obvious, the same way `core/PLAN.md` is maintained in the sibling repo.

"MHS" here is this project's own name. Anthropic and Arm's **Model Hardware Standard** is a
separate thing whose spec isn't public. `MHS-PUBLIC.md` holds the sourced facts; recheck its
"Rechecking" links before relying on them. Never describe this project as MHS-compliant, and
don't treat the community "OpenMHS" repos as the standard.

## Architecture

Eleven files, one responsibility each:

- **`mhs2core/grbl_link.py`** - the transport. `GrblLink` is a long-lived asyncio
  connection to one controller, multiplexing three kinds of traffic on one serial port:
  line commands (answered by `ok`/`error:N`), realtime command bytes (no reply of their
  own), and `<...>` status reports (arrive asynchronously, whether requested or pushed
  unprompted by the controller's own auto-report timer). Reconnects on its own if the
  connection drops (see below). Knows nothing about MCP. Bytes move through a plain
  pyserial port with a dedicated reader thread (`_open_transport()`), not
  `pyserial-asyncio`, which polled on Windows and capped streaming at ~80 lines/s (see
  below). `GrblStatus.parse()` is pure and unit-tested directly
  (`tests/test_grbl_link.py`). The multiplexing/reconnect logic is unit-tested with
  `_open_transport()` mocked (`tests/test_grbl_link_transport.py`), and the threaded
  transport itself on pyserial's `loop://` and a fake port
  (`tests/test_serial_transport.py`).
- **`mhs2core/parsing.py`** - pure functions turning grblHAL's handful of response shapes
  (`[TAG:content]` bracket lines, `$n=value` settings dumps) into plain dicts. No I/O.
  Unit-tested (`tests/test_parsing.py`).
- **`mhs2core/ownership.py`** - `ControlRegistry`, session-scoped exclusive control of the
  motion/reboot-commanding tools. No I/O, no MCP - just in-memory bookkeeping keyed by
  session object identity. Unit-tested (`tests/test_ownership.py`).
- **`mhs2core/limits.py`** - `LimitsConfig`, per-axis soft position limits and
  velocity/acceleration ceilings, loaded from the JSON file `MHS_LIMITS_CONFIG` points
  at. No I/O in the module itself (`from_dict()` takes an already-parsed dict, same
  convention as `parsing.py`) - reading the file is `operations.py`'s job. Unit-tested
  (`tests/test_limits.py`).
- **`mhs2core/ports.py`** - which port is which board: `resolve_port()` turns
  `MHS_SERIAL_PORT` into the port to open, resolving `hwgrep://<regex>` itself and refusing
  zero or several matches (pyserial's own hwgrep silently takes the first, and every
  grblHAL Pico shares VID:PID 2E8A:000A). Also the device-id rule and whether a port is
  opened exclusively. `GrblLink` calls it on every (re)connect. No I/O beyond listing
  ports; unit-tested with hand-built port lists (`tests/test_ports.py`).
- **`mhs2core/registry.py`** - reads the bench registry (`Controller/bench/boards.json`,
  via `MHS_BOARDS` or next to this checkout) for `scripts/list_boards.py` and
  `scripts/mcp_config.py`. The server never reads it; it's configured by environment
  variables, one process per board. Unit-tested (`tests/test_registry.py`).
- **`mhs2core/reference.py`** - renders `device://{id}/reference` from `build_capabilities()`'s
  result and the registered resources and tools, plus the operator's notes
  (`MHS_OPERATOR_NOTES`). Pure except for reading that file. Unit-tested
  (`tests/test_reference.py`).
- **`mhs2core/capabilities.py`** - builds the capability manifest and its generated
  description from already-read controller output, and holds grblHAL's per-axis setting
  numbers. Pure. Unit-tested (`tests/test_capabilities.py`).
- **`mhs2core/operations.py`** - everything this project will do to its controller, with the
  safeguards built in: `Machine` owns the `GrblLink`, the `ControlRegistry`, the limits, jobs
  and the startup/reconnect checks; `Config.from_env()` reads the environment. No MCP.
  Unit-tested (`tests/test_operations.py`).
- **`mhs2core/server.py`** - the MCP front end: turns resources and tools into `Machine`
  calls, and keeps what is MCP's own (URIs, `resources/subscribe` sessions, progress
  notifications, the docstrings agents read). Unit-tested (`tests/test_server.py`).
- **`mhs2core/device_connect.py`** - the experimental second front end, for Arm's Device Connect
  (optional extra, Python 3.11+). Runs instead of the MCP server. Its module docstring holds the
  reasons for its shape. Unit-tested (`tests/test_device_connect.py`, partly over a real
  connection), and `scripts/device_connect_test.py` measures its stop.

## Conventions

- Async throughout `grbl_link.py`, `operations.py` and `server.py`; `parsing.py` stays
  synchronous and pure.
- **Every safeguard lives in `operations.py`, never in a front end.** A front end only calls
  `Machine` and never touches its link; if it needs something new, add an operation. Nothing
  in `operations.py` may import MCP. `tests/test_server.py` and `tests/test_operations.py`
  check all three. Mark an operation that commands motion or changes the controller `@gated`.
- Pinned to `mcp<2` (the 1.x line's `FastMCP` decorator API) - `mcp` 2.x renamed `FastMCP`
  to `MCPServer` and changed other APIs. Re-evaluate this pin deliberately, not
  incidentally, if a dependency update ever wants to pull in 2.x.
- **Verify against the real bench hardware, not just imports.** This project's own history
  (see `PLAN.md`) has already caught real things a code read alone would have missed: `$481`
  turned out to need a real hardware reboot to take effect (not even a soft reset); the
  `mcp` SDK hardcodes `resources.subscribe: false` regardless of registered handlers; a
  disconnect sentinel meant for one in-flight command could be silently consumed by the next,
  unrelated one instead; `jog()`'s `ok` reply means accepted, not physically finished, so a
  command sent right after can be rejected (`error:9`) until the state settles back to Idle;
  and `$PINS` genuinely doesn't expose core's per-port `async` capability bit over the wire,
  discovered by reading `report_pin_info()`'s actual implementation rather than assuming.
  Add a script under `scripts/` that drives the server the way a real MCP client does (stdio
  subprocess, `mcp.client.stdio` + `ClientSession`) for anything that touches hardware
  behavior, and run it before calling a change done. A hardware test that runs two related
  operations back to back (not just one) is what caught the sentinel bug above - prefer that
  shape when a change touches state that could leak between calls. When a "$`n`=value" write
  round-trips through a resource read, compare numerically, not as strings - grblHAL
  normalizes a `Format_Decimal` setting's stored value (`"9"` comes back as `"9.0"`).
- **`GrblLink` reconnects on its own.** A supervisor task detects a drop (unplugged, a
  driver-triggered reset, `reboot()`) and retries the same port with backoff
  (`RECONNECT_BACKOFF`) until it reopens; callers don't need to recreate a `GrblLink` after a
  disconnect. `_mark_disconnected()` delivers its "disconnected" reply only to the command on
  the wire (`_current`), if any. Keep it that way if you touch this: when it went into a
  shared queue, a disconnect with nothing in flight (an unplug or reset while idle) left the
  sentinel to be wrongly consumed by whatever unrelated command ran next after reconnecting - a real bug, found and fixed this
  way (see `PLAN.md`), and now a regression test too
  (`tests/test_grbl_link_transport.py::test_disconnect_with_nothing_in_flight_does_not_leave_a_stale_sentinel`) -
  no hardware needed to catch it coming back.
- **Keep the transport thread-based; don't reintroduce a polling transport.**
  `_open_transport()` gives the port to a reader thread that blocks in `read()` and hands
  bytes to the loop with `call_soon_threadsafe`, so a command's reply is seen the moment
  it arrives: 1.00 ms per line on the Pico, the hardware's own round trip. The
  `pyserial-asyncio` transport it replaced polled on Windows, and the event loop's
  ~15.6 ms timer made that 13.7 ms per line (PLAN.md items 22-23). Two details matter: an
  empty `read()` is only the timeout, not end-of-stream; and the thread closes the port
  itself when the stream ends, because on Windows a leaked handle keeps the COM port
  claimed and the reconnect's reopen fails with "Access is denied". `scripts/stream_throughput.py`
  measures whether a change keeps the planner fed.
- **Anything that writes to the controller must consume its own reply.** The general
  form of the rule above: a line written outside `_cmd_lock`, or without reading its
  `ok`/`error:N`, leaves that reply for the *next* command. `reboot()` used to do exactly
  this - harmless on the Pico (the port vanishes first) but, against a controller that
  answers `$REBOOT` (grblHAL/Simulator's `error:3`), the next command got blamed for it. It
  now goes through `_exchange()` and returns only once the disconnect is actually seen
  (`error:N` raises; see `PLAN.md` item 19). **Write lines only through `_exchange()`**: it
  also covers a caller that stops waiting (timeout, or a cancelled MCP call). The reply is
  then still owed, so nothing else is sent until it arrives, or a reset or disconnect rules
  it out (item 26). Don't "recover" by assuming a reply is lost. Only realtime bytes (`send_realtime()`, `?`) may skip
  the lock, since they get no line reply at all.
- **core's welcome banner means two things**: a reset (the line in flight will never be
  answered), or a greeting 200 ms after a USB connection opens (it still will be).
  `_banner_means_reset()` tells them apart. The simulator doesn't send the greeting this
  way, so test changes here on a board (`scripts/late_reply_test.py`, which moves nothing).
- **A stop also ends what hasn't been sent yet.** grblHAL accepts motion again right after a
  reset, so a move queued behind the line the stop killed used to run (item 32). `_exchange()`
  refuses a line if `GrblLink.interruptions` changed since its operation began. An operation in
  `operations.py` that sends several lines has to note `interruptions` first and pass it as
  `since=` with the line that moves something. `scripts/stop_test.py` checks it.
- **In `device_connect.py`, a call never waits for the controller except through `_run()`**, so
  that a stop is never stuck behind one. `device-connect-edge` is pinned exactly because two of
  its private methods are overridden; on an upgrade, run `scripts/device_connect_test.py`.
- Scope honestly. `home`'s selective-axis support and the `.../state` subscribe path are
  deliberately thinner than the full design in `MHS-PROPOSAL.md` - each says so in its own
  docstring, with a pointer to what's deferred and why. `capabilities` documents the one
  real protocol gap it ran into (the `async` port bit isn't on the wire at all) rather than
  silently omitting it. Match that pattern rather than quietly overclaiming a resource or
  tool does more than it does.
- **`capabilities`'s `description` is generated, never hand-written.**
  `_describe_machine()` builds it only from facts `build_capabilities()` also reports
  (settings, `$I`, `MHS_LIMITS_CONFIG`), and says what is *off* as plainly as what is on
  (no homing means coordinates aren't physically referenced). If you add a fact to it,
  add the structured field too, and derive a setting's meaning from core/, not memory:
  `$21`/`$22` are bitfields whose bit 0 is the enable bit, and `REBOOT` appears in `$I`'s
  `NEWOPT` only when the driver sets `hal.reboot`.
- **The ceilings rest on the controller's own `$110+`/`$120+`**, which cap every move. So
  `limits_problem()` refuses startup (and closes the link after a reconnect) when one is
  above its ceiling, and `_clamp_setting_line()` reads `$` lines the way core does. Check a
  new spelling or `$` command on the simulator before assuming it's covered.
- **Raising in `Machine.start()` is enough to refuse startup.** `server._lifespan()` logs the reason and
  ends the process; without it the SDK's stdin thread kept a failed server running silently.
- **`.../reference` says who enforces each limit, so keep it true.** If you change what
  mhs2core checks, update `_limit_rows()`/`_limit_gaps()` in the same change, and confirm the
  claim by trying to break it (that's how item 31 was found). Operator notes stay quoted,
  labelled unverified and out of `description`. Which tools need
  control comes from `@gated`, so there is no list to update.
- **`run_gcode_program` enforces confirmation itself, via a plain argument, not MCP
  elicitation.** Over `MHS_CONFIRM_LINE_THRESHOLD` lines (default 20), a call without
  `confirm=True` returns a preview and runs nothing; a client needs to call again with
  `confirm=True` to actually stream the program. This is a deliberate answer to
  `MHS-PROPOSAL.md` §4's uncertainties 3 and 4 (whether MHS enforces safety confirmation
  itself, and whether to lean on elicitation) - chosen because it works identically
  regardless of what MCP client is calling this server, where elicitation support varies.
  If you add another tool with real physical consequences at scale (a big batch operation,
  something similarly hard to undo), consider whether it needs the same pattern rather than
  assuming the calling agent will always ask first.
- `emergency_stop()` sends grblHAL's reset/abort realtime command - the strongest stop
  available over this serial link, and explicitly *not* a substitute for a physical E-stop
  circuit. Keep that distinction stated plainly in its docstring; don't let it read as more
  of a safety guarantee than it is.
- **Safety-relevant tools are never gated by `ControlRegistry`.** `send_realtime_command`,
  `emergency_stop`, and `cancel_job` must stay callable by every session regardless of who
  holds the ownership claim - see `ownership.py`'s module docstring. If you add a new tool,
  decide deliberately whether it commands motion/config (gate it, like `move_axis` or
  `set_setting`) or stops/reads something (never gate it), rather than defaulting either way.
- **`MHS_LIMITS_CONFIG`'s per-axis position/velocity/acceleration limits (`limits.py`) are
  checked *before* a line is ever sent, not after.** Position (`min`/`max`) is rejected
  outright (`LimitExceeded`) if violated; velocity/acceleration are clamped down to the
  configured ceiling instead, matching how grblHAL's own planner already treats a `F` word
  above `$110`-`$117`'s max rate (capped, not refused). `move_axis`/`jog` check position
  through `_motion_words()`, which works out the machine position in mm, checks it, and sends
  that same number with `G53`. **Send what you checked**: checking a number the controller
  will still offset, scale or convert is how item 31 got past the limit. A `$110`-`$117`/`$120`-`$127` write is
  clamped by `_clamp_setting_line()`, one helper **shared by `set_setting`, `run_gcode_line`,
  and `run_gcode_program` (every line, before the first is sent) - deliberately all three, not just
  `set_setting`.** A hardware run of `scripts/limits_test.py` caught a real bug from an
  earlier version that clamped `set_setting` only: `run_gcode_line("$110=<value>")` wrote
  the raw value straight through, unclamped, bypassing the exact ceiling `set_setting`
  enforced for the identical setting (see `PLAN.md` item 18). If you add another path that
  can put a raw `$`-setting line on the wire, route it through `_clamp_setting_line()` too -
  don't assume `set_setting`'s own clamp covers it, that's exactly the bug that shipped
  once. `run_gcode_line`/`run_gcode_program` deliberately do **not** check *position* line by
  line (would need parsing arbitrary G-code - out of scope, said plainly in their
  docstrings, same "scope honestly" pattern as above); prefer `move_axis`/`jog` for anything
  that needs position enforced. If you add a tool that computes a target position from user
  input, route it through `LimitsConfig.check_position()` the same way rather than leaving
  it unchecked.
- **Tools are agent-driven, so host filesystem access is confined.** `run_gcode_program`'s
  `file` argument only reads inside `MHS_PROGRAM_DIR`, via `_read_program_file()`. That
  function resolves both paths (following symlinks), requires the result to be under
  the root, and refuses otherwise; `file` is disabled when the variable is unset. If you
  add anything else that reads or writes host files from a tool argument, route it
  through the same kind of confinement - never a bare `open(user_supplied_path)`.
- **Two-session contention can't be tested against real hardware.** stdio transport is one
  server process per client, so `scripts/ownership_test.py` can only prove the single-session
  path. The rejection path (a *different* session's gated call while the claim is held) is
  only covered by `tests/test_ownership.py`'s mocked-session unit tests - keep both when you
  touch this, since each proves something the other structurally cannot.

- **Let the reader thread close the port.** `_SerialWriter.close()` sets the stop flag and
  waits for the reader thread, which closes the port itself in its `finally`. The port is
  closed from outside only if the thread hasn't finished. Closing it from another thread
  while the reader is inside `read()` crashed a server once in ~25 startups with an access
  violation on Windows (the refusal path: close, then exit at once). After the change,
  30 of 30 were clean (PLAN.md item 25).
- **Board identity is checked, not assumed.** `MHS_EXPECT_DRIVER` is compared with `$I`'s
  `[DRIVER:...]` at startup (a mismatch refuses to start) and again after every
  reconnect, because re-flashing a board reconnects through the same path. A mismatch
  then closes the link, and `.../state` reports why. `$I` is answered even mid-motion
  (`allow_blocking` in core's system.c), so the startup check is safe while moving.

## Known limitations (see `PLAN.md` for the fuller list)

- **`MHS_LIMITS_CONFIG` doesn't cover positions in raw G-code**, or programs and macros stored
  on the controller (`$F=`).
- **`capabilities`'s aux-port entries carry no capability bits**, including the `async`
  one - not a gap in this project, a gap in what `$PINS` puts on the wire at all (see above).
- **One board per server process, by design.** Several boards means several servers
  (PICO2-PLAN 2.3, approach A): select each by USB serial (`hwgrep://SER=...`), give each
  its own `MHS_DEVICE_ID`, and `scripts/mcp_config.py` writes the client config from the
  bench registry. Each server's `emergency_stop` stops only its own board. A single
  process driving several boards (approach B) is deferred. The `_subscribers` registry
  supports multiple sessions (a set per URI), but stdio only ever has one client per
  process.
- **`_jobs` is never pruned.** Every `run_gcode_program()` job stays in memory for the life
  of the server process. Fine for a bench session; not for a long-lived deployment running
  many jobs over days.

## Working effectively here

- Set up: `python -m venv .venv && .venv\Scripts\pip install -e ".[dev]"` (Windows; adjust
  activation for other shells). Run: `MHS_SERIAL_PORT=COM6 python -m mhs2core.server`.
- `pytest -v` runs the unit suite (`tests/`) - no hardware needed, and this is what
  `.github/workflows/test.yml` runs on every push and PR. This includes
  `grbl_link.py`'s own multiplexing/reconnect logic (`tests/test_grbl_link_transport.py`,
  against a mocked serial transport - only `grbl_link._open_transport()` is faked,
  everything downstream is the real code; the transport itself is tested in
  `tests/test_serial_transport.py`) - it does NOT need a real connection to
  test that logic, only `scripts/*.py` below do, for confirming the real firmware's
  actual behavior rather than this project's own code.
- `scripts/*.py` take a port argument: `COM6` for the Pico, or `socket://127.0.0.1:<port>`
  for grblHAL/Simulator. Ten of them (`smoke`, `ownership`, `subscribe`, `program`,
  `confirm`, `limits`, `startup_while_moving`, `late_reply`, `stop`, `device_connect`) also run against a pinned Simulator in CI via
  `scripts/simulator_suite.sh` (Linux/macOS/Docker; see its header for the flags and
  gotchas). A simulator pass is **not** a hardware pass: `reconnect_test.py` and
  `native_autoreport_test.py` can only pass on the Pico (the Simulator can't reboot), and
  `$PINS`/aux ports and real timing differ. For a change that touches hardware behavior,
  still run the relevant scripts on the Pico, and say so plainly if you can't, rather
  than claiming it works. If you add a hardware script, add it to the suite unless it
  genuinely needs the board. Every script must **exit non-zero on failure**
  (`smoke_test.py` once always returned 0, so it couldn't gate anything), must **leave
  the machine Idle before exiting** (a `move_axis`/`jog` `ok` only means accepted - a
  script that exits mid-move makes the next server's startup `$$` fail with `error:8`;
  and a wait-for-Idle loop must keep waiting through `.../state`'s `"Unresponsive"`, a
  slow or lost status reply that says nothing about whether the machine has stopped),
  and should not trust a settings value it reads as its restore baseline if an earlier
  failed run could have left it changed (see `PLAN.md` item 20).
- For hand-driven bench work use the MCP Inspector on the `mhs2core` console script,
  so every safeguard stays in force - exact command in README "Manual bench work". Not
  `mcp dev` (it breaks the package's relative imports), and not a new CLI.
- `*.sh` files are pinned to LF in `.gitattributes`: bash in Linux containers/CI can't run
  a CRLF script, and `core.autocrlf=true` on Windows would otherwise rewrite them.
- Settings numbers (`$n`) and status report field names are grblHAL's own external
  contract, not this project's - don't reinterpret them; grep `core/` for a setting's exact
  meaning before assuming what a `$n=value` does.

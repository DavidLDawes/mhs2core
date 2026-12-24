# mhs2core: status and plan

Living document tracking what's built against `MHS-PROPOSAL.md`'s design, what was
learned along the way, and what's next. See `MHS-PROPOSAL.md` for the design itself and
its numbered uncertainties (§4); this file tracks execution against it.

## Status

Last updated 2026-12-23 (items 26-29, 31 and 32 done; 30 waits for the real MHS spec - see
`MHS-PUBLIC.md`). The bench Pico runs firmware built from the user's core fork (item 24).

| # | Item | Status |
|---|---|---|
| 1 | Design proposal, synthesized from two drafts (`MHS-PROPOSAL.md`) | **done** |
| 2 | Project scaffolding: `pyproject.toml`, `.venv`, `mcp<2` + `pyserial`/`pyserial-asyncio` | **done** |
| 3 | `grbl_link.py`: async serial link reusing `core/test/serial_bridge.py`'s protocol | **done**, verified on hardware |
| 4 | `parsing.py`: `$I`/`$$`/`$SED=n` response parsing | **done** |
| 5 | Proposal's "suggested starting point" — all 9 resources/tools | **done**, verified on hardware |
| 6 | `resources/subscribe` on `device://{id}/state` | **done**, verified on hardware both ways (native push and polling fallback) |
| 7 | `device://{id}/alarms`, `device://{id}/errors` resources | **done**, verified on hardware |
| 8 | `set_setting(id, value)` tool | **done**, verified on hardware |
| 9 | `jog(axis, distance, feed_rate)` tool | **done**, verified on hardware |
| 10 | `run_gcode_program` + `device://{id}/jobs/{job_id}` + progress | **done**, verified on hardware |
| 11 | Reconnect-after-disconnect (planned or unplanned) | **done**, verified on hardware |
| 12 | A deliberate flow to turn on `$481` native push (survives its own reboot) | **done**, verified on hardware |
| 13 | Ownership/exclusivity model (proposal §4 uncertainty 1) | **done**, unit-tested + verified on hardware |
| 14 | Richer capability manifest: aux ports, spindle, coolant (proposal §4 uncertainty 2) | **done**, verified on hardware; the `async` port bit is NOT exposed over the wire - see below |
| 15 | Safety confirmation model for physical actuation (proposal §4 uncertainties 3-4) | **done**, verified on hardware |
| 16 | Automated tests + CI | **done** — `ownership.py`, `parsing.py`, `limits.py`, `GrblStatus.parse()`, `server.py`'s pure helpers, and `grbl_link.py`'s own multiplexing/reconnect logic (mocked serial transport) all unit-tested (138 tests) + GitHub Actions |
| 17 | Packaging: console-script entry point | **done** |
| 18 | Per-axis position/velocity/acceleration limits (`limits.py`, `MHS_LIMITS_CONFIG`) | **done**, unit-tested (26 tests) + verified on hardware |
| 19 | Simulator CI tier: hardware scripts against grblHAL/Simulator on every push (now ten) | **done** — plus three bugs it found, fixed and verified on hardware (see below) |
| 20 | Plain-language machine description in `capabilities`; manual bench work via the MCP Inspector | **done**, unit-tested + verified on hardware and the simulator |
| 21 | Server starts cleanly while the machine is still moving; `"Unresponsive"` vs `"Disconnected"`; simulator lost-status fix (fork) | **done**, unit-tested + verified on hardware and the simulator |
| 22 | `run_gcode_program(file=)` confined to `MHS_PROGRAM_DIR`; streaming throughput measured | **done**, unit-tested + verified on hardware and the simulator; the Windows transport fix it proposed is item 23 |
| 23 | Thread-based serial transport replacing `pyserial-asyncio` | **done**, unit-tested + verified on hardware (including a physical USB unplug) and the simulator |
| 25 | Several boards: select by USB serial, exclusive open, device-id rule, driver check, identity; `list_boards.py`, `mcp_config.py` (Controller/PICO2-PLAN.md item 3) | **done**, unit-tested (181) + verified on the Pico 2: hardware suite 9/9, reboot scripts via `hwgrep://SER=`, refusals (wrong driver, busy board, ambiguous selector, bad id). Found and fixed on the way: a close-order race that crashed a server once in ~25 startups |
| 24 | Simulator startup segfault: `printBlock()` read the planner from the wrong thread | **done**, fixed in the user's fork and proven (11 of 400 launches crashed before, 0 after); CI builds the fix; the core fix is on the Pico (firmware from the user's core fork) |
| 26 | Bug: a command whose caller stopped waiting (timeout, client cancel) left its reply for the next command; a reset mid-command held the link for 30 s | **done**, unit-tested + verified on the Pico 2 and the simulator (`late_reply_test.py`) |
| 27 | Reference document plus operator notes, matching MHS's public "reference file" and "tags" | **done** (`reference.py`), unit-tested + read through a real client on the Pico 2 and the simulator |
| 28 | Shared operations layer, so every front end goes through the same safety checks | **done** (`operations.py`), unit-tested + all scripts on the simulator and the Pico 2 |
| 29 | Device Connect front end (Arm's public part of MHS), experimental and optional | **done**, experimental (`device_connect.py`), unit-tested + `device_connect_test.py` on the simulator and the Pico 2 |
| 30 | Conform to the real MHS spec | **blocked**: not published |
| 32 | Bug: after an emergency stop, a queued move still ran, and a program could carry on | **done**, unit-tested + `stop_test.py` on the simulator and the Pico 2 |
| 31 | Bug: moves can get past `MHS_LIMITS_CONFIG` (work offsets, inches, a `$110` already above the ceiling) | **done**, unit-tested + `limits_test.py` on the simulator and the Pico 2 |

Everything marked "done" has been verified against the real bench grblHAL/RP2040
controller, not just read through - see each section below for how.

## What's done

### The full "suggested starting point" (item 5)

`MHS-PROPOSAL.md` §5 listed nine specific resources/tools as the first slice to prove
the MCP mapping end to end. All nine are implemented and were exercised against the
bench hardware via `scripts/smoke_test.py`, which drives the server exactly the way a
real MCP client does (stdio subprocess, not an in-process shortcut):

- Resources: `info`, `capabilities`, `settings`, `settings/{n}/description`, `state`.
- Tools: `run_gcode_line`, `move_axis`, `home`, `send_realtime_command`,
  `emergency_stop`.

Two of these were deliberately scoped thin rather than built out fully, per the
proposal's own uncertainty #2 (don't guess at a general schema before proving the
narrow case):

- `capabilities` reports only axis count/names (from which of `$100`..`$107` are
  present). No aux ports, spindle, or coolant channels yet - see item 14.
- `home` accepts an `axes` argument and sends `$H<axes>`, but selective-axis homing
  is a grblHAL extension whose availability isn't guaranteed on every board config;
  not independently verified since the bench rig homes fine either way.

### `resources/subscribe` on `.../state` (item 6)

Real, working push notifications, sourced from whichever of two paths is actually
live - grblHAL's own `$481` auto-report if it's already turned on, or this server's
own polling fallback otherwise (`scripts/subscribe_test.py`, run against the bench
board both ways: once with `$481` left at 200 from earlier manual testing, once after
restoring it to 0). Two real findings came out of building this, both worth keeping
in mind for anything that touches this again:

- **`$481` is genuinely reboot-required.** Writing it has no effect on the running
  controller, not even across a soft reset (ctrl-X) - only `$REBOOT` (the driver's
  `hal.reboot()`, a real hardware reboot) picks up the new value, and that drops the
  USB CDC connection and re-enumerates the device. This is why subscribing doesn't
  auto-enable native push: doing so would silently reboot the machine (losing homed
  status) as a side effect of a client just asking to be notified.
- **The `mcp` 1.x SDK hardcodes `resources.subscribe: false`** in
  `Server.get_capabilities()`, regardless of whether a `subscribe_resource()` handler
  is registered. Without patching this (`server.py` does, with a comment explaining
  why), a spec-following client would never even attempt `resources/subscribe`
  against an otherwise-working implementation. Worth checking again if this project
  ever moves off the 1.x pin.

### Reconnection resilience + the native auto-report flow (items 11-12)

`GrblLink` now owns a supervisor task that keeps the connection alive: it detects a
drop (unplugged, a driver-triggered reset, a deliberate `$REBOOT`) and reconnects with
backoff (`RECONNECT_BACKOFF`, 0.5s/1s/2s/5s, repeating), all without the server process
restarting. `on_connection_change` surfaces the drop as a synthetic `"Disconnected"`
`.../state` update (`MHS-PROPOSAL.md` §3 asked for exactly this - "surface 'device
disconnected' as a resource state change rather than hang a pending call") and
`get_state()` returns that synthetic state on a plain read too, instead of raising.
Verified on hardware with `scripts/reconnect_test.py`: subscribes, triggers a real
`$REBOOT`, confirms the Disconnected notification arrives, confirms `.../state`
reports a real state again once reconnected, and confirms a plain command succeeds
afterward - not just that `connected` flips back to `True`.

This unblocked the `enable_native_auto_report(ms)` tool - sets `$481`, reboots, waits
for the (now-automatic) reconnect, and switches `.../state` subscribers from this
server's polling to grblHAL's own push (or back, for `ms=0`). Verified on hardware
round-trip with `scripts/native_autoreport_test.py`: polling → native push → polling
again → unsubscribe stops delivery, `$481` left back at its starting value of 0.

**A real bug was found and fixed while verifying this**, not just while reading code:
`_mark_disconnected()` unconditionally enqueued a "disconnected" sentinel reply for
whatever `send_command()` might be waiting on it. `reboot()` doesn't go through
`send_command()` (there's no reply worth awaiting once a reboot is already
in-flight) - so when *it* triggered the disconnect, that sentinel had nothing to
consume it and sat in the reply queue. The *next*, unrelated `send_command()` call
picked it up instead of its own real reply, reporting a spurious disconnect for a
command that had actually succeeded normally on the reconnected link. Caught by
`scripts/native_autoreport_test.py`'s second `enable_native_auto_report(0)` call
failing right after the first one succeeded - a plain code read would not have
surfaced this, since the logic looks correct until you trace which coroutine is
actually waiting on the queue at the moment of disconnect. Fixed by only enqueueing
the sentinel when `_cmd_lock.locked()` - i.e. a command is genuinely in flight.

### Ownership/exclusivity model (item 13)

`mhs2core/ownership.py`'s `ControlRegistry` implements the proposal's first listed
option (acquire/release), chosen over first-connected-wins (too weak - nothing stops
a second client jumping in) or a full external arbiter (more machinery than justified
before there's more than one client transport to arbitrate between). Gates exactly
the tools that command motion, write configuration, or a disruptive reboot:
`run_gcode_line`, `move_axis`, `home`, `jog`, `set_setting`, `run_gcode_program`,
`enable_native_auto_report`. Deliberately does **not** gate `send_realtime_command`,
`emergency_stop`, or `cancel_job` - every session can always use those, regardless of
who holds the claim; a safety control (or a way to stop something already running)
must never depend on having claimed the machine first. A claim expires after
`MHS_CLAIM_TIMEOUT_S` (default 300s) of no gated call from its owner, since MCP's
stdio transport gives no clean "session closed" signal to release it deterministically
otherwise.

Two verification paths, because stdio transport (one server process per client) makes
genuine two-session contention untestable against real hardware:

- `scripts/ownership_test.py` proves the real, end-to-end plumbing from one session's
  point of view against the bench board: acquire → gated tool works → release → gated
  tool still works (nobody holds it) → the ungated tool works throughout regardless.
- `tests/test_ownership.py` (10 unit tests, mocked session objects - see item 16)
  covers what the hardware script structurally can't: the actual rejection path when
  a *different* session tries to act while the claim is held, idempotent
  re-acquisition, non-owner release being a harmless no-op, and expiry.

### Tests + CI (item 16)

`tests/` covers everything pure enough to test without hardware - `ownership.py`'s
`ControlRegistry` (mocked sessions - the only way to exercise rejection at all, see
above), `parsing.py`'s parsers, `limits.py`'s `LimitsConfig`, `server.py`'s setting-line
clamp helpers, and `GrblStatus.parse()` - plus, now, `grbl_link.py`'s own multiplexing
and reconnect logic, against a **mocked serial transport** rather than pure functions:
97 tests total. `.github/workflows/test.yml` runs them on every push and PR. Confirmed
passing both locally and in a fresh Ubuntu container matching what CI actually runs (not
just "should work on Linux too").

**`tests/test_grbl_link_transport.py`** is the piece that closes this item out. Only
`grbl_link._open_transport()` is mocked (since item 23; originally `serial_asyncio.open_serial_connection()`) - a `FakeTransport` standing in for
both the `StreamReader`/`StreamWriter` GrblLink gets from it, driven line-by-line with
`feed()`/`feed_eof()`, plus a `ConnectSequencer` that scripts what a *retry* attempt
gets - a transport, or an exception) - everything downstream (`connect`/`_open_once`/
`_reader_loop`/`_handle_line`/`send_command`/`send_realtime`/`request_status`/
`_supervise`/`_mark_disconnected`/`close`) is the real code. This covers exactly what a
pure-function test structurally can't: demultiplexing (line replies vs. realtime bytes
vs. status reports vs. a malformed status-shaped line falling back to plain output vs.
`ALARM:` lines) arriving interleaved on one fake stream, the `_cmd_lock` actually
serializing two concurrent `send_command()` calls, a realtime byte going out while a
line command is still outstanding, and reconnection with backoff through scripted
failed attempts before a successful one.

**Most notably, the stale-disconnect-sentinel bug is now a regression test** -
`test_disconnect_with_nothing_in_flight_does_not_leave_a_stale_sentinel` - not just a
paragraph in this file. It was previously only ever caught (and only re-provable) on
real hardware; this test reproduces the exact sequence (a disconnect with nothing in
`send_command()` waiting, then a real command after reconnecting) entirely against the
fake transport, in well under a second. If `_mark_disconnected()`'s
`_cmd_lock.locked()` guard ever regresses, this fails in CI on the next PR instead of
waiting for someone to notice it on the bench again.

One timing lesson worth keeping in mind for any test added here later: `connected`
alone is not a safe thing to poll for "has it reconnected yet" - it's already `True`
from the *original* connection the instant `feed_eof()` is called (the reader loop
hasn't even run yet to notice the drop), so a bare `if link.connected: break` can exit
before the drop was ever processed at all. The tests that need to observe a real
reconnect poll `link._writer is <specific transport>` instead, which can't
false-positive that way.

### Packaging (item 17)

`pyproject.toml` now has a `[project.scripts]` entry (`mhs2core = "mhs2core.server:main"`)
and a `dev` extra (`pip install -e ".[dev]"`) for `pytest`/`pytest-asyncio`.

### Richer capability manifest (item 14)

`get_capabilities()` now reports aux digital in/out ports, spindles (with decoded
capability letters and RPM range), and flood/mist coolant support, alongside the
axis names it already had - all grounded in what `$PINS`, `$SPINDLESH`, and `$I`'s
`OPT` tag actually put on the wire (`parse_aux_ports`, `parse_spindles`,
`parse_coolant_capabilities` in `parsing.py`, unit-tested against real captured
output, then the whole resource verified against the bench board directly).

**A real gap, discovered while building this, not assumed away**: core's per-aux-port
`async` capability bit (`crossbar.h`'s `pin_cap_t.async`, added earlier to mark a port
unsafe for motion-synced M62/M63/M67 output) is confirmed **not** exposed over the
wire - `$PINS`' actual implementation (`report.c`'s `report_pin_info()`) only ever
writes a pin's function name and description, never its capability bits. A client
can't currently tell an async-flagged port apart from an ordinary one except by
trying to bind M62 to it and getting rejected (which core's own gcode.c validation
does correctly - see the grblHAL core engagement's item 17). Surfacing it here would
need a core change (a new bracket tag, or extending `[PIN:...]`'s format); out of
scope for this Python-only project, documented in `get_capabilities()`'s own
docstring so it isn't silently forgotten.

### Remaining proposal resources/tools (items 7-10)

- **`device://{id}/alarms` / `.../errors`** (`$EA`/`$EE`) - `parse_alarm_catalog()`/
  `parse_error_catalog()` share one internal helper for the common
  `[TAG:id||description]` shape both commands emit. 22 alarm codes, 67 error codes
  on the bench firmware.
- **`set_setting(setting_id, value)`** - a structured alternative to
  `run_gcode_line(f"${id}={value}")`, gated by `acquire_control()` like the other
  write tools. Verified round-trip against `$0` on hardware - and along the way,
  confirmed grblHAL normalizes a `Format_Decimal` setting's stored value (`"9"`
  written comes back as `"9.0"` from `$$`), not a bug, just something a caller
  comparing values needs to know.
- **`jog(axis, distance, feed_rate)`** - grblHAL's dedicated jog mode (`$J=`), not a
  plain G1 move. **A real, non-obvious behavior was found verifying this**: `jog`'s
  `ok` reply means the move was *accepted*, not that it has *physically finished* -
  the controller can still report state `"Jog"` briefly afterward. A command sent
  immediately after (a plain G-code line, or a `$`-setting write) can be rejected
  with `error:9` (`Status_SystemGClock` - "G-code locked out during alarm or jog
  state") if it arrives before the state transition back to Idle. `jog()`'s
  docstring documents this plainly rather than silently working around it -
  callers that chain a jog with something else should check
  `device://{id}/state` first.
- **`run_gcode_program` + `device://{id}/jobs/{job_id}` + progress** - streams a
  whole program in a background task and returns immediately with a job handle,
  exactly as the proposal's §2 called for (a real job can run for hours; an MCP tool
  call isn't meant to sit open that long). `notifications/progress` are sent from
  that background task using the session/token/request-id captured from the
  *original* tool call before it returned - `Context.report_progress()` reads
  exactly those three off the live request context, so sending through
  `session.send_progress_notification()` directly, after the original request has
  already completed, reaches the same client the same way. Verified on hardware:
  a 9-line program completed with 9 matching progress notifications; a longer
  (41-line, dwell-padded) program's `cancel_job()` stopped it after 2 lines rather
  than running to completion. `cancel_job()` is deliberately **not** gated by
  `acquire_control()` - stopping a job should never be harder than starting one,
  the same reasoning as `emergency_stop()`.

### Safety confirmation model (item 15)

`run_gcode_program` enforces a two-step propose-then-confirm pattern for anything
over `MHS_CONFIRM_LINE_THRESHOLD` lines (default 20): called without `confirm=True`,
it returns a preview (line count, first/last few lines) and touches the controller
not at all; called again with `confirm=True`, it actually runs. This is uncertainty
3 and 4 from the proposal's §4, made into a concrete decision rather than left open:
**MHS enforces the confirmation itself** (defense in depth, uncertainty 3), using
**a plain tool argument rather than MCP elicitation** (uncertainty 4) - elicitation
isn't consistently supported across MCP clients, and a `confirm` flag works
identically regardless of what's calling this server. Verified on hardware with
`scripts/confirm_test.py`: a 31-line program without `confirm` returns the preview
and leaves the machine exactly where it was (`machine_position` unchanged); the same
call with `confirm=True` runs it to completion; a 7-line program (under threshold)
needs no confirmation at all.

### Per-axis limits (item 18)

`mhs2core/limits.py`'s `LimitsConfig` (position `min`/`max`, `max_velocity`,
`max_acceleration`, per axis, loaded from `MHS_LIMITS_CONFIG`) is wired into
`move_axis`, `jog`, `set_setting`, `run_gcode_line`, and `run_gcode_program`:

- `move_axis`/`jog` check the *resulting* position against the axis's `[min, max]`
  before sending anything - a relative move is resolved against a fresh
  `request_status()` read first, since it's relative to wherever the machine
  currently is, not a cached position. Out of range: rejected outright
  (`LimitExceeded`), nothing reaches the controller. `feed_rate` above the axis's
  `max_velocity` is clamped down to it instead of rejected - matching how grblHAL's
  own planner already treats an `F` word above `$110`-`$117`'s max rate.
- A `$110`-`$117` (max rate) or `$120`-`$127` (acceleration) write - however it's
  sent - is clamped to the configured ceiling by `_clamp_setting_line()`, one helper
  shared by `set_setting`, `run_gcode_line`, and `run_gcode_program`'s per-line
  streaming. This is what closes the gap for rapids (G0 has no `F` word of its own
  to clamp - its actual rate comes from `$110`-`$117`) and keeps every tool's
  ceiling identical instead of only some of them enforcing it.

**A real bug was found verifying this on hardware, not just by reading the code**:
the first version clamped `set_setting` only. `scripts/limits_test.py`'s first run
passed every rejection/clamp check but failed restoring `$110`/`$120` afterward -
tracing why showed `run_gcode_line("$110=9999")` had written the raw value straight
through, unclamped, entirely bypassing the ceiling `set_setting` enforced for the
exact same setting. Fixed by moving the clamp into `_clamp_setting_line()` and
calling it from all three paths that can put a `$`-setting line on the wire, so the
ceiling can't be bypassed just by choosing a different tool.

Position (`[min, max]`) is still deliberately not checked line-by-line inside raw
`run_gcode_line`/`run_gcode_program` G-code - that would need parsing arbitrary
G-code (modal state, multi-axis words, arcs), out of scope for this project, said
plainly in both tools' docstrings (the "scope honestly" pattern item 14 set). Both
stay velocity/acceleration-bounded regardless, via the shared clamp above.

`tests/test_limits.py` (17 tests, `LimitsConfig` itself) and `tests/test_server_limits.py`
(9 tests, `_clamp_setting_line`/`_axis_for_setting` - added after the bug above, so a
regression there fails in CI, not just on a bench run) cover this without hardware.
`scripts/limits_test.py` verifies the real thing against the bench board: rejected
out-of-range `move_axis`/`jog` with position provably unchanged, an accepted in-range
one with an over-ceiling `feed_rate` that actually lands at the target, `set_setting`
*and* `run_gcode_line` both clamping `$110`/`$120` (reading settings back rather than
trusting "ok"), then a **second** session - started without `MHS_LIMITS_CONFIG` -
restores `$110`/`$120` and X's position. That second session is required, not
incidental: once a ceiling has clamped a setting down, nothing in the session
enforcing that ceiling can write it back above that value, by design (see the
script's own docstring) - restoring it needs a session that isn't enforcing it.

```
.venv\Scripts\python scripts/limits_test.py COM6
```

### Simulator CI tier (item 19)

[grblHAL/Simulator](https://github.com/grblHAL/Simulator) compiles the real grblHAL core
into a host executable. Its `-p <port>` mode serves the controller's line protocol over
raw TCP, and pyserial's `socket://host:port` URLs mean `GrblLink` talks to it with **no
code change** - `MHS_SERIAL_PORT=socket://127.0.0.1:5000`. `scripts/simulator_suite.sh`
runs six hardware scripts against it (`smoke`, `ownership`, `subscribe`, `program`,
`confirm`, `limits`), and `.github/workflows/test.yml`'s `simulator` job builds a pinned
Simulator commit (`91eda77`, core `d7aaee3`) and runs that suite on every push and PR.
That's the full stdio MCP client -> server -> `GrblLink` -> real firmware parser/planner
path in CI, not just the mocked-transport unit tests - but it is **not** a replacement
for the bench: `reconnect_test.py` and `native_autoreport_test.py` stay Pico-only (the
Simulator has no `hal.reboot`, so `$REBOOT` answers `error:3` and the connection never
drops), as do `$PINS`/aux ports (none registered in the Simulator driver) and anything
timing-sensitive (it runs in "approximate" real time).

**Three real bugs came out of the first run against it** - none of them visible on the
Pico, all fixed here and re-verified on the Pico (`native_autoreport_test`,
`reconnect_test`, `program_test` all pass):

- **`scripts/program_test.py` was stale.** Its 41-line program for exercising
  `cancel_job` is over `MHS_CONFIRM_LINE_THRESHOLD` but never passed `confirm=True`, so
  `run_gcode_program` correctly returned a preview with no `job_id` and the script died
  with a `KeyError`. It was written in the same commit as the confirmation model; it now
  passes `confirm=True`.
- **`GrblLink.reboot()` could leave its reply for the next command.** It wrote `$REBOOT`
  outside `_cmd_lock` and never read a reply - fine on the Pico, where the port vanishes
  first, but a controller that *answers* (the Simulator's `error:3`, or any firmware that
  sends `ok` before resetting) left that reply queued, and the next, unrelated command
  consumed it: `$481=0` was "rejected" with an `error:3` it never received. Same bug class
  as the stale disconnect sentinel (item 11). `reboot()` now holds `_cmd_lock` and waits
  until it has actually seen the disconnect: `error:N` raises `GrblCommandError`, a bare
  `ok` keeps it waiting for the drop, and a controller that does neither raises
  `GrblLinkError` after `timeout`. Five mocked-transport regression tests, each confirmed
  to fail against the old implementation.
- **`enable_native_auto_report` could claim success without rebooting anything.** It
  checked `link.connected` - which on the Simulator had never gone `False` - and
  returned "applied and reconnected". With `reboot()` now returning only after a real
  drop, that wait is genuine; a refused reboot now raises, saying `$481` was written but
  won't take effect until a real reboot or power cycle.

Three Simulator gotchas `simulator_suite.sh` encodes, each found the hard way: pass `-n`
(otherwise every response line gets a `#` prefix and `GrblLink` never sees its `ok`); it
ignores `SIGTERM`, so a plain `kill`/`pkill` leaves it running and the next instance
silently fails to bind - hence `kill -9` and a fresh port per script; and a fresh
simulator restores default settings byte by byte on first boot, which in real-time mode
(`-t 1`, needed by `program_test`'s cancel check) made the server's startup `$$` fail with
`error:7` - hence one seeded settings file copied into every instance.

**The `ubuntu-26.04` build break (December 2026).** When `ubuntu-latest` moved to 26.04,
the pinned Simulator stopped compiling with "conflicting types for 'powf'" in
`ngc_params.c` and `stepper2.c`. The cause is glibc, not GCC (GCC 15 on Debian's older
glibc builds it fine): glibc 2.43 declares C23's `powr()` in `<math.h>`, and core's
`real.h` defines `#define powr(a, b) powf(a, b)` (the float build) before `<math.h>` is
included. The macro rewrites glibc's `double powr(double, double)` declaration into
`double powf(double, double)`, which then clashes with the real `powf`. That's why GCC
blames `real.h:50`, a line with no declaration on it. CI was pinned to `ubuntu-24.04`
(#19, #20) while it was fixed at the source:

- **Core fork** (`DavidLDawes/core#22`, merged as `3b48adc`): `real.h` includes
  `<math.h>` before its macros. The fork's `main` branched from upstream before `real.h`
  existed, so the PR is based on a branch `upstream-d7aaee3` (exactly the upstream core the
  Simulator used); the result is `d7aaee3` plus that one change.
- **Simulator fork** (`DavidLDawes/Simulator#4`, merged as `9f4dff8`): the `src/grbl`
  submodule now points at the core fork at `3b48adc`, not upstream grblHAL/core.
- **Here:** `SIMULATOR_REF` re-pinned to that Simulator commit, and the job is back on
  `ubuntu-latest`.

Before CI, verified in an `ubuntu:26.04` container (GCC 15.2, glibc 2.43): unpatched, the
build fails with CI's exact error; patched, it builds and `simulator_suite.sh` passes 7/7.
Not fixed, because nothing here builds it: `-DREAL_IS_DOUBLE=1` fails with an unrelated
error in `gcode.c` (`mc_cubic_b_spline` pointer types). Upstream core `master` still has
the `real.h` bug.

### Plain-language machine description + manual bench work (item 20)

**`device://{id}/capabilities` now describes *this* machine**, not just the API (tool
docstrings already did that). Per axis it reports the controller ceilings (`$110`/`$120`/
`$130`) and any `MHS_LIMITS_CONFIG` limits. It also reports whether homing, hard limits
and soft limits are on (`$22`/`$21`/`$20`; the first two are bitfields whose bit 0 is the
enable bit - confirmed in core/settings.c/.h), firmware and driver from `$I`, and
`reboot_supported`. Plus `description`, a paragraph **generated** from exactly those
facts by `_describe_machine()`. That's deliberately unlike open-mhs's hand-written
per-class prose, which can go stale or overclaim. It says what is *off* as plainly as what
is on. The bench Pico's reads: "Homing is disabled ($22), so machine positions count from
wherever the machine was at power-up or reset, not from a physical reference point.
Firmware protection: hard limit switches off ($21), soft limits off ($20)." The logic is
pure (`_build_capabilities()`), unit-tested against the real captured Pico `$$`/`$I`.

**`reboot_supported`** comes from `REBOOT` in `$I`'s `NEWOPT`, which core/report.c only
lists when the driver sets `hal.reboot`: the Pico has it, grblHAL/Simulator doesn't.
`enable_native_auto_report` now checks it first and refuses **without writing `$481`**,
instead of writing it and then finding the reboot refused (the item 19 fix, which stays
as a backstop).

**It found a real problem on its first run against the Pico**: the description said
"max rates: X 200, Y 500, Z 500 mm/min", and `$120` for X was 5 against 10 for Y/Z. X's
`$110`/`$120` were still at `scripts/limits_test.py`'s clamp ceilings from item 18: the
first hardware run failed to restore them (the `run_gcode_line` clamp bug), and the rerun
then "restored" the already-clamped values it read as its baseline. They should be 500/10,
as they were at the start of the item 18 session. Lesson for any script that mutates
settings: a failed run can leave a bad baseline for the next one.

**Two script bugs came out of verifying this**:
- `smoke_test.py` **always returned 0**. It printed tool errors but never failed on them,
  so as a CI gate (item 19) it could not catch anything. It now tracks PASS/FAIL like
  the other scripts, and also checks the new capabilities fields over real MCP.
- It also exited while the Pico was still moving, because `move_axis`'s `ok` means
  *accepted*, not finished (the same lesson as `jog`). Run back to back with another
  script, the next server's **startup** `$$` was rejected with `error:8` (`$` commands
  need Idle, core/errors.c) and the server failed to start. It now waits for Idle
  before exiting. The simulator can't show this: at `-t 0` moves finish instantly.

**Fixed in a follow-up (item 21):** that second bug pointed at a real server fragility.
`app_lifespan` reads `$481` with `$$` on startup, so a server started while the machine
was mid-motion (for example a client restarting it while the planner buffer drains)
failed to start at all.

**Manual bench work: no CLI.** The MCP Inspector (`npx @modelcontextprotocol/inspector`,
web UI or `--cli`) goes through the real server with every safeguard in force. A
hand-rolled CLI would either duplicate it (as an MCP client) or bypass
`MHS_LIMITS_CONFIG` (talking to `GrblLink` directly). Verified against the Pico with
Inspector 2.8.0 (listing tools, reading `capabilities`). Its argument order is finicky, and
`mcp dev` doesn't work with this package (relative imports) - README "Manual bench work"
has the exact working command.

Also: `.gitattributes` now pins `*.sh` to LF. With `core.autocrlf=true`, a Windows
checkout had rewritten `scripts/simulator_suite.sh` with CRLF, which broke the Docker
route the README recommends (bash exits 2 before running anything). CI was unaffected,
since the repo stores LF.

### Server starts while the machine is moving (item 21)

`app_lifespan`'s startup `$481` read (`$$`) now goes through
`_read_auto_report_interval_when_idle()`. It retries while the controller answers
`error:8` (`$` commands need Idle), for up to `MHS_STARTUP_IDLE_WAIT_S` (default 30 s),
then fails with a message saying why. Any other error is still raised immediately. It's
covered by three mocked-transport tests (retries then succeeds, other errors don't retry,
and it gives up clearly) and by a new hardware script, `scripts/startup_while_moving_test.py`.
That script sends a ~3 s move over a raw connection, starts the server while the controller
is in `Run`, then moves back.
- **Pico, before the fix:** the server died on startup with `error:8`, reproducing the bug.
- **Pico, after the fix:** passes 4 of 4 runs where the setup move ran. One earlier run's
  setup move didn't happen (right after the pre-fix crash; the reply wasn't captured),
  and the script flagged that as a failed precondition, not a false pass.

**Two more findings came from trying to add that script to the simulator CI suite. Both
are now fixed.**
- **`get_state()` reported a status *timeout* as `"Disconnected"`.** It caught every
  `GrblLinkError` from `request_status()` the same way, so "no status report within 3s"
  on a live link read exactly like a dropped connection, against this project's own
  "scope honestly" rule. It now reports `"Unresponsive"` (with an `error` field) when the
  link is up but no report came back, and keeps `"Disconnected"` for a link that's
  actually down, including one that drops mid-request. The logic moved into
  `_read_state()`, covered by three mocked-transport tests. Every script's
  wait-for-Idle loop now keeps waiting through `"Unresponsive"`, because it says nothing
  about whether the machine has stopped.
- **grblHAL/Simulator silently lost about 1.6% of `?` status requests during motion.**
  It showed up as 4 of 14 `startup_while_moving_test` failures, with no crash and no real
  disconnect. A raw-socket probe with no mhs2core involved reproduced it: 50 of 3,200
  `?` got **no reply at all**, while every answered one came back in 30 ms or less. So
  it was loss, not latency. **Cause:** the simulator driver's `bitsSetAtomic` /
  `bitsClearAtomic` / `valueSetAtomic` were plain read-modify-writes; the interrupt
  masking a real MCU uses is commented out. In the simulator the serial RX "ISR" (which
  sets `EXEC_STATUS_REPORT` for a `?`) runs on the hardware thread, while grblHAL's main
  loop updates the same flags word on the grbl thread, so updates interleave and get
  lost. **Fix,** in the user's fork per their instruction: `__atomic_fetch_or` /
  `__atomic_fetch_and` / `__atomic_exchange_n`, on branch `fix-atomic-flag-ops`, PR
  DavidLDawes/Simulator#1. After the fix: 0 of 1,600 lost, `startup_while_moving_test`
  passes 14 of 14, and the full suite passes 3 of 3. CI now builds the fork at that
  commit (`f013eb2`), so `startup_while_moving_test` is back in the default suite. This
  probably also explains the one unexplained `subscribe_test` failure during item 20. Upstream
  `grblHAL/Simulator` has the same code; upstreaming the fix is the user's call.

`simulator_suite.sh` now also reports when the simulator exits on its own before a script
finishes, so a simulator crash can't be mistaken for a link drop. That check is how the
simulator was ruled out as crashing here.

**The simulator fix exposed a latent race in the scripts themselves.** In CI, against the
fixed simulator, `limits_test` read X=14.984 mid-move. Its wait-for-Idle had accepted a
single `Idle` read taken right after `move_axis`'s `ok`, which means *accepted*, before
motion had even started. Faster, reliable status replies made that gap reachable. Every
script's wait loop now requires three non-moving reads in a row, ~50 ms apart, with an
unchanged position. After that: the full suite passed 4 of 4 against the fork build, and
`smoke`/`program`/`limits`/`startup_while_moving` all pass on the Pico.

**Seen once, not explained:** in one Pico run of `smoke_test`, the second
`capabilities` read got no reply to `$I` within 30 s. It was the first run after ~40
minutes idle, the same read had just worked in that session, and 5 immediate reruns all
passed. Nothing in this change touches that path. Worth watching for: if it recurs, the
first suspect is the USB CDC link after a long idle, not the protocol code.

**Re-pinned after the fork PR merged (2026-09-24).** CI's `SIMULATOR_REF` first
pointed at the fork PR's head commit (`f013eb2`). It now points at the fork's `master`
merge commit `a6337bf`. That was a true merge, and its tree is identical to `f013eb2`
(same core submodule, `d7aaee3`), so the code CI builds is exactly what was tested.

### Program files, and how fast streaming really is (item 22)

**`run_gcode_program(file=...)`**: the server reads the program itself, so a large
program never has to pass through the client (for an LLM client, its context). It's
confined to `MHS_PROGRAM_DIR` and disabled when that's unset. Both paths are resolved
(following symlinks) and the file must sit under the root, which rejects `..`, absolute
paths elsewhere, and symlinks pointing out. Files over `MHS_PROGRAM_MAX_BYTES` (default
10 MB) and non-text files are refused. The confinement matters because the tool is
agent-driven: without it, it would be a way to read any file on the PC. Covered by 10
unit tests (`tests/test_program_file.py`; the symlink case runs on Linux CI, since
creating symlinks on Windows needs privileges), and end to end by `program_test.py`,
which runs a file and checks a `../` escape is refused, on the Pico and the simulator.

**Streaming throughput, measured before deciding anything** (`scripts/stream_throughput.py`,
a measurement tool, not in the CI suite). It streams dense back-and-forth programs at the
machine's max 500 mm/min through the real server, and samples the planner's free blocks
(`Bf`) throughout. On the Pico:

| Segment | Motion time per segment | Planner blocks queued (median) | Wall time vs. motion time |
|---|---|---|---|
| 0.1 mm | 12 ms | ~109 of 400 | 11.3 s vs 9.6 s: keeps up |
| 0.02 mm | 2.4 ms | ~10 | 15.4 s vs 3.6 s: stream-bound |
| 0.005 mm | 0.6 ms | ~0-5, often empty | 20.1 s vs 1.2 s: starved |

The stream topped out at ~100 lines/s. **The cause is not the protocol.** A blocking
pyserial round trip to the Pico is **1.00 ms** (~1,000 lines/s), while `GrblLink`'s is
**15.8 ms**: on Windows, `pyserial-asyncio` 0.6 polls for reads and writes with
`call_later(0.0005)`, which the event loop's ~15.6 ms timer resolution rounds up to a full
tick per line. On Linux it uses `add_reader` (event-driven), so this is Windows-only and
the Linux simulator tier can't see it.

So grbl's character-counting protocol (keeping several lines in flight to fill the
1024-byte RX buffer) is **not** the fix it looked like: it would cost the
one-command-in-flight design, which has already prevented two bugs, to work around a
transport problem. **Built in item 23** as a thread-based transport, on every OS rather
than Windows only.

### Thread-based transport (item 23)

`GrblLink` no longer uses `pyserial-asyncio`. `_open_transport()` opens a plain pyserial
port (`serial_for_url`, so COM ports and `socket://` alike) and starts a reader thread
that blocks in `read()` and hands each chunk to the loop with `call_soon_threadsafe`, so a
reply is seen the moment it arrives. A small writer supplies the `write()`/`drain()`/
`close()` that `GrblLink` uses. It plugs in exactly where
`serial_asyncio.open_serial_connection()` did, so the reader loop, command lock,
reconnect supervisor and stale-sentinel guard are untouched. One transport on every OS
means the Linux simulator tier now exercises it on every push.

Two details are load-bearing: an empty `read()` is only the 50 ms timeout, never
end-of-stream; and the reader thread **closes the port itself** when the stream ends.
On Windows a leaked handle keeps the COM port claimed, so the reconnect's reopen would
fail with "Access is denied". A write failure (bounded by a 2 s write timeout) closes
the port too, so a stalled device becomes an ordinary drop-and-reconnect rather than a
blocked event loop. Thread-safety relies on pyserial supporting a read on one thread and
a write on another.

**Measured on the Pico:**

| | Before (`pyserial-asyncio`) | After (threaded) |
|---|---|---|
| `GrblLink` per line (median, 300 lines) | 13.7 ms, ~78 lines/s | **1.00 ms, 998 lines/s** (raw pyserial: 1.00 ms) |
| Idle CPU while connected | 0.62% of a core | **0.31%** |
| 0.1 mm segments: planner free, wall/motion | 291 of 400, 11.3/9.6 s | **0 (full)**, 11.3/9.6 s |
| 0.02 mm segments | 390, 15.4/3.6 s | **0 (full)**, **5.6**/3.6 s |
| 0.005 mm segments | 395 (starved), 20.1/1.2 s | **~190**, **3.6**/1.2 s |

The ~2 s left between wall and motion time is constant across cases: job start plus
the script's own end-of-job detection. `timeBeginPeriod(1)` was tried as a stopgap: it
got 1.40 ms per line but raised idle CPU to 3.44%, because `pyserial-asyncio` kept polling,
just faster. The threaded transport beats it on both counts.

**Side effect, confirmed:** the `SerialException` traceback that `pyserial-asyncio`'s
own polling logged on every disconnect (a `CLAUDE.md` known limitation) is gone. The
hardware scripts' logs, including three real `$REBOOT`s, now contain no tracebacks.

**Verified:**
- 7 new transport tests (`tests/test_serial_transport.py`): pyserial's `loop://`
  loopback for round trips, timeouts and close, a fake port for read/write failures,
  and a full `GrblLink` drop-and-reconnect onto a fresh port. Stable over 10 runs.
- The 34 protocol tests pass unchanged, with the patch target renamed.
- 138 tests total on Linux.
- All 9 hardware scripts pass on the Pico, including `reconnect_test` and
  `native_autoreport_test` (disconnects are now detected by the reader thread).
- The simulator suite passes 7/7 three times on Linux over `socket://`.
- `pyserial-asyncio` is removed from `pyproject.toml` and confirmed absent in a clean
  install.
- **Physical USB unplug and replug on the Pico** (the one disconnect path no script
  can trigger; done by hand, watched by a small script): the drop was detected, and
  the link reconnected on its own once the cable was back. That also proves the
  reader thread released the COM handle, since Windows refuses the reopen otherwise.
  `$I` and a status request both succeeded afterwards. The 88.7 s from drop to
  reconnect was mostly the time the cable was out; the retry loop tries at least
  every 5 s.

**Line-rate record (2026-09-24, Pico, threaded transport).** Maximum rate per block
over the serial link, measured directly through `GrblLink`:

| Blocks | Median per block | Rate |
|---|---|---|
| Non-motion line (`G91`), x1,000 | 0.997 ms | 999 lines/s |
| One-step `G1` from an empty planner, x350 | 1.005 ms | 997 lines/s |
| One-step `G1`, same direction, x4,000 | 1.042 ms | 766 lines/s overall (the planner briefly fills while the machine accelerates at the start) |

So the ceiling is **~1,000 lines/s**, the Pico's own round trip, whether or not a line moves
anything, as long as the planner has room. The server adds ~5% on top. From a file via
`run_gcode_program(file=)`, 4,000 lines each:

| File | Rate while sending | Planner free (of 400) | Limited by |
|---|---|---|---|
| Non-motion lines | 953 lines/s | - | the stream |
| One-step moves, +0.004 mm (0.48 ms of motion each) | 739 lines/s | ~274 | the stream |
| 0.02 mm moves (2.4 ms each), 2,000 lines | 443 lines/s | ~0 (full) | the motion |

In practice, at 500 mm/min: blocks of about 0.01 mm or more keep the planner full and
run at the programmed speed. Only single-step blocks are still stream-bound, at roughly
40-50% of the programmed speed. **Measurement lesson:** one-step blocks must all go the
**same direction**. Alternating +X/-X forces a full stop at every reversal, and at
10 mm/s^2 a 0.004 mm move from rest to rest takes ~40 ms whatever the stream rate. A
first attempt that alternated showed 22 lines/s with the planner completely full, which
measured the physics, not the link. Zero-step moves (under 0.004 mm at 250 steps/mm)
aren't planned at all, so they can't measure motion blocks either.

**CI after merging #12: a script race, and a simulator crash.**
- **The post-merge simulator job failed `limits_test`** by reading X=14.932 mid-move,
  despite the item 21 settled-Idle rule. That rule requires three identical non-moving
  reads, but if the move starts late (a loaded runner can delay the simulator's motion
  thread), three reads of the *old* Idle position satisfy it before motion begins.
  **Fixed:** every script's wait now also requires the *known target position* when
  there is one (`limits_test`, `program_test`, `smoke_test`, `startup_while_moving_test`),
  and the wait timeouts are raised (10 s to 30 s) for slow runners. Stress-tested with
  the simulator on one CPU, then 4 CPUs; all four scripts pass on the Pico.
- **grblHAL/Simulator occasionally segfaulted** (exit code 139): once in ~62 single-CPU
  `limits_test` runs, and once at 4 CPUs in 4 full-suite runs. **Found and fixed in
  item 24.**

### Simulator startup segfault (item 24)

**How it was found.** The crash didn't reproduce under gdb (120 script runs) or
AddressSanitizer (120 more); both change thread timing. But the containers' crash
handler is WSL's (`|/wsl-capture-crash`), which had **saved seven real crash dumps** to
`%LOCALAPPDATA%\Temp\wsl-crashes`. gdb against the exact binaries gave the same stack
every time, in both the fork's build and upstream's: `sim_loop` -> `printBlock` ->
`plan_get_recent_block`, on the simulator thread.

**Cause.** The simulator's block logger, `printBlock()`, reads grblHAL's planner through
`plan_get_recent_block()` (`block_buffer.head->prev`), but it was called from
`grbl_per_byte()` on the **simulator** thread. That call is unconditional whenever no
client is connected, which includes startup. Meanwhile `plan_reset()` on the grbl
thread `malloc()`s the block ring and relinks it. The simulator thread could read `head`
before `prev` was linked and dereference uninitialized heap. Dropping our `-b /dev/null`
flag would not have avoided it: that flag only gates the call while a client is
connected.

**Fix, in the user's fork** (`DavidLDawes/Simulator#2`, merged as `e3bb615`; CI now
builds `9f4dff8`, which includes it): the call moves into `sim_process_realtime()`, the
`grbl.on_execute_realtime` hook that already runs on the grbl thread each main-loop
pass. The planner is then only read by the thread that mutates it. **Proven:**
- **Launch hammer:** 400 launches segfaulted **11** times before the fix, **0** after.
- **Block output unchanged:** tested over the socket (`-b file`) and in stdin mode
  (stdout).
- **The mhs2core suite passes 7/7, three times.**
- A soft-reset hammer (12,700 ctrl-X resets) didn't crash even the old build. Startup
  was the window, not resets.

**Found along the way, then also fixed:**
- **A grblHAL core bug:** AddressSanitizer flagged `settings_write_build_info()`
  (`settings.c:2806`), which copied `sizeof(stored_line_t)` bytes from `BUILD_INFO`, a
  string literal that can be one byte - a global-buffer-overflow read on every first
  boot. It's harmless on the Pico (it stores adjacent flash as build info).
  **Fixed in the user's core fork** (`DavidLDawes/core#17`, merged): the string is
  copied into a zeroed `stored_line_t` before the write. Verified with AddressSanitizer
  in the simulator: 0 reports on a first boot, and `$I=` round-trips unchanged. **Now on
  the Pico too** - see "The bench Pico's firmware" below.
- **A simulator race that could stall, not crash:** ThreadSanitizer reports hundreds of
  cross-thread accesses, mostly in the simulated UART and stepper buffers. Most are
  single-producer/single-consumer designs with fences, likely TSan false positives. One
  is real: `uart_interrupt_handler()` could clear `uart.tx_irq_enable` just after
  `serialPutC()` set it, leaving transmit disabled with a byte pending until the next
  write. **Fixed in the fork** (`DavidLDawes/Simulator#3`, merged as `3321177`; CI now
  builds `9f4dff8`, which includes it): matching `seq_cst` fences, and a recheck of `head` after clearing the
  enable. This one is **defensive**. The stall was never observed before or after the
  fix (40,000 round trips and 4,000 `$$` dumps each), since the window is a few
  instructions wide. No latency change, and the suite passes 7/7 x3.

**Lessons for anything that drives the simulator:** plain `timeout` can't stop it, since
it ignores SIGTERM; use `timeout -s KILL`, and end stdin-mode input with `^F` (0x06)
for a clean exit. A verification container hung for 24 minutes on exactly this before
being killed.

**The bench Pico's firmware (2026-09-24).** The Pico was reflashed with grblHAL built
from the user's core fork's `main` (`DavidLDawes/core` `9fd9508`): the build-info fix plus
40 other fork commits (planner/stepper performance work, the ISR `free()` and M62-M65
use-after-free fixes, the settings-changed hook fix), 41 past the upstream `516e5ad` it
ran before.
- **Where it's built:** the firmware comes from `play/RP2040`'s own `grbl` submodule, not
  `play/core`, via `play/build.sh`, then `play/flash.sh` over SWD with the attached Debug
  Probe (its UART is COM5). `DavidLDawes/RP2040#5` records that pin and points the
  submodule at the fork; `9fd9508` isn't in upstream, so the old URL couldn't fetch it.
- **Before flashing:** the Pico's `$I` and all 87 `$$` settings were saved, plus a full
  2 MB flash backup (`openocd` `dump_image … 0x10000000 0x200000`). The backup showed the
  Pico had been running the Sep 21 `RP2040/build` image exactly.
- **Checked after flashing:**
  - the disassembly shows the fix is in the image;
  - "Verified OK" from `flash.sh`;
  - all 87 settings identical (`SETTINGS_VERSION` 23 in both cores);
  - all nine hardware scripts pass, including three real `$REBOOT`s;
  - `$I=` round-trips (tested, then restored to empty);
  - `stream_throughput.py` is equal or better. The 0.005 mm case keeps the planner
    much fuller (median free 190 -> 36; 3.6 -> 3.4 s), consistent with the fork's
    planner work.

### Several boards (item 25)

Implements Controller/PICO2-PLAN.md 2.2-2.3 (approach A, one server per board), now
that a Pico 2 is on the bench next to the Pico.

- `ports.resolve_port()` resolves `MHS_SERIAL_PORT` on every (re)connect. For
  `hwgrep://<regex>` it requires exactly one match, where pyserial's own handler takes
  the first: every grblHAL Pico enumerates as 2E8A:000A, so a loose pattern would pick
  a board at random. `hwgrep://SER=<usb serial>` is how boards are selected.
- **Exclusive open** for real serial ports (`exclusive=True`; not for `socket://` or
  `loop://`). Windows already refuses a second open ("Access is denied", confirmed); on
  Linux/macOS two servers could otherwise share a board and take each other's replies.
- `MHS_DEVICE_ID` must match `^[a-z0-9]([a-z0-9-]*[a-z0-9])?$`, checked at startup:
  spaces break `device://` URIs, and upper case can be folded by clients.
- `MHS_EXPECT_DRIVER`: `$I`'s `[DRIVER:...]` must name that MCU. At startup a mismatch
  refuses to start. After a reconnect (a re-flash comes back this way) the link is
  closed and `.../state` carries the reason.
- `info.connection` and the capabilities `connection`/description say which physical
  board this is: selector, port, USB serial.
- `scripts/list_boards.py` and `scripts/mcp_config.py` read the bench registry
  (`registry.py`).

**Verified on the Pico 2 (COM7, RP2350 A2):**
- All 9 hardware scripts pass, in the documented order.
- `reconnect_test`, `native_autoreport_test` and `smoke_test` also pass with
  `hwgrep://SER=04A8F0064465D11` as the port.
- An ad-hoc MCP client confirmed:
  - `hwgrep` resolves to COM7, and `info`/`capabilities` report the serial;
  - a second server on the same board is refused;
  - `MHS_EXPECT_DRIVER=RP2040` refuses to start;
  - `hwgrep://2E8A` is refused (it matches the Debug Probe too);
  - an invalid id is refused.
- `list_boards.py` found the board, skipped it while another process held the port, and
  flagged `$18=1` on the A2 (then restored).

**Found on the way:**
- **A close-order race.** In one of ~25 wrong-driver refusals the process died with
  0xC0000005 (access violation). `_SerialWriter.close()` closed the port from the event
  loop's thread while the reader thread could be inside `read()`; on Windows that frees
  overlapped-I/O state under the read. Now the reader is told to stop and closes the
  port itself (it wakes within `READ_TIMEOUT_S`), with the old forced close only as a
  fallback. After the change: 30 of 30 refusals clean, and the full suite, including both
  reboot scripts, passes. The race predates this item; the refusal path, which closes and
  exits at once, is what exposed it.
- **`confirm_test` depended on script order.** It assumed the machine starts at 0,0,0, but
  `program_test` cancels a job part-way and can leave X at 0.012. It now compares with
  the position read just before.

Not verified: the post-reconnect identity check against a genuinely re-flashed board.
That needs an image for a different chip, which the Pico 2 would refuse to boot. It's
covered by unit tests with a fake link.

### Late replies (item 26)

Replies carry nothing that says which line they answer; only their order does. All
commands shared one reply queue, so a reply whose caller had stopped waiting went to the
*next* command, and every one after that was off by one. Two ways to get there:
- **a timeout**: `home` had the ordinary 30 s, and `$H` is answered only when homing ends;
- **the MCP client cancelling a call** (Esc in Claude Code), which cancels the
  `send_command()` under it. On the old code, after one cancelled `G4 P3`, the next `info`
  came back empty and a 20 s dwell reported `ok` after 0.0 s.

Now each command has its own `_Command` record, which outlives its caller:
- An abandoned command's reply is discarded when it arrives. Until then nothing else is
  sent: later calls wait, then fail with "was not sent: the controller still hasn't answered
  ...". Refusing is deliberate. Guessing that the reply is lost would bring the bug back.
- **A reset ends the wait.** core never answers a line that a reset interrupted
  (`if(ABORTED) break;`, protocol.c); it only prints its banner. An emergency stop used to
  leave the link blocked for the rest of the 30 s, so `$X` had to wait too. Now it's ~1.5 s
  (`RESET_GRACE_S`, because a line sent just after the reset does get its reply).
- A reply with nothing outstanding is dropped, for example one to a line that a previous
  server process sent.
- `home` waits `MHS_HOMING_TIMEOUT_S` (default 300).

**The bench caught what the simulator couldn't.** The first version passed every unit test
and the whole simulator suite, then failed on the Pico 2: core also prints the banner as a
greeting, 200 ms after a USB connection opens. A dwell already running at that point was
declared lost, and its real `ok` then went to the next command: the same bug, from the fix. A
banner within `GREETING_S` of connecting now counts as a reset only if this link sent one.

Verified: `late_reply_test.py` 3 of 3 on the Pico 2 (RP2350, COM7), as well as
`reconnect_test` and `native_autoreport_test`; all 8 suite scripts on the simulator, where
the new script fails against the old link; unit tests on Python 3.10 and 3.15; 1.01 ms per
line, unchanged. **Not run on hardware:** the scripts that move axes, and a real homing cycle
(homing is disabled on the bench).

**Left as is:** a program line that legitimately takes over 30 s (a long `G4`, or `M0` waiting
for the operator) still fails its job, as before. It no longer corrupts what follows. Fixing it
means deciding how long a job may wait on one line.

### Reference document (item 27)

`device://{id}/reference` is one Markdown document: the generated description, the operator's
notes, every limit with who enforces it (mhs2core, grblHAL or **nobody**), what can be read and
set, and every tool. `reference.py` only renders: facts come from `_build_capabilities()`, and
the resource and tool lists from what the server has registered. The layout is ours and will
change when the real format is published.

`MHS_OPERATOR_NOTES` names a text file (at most 16 KB) for what no setting can say: tool fitted,
clamp positions, what's on the bed. It's read afresh each time, dated by its last edit, labelled
unverified, and quoted line by line so it can't pass for a generated section. If it can't be
used, the document says so, because it may hold a warning. The `description` stays
generated-only.

Like `capabilities`, it needs `$$`, so it can't be read while the machine is moving
(`error:8`). `mcp_config.py` doesn't set `MHS_OPERATOR_NOTES` yet: that needs a new field in
the bench registry, whose format is defined in the Controller repo.

### Gaps in the configured limits (item 31)

Writing down who enforces what (item 27) meant checking it. With X limited to 0-20 mm and
200 mm/min, on the simulator, through the real server:

| Situation | Before |
|---|---|
| `$110` already 500 | a rapid ran at 500 mm/min |
| `G92 X0` sent at 15 mm, then `move_axis` to 18 | machine at 33 mm |
| `G20` (inches) active, then `move_axis` to 1.5, or `jog` by 1.5 | machine at 38.1 mm |
| `$RST=$`, `$ 110=9999`, `$110=9999;x` | the ceiling was gone |

**Position.** The range means machine coordinates in mm: a clamp doesn't move with `G54`.
`move_axis` still takes work coordinates, but on a limited axis the server reads the active
offset (`$G`, `$#`), works out the machine position, checks it and sends **that same number**
with `G21 G90 G53`. A wrong or changed offset can then make a move land in the wrong place, but
not outside the range. What can't be checked is refused:
- `G51` scaling, which core applies even under `G53`, and a rotated coordinate system;
- a relative move or jog on a limited axis while the machine isn't Idle. It starts from the end
  of the last queued move, which grblHAL doesn't report. `G4 P0` covers a move accepted but not
  yet started.

`move_axis` and `jog` are now always in mm, with or without limits.

**Speed and acceleration.** Startup is refused if `$110+`/`$120+` is above its ceiling, or if
`$13` (report in inches) is on. The same check runs after every reconnect. Refusing was chosen
over lowering the setting, which would rewrite the board's flash unasked. `$` writes are read the
way core reads them, and `$RST` (except `$RST=#`) and `$13=1` are refused while limits are set.

**Also found and fixed:**
- A startup that failed for any reason, the driver mismatch included, left the process running
  and never logged why: the SDK's thread was still blocked on stdin. A client just waited.
  `_lifespan()` now logs the reason and ends the process, in about a second.
- A line break inside one command sent two lines, the second unchecked and its reply owed to
  nobody. `_exchange()` refuses it.

- Refusing `$RST` made a program containing it stop partway and stay "running" forever.
  Programs are now checked whole before the first line is sent, and any error ends the job.

**Worth knowing about grblHAL:** after any line fails, every later G-code line gets that same
error back until a `$` command succeeds (`gc_state.last_error`, protocol.c).

**Verified:** `limits_test.py` was rewritten around the table above; the whole suite passes on
the simulator, and `limits_test.py` plus the nine other `*_test.py` scripts pass on the Pico 2
(no motors attached: positions are the controller's own count). There, a rapid peaked at exactly
200 mm/min, and 10 of 10 refused starts exited cleanly. The rotation check is unit-tested only,
because neither build supports rotation.

**A simulator quirk found on the way:** at unlimited speed (`-t 0`) `limits_test` failed often. The
rapid could finish before its speed was sampled, and in 10 of 80 runs under load the simulator
went Idle 0.01-0.06 mm (a few steps) short of the target. Neither happened in 16 runs at real
speed (`-t 1`), which the suite now uses for this test, nor on the Pico. The lost steps are the
simulator's, not chased further here.

**Still not covered:** positions in raw G-code, and programs or macros stored on the controller.

### Shared operations layer (item 28)

The limit checks, clamping, confirmation and ownership calls lived in `server.py`'s MCP tool
bodies. A second front end would have had to copy them, and item 18 showed what one missed
path costs. They are now in `operations.py`:
- **`Machine`** is one controller with its safeguards. It keeps the link private, so a front
  end can't send anything around them.
- **`@gated`** does the control check and fills the list `.../reference` prints. That list
  used to be written by hand next to the calls.
- **`caller`** is whatever identifies a client to that front end; for MCP, the session.
- **`on_state`, `on_progress`** are plain callbacks. Subscriptions and progress
  notifications stay in `server.py`.

`capabilities.py` holds the machine description, which is pure. `server.py` went from about
1390 lines to 580. It is layer 2 of "Device abstraction" below for a different reason, a second
way in to the same device, so it stays grblHAL-shaped.

**For MCP clients nothing changed.** The names, schemas and descriptions of all tools and
resources were compared before and after: the only difference is where three docstrings point.
The safety helpers moved unedited (compared as syntax trees). Behaviour that did change:
- after `enable_native_auto_report(0)`, status is polled only if someone is subscribed (it
  used to start regardless);
- a startup that fails for any reason closes the port, not just a refused one;
- running jobs are held by a strong reference; asyncio itself keeps only a weak one.

**Verified:** unit tests on Python 3.10 too, the simulator suite, and all ten `*_test.py`
scripts on the Pico 2 (no motors attached).

### An emergency stop left queued work alive (item 32)

Found while checking what item 29 could rely on, and reproduced on the Pico 2. grblHAL accepts motion
again right after a reset, so whatever mhs2core sent next was carried out:
- a move waiting behind another line (a dwell, here) ran after the stop that killed that line;
- a program whose stop landed between two lines carried on to the end and said "completed".

A stop during motion usually hid this, because grblHAL then goes into Alarm and refuses G-code.

`GrblLink.interruptions` now counts resets, ours or the board's own, and disconnects. A line belonging to
something that began before the latest one is refused. Programs, `move_axis` and `jog` note the count
before their first exchange. NaN as a target is also refused here now; before, only grblHAL rejected it.

**Verified:** `stop_test.py` fails on the old code and passes on the new, on the Pico 2. It also passes on
the simulator. The program case is unit-tested, and was reproduced and re-checked on the Pico 2 by hand.

### Device Connect front end (item 29)

`device_connect.py` offers every MCP tool, and the resources as `get_...` functions, to Arm's Device
Connect. All the rules still come from `operations.py`. It is experimental: only one version (0.2.5) and
only this computer were tried.

**The stop was the open question. It matches MCP, except behind a burst of calls on a busy PC.** Through
Arm's MCP bridge on the Pico 2, five each:

| Stop while | Device Connect, median (worst) | mhs2core over MCP |
|---|---|---|
| idle | 3 ms (4) | 4 ms (9) |
| holding a dwell | 4 ms (4) | 5 ms (6) |
| running a program | 3 ms (12) | 5 ms (8) |
| 20 other calls were just made | 27 ms (41) | 38 ms (43) |

Making long calls into jobs wasn't enough. Their runtime also works through short calls one by one, and the
simulator, which answers more slowly than the Pico, took 0.6-0.8 s to get to a stop behind 20 of them. So
each call now runs as its own task, and a second call that needs the controller is refused, not queued.

On a busy PC (load average 13-32 on 16 threads), a stop behind the 20 calls was slower over Device Connect
than over MCP in 7 of 8 pairs of runs on the simulator: medians of 57-191 ms against 62-127 ms, and at worst
about 0.35 s on both. The other three cases kept medians under 25 ms on both, with one stop during a program
taking 0.58 s over Device Connect.

That load also made `device_connect_test.py` fail with nothing wrong. It now allows more time when plain calls
are slow too, and compares medians, because the slowest call alone couldn't tell a busy PC from a stop
that waits its turn. Its docstring has the numbers.

**Found in Device Connect 0.2.5, each handled or avoided here:**
- Broadcasts can carry a time to run at, so a move could start after a later stop. Not accepted. With
  the override removed, one did move the axis.
- Its log includes the arguments and results of calls, so control tokens too. Turned down.
- Only a docstring's first line reaches the agent. That cut off warnings such as "NOT checked
  against the configured limits"; full descriptions are now passed.
- Its LAN mode repeats an unanswered request up to three times, which for a relative move would be three
  moves (from reading the code). Running our own router on 127.0.0.1 avoids that mode.
- Zenoh shares a port that is already in use, on Windows, without an error. Startup checks first.

**Not done:** access from other computers, which needs their authenticated setup.

## What's next

### Toward the real MHS (items 26-30)

Anthropic, Arm and HHMI Janelia have a Model Hardware Standard in a closed research
preview. `MHS-PUBLIC.md` has the sourced facts, a comparison with this project, and the
results of running Arm's Device Connect. In short: the spec isn't public, so compliance
isn't possible yet. Device Connect is the one real component that is, and it can be
targeted now.

Items 26-29, 31 and 32 are done. What remains, 30, waits for the spec.

**26. Late replies: done** - see its section above.

**27. Reference document: done** - see its section above.

**28. Shared operations layer: done** - see its section above.

**29. Device Connect front end: done, experimental** - see its section above.

**30. Conform to the published spec.** Nothing to do until it exists. When it does:
compare it with `MHS-PUBLIC.md`'s "Not published" list, then remap item 27's document and
item 29's front end. Don't rename tools or invent a `read`/`write` layer before then.

**Not doing:** targeting a community "OpenMHS" (independent designs, not the standard);
Strands Robots (its MHS build is only for preview participants); running MHS on the
microcontroller (no public implementation, and `MHS-PROPOSAL.md` §3's reasons for a PC-side
server still hold).

**For the user:** re-applied to the preview on 2026-12-22. If a follow-up helps: the August call was aimed at labs and
manufacturers, but the announcement says the next phase should cover "more of the devices
developers build on" and names Raspberry Pi as an early adopter. A driver already verified
on RP2040 and RP2350 hardware is a more specific case than a general request.

### Everything else

Everything from the original review-driven roadmap (items 1-18) is now done, and items
19-22 added the simulator CI tier, the machine description, startup-while-moving, and
program files. Item 21's two follow-ups are fixed as well: the `"Unresponsive"` state, and the
simulator's lost status reports (fixed in the fork). CI builds the fork's merged
`master` (`9f4dff8`), which also fixes the startup segfault and a UART race (item 24). Item 23 replaced the transport, making streaming about 13x faster
on Windows and matching the hardware's 1 ms round trip, verified on hardware down to a
physical USB unplug. Otherwise, nothing
open is a gap in what was planned;
what's left is either genuinely new scope this project never committed to, or small
hardening nobody's hit a concrete need for yet:

- **Genuinely new scope** (`MHS-PROPOSAL.md` §4 uncertainties 2, 5, 6, all still
  unresolved by design, not by oversight - see its §6): multi-device support, a
  generalized cross-hardware-class capability-manifest schema, SSE/HTTP transport for
  remote clients (item 29's front end only serves this computer), `jobs/{job_id}` as a true subscribed resource (currently poll +
  `progressToken` only), and notification-cadence coalescing if auto-report ever needs
  to run faster than what's been used on the bench so far.
- **Small hardening**: pruning `_jobs`/`_subscribers` for a long-lived deployment
  rather than a bench session (see "Known limitations" in `CLAUDE.md`).

### Device abstraction: the seam, deliberately not built yet

Decided 2026-09-23, once the suite ran against both the Pico and grblHAL/Simulator: **don't
build a driver/device abstraction yet.** Those are two instances of the *same* device kind
over two transports (USB serial vs `socket://`), and pyserial's URL handling already
covers that with no abstraction. Their one behavioral difference, `$REBOOT` support,
shows up through the protocol itself (`error:3`), not as special-case code. An interface
designed against one protocol would guess at the shape a second one needs. Revisit when
any of these happens:

- **a second device kind** - the open-mhs arm, a Marlin printer, a thermal controller
  (`MHS-PROPOSAL.md` §4 uncertainty 2);
- **one server driving several controllers at once** - the separate multi-device item
  above, orthogonal to this one;
- **board differences leaking into code** - `if simulator:`/`if pico:` branches in
  `server.py` or `scripts/`.

**Update 2026-12-23:** item 28 extracted part of this for a different reason, a second front end
to the same device: `operations.py` is layer 2 below, still grblHAL-shaped, with no general
interface. What follows was written before that, when `server.py` held all of it; read
`server.py` as `operations.py`, and `app_lifespan` as `Machine.start()`.

What the seam looks like today, so that decision starts from facts rather than a re-read of
`server.py`. **Everything `server.py` uses from `grbl_link.py`:**

| Surface | Used by |
|---|---|
| `GrblLink(port, on_status=, on_connection_change=)`, `connect()`, `close()` | `app_lifespan` |
| `send_command(line) -> list[str]` (raises `GrblCommandError` / `GrblLinkError`) | nearly every resource and tool, and `_run_job` |
| `send_realtime(name)` + `REALTIME_BYTES` (the allowed names) | `send_realtime_command`, `emergency_stop` |
| `request_status() -> GrblStatus` | `.../state`, relative-move limit checks, the polling fallback |
| `connected` | `.../state`, `enable_native_auto_report` |
| `get_auto_report_interval()`, `set_auto_report_interval(ms)`, `reboot()` | `app_lifespan`, `enable_native_auto_report` |
| `GrblStatus` (`state`, `fields`, `machine_position`) | `.../state`, the `on_status` hook, the synthetic `"Disconnected"` state |

Not used: `latest_status`, `latest_alarm`.

**The important finding: that table is the *transport* seam, and it is not where the
grblHAL coupling lives.** `send_command()` just moves opaque lines. The device-specific
knowledge sits one layer up, spread through `server.py`'s tool/resource bodies and
`parsing.py`:
- the command vocabulary: `$I`, `$$`, `$PINS`, `$SPINDLESH`, `$SED=n`, `$EA`, `$EE`,
  `$H<axes>`, `$J=G91 ...`, `G90`/`G91` + `G0`/`G1 ... F`, `$481`, `$REBOOT`;
- the setting numbers: `$100`-`$107` (axis count), `$110+i`/`$120+i`
  (`MAX_RATE_SETTING_BASE`/`ACCELERATION_SETTING_BASE`, which the limits clamp depends
  on);
- the response shapes: `[TAG:...]`, `$n=value`, `<State|MPos:...>`, `ok`/`error:N`,
  `ALARM:`;
- the realtime byte set, and its assumption that realtime commands exist at all.

So a real device abstraction would be **two layers, not one**:
1. **A transport** (roughly `GrblLink` as it is): framing, one command in flight at a
   time, out-of-band bytes, pushed status, reconnect. Parts of it are already
   grbl-shaped: `<...>` status parsing and `ok`/`error:N` termination.
2. **A device model** above it: "list axes", "read/write setting", "jog", "home",
   "stream program", "stop", which each device kind implements in its own command
   vocabulary.

`server.py`'s tools would then be written against layer 2. The MCP-side safety
machinery - `ControlRegistry`, confirm-before-run, `LimitsConfig` - stays device-neutral
as it is, except `_clamp_setting_line()`, which is grblHAL `$`-setting syntax and would
move into the grblHAL device model. Expect that refactor to touch most of `server.py`'s
12 tools and 8 resources, and fold in `MHS-PROPOSAL.md` §4 uncertainty 6 (whether to adopt an external
schema) when it happens.

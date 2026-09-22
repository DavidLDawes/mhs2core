# mhs2core: status and plan

Living document tracking what's built against `MHS-PROPOSAL.md`'s design, what was
learned along the way, and what's next. See `MHS-PROPOSAL.md` for the design itself and
its numbered uncertainties (§4); this file tracks execution against it.

## Status

Last updated 2026-09-22 (ownership model, tests + CI, and packaging landed).

| # | Item | Status |
|---|---|---|
| 1 | Design proposal, synthesized from two drafts (`MHS-PROPOSAL.md`) | **done** |
| 2 | Project scaffolding: `pyproject.toml`, `.venv`, `mcp<2` + `pyserial`/`pyserial-asyncio` | **done** |
| 3 | `grbl_link.py`: async serial link reusing `core/test/serial_bridge.py`'s protocol | **done**, verified on hardware |
| 4 | `parsing.py`: `$I`/`$$`/`$SED=n` response parsing | **done** |
| 5 | Proposal's "suggested starting point" — all 9 resources/tools | **done**, verified on hardware |
| 6 | `resources/subscribe` on `device://{id}/state` | **done**, verified on hardware both ways (native push and polling fallback) |
| 7 | `device://{id}/alarms`, `device://{id}/errors` resources | **not started** |
| 8 | `set_setting(id, value)` tool | **not started** |
| 9 | `jog(axis, distance, feed_rate)` tool | **not started** |
| 10 | `run_gcode_program` + `device://{id}/jobs/{job_id}` + progress | **not started** |
| 11 | Reconnect-after-disconnect (planned or unplanned) | **done**, verified on hardware |
| 12 | A deliberate flow to turn on `$481` native push (survives its own reboot) | **done**, verified on hardware |
| 13 | Ownership/exclusivity model (proposal §4 uncertainty 1) | **done**, unit-tested + verified on hardware |
| 14 | Richer capability manifest: aux ports (incl. the `async` bit), spindle, coolant (proposal §4 uncertainty 2) | **not started** |
| 15 | Safety/elicitation model for physical actuation (proposal §4 uncertainties 3-4) | **not started** |
| 16 | Automated tests + CI | **mostly done** — `ownership.py`, `parsing.py`, `GrblStatus.parse()` unit-tested (26 tests) + GitHub Actions; `grbl_link.py`'s multiplexing logic still untested without hardware |
| 17 | Packaging: console-script entry point | **done** |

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
the tools that command motion or a disruptive reboot: `run_gcode_line`, `move_axis`,
`home`, `enable_native_auto_report`. Deliberately does **not** gate
`send_realtime_command` or `emergency_stop` - every session can always use those,
regardless of who holds the claim; a safety control must never depend on having
claimed the machine first. A claim expires after `MHS_CLAIM_TIMEOUT_S` (default 300s)
of no gated call from its owner, since MCP's stdio transport gives no clean "session
closed" signal to release it deterministically otherwise.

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

`tests/` now covers everything that's pure enough to test without hardware:
`ownership.py`'s `ControlRegistry` (mocked sessions - the only way to exercise
rejection at all, see above), `parsing.py`'s three parsers, and
`GrblStatus.parse()` - 26 tests, fixtures built from real captured hardware output
rather than invented examples. `.github/workflows/test.yml` runs them on every push
and PR. Confirmed passing both locally and in a fresh Ubuntu container matching what
CI actually runs (not just "should work on Linux too").

Still not covered: `grbl_link.py`'s actual multiplexing logic (line replies vs.
realtime vs. status reports vs. disconnect, arriving interleaved on one stream) - that
needs a mocked serial transport, not just pure functions, and hasn't been built yet.

### Packaging (item 17)

`pyproject.toml` now has a `[project.scripts]` entry (`mhs2core = "mhs2core.server:main"`)
and a `dev` extra (`pip install -e ".[dev]"`) for `pytest`/`pytest-asyncio`.

## What's next

Roughly in the order it'd make sense to tackle them - each is independent, so this
isn't a strict sequence:

### Richer capability manifest (item 14)

Extend `get_capabilities()` beyond axis names: aux digital/analog ports (surfacing the
`async` capability bit from grblHAL core's own recent work, so a client can see up
front which output ports can't be used for M62/M63-synced output), spindle presence,
coolant. Should stay grounded in what `$$`/`$AXS`/port introspection can actually
report, not a speculative schema (uncertainty #2 again).

### Remaining proposal resources/tools (items 7-10)

- `device://{id}/alarms` / `.../errors` from `$EA`/`$EE` - listed in the proposal,
  not yet built.
- `set_setting(id, value)` - listed in the proposal's tool table, not yet built (the
  read side, `settings`/`settings/{n}/description`, exists; the write side doesn't).
- `jog(axis, distance, feed_rate)` - grblHAL's dedicated jog mode ($J=, cancellable
  mid-move) is meaningfully different from `move_axis` and worth its own tool.
- `run_gcode_program` + `device://{id}/jobs/{job_id}` + `progressToken` - the
  long-running-job design from the proposal's §2. Bigger than the others; probably
  its own step.

### Safety/elicitation (item 15)

Whether and how to add a soft-limit-style confirmation step (elicitation vs. a
two-step propose-then-confirm tool pattern) is still open per uncertainty #4 - no
client-support survey has been done.

### The remaining piece of item 16: `grbl_link.py`'s multiplexing logic

A mocked-serial-port test of the reader loop's demultiplexing (line replies vs.
realtime vs. status reports vs. a mid-command disconnect, arriving interleaved on one
stream) would catch regressions there without needing the bench board for every
change - the kind of test that would have caught the stale-sentinel bug (see items
11-12 above) without needing real hardware to reproduce it.

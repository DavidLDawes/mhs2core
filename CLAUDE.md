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

## Architecture

Four files, one responsibility each:

- **`mhs2core/grbl_link.py`** - the transport. `GrblLink` is a long-lived asyncio
  connection to one controller, multiplexing three kinds of traffic on one serial port:
  line commands (answered by `ok`/`error:N`), realtime command bytes (no reply of their
  own), and `<...>` status reports (arrive asynchronously, whether requested or pushed
  unprompted by the controller's own auto-report timer). Reconnects on its own if the
  connection drops (see below). Knows nothing about MCP.
- **`mhs2core/parsing.py`** - pure functions turning grblHAL's handful of response shapes
  (`[TAG:content]` bracket lines, `$n=value` settings dumps) into plain dicts. No I/O.
  Unit-tested (`tests/test_parsing.py`).
- **`mhs2core/ownership.py`** - `ControlRegistry`, session-scoped exclusive control of the
  motion/reboot-commanding tools. No I/O, no MCP - just in-memory bookkeeping keyed by
  session object identity. Unit-tested (`tests/test_ownership.py`).
- **`mhs2core/server.py`** - the MCP wiring: `FastMCP` resources and tools built on top of
  a `GrblLink` and a `ControlRegistry`, plus the `resources/subscribe` machinery for
  `.../state`.

## Conventions

- Async throughout `grbl_link.py` and `server.py`; `parsing.py` stays synchronous and pure.
- Pinned to `mcp<2` (the 1.x line's `FastMCP` decorator API) - `mcp` 2.x renamed `FastMCP`
  to `MCPServer` and changed other APIs. Re-evaluate this pin deliberately, not
  incidentally, if a dependency update ever wants to pull in 2.x.
- **Verify against the real bench hardware, not just imports.** This project's own history
  (see `PLAN.md`) has already caught three things a code read alone would have missed: `$481`
  turned out to need a real hardware reboot to take effect (not even a soft reset), the
  `mcp` SDK hardcodes `resources.subscribe: false` regardless of registered handlers, and a
  disconnect sentinel meant for one in-flight command could be silently consumed by the next,
  unrelated one instead. Add a script under `scripts/` that drives the server the way a real
  MCP client does (stdio subprocess, `mcp.client.stdio` + `ClientSession`) for anything that
  touches hardware behavior, and run it before calling a change done. A hardware test that
  runs two related operations back to back (not just one) is what caught the third bug above -
  prefer that shape when a change touches state that could leak between calls.
- **`GrblLink` reconnects on its own.** A supervisor task detects a drop (unplugged, a
  driver-triggered reset, `reboot()`) and retries the same port with backoff
  (`RECONNECT_BACKOFF`) until it reopens; callers don't need to recreate a `GrblLink` after a
  disconnect. `_mark_disconnected()` only enqueues its "disconnected" reply sentinel when
  `_cmd_lock.locked()` - i.e. an actual `send_command()` is waiting on it right now. Keep that
  guard if you touch this: without it, a disconnect that happens with nothing in flight (e.g.
  from `reboot()`, which doesn't go through `send_command()`) leaves the sentinel to be
  wrongly consumed by whatever unrelated command runs next after reconnecting - a real bug,
  found and fixed this way (see `PLAN.md`).
- Scope honestly. `capabilities`, `home`'s selective-axis support, and the `.../state`
  subscribe path are all deliberately thinner than the full design in `MHS-PROPOSAL.md` -
  each says so in its own docstring, with a pointer to what's deferred and why. Match that
  pattern rather than quietly overclaiming a resource or tool does more than it does.
- `emergency_stop()` sends grblHAL's reset/abort realtime command - the strongest stop
  available over this serial link, and explicitly *not* a substitute for a physical E-stop
  circuit. Keep that distinction stated plainly in its docstring; don't let it read as more
  of a safety guarantee than it is.
- **Safety-relevant tools are never gated by `ControlRegistry`.** `send_realtime_command`
  and `emergency_stop` must stay callable by every session regardless of who holds the
  ownership claim - see `ownership.py`'s module docstring. If you add a new tool, decide
  deliberately whether it commands motion/state (gate it, like `move_axis`) or is a safety
  control (never gate it), rather than defaulting either way.
- **Two-session contention can't be tested against real hardware.** stdio transport is one
  server process per client, so `scripts/ownership_test.py` can only prove the single-session
  path. The rejection path (a *different* session's gated call while the claim is held) is
  only covered by `tests/test_ownership.py`'s mocked-session unit tests - keep both when you
  touch this, since each proves something the other structurally cannot.

## Known limitations (see `PLAN.md` for the fuller list)

- **`capabilities` is axis-names-only** - no aux ports, spindle, or coolant channels yet.
- **Cosmetic log noise on disconnect.** `pyserial-asyncio`'s own internal polling logs a
  `SerialException` traceback via asyncio's default exception handler at the moment a port
  drops, on top of (not instead of) `GrblLink` handling the same drop cleanly. Harmless -
  reconnection still proceeds correctly - but noisy; squelching it would need a custom
  asyncio loop exception handler, not done yet.
- **Single device, single session assumed.** `DEVICE_ID` is one fixed value from an
  environment variable; the `_subscribers` registry is written to support multiple sessions
  correctly (a set per URI) but stdio transport only ever has one client per server process
  in practice.

## Working effectively here

- Set up: `python -m venv .venv && .venv\Scripts\pip install -e ".[dev]"` (Windows; adjust
  activation for other shells). Run: `MHS_SERIAL_PORT=COM6 python -m mhs2core.server`.
- `pytest -v` runs the unit suite (`tests/`) - no hardware needed, and this is what
  `.github/workflows/test.yml` runs on every push and PR. It does not exercise
  `grbl_link.py`'s serial multiplexing or anything else that needs a real connection - that
  gap is still open (`PLAN.md` item 16).
- `scripts/*.py` need a real board attached and are run manually, not in CI. Say so plainly
  if you can't run them, rather than claiming a hardware-touching change works.
- Settings numbers (`$n`) and status report field names are grblHAL's own external
  contract, not this project's - don't reinterpret them; grep `core/` for a setting's exact
  meaning before assuming what a `$n=value` does.

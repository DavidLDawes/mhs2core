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

Three files, one responsibility each:

- **`mhs2core/grbl_link.py`** - the transport. `GrblLink` is a long-lived asyncio
  connection to one controller, multiplexing three kinds of traffic on one serial port:
  line commands (answered by `ok`/`error:N`), realtime command bytes (no reply of their
  own), and `<...>` status reports (arrive asynchronously, whether requested or pushed
  unprompted by the controller's own auto-report timer). Knows nothing about MCP.
- **`mhs2core/parsing.py`** - pure functions turning grblHAL's handful of response shapes
  (`[TAG:content]` bracket lines, `$n=value` settings dumps) into plain dicts. No I/O, easy
  to unit-test without hardware (not yet done - see `PLAN.md`).
- **`mhs2core/server.py`** - the MCP wiring: `FastMCP` resources and tools built on top of
  a `GrblLink`, plus the `resources/subscribe` machinery for `.../state`.

## Conventions

- Async throughout `grbl_link.py` and `server.py`; `parsing.py` stays synchronous and pure.
- Pinned to `mcp<2` (the 1.x line's `FastMCP` decorator API) - `mcp` 2.x renamed `FastMCP`
  to `MCPServer` and changed other APIs. Re-evaluate this pin deliberately, not
  incidentally, if a dependency update ever wants to pull in 2.x.
- **Verify against the real bench hardware, not just imports.** This project's own history
  (see `PLAN.md`) has already caught two things a code read alone would have missed: `$481`
  turned out to need a real hardware reboot to take effect (not even a soft reset), and the
  `mcp` SDK hardcodes `resources.subscribe: false` regardless of registered handlers. Add a
  script under `scripts/` that drives the server the way a real MCP client does (stdio
  subprocess, `mcp.client.stdio` + `ClientSession`) for anything that touches hardware
  behavior, and run it before calling a change done.
- Scope honestly. `capabilities`, `home`'s selective-axis support, and the `.../state`
  subscribe path are all deliberately thinner than the full design in `MHS-PROPOSAL.md` -
  each says so in its own docstring, with a pointer to what's deferred and why. Match that
  pattern rather than quietly overclaiming a resource or tool does more than it does.
- `emergency_stop()` sends grblHAL's reset/abort realtime command - the strongest stop
  available over this serial link, and explicitly *not* a substitute for a physical E-stop
  circuit. Keep that distinction stated plainly in its docstring; don't let it read as more
  of a safety guarantee than it is.

## Known limitations (see `PLAN.md` for the fuller list)

- **No reconnection logic.** If the controller disconnects for any reason - unplugged, a
  driver-triggered reset, a deliberate `$REBOOT` - `GrblLink`'s reader loop dies and the
  link is unusable until the server process restarts. This blocks a "turn on grblHAL's
  native auto-report push" flow, since doing that requires triggering (and surviving) a
  real reboot.
- **No ownership/exclusivity model.** Nothing stops two clients from sending conflicting
  commands to the same controller at once.
- **Single device, single session assumed.** `DEVICE_ID` is one fixed value from an
  environment variable; the `_subscribers` registry is written to support multiple sessions
  correctly (a set per URI) but stdio transport only ever has one client per server process
  in practice.

## Working effectively here

- Set up: `python -m venv .venv && .venv\Scripts\pip install -e .` (Windows; adjust
  activation for other shells). Run: `MHS_SERIAL_PORT=COM6 python -m mhs2core.server`.
- There is no CI and no automated test suite yet (`PLAN.md` item 16) - `scripts/*.py` are
  the only verification, and they need a real board attached. Say so plainly if you can't
  run them, rather than claiming a change works.
- Settings numbers (`$n`) and status report field names are grblHAL's own external
  contract, not this project's - don't reinterpret them; grep `core/` for a setting's exact
  meaning before assuming what a `$n=value` does.

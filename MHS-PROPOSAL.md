# MHS: an MCP-shaped server for real hardware

Proposal. Working name only. Grounded in what was actually built and verified against a
real grblHAL/RP2040 controller — not a clean-slate design. This synthesizes an earlier pass
at this same document with a follow-up revision done after two more rounds of work on
grblHAL core (a settings-notification bug fix, and a new per-port I/O capability flag) that
turned out to matter directly to the design below.

**Scope of the ask**: a discovery mechanism for what a device can report (settings, live
values) and what it can be told to do (per-axis moves, per-line and per-file G-code, robot
arm moves, setpoints like temperature); an MCP mapping for that; a build proposal using the
core module (grblHAL core) and customer hardware; a review of "MCP server on a PC, USB to
the controller" as the split; and the open questions. The PC-side component is Python,
reusing the asyncio-based official MCP Python SDK plus `pyserial` for the USB link — chosen
specifically to reuse the hardware-validated serial protocol already implemented in
`test/serial_bridge.py`, rather than reimplementing and re-verifying it in a new language.

> **Correction, 2026-12-22:** Anthropic does have a Model Hardware Standard, announced
> 2026-08-27 with HHMI Janelia and now co-developed with Arm. Its spec isn't public, so the
> practical conclusion below still holds for now, but the name in this document is this
> project's own and implies no compatibility. See `MHS-PUBLIC.md`.

There's no specific existing "Anthropic MHS" spec to conform to — this treats the
description above as the spec, drawing on MCP as documented (Resources, Tools, Prompts,
subscriptions, progress notifications, elicitation) and on the concrete protocol proven out
against real hardware throughout this engagement: grblHAL's `$I`/`$$`/`?`/`$EA`/`$EAG`
reports and the line-based ok/error send protocol in `test/serial_bridge.py`.

---

## 1. The core idea: discovery is two-layered, not one flat list

MCP already has a discovery mechanism — `resources/list` and `tools/list` — but that only
tells a client "here are some named things," not "this device has 3 linear axes, a heater,
and streams G-code." Building a bespoke MCP server per device class defeats the point of a
generic hardware layer. So the design needs two layers:

1. **A capability manifest** — one resource, `device://{id}/capabilities`, that describes
   the device's *shape*: what channels it has (axes, joints, heaters, spindles, aux ports),
   each channel's type, units, range, and which of the standard tool/resource templates
   below apply to it.
2. **A fixed catalog of channel *classes*** (linear axis, rotary axis, joint, thermal
   setpoint, digital/analog I/O, streamable program executor) with canonical resource and
   tool shapes. A client — human or LLM — that has learned the shape for `linear_axis` once
   can operate any device that exposes one, without per-device bespoke logic.

This is not a new idea for this codebase — it's what grblHAL's own `$I` (build info),
`hal.driver_cap` (capability bitflags), and `$AXS` reporting already do at the firmware
level. The manifest resource is mostly a JSON re-expression of information the firmware
already computes and reports today.

A concrete, now-real example of exactly this kind of metadata: grblHAL core recently gained
a per-aux-port `async` capability bit, marking an output as too slow (I²C/Modbus-backed) to
safely bind to motion-synchronized output (M62/M63/M67 execute from the stepper ISR when
their move starts). That's channel-class metadata a capability manifest should surface
directly — "this digital-output channel cannot be used as a synced output" — rather than
something an MHS client has to discover by trial and error or a rejected command.

## 2. Proposed MCP mapping

### Resources — the read side ("settings and real time values")

| Resource | Content | Grounds it in |
|---|---|---|
| `device://{id}/info` | Identity: firmware/driver version, build options, axis count and names, units | `$I` |
| `device://{id}/capabilities` | The structured manifest from §1 | `hal.driver_cap`, `$AXS`, per-port capability bits |
| `device://{id}/settings` | Full settings table, read-only view | `$$` |
| `device://{id}/settings/{n}/description` | Human-readable description of one setting | `$SED=<n>` |
| `device://{id}/state` | Live status: machine state, position (machine + work), overrides, active alarm | `?` |
| `device://{id}/alarms` | Alarm code catalog for this firmware build | `$EA` / `$EAG` |
| `device://{id}/errors` | Error code catalog | `$EE` / `$EEG` |
| `device://{id}/jobs/{job_id}` | Status/progress of a submitted program run | new, see Tools below |

`device://{id}/state` and `device://{id}/jobs/{job_id}` are the two that change on their
own and should be **subscribed**, not polled — `resources/subscribe` +
`notifications/resources/updated`. The server should drive these pushes from grblHAL's own
auto-report mechanism (`settings.report_interval`), which already exists specifically to
stream `?`-equivalent reports at a fixed interval without the host having to poll. The MHS
server should turn that on once and relay the stream, not re-invent polling on the PC side.

That mechanism is more trustworthy now than when this proposal was first drafted: a real
core bug meant a hook installed after boot — the same registration pattern any MHS-side
settings-change listener would use — was silently never notified of a runtime `$nnn=value`
write. This was found, fixed, and confirmed on hardware with a breakpoint. An MHS server
reacting to settings changes now sees them reliably, where it previously might not have.

### Tools — the write side (actions with side effects)

| Tool | Shape | Grounds it in |
|---|---|---|
| `move_axis(axis, target, mode: absolute\|relative, feed_rate?)` | Finest-grained motion, one call per axis or a coordinated set | motion mapped to a `G0`/`G1` line |
| `jog(axis, distance, feed_rate)` | Bounded, cancellable manual move | grblHAL's dedicated jog mode |
| `home(axes?)` | Run the homing cycle | `$H` |
| `run_gcode_line(line)` | Exactly one block, synchronous ok/error | the send-and-wait protocol `serial_bridge.py` already implements |
| `run_gcode_program(program \| resource_ref)` | A whole file — see below, this does **not** block for the job's duration | — |
| `set_setting(id, value)` | Write one `$`-setting | `$n=value` |
| `send_realtime_command(cmd: feed_hold\|cycle_start\|reset\|jog_cancel\|...)` | The out-of-band byte channel | `CMD_*` in `grbl.h`, `0x80`–`0xBF` |
| `emergency_stop()` | Its own tool, no parameters | see below |
| `set_temperature(channel, target)` | Thermal-controller class | — |
| `move_joint(joint, angle)` / `move_pose(x,y,z,rx,ry,rz)` | Robot-arm class | — |

Two things worth calling out explicitly:

**`emergency_stop()` is deliberately not just `send_realtime_command(cmd=reset)`.** For a
tool an operator or an agent needs to find and call correctly under pressure, it should be
its own single, parameterless, always-listed, impossible-to-misuse entry — not one value
among several in a generic enum. The MHS server's own process should also expose a non-MCP
path to the same action (a local HTTP endpoint, a hotkey, a physical button wired to the
host) so stopping the machine never depends on an LLM correctly choosing a tool call.

**`run_gcode_program` cannot be a normal synchronous tool call.** A real job can run for
hours; MCP tool calls are a request/response over JSON-RPC and aren't meant to sit open that
long. Two mechanisms fit, used together rather than choosing one:

- MCP's `progressToken`/`notifications/progress` for live progress while the client is
  connected, exactly as designed for a long-running tool call.
- `device://{id}/jobs/{job_id}` as a resource for anything that outlives the call or the
  connection — history, resuming a disconnected client's view, an audit trail after the
  fact.

The tool itself should return quickly with the job handle; it should not hold the
connection open for the run.

### What doesn't need a bespoke tool

Prompts could hold canned procedures ("home all then run warmup") as pre-composed tool-call
sequences — a nice-to-have, not core. Elicitation (MCP's mechanism for a server to ask the
calling client mid-operation for structured confirmation) is the natural fit for "this move
would exceed a soft limit — confirm?", but see the open question on maturity, below.

## 3. Architecture: MHS on the PC, USB to the controller

Reviewed as asked. This is the right split, and not simply because it's the path of least
resistance — three separate reasons converge on it:

**It keeps every hard-real-time thing exactly where it must live.** The stepper ISR, the
interrupt-nesting contract, the use-after-free found and fixed in the M62–M65
output-command path — none of that should be within a mile of a JSON-RPC server, a
subscription/notification fan-out mechanism, or a garbage-collected host runtime. MHS
should talk to the controller only through the existing ASCII line protocol (`ok`/`error:n`,
realtime bytes, `?`/`$$`/`$I` reports) — the same boundary `serial_bridge.py` already
crosses successfully. The firmware stays exactly as dumb and deterministic as it needs to
be; MHS is purely a host-side adapter.

**The PC has what an MCP server actually needs and the MCU doesn't**: a real filesystem for
a program library, a real network stack if remote access is ever wanted, and enough
RAM/CPU for JSON-RPC parsing, subscription bookkeeping, and job-queue state — none of which
would fit in a Pico's budget alongside grblHAL itself, and none of which should compete with
it for cycles even if it did fit.

**It reuses infrastructure already proven out**, rather than inventing a new transport: USB
CDC serial, the send/wait-for-reply protocol, the auto-report mechanism for live state, and
now the Python serial layer itself (§0).

Where the split needs more design than "put it on the PC," in order of how much it matters:

- **Ownership.** MCP doesn't solve "who's allowed to move the machine right now." A physical
  controller is fundamentally single-owner at any instant — two clients cannot stream two
  programs into the same controller. This needs an explicit model (acquire/release, or
  first-connected-wins, or an operator arbitrating), and it's not answered by anything in
  MCP itself.
- **USB reliability.** Unplug, driver reset, board reset — a long-lived server needs a real
  reconnect/backoff strategy, and needs to surface "device disconnected" as a resource state
  change rather than hang a pending call.
- **Reachability.** As long as MHS only speaks stdio to one local client, this is moot. The
  moment it also serves remote clients over SSE/HTTP, that's a service exposed on the
  network that can move physical machinery — it needs real authorization, not just a bearer
  token, and should not be exposed to anything beyond a trusted LAN without a lot more
  thought than fits in this proposal.
- **Notification cadence.** Auto-reports can arrive every few tens of milliseconds. Whether
  that rate is fine to push straight through `notifications/resources/updated`, or needs
  coalescing/rate-limiting in MHS before it reaches the client, isn't settled by anything
  verified so far.

## 4. Uncertainties — the parts not confident enough to just assert

1. **Ownership/exclusivity model.** Genuinely unsolved above; needs a decision, not a
   default.
2. **How generic to build the capability manifest on day one.** A version scoped tightly to
   grblHAL-class motion controllers — the hardware actually on hand and tested against — is
   much lower risk than a from-day-one schema meant to also cover robot arms and thermal
   controllers. The ask wants the general shape thought through now, which is a real
   trade-off against shipping something verified rather than speculative.
3. **Safety/authorization model for physical actuation** — how much confirmation is required
   for which class of action, and whether MHS enforces it itself (defense in depth) or
   leaves it entirely to the calling agent. This shouldn't be decided by default.
4. **Whether MCP elicitation is mature and consistently supported enough across clients to
   rely on for safety confirmations**, versus a more conservative two-step
   propose-then-confirm tool pattern that works regardless of client support.
5. **Transport for MHS itself** — stdio-only for a single local agent, versus also exposing
   SSE/HTTP for remote agents. Real security implications, not settled here.
6. **Whether an existing standard should be adopted for the capability manifest schema**
   instead of inventing one — MTConnect for machine-tool data, or ROS's joint-state/URDF
   conventions for arms, are the obvious candidates if the goal is genuinely
   customer-hardware-agnostic rather than grblHAL-shaped.

## 5. Suggested starting point

Given #2 and #6 above, scope a first version to exactly the hardware already verified end
to end — the grblHAL/RP2040 controller on the bench — implementing `info`, `capabilities`,
`settings`, `state` (subscribed), `run_gcode_line`, `move_axis`, `home`,
`send_realtime_command`, and `emergency_stop`. Build it in Python (§0) against the official
MCP Python SDK and `pyserial`, reusing `serial_bridge.py`'s protocol handling directly rather
than reimplementing it. That's enough to prove the MCP mapping end to end against real
hardware using the same USB link and protocol already in daily use, before spending design
effort generalizing to device classes that don't exist on the bench yet.

## 6. Status: what was actually built

This section was added after the fact, once `mhs2core` existed and had been run against the
bench board repeatedly — it's a summary cross-referenced against §2/§3/§4/§5 above, not a
restatement of them. `PLAN.md` is the living, detailed version of this (status table, what
was learned, what's left); this section just closes the loop on the specific questions this
proposal raised. Everything below marked **done** has been verified against the real
grblHAL/RP2040 controller on the bench, not just read through — see `PLAN.md` for how, and
`README.md`'s "Verifying against real hardware" section for the scripts that do it.

**A second verification tier, not in the original proposal:** seven of those same hardware
scripts also run in CI on every push, end to end, against
[grblHAL/Simulator](https://github.com/grblHAL/Simulator). That's the real grblHAL core
compiled for the host and reached over TCP, which `GrblLink` handles with no code change.
CI builds the user's fork, `DavidLDawes/Simulator`, which carries a simulator fix upstream
doesn't have yet. The first runs against it found several real bugs the bench runs had
missed, including one inside the simulator itself (see `PLAN.md` items 19-21). It
complements the bench rather than replacing it: reboot/reconnect, `$PINS`/aux ports and
real timing still need the Pico.

**§5's suggested starting point — all nine items done, verified on hardware.** `info`,
`capabilities`, `settings`, `settings/{n}/description`, `state` (subscribed),
`run_gcode_line`, `move_axis`, `home`, `send_realtime_command`, `emergency_stop`. Built in
Python against `mcp<2`'s `FastMCP` and `pyserial` (a thread-based transport, since item 23), reusing `serial_bridge.py`'s
send-and-wait protocol rather than reimplementing it, exactly as proposed.

**§2's resource table — done, with one deliberate gap against what this section originally
asked for.** `alarms`, `errors`, and `jobs/{job_id}` were added beyond the starting point,
alongside the original nine. The gap: this section said `device://{id}/jobs/{job_id}`
"should be subscribed, not polled" — it isn't. `run_gcode_program()` returns a job handle and
reports progress via `notifications/progress` (the `progressToken` mechanism, for a client
connected and watching live) plus plain polling of `.../jobs/{job_id}` (for anything that
outlives the call). Only `.../state` actually implements `resources/subscribe` in this build
(`server.py` rejects a subscribe attempt on any other URI). `progressToken` covers the
"live progress while connected" case this section cared about; the "resuming a disconnected
client's view" case it also named is poll-only here, not pushed - a real, narrower-than-asked
answer, not an oversight.

Two resources grew past what this section described:
- **`capabilities`** also describes *this* machine: per-axis controller ceilings and any
  configured limits, whether homing and hard/soft limits are on, whether it can reboot on
  request, and a plain-language `description` generated from exactly those facts. It is
  never hand-written, so it can't go stale or overclaim. See `PLAN.md` item 20.
- **`state`** distinguishes `"Disconnected"` (the link is down) from `"Unresponsive"` (the
  link is up but no status report came back in time), which it originally conflated. See
  `PLAN.md` item 21.

**§2's tool table — the grblHAL-shaped half is done; the two device-class tools aren't, on
purpose.** `move_axis`, `jog`, `home`, `run_gcode_line`, `run_gcode_program`, `set_setting`,
`send_realtime_command`, and `emergency_stop` (its own parameterless tool, exactly as this
section argued for) are all built and verified. `set_temperature` and `move_joint`/
`move_pose` were never built - there's no thermal-controller or robot-arm hardware on the
bench to build or verify them against, and §4 uncertainty 2 already flagged this as a
lower-risk choice than guessing at those shapes speculatively. Still open if that hardware
ever shows up.

**§3's architecture questions:**

- **Ownership** - done. `mhs2core/ownership.py`'s `ControlRegistry` is the acquire/release
  model this section named as its first option, chosen for the reason this section gave
  (first-connected-wins is too weak; a full arbiter is more machinery than one transport
  justifies). Unit-tested plus verified on hardware from one session's point of view; the
  genuine two-session rejection path can't be produced against real hardware over stdio
  (one server process per client) and is covered by mocked-session unit tests instead - see
  `PLAN.md` item 13.
- **USB reliability** - done. `GrblLink` reconnects on its own with backoff after an unplug,
  a driver-triggered reset, or a deliberate `$REBOOT`, and surfaces the gap to `.../state`
  subscribers as a synthetic `"Disconnected"` state exactly as this section asked, rather
  than hanging a pending call. See `PLAN.md` items 11-12. Later hardening:
  - `reboot()` now consumes its own reply, so a controller that answers `$REBOOT` instead
    of dropping can't hand that reply to the next command (item 19);
  - a slow or lost status reply reads `"Unresponsive"`, not `"Disconnected"`;
  - the server now starts cleanly while the machine is still moving, where before it
    failed on startup (item 21).
- **Reachability** - not pursued, and still moot for the reason this section gave: MHS only
  ever speaks stdio to one local client. No SSE/HTTP transport was built; §4 uncertainty 5
  is unchanged from "not settled here."
- **Notification cadence** - not addressed. Auto-reports (native `$481` push or this
  server's own polling fallback) are relayed straight through to subscribers with no
  coalescing or rate-limiting. Hasn't caused a problem on the bench at the poll intervals
  used so far, but that's a property of how it's been run, not something this build decided
  or tested at a faster cadence - still exactly as unsettled as this section originally said.

**§4's uncertainties, one by one:**

1. **Ownership/exclusivity** - resolved; see above.
2. **How generic the capability manifest should be** - resolved the way this section's lower-
   risk option suggested: `capabilities` stayed grblHAL-shaped (axes from `$100`-`$107`, aux
   ports from `$PINS`, spindles from `$SPINDLESH`, coolant from `$I`'s `OPT` tag), not a
   speculative cross-hardware schema. Genuinely still open if non-grblHAL hardware ever needs
   supporting. A related decision was made deliberately in `PLAN.md` ("Device abstraction:
   the seam, deliberately not built yet"): no driver/device abstraction yet. The Pico and
   the simulator are the same device kind over two transports, and an interface designed
   against one protocol would guess at a second one's shape. The same section lists what
   `server.py` depends on today, and why a real abstraction would need two layers (a
   transport and a device model), not one. It also lists the conditions that should reopen
   the question.
3. **Safety/authorization model** - resolved, and then extended beyond what this section
   asked. `run_gcode_program` enforces confirmation itself (a plain `confirm` argument, not
   elicitation) over `MHS_CONFIRM_LINE_THRESHOLD` lines - the "defense in depth" half of this
   uncertainty, decided concretely. Beyond that: `mhs2core/limits.py`'s `MHS_LIMITS_CONFIG`
   adds a second, independent safety layer this proposal never anticipated - per-axis
   position `[min, max]` (rejected outright if violated) and velocity/acceleration ceilings
   (clamped, not rejected) enforced across `move_axis`, `jog`, `set_setting`,
   `run_gcode_line`, and `run_gcode_program` before anything reaches the controller. See
   `PLAN.md` item 18, including a real bug a hardware run of this found (a clamp that
   `set_setting` enforced but `run_gcode_line` initially didn't, for the identical setting).
4. **MCP elicitation maturity** - resolved by not depending on it: the plain-argument
   propose-then-confirm pattern above was chosen specifically because it works identically
   regardless of a client's elicitation support, rather than this proposal's open question
   being separately investigated and settled on its own terms.
5. **Transport** - not pursued; still stdio-only, still an open question if remote agents are
   ever wanted.
6. **Adopting an existing manifest standard (MTConnect, ROS)** - not pursued; `capabilities`
   stayed grblHAL-shaped rather than adopting an external schema, same as uncertainty 2. Still
   open, but the candidate has changed: Anthropic and Arm's MHS defines its own reference
   file. Wait for that format before adopting any other (`PLAN.md` items 27 and 30).

**What's left, concretely** (see `PLAN.md` for the full, current list): everything in this
proposal's original scope - the starting point, subscribe, ownership, the remaining
resources/tools, and the safety model - is built and verified on hardware, plus the
limits layer this proposal didn't originally ask for. The one piece of unfinished
*testing* this section originally flagged (not missing functionality) - `grbl_link.py`'s
own multiplexing logic (line replies vs. realtime bytes vs. status reports vs. a
mid-command disconnect, arriving interleaved on one stream) - is now closed too:
`tests/test_grbl_link_transport.py` drives the real `GrblLink` code against a mocked
serial transport (only `grbl_link._open_transport()` is faked), including a
regression test for the stale-disconnect-sentinel bug that was previously only ever
reproducible on real hardware. Beyond that, the simulator CI tier above now runs the
protocol-level hardware scripts on every push. Everything genuinely still open is exactly
what §4 already named as unresolved and not yet needed: multi-device/SSE-HTTP transport, a
generalized cross-hardware capability schema (with the device abstraction it implies),
`jobs/{job_id}` as a true subscribed resource, and notification-cadence coalescing.

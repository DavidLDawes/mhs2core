# The real MHS: what is public, and what it means here

Anthropic, Arm and HHMI Janelia are developing a **Model Hardware Standard (MHS)**. This
project uses the same three letters for its own design, made without access to that spec.
This file tracks what the real one has published, so planning rests on sources and not
guesses. `PLAN.md` items 26-30 are the work that follows from it.

**Last checked: 2026-12-22.** A web AI's summary of MHS prompted this check. Several of its
claims didn't hold up; see "Claims that didn't check out" below.

## Bottom line

- **Nothing can be MHS-compliant today.** No spec, schema, SDK, driver format or
  conformance test is public. The official GitHub organization exists and has 0 public
  repositories.
- **One real component is public: Arm's Device Connect** (Apache-2.0). Arm says "MHS builds
  on Device Connect". It is the only thing we can build against that is part of MHS and not
  a guess about it.
- **mhs2core already has the right shape.** MCP is one of MHS's three official control
  mechanisms, and host-side driver, declared limits and device-side enforcement all match
  the public description. The gaps are listed under "How mhs2core compares".

## What is published

| Fact | Source |
|---|---|
| Research preview opened 2026-08-27, for "a first group of scientific research labs and advanced manufacturers". Access is by application; the post calls it a waitlist | [A1], [M] |
| The driver uses "a simple set of primitives" such as `read` and `write`, and makes devices "discoverable in a standard format" | [A1] |
| Drivers carry natural-language **tags** written by the user, or by an agent interviewing them. From these the driver generates a **reference file**: what the device can measure, what can be adjusted, "what safety limits will be enforced" | [A1] |
| Three control mechanisms: **MCP, a command line interface, and code files (APIs)** | [A1] |
| For long or fast work, agents chain driver commands in code files and don't reason at every step | [A1] |
| Devices declare "bounds, interlocks and emergency stops"; agents operate within them, and the device's own safety system stays in charge underneath | [U], [S] |
| Janelia's setup keeps every device's state in one dictionary in shared memory, readable by any process | [J] |
| 2026-12-16: Arm is a co-developer and contributed Device Connect: capability descriptions, network discovery, and owner-controlled permissions | [A2], [R] |
| MHS can run on "the chip inside a temperature sensor", with no separate computer | [A2] |
| Open source is planned. **No date is given.** Arm: "We'll share more in the first half of 2027" | [A1], [A2], [R] |
| Raspberry Pi is "enabling MHS integration across a number of their products", after tests with a Camera MHS Driver. The next phase should "cover more of the devices developers build on" | [A1] |

Nothing found mentions grblHAL, G-code or CNC controllers. The closest public analog is
Universal Robots [U]: a motion controller with its own program language and its own safety
layer, driven by an agent through MHS.

**Not published:** wire format, reference file format, tag syntax, how `read`/`write` map to
actions such as "move" or "home", MCP tool names, error codes, e-stop semantics, versioning.

## Device Connect, checked by running it

Repository `arm/device-connect`; version 0.2.5 on PyPI (2026-06-13, before the MHS
announcements). The repository itself doesn't mention MHS, so the version inside MHS may
differ.

A device is a Python class: `@rpc` methods are callable, `@emit` methods are events, and
`identity`/`status` describe it. Agents reach it over Zenoh, NATS or MQTT, including through
an MCP bridge that Arm ships.

Tested 2026-12-22 on Windows with Python 3.15, using a **toy driver on localhost: no
grblHAL, no simulator, no board**:

| Question | Result |
|---|---|
| Installs next to our `mcp<2` pin? | Yes (mcp 1.30.0). The bridge *needs* mcp 1.x: it crashes on 2.x (their issue #71) |
| Round trip through the MCP bridge | 2-3 ms median |
| Does an exception (e.g. our `LimitExceeded`) reach the agent? | Yes, with its message |
| **Does a stop get through while another call is running?** | **No.** `emergency_stop` waited 5.5 s for a 6 s call to finish, and that call was never interrupted. A separate client process waited too |
| Same, when the long work returns a job id at once | Stop took 5 ms, and the job ended early |
| Do declared ranges reach the agent's schema? | No. `Annotated[float, Field(ge=-10, le=10)]` became plain `number`, and `Literal["X","Y","Z"]` became plain `string` (related: their issue #68). An axis named "Q" was accepted |

The stop result comes from the device runtime: `DeviceRuntime._cmd_subscription()` awaits
each command before taking the next. mhs2core over MCP doesn't have this problem, because
the MCP SDK runs each request as its own task. **So a direct port of our tools would make
stopping the machine worse than it is now.** `device_connect.py` works around it: on the Pico 2 its
stop is as fast as over MCP, though on a busy PC it can be slower behind a burst of other calls
(`PLAN.md` item 29, with more findings about 0.2.5).

From reading the code, also relevant to moving machinery:
- With no broker configured, devices use LAN multicast discovery. In insecure mode anyone on
  the network can call them.
- The caller id a driver sees (`get_rpc_source_device()`) is copied from the message itself.
  It is described as authenticated, but this layer doesn't verify it.
- The edge SDK needs Python 3.11 or newer. No microcontroller implementation is public, so
  running it on an RP2040/RP2350 isn't an option today.

## How mhs2core compares

| Public MHS concept | mhs2core today | Gap |
|---|---|---|
| Controlled through MCP | Yes | None known |
| CLI and code files | `run_gcode_program` covers chained motion | Through Device Connect (item 29), run instead of the MCP server |
| Reference file | `reference`: one generated document, with who enforces each limit | Our own layout; theirs isn't published |
| Natural-language tags | Operator notes in `reference` (`MHS_OPERATOR_NOTES`) | One free-text file, not per-feature tags; no agent interview |
| Declared, device-enforced limits | `MHS_LIMITS_CONFIG`, plus grblHAL's own | Position isn't checked inside raw G-code (documented) |
| Emergency stop | Own tool, never gated | None known |
| `read`/`write` primitives | Resources and tools | Unknown until the spec is out; don't guess |
| Network discovery | Through Device Connect (item 29) | On this computer only, no login |
| Owner-controlled permissions | `ControlRegistry`, per session | Different idea: ours arbitrates, theirs authorizes |

## Claims that didn't check out

From that summary, and likely to turn up in others:

| Claim | What the sources show |
|---|---|
| The spec "drops in H1 2027" | Arm promised to *share more* in that period. No release date exists |
| Structure the MCP interface around `discover_devices`, `invoke_device`, `get_device_status`, `subscribe` | These are *agent-side* functions that Device Connect supplies; a driver author writes `@rpc` methods. The first two are already marked deprecated in 0.2.5, in favor of `discover`/`invoke`. Renaming our tools would gain nothing |
| Infineon and NXP are both integrating MHS | Infineon is; NXP is "exploring" it |
| AWS's route is an alternative way in | It is the same application. Public `strands-robots` 0.6.0 contains no MHS code |
| Refuse moves unless homed | Not an MHS requirement that we could find. The bench Pico has homing disabled, so it would block every move. We report homing status instead |
| Hashed command logs and correlation IDs "mirror MHS's production traceability requirements" | No such requirement found in any primary source |
| Feed hold is part of an e-stop | `!` is a pause. `emergency_stop` sends a reset, and neither replaces a physical E-stop |

The same summary's advice to declare `$110`-`$117` and `$130`-`$137`, and to stream programs instead of
stepping through them, was sound and already done (items 20 and 10).

## Community projects with "MHS" in the name

`tongriyaotxt/open-mhs`, `Abenor-Labs/Open-MHS`, `PKU-YuanGroup/OpenMHS` and others are
independent designs. The ones we read say so themselves, and they are not compatible with
each other or, knowably, with the real standard. They are useful for ideas. **Don't target
one as if it were MHS.**

## Rechecking

Look at these first; any change is a reason to revisit item 30:

- <https://github.com/modelhardwarestandard> (0 public repos on 2026-12-22)
- <https://modelhardwarestandard.com> (also the application form)
- <https://github.com/arm/device-connect> releases (0.2.5 on 2026-12-22)

## Sources

- [A1] [Anthropic, Previewing the Model Hardware Standard](https://www.anthropic.com/news/model-hardware-standard-research-preview), 2026-08-27
- [A2] [Anthropic, Advancing MHS with Arm](https://www.anthropic.com/news/model-hardware-standard-arm), 2026-12-16
- [R] [Arm Newsroom](https://newsroom.arm.com/news/arm-anthropic-model-hardware-standard), 2026-12-16
- [M] [modelhardwarestandard.com](https://modelhardwarestandard.com)
- [U] [Universal Robots, testing MHS on cobots](https://www.universal-robots.com/blog/testing-agentic-physical-ai-univeral-robots-cobots/)
- [S] [Strands Agents, Strands Robots and MHS](https://strandsagents.com/blog/robots-working-together-model-hardware-standard-strands-robots/)
- [J] [HHMI Janelia case study](https://www.anthropic.com/physical-ai/hhmi-janelia)
- [Device Connect site](https://deviceconnect.dev/) and [source](https://github.com/arm/device-connect)

[A1]: https://www.anthropic.com/news/model-hardware-standard-research-preview
[A2]: https://www.anthropic.com/news/model-hardware-standard-arm
[R]: https://newsroom.arm.com/news/arm-anthropic-model-hardware-standard
[M]: https://modelhardwarestandard.com
[U]: https://www.universal-robots.com/blog/testing-agentic-physical-ai-univeral-robots-cobots/
[S]: https://strandsagents.com/blog/robots-working-together-model-hardware-standard-strands-robots/
[J]: https://www.anthropic.com/physical-ai/hhmi-janelia

"""Unit tests for device_connect.py: calls stay short, so that a stop is never stuck behind
one, and nothing reaches the machine except through operations.py's checks.

The last ones run Device Connect's real runtime over a real router on 127.0.0.1, because
what they check depends on its internals. Skipped where the optional dependency isn't
installed (it needs Python 3.11).
"""

import ast
import asyncio
import inspect
import json
import socket
import time

import pytest

pytest.importorskip("device_connect_edge")

from device_connect_edge.errors import FunctionInvocationError  # noqa: E402
from device_connect_edge.messaging import create_client  # noqa: E402

from mhs2core import device_connect, server  # noqa: E402
from mhs2core.device_connect import QUICK_S, GrblDriver  # noqa: E402
from mhs2core.limits import LimitsConfig  # noqa: E402
from mhs2core.operations import GATED_OPERATIONS, Config  # noqa: E402
from test_operations import COMMANDING, RecordingLink  # noqa: E402


class SlowLink(RecordingLink):
    """Doesn't answer a dwell until released, or until it is reset."""

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.release = asyncio.Event()

    async def send_command(self, line, **kwargs):
        if line.startswith("G4"):
            await self.release.wait()
        return await super().send_command(line, **kwargs)

    async def send_realtime(self, cmd):
        await super().send_realtime(cmd)
        self.release.set()


def driver_on(link, limits=None) -> GrblDriver:
    driver = GrblDriver(Config())
    driver._machine._link = link
    driver._machine.limits = limits or LimitsConfig(axes={})
    return driver


async def outcome(driver, job_id) -> dict:
    for _ in range(100):
        status = await driver.invoke("get_job", job_id=job_id)
        if status["state"] != "running":
            break
        await asyncio.sleep(0.01)
    return status


def test_it_never_touches_the_link():
    used = {n.attr for n in ast.walk(ast.parse(inspect.getsource(device_connect))) if isinstance(n, ast.Attribute)}
    assert not used & {"_link", "link", "send_command", "send_realtime", "request_status"}


@pytest.mark.asyncio
async def test_it_offers_every_tool_the_mcp_server_has():
    offered = {f.name for f in GrblDriver(Config()).functions}
    assert {t.name for t in await server.mcp.list_tools()} <= offered


@pytest.mark.asyncio
async def test_exactly_the_gated_functions_are_refused_without_the_token():
    link = RecordingLink()
    driver = driver_on(link)
    token = (await driver.invoke("acquire_control"))["control_token"]
    refused = set()
    for name, args in {**COMMANDING, "emergency_stop": (), "send_realtime_command": ("feed_hold",)}.items():
        parameters = [p for p in inspect.signature(getattr(driver, name)).parameters]
        try:
            await driver.invoke(name, **dict(zip(parameters, args)))
        except FunctionInvocationError as e:
            assert "claimed" in str(e)
            refused.add(name)
    assert refused == GATED_OPERATIONS
    assert link.sent == ["reset", "feed_hold"]
    with pytest.raises(FunctionInvocationError, match="not valid"):
        await driver.invoke("run_gcode_line", line="G21", control_token="guess")
    await driver.invoke("run_gcode_line", line="G21", control_token=token)
    await driver.invoke("release_control", control_token=token)
    await driver.invoke("run_gcode_line", line="G20")
    assert link.sent[2:] == ["G21", "G20"]


@pytest.mark.asyncio
async def test_slow_work_becomes_a_job_and_nothing_queues_behind_it():
    link = SlowLink()
    driver = driver_on(link)
    start = time.monotonic()
    answer = await driver.invoke("run_gcode_line", line="G4 P60")
    assert answer["state"] == "running" and time.monotonic() - start < QUICK_S + 0.2
    for name, arguments in (("get_info", {}), ("move_axis", {"axis": "X", "target": 1}), ("run_gcode_program", {"program": "G0 X1"})):
        with pytest.raises(FunctionInvocationError, match="hasn't answered run_gcode_line"):
            await driver.invoke(name, **arguments)
    assert (await driver.invoke("get_state"))["state"] == "Idle"
    link.release.set()
    assert (await outcome(driver, answer["job_id"]))["state"] == "completed"
    assert (await driver.invoke("run_gcode_line", line="G21"))["state"] == "completed"
    assert link.sent == ["?", "G4 P60", "G21"]


@pytest.mark.asyncio
async def test_a_failed_job_says_why():
    driver = driver_on(SlowLink(fail=RuntimeError("error:9")))
    answer = await driver.invoke("run_gcode_line", line="G4 P60")
    driver._machine._link.release.set()
    status = await outcome(driver, answer["job_id"])
    assert (status["state"], status["error"]) == ("failed", "error:9")


@pytest.mark.asyncio
async def test_descriptions_are_whole_and_carry_this_machines_limits():
    limits = LimitsConfig.from_dict({"X": {"min": -5, "max": 20, "max_velocity": 300, "max_acceleration": 5}})
    functions = {f.name: f for f in driver_on(RecordingLink(), limits).functions}
    assert "X -5 to 20 mm" in functions["move_axis"].description and "X 300 mm/min" in functions["jog"].description
    assert "NOT checked against the configured limits" in functions["run_gcode_line"].description
    assert "NOT a substitute for a physical E-stop" in functions["emergency_stop"].description
    for f in functions.values():
        for name, spec in f.parameters["properties"].items():
            assert spec.get("description"), f"{f.name}({name})"


@pytest.mark.asyncio
async def test_a_programs_end_is_announced():
    driver = driver_on(RecordingLink())
    events = []

    async def record(name, payload):
        events.append((name, payload["job_id"], payload["state"]))

    driver.set_event_callback(record)
    await driver.connect()
    started = await driver.invoke("run_gcode_program", program="G21\nG90")
    await asyncio.sleep(0.05)
    assert [e[1:] for e in events] == [(started["job_id"], "completed")]


# ------------------------------------------------------------- with the real runtime

def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@device_connect.rpc(description="A call that breaks the rule about being short.")
async def wait_a_moment(self) -> str:
    await asyncio.sleep(1)
    return "waited"


@pytest.mark.asyncio
async def test_over_the_wire(monkeypatch):
    monkeypatch.setenv("MESSAGING_URLS", "tcp/192.0.2.1:7447")  # must be ignored
    monkeypatch.setenv("DEVICE_CONNECT_DISCOVERY_MODE", "infra")
    link, port = SlowLink(), free_port()
    monkeypatch.setattr(GrblDriver, "wait_a_moment", wait_a_moment, raising=False)
    driver = driver_on(link)
    router = device_connect.open_router(port)
    running = asyncio.create_task(device_connect.make_runtime(driver, "pico1", port).run())
    client = create_client("zenoh")
    await client.connect(servers=[f"tcp/127.0.0.1:{port}"])

    async def call(function, **params):
        request = {"jsonrpc": "2.0", "id": "1", "method": function, "params": params}
        return json.loads(await client.request("device-connect.default.pico1.cmd", json.dumps(request).encode(), timeout=5))

    try:
        for _ in range(100):
            if driver._online:
                break
            await asyncio.sleep(0.05)
        await asyncio.sleep(0.3)  # subscribing follows
        assert (await call("run_gcode_line", line="G4 P60"))["result"]["state"] == "running"
        start = time.monotonic()
        assert (await call("emergency_stop"))["result"] == {"sent": True}
        assert time.monotonic() - start < 0.5
        await asyncio.sleep(0.05)

        # Device Connect alone would get to the stop only after all of these
        burst = [asyncio.create_task(call("wait_a_moment")) for _ in range(3)]
        await asyncio.sleep(0.1)
        start = time.monotonic()
        await call("emergency_stop")
        assert time.monotonic() - start < 0.5
        assert [r["result"] for r in await asyncio.gather(*burst)] == ["waited"] * 3

        before = list(link.sent)
        broadcast = {"correlation_id": "b", "function": "run_gcode_line", "params": {"line": "G0 X9"}}
        await client.publish("device-connect.default.broadcast", json.dumps(broadcast).encode())
        await asyncio.sleep(0.3)
        assert link.sent == before
    finally:
        await client.close()
        running.cancel()
        await asyncio.gather(running, return_exceptions=True)
        router.close()


def test_a_port_in_use_is_refused():
    port = free_port()
    router = device_connect.open_router(port)
    try:
        with pytest.raises(RuntimeError, match="already in use"):
            device_connect.open_router(port)
    finally:
        router.close()

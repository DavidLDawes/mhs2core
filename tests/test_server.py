"""Unit tests for server.py as a front end: it adds nothing of its own between an MCP call
and operations.py, so it can't skip a safeguard."""

import ast
import inspect
from types import SimpleNamespace

import pytest

from mhs2core import server
from mhs2core.operations import GATED_OPERATIONS, Config, Machine
from mhs2core.ownership import ControlClaimed
from test_operations import COMMANDING, RecordingLink

OTHER_TOOLS = {
    "acquire_control": (),
    "release_control": (),
    "cancel_job": ("no-such-job",),
    "send_realtime_command": ("feed_hold",),
    "emergency_stop": (),
}


def context(machine, session="me", progress_token=None, request_id=7):
    meta = SimpleNamespace(progressToken=progress_token) if progress_token is not None else None
    request = SimpleNamespace(lifespan_context=machine, session=session, meta=meta)
    return SimpleNamespace(request_context=request, request_id=request_id)


def test_it_never_touches_the_link():
    tree = ast.parse(inspect.getsource(server))
    used = {node.attr for node in ast.walk(tree) if isinstance(node, ast.Attribute)}
    assert not used & {"_link", "link", "send_command", "send_realtime", "request_status"}
    imported = {alias.name for node in ast.walk(tree) if isinstance(node, ast.ImportFrom) for alias in node.names}
    assert "GrblLink" not in imported


@pytest.mark.asyncio
async def test_exactly_the_gated_tools_are_refused_without_control():
    calls = {**COMMANDING, **OTHER_TOOLS}
    assert {t.name for t in await server.mcp.list_tools()} == set(calls)
    refused, link = set(), RecordingLink()
    machine = Machine(Config())
    machine._link = link
    machine.acquire_control("other")
    for name, args in calls.items():
        if name == "acquire_control":
            continue  # refused for its own reason: someone has it
        names = [p for p in inspect.signature(getattr(server, name)).parameters if p != "ctx"]
        try:
            await getattr(server, name)(ctx=context(machine), **dict(zip(names, args)))
        except ControlClaimed:
            refused.add(name)
        except ValueError:
            assert name == "cancel_job"
    assert refused == GATED_OPERATIONS
    assert link.sent == ["feed_hold", "reset"]


@pytest.mark.asyncio
async def test_progress_goes_to_the_session_that_asked():
    pushed = []

    class Session:
        async def send_progress_notification(self, **kwargs):
            pushed.append(kwargs)

    assert server._progress_notifier(context(None)) is None
    notify = server._progress_notifier(context(None, session=Session(), progress_token=0))
    await notify(1, 3)
    assert pushed == [{"progress_token": 0, "progress": 1, "total": 3, "related_request_id": 7}]

"""Unit tests for ownership.ControlRegistry.

No hardware and no real MCP transport needed - "session" here is just any hashable
object with identity, exactly what ControlRegistry actually keys off. This is also
the only way to exercise the *rejection* path at all: stdio transport is one server
process per client, so two real, concurrently-connected MCP sessions sharing one
ControlRegistry can't be produced by scripts/*.py against real hardware - see
PLAN.md.
"""

import time

import pytest

from mhs2core.ownership import ControlClaimed, ControlRegistry


def make_registry(timeout_s: float = 300.0) -> ControlRegistry:
    return ControlRegistry(timeout_s=timeout_s)


def test_require_passes_when_unclaimed():
    reg = make_registry()
    reg.require(object())  # anyone may act when nobody holds the claim


def test_acquire_then_require_same_session_ok():
    reg = make_registry()
    session = object()
    reg.acquire(session, "tok1")
    reg.require(session)


def test_require_rejects_other_session_once_claimed():
    reg = make_registry()
    owner = object()
    other = object()
    reg.acquire(owner, "tok1")
    with pytest.raises(ControlClaimed):
        reg.require(other)


def test_acquire_rejects_other_session():
    reg = make_registry()
    owner = object()
    other = object()
    reg.acquire(owner, "tok1")
    with pytest.raises(ControlClaimed):
        reg.acquire(other, "tok2")


def test_acquire_is_idempotent_for_the_owner():
    reg = make_registry()
    owner = object()
    token = reg.acquire(owner, "tok1")
    token_again = reg.acquire(owner, "tok2")  # new token offered, but not used
    assert token == token_again == "tok1"


def test_release_by_owner_clears_the_claim():
    reg = make_registry()
    owner = object()
    other = object()
    reg.acquire(owner, "tok1")
    assert reg.release(owner) is True
    assert not reg.held
    reg.require(other)  # anyone may act again


def test_release_by_non_owner_is_a_harmless_no_op():
    reg = make_registry()
    owner = object()
    other = object()
    reg.acquire(owner, "tok1")
    assert reg.release(other) is False
    assert reg.held  # owner's claim is untouched
    reg.require(owner)  # still only the real owner may act


def test_release_when_unclaimed_is_a_harmless_no_op():
    reg = make_registry()
    assert reg.release(object()) is False


def test_claim_expires_after_timeout_and_becomes_available():
    reg = make_registry(timeout_s=0.05)
    owner = object()
    other = object()
    reg.acquire(owner, "tok1")
    time.sleep(0.1)
    reg.require(other)  # the stale claim no longer blocks a different session


def test_require_from_owner_refreshes_the_claim_before_it_expires():
    reg = make_registry(timeout_s=0.15)
    owner = object()
    other = object()
    reg.acquire(owner, "tok1")
    time.sleep(0.08)
    reg.require(owner)  # keeps the claim alive
    time.sleep(0.08)
    # 0.16s have passed since acquire(), but only 0.08s since the refresh above -
    # still within timeout_s, so the claim must still hold.
    with pytest.raises(ControlClaimed):
        reg.require(other)

"""Session-scoped exclusive control of the controller's write commands.

MHS-PROPOSAL.md §4 uncertainty 1: "MCP doesn't solve who's allowed to move the
machine right now... needs an explicit model." This is the acquire/release model it
asked for - the proposal's first listed option, chosen over first-connected-wins
(too weak: nothing to stop a second client jumping in) or a full external arbiter
(more machinery than justified before there's more than one client transport to
arbitrate between).

Deliberately narrow: this gates the tools that command *motion or a disruptive
reboot* (`run_gcode_line`, `move_axis`, `home`, `enable_native_auto_report`), not
reads, and not `send_realtime_command`/`emergency_stop` - a safety control must
never depend on having claimed the machine first. See server.py's tool docstrings.

One claim at a time. A claim that goes quiet (the owning session crashed or
disconnected without calling release()) expires after `timeout_s` with no gated
call from it, rather than locking the controller out forever - MCP's stdio
transport gives no clean "session closed" signal to release it deterministically.
"""

from __future__ import annotations

import time


class ControlClaimed(PermissionError):
    """A gated call came from a session that doesn't hold the claim."""


class ControlRegistry:
    def __init__(self, timeout_s: float = 300.0):
        self.timeout_s = timeout_s
        self._owner = None
        self._token: str | None = None
        self._last_seen = 0.0

    def _expire_if_stale(self, now: float) -> None:
        if self._owner is not None and (now - self._last_seen) > self.timeout_s:
            self._owner = None
            self._token = None

    @property
    def held(self) -> bool:
        return self._owner is not None

    def acquire(self, session: object, token: str) -> str:
        """Claim control for `session`. Idempotent if it already holds the claim
        (returns the existing token); raises ControlClaimed if another session does.
        `token` is only used the first time - supplied by the caller so this class
        stays free of any opinion about how tokens are generated."""
        now = time.monotonic()
        self._expire_if_stale(now)
        if self._owner is not None and self._owner is not session:
            raise ControlClaimed("the controller is already claimed by another session")
        if self._owner is None:
            self._token = token
        self._owner = session
        self._last_seen = now
        return self._token

    def release(self, session: object) -> bool:
        """Release `session`'s claim. Returns False, harmlessly, if it doesn't hold
        one - a session can't release someone else's claim this way."""
        if self._owner is session:
            self._owner = None
            self._token = None
            return True
        return False

    def require(self, session: object) -> None:
        """Raise ControlClaimed unless `session` may act: nobody holds the claim, or
        `session` itself does. Refreshes the claim's activity timestamp on success."""
        now = time.monotonic()
        self._expire_if_stale(now)
        if self._owner is None:
            return
        if self._owner is not session:
            raise ControlClaimed(
                "the controller is claimed by another session - call acquire_control() "
                "first, or wait for the claim to be released"
            )
        self._last_seen = now

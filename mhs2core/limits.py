"""Per-axis soft position limits and velocity/acceleration ceilings.

Config-driven (`MHS_LIMITS_CONFIG`), loaded and enforced by operations.py
*before* anything is sent to the controller - independent of grblHAL's own `$20`
soft-limits/`$130`-`$132` max-travel machinery, which this project doesn't rely on
for that: a `$`-setting is one `set_setting()` call away from being changed, and
tripping grblHAL's own soft-limit alarm means the move was already accepted and
had to be aborted mid-flight, not refused up front. The point of this module is a
command that would violate a configured limit never reaches the serial link at all.

Two different responses, deliberately not the same:

- **Position** (`min`/`max`) is a hard boundary, in machine coordinates and mm - a target outside it is *rejected*
  (`LimitExceeded`, a `ValueError`), same as an unknown axis letter already was.
- **Velocity** (`max_velocity`) and **acceleration** (`max_acceleration`) are
  ceilings - a request above one is *clamped down to it* silently, not rejected.
  grblHAL itself works this way for feed rate (a `G1 F<n>` above `$110`-`$117`'s max
  rate doesn't error, the planner just caps the actual move at the configured max),
  so clamping here matches the firmware's own convention rather than inventing a
  new one.

An axis with no entry in the loaded config is unrestricted - this module never
invents a default ceiling. `MHS_LIMITS_CONFIG` not being set at all means no axis is
restricted; operations.py logs a warning at startup either way so that isn't silent.

No I/O here, same convention as parsing.py and ownership.py - `from_dict()` takes an
already-parsed dict; reading the JSON file itself is operations.py's job.
"""

from __future__ import annotations

from dataclasses import dataclass


class LimitExceeded(ValueError):
    """A commanded position falls outside an axis's configured [min, max]. Caught
    nowhere deliberately - it propagates as a normal tool error, so the command that
    would have violated it is never sent to the controller."""


@dataclass(frozen=True)
class AxisLimits:
    axis: str
    min: float
    max: float
    max_velocity: float
    max_acceleration: float

    def __post_init__(self) -> None:
        if self.min >= self.max:
            raise ValueError(f"axis {self.axis!r}: min ({self.min}) must be < max ({self.max})")
        if self.max_velocity <= 0:
            raise ValueError(f"axis {self.axis!r}: max_velocity must be > 0")
        if self.max_acceleration <= 0:
            raise ValueError(f"axis {self.axis!r}: max_acceleration must be > 0")


@dataclass(frozen=True)
class LimitsConfig:
    axes: dict[str, AxisLimits]

    @classmethod
    def from_dict(cls, raw: dict) -> "LimitsConfig":
        """Parse the JSON object `MHS_LIMITS_CONFIG` loads into - e.g.

            {"X": {"min": 0, "max": 200, "max_velocity": 500, "max_acceleration": 10}, ...}

        Every axis entry must give all four fields; there is no implicit default for
        a field that's present for one axis but missing for another - a config
        that's wrong in a way that would silently under-protect one axis is worse
        than one that fails to load at all.
        """
        axes: dict[str, AxisLimits] = {}
        for letter, spec in raw.items():
            axis = letter.upper()
            missing = {"min", "max", "max_velocity", "max_acceleration"} - spec.keys()
            if missing:
                raise ValueError(f"axis {axis!r}: missing required field(s) {sorted(missing)}")
            axes[axis] = AxisLimits(
                axis=axis,
                min=float(spec["min"]),
                max=float(spec["max"]),
                max_velocity=float(spec["max_velocity"]),
                max_acceleration=float(spec["max_acceleration"]),
            )
        return cls(axes=axes)

    def check_position(self, axis: str, position: float) -> None:
        """Raise LimitExceeded if `position` falls outside `axis`'s configured
        [min, max]. A no-op if `axis` has no entry in this config."""
        limits = self.axes.get(axis)
        if limits is None:
            return
        if position < limits.min or position > limits.max:
            raise LimitExceeded(
                f"{axis}{position} is outside the configured limit [{limits.min}, {limits.max}] for axis {axis}"
            )

    def clamp_velocity(self, axis: str, feed_rate: float) -> float:
        """`feed_rate`, capped at `axis`'s configured max_velocity if it's exceeded.
        Returns `feed_rate` unchanged if `axis` has no entry in this config."""
        limits = self.axes.get(axis)
        if limits is None:
            return feed_rate
        return min(feed_rate, limits.max_velocity)

    def clamp_acceleration(self, axis: str, acceleration: float) -> float:
        """`acceleration`, capped at `axis`'s configured max_acceleration if it's
        exceeded. Returns `acceleration` unchanged if `axis` has no entry in this
        config."""
        limits = self.axes.get(axis)
        if limits is None:
            return acceleration
        return min(acceleration, limits.max_acceleration)

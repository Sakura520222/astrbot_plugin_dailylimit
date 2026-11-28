"""Reset-period clock.

The plugin's accounting day is the *reset period*: it starts at the
configured ``daily_reset_time`` on the host's local clock. A request before
the reset time belongs to the period that started the previous day. This
matches the historical Redis key semantics exactly
(``astrbot:daily_limit:{period_date}:...``), so migration can copy buckets
without reinterpreting dates.

All methods take an explicit ``now`` so a single request decision uses one
clock reading (contract 3.2.3 in the refactor plan).
"""

from __future__ import annotations

import datetime
from dataclasses import dataclass


def parse_reset_time(value: object) -> datetime.time | None:
    """Parse an ``HH:MM`` 24-hour time, leniently about zero padding.

    The historical reader accepted ``6:5`` (``map(int, ...)`` + range check),
    so saved values like that keep working; the new editor commands stay
    strict via the padded round-trip check in main.py.

    Args:
        value: Config value; anything with non-integer parts, out-of-range
            fields, or extra segments is invalid.

    Returns:
        A ``datetime.time``, or ``None`` when the value is malformed.
    """
    if not isinstance(value, str):
        return None
    parts = value.split(":")
    if len(parts) != 2:
        return None
    try:
        hour, minute = int(parts[0]), int(parts[1])
    except ValueError:
        return None
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        return None
    return datetime.time(hour, minute)


@dataclass(frozen=True)
class CycleClock:
    """Immutable clock derived from one validated reset time."""

    reset_time: datetime.time

    @property
    def reset_time_text(self) -> str:
        """Config-style ``HH:MM`` text of the reset boundary."""
        return self.reset_time.strftime("%H:%M")

    def cycle_date(self, now: datetime.datetime) -> str:
        """Return the reset-period date (``YYYY-MM-DD``) covering ``now``."""
        boundary = now.replace(
            hour=self.reset_time.hour,
            minute=self.reset_time.minute,
            second=0,
            microsecond=0,
        )
        if now >= boundary:
            return now.strftime("%Y-%m-%d")
        return (now - datetime.timedelta(days=1)).strftime("%Y-%m-%d")

    def next_reset(self, now: datetime.datetime) -> datetime.datetime:
        """Return the next reset boundary as a full datetime."""
        boundary = now.replace(
            hour=self.reset_time.hour,
            minute=self.reset_time.minute,
            second=0,
            microsecond=0,
        )
        if now >= boundary:
            return boundary + datetime.timedelta(days=1)
        return boundary

    def seconds_until_reset(self, now: datetime.datetime) -> int:
        """Whole seconds until the next reset boundary (at least 1)."""
        delta = self.next_reset(now) - now
        return max(1, int(delta.total_seconds()))

    def current_time_text(self, now: datetime.datetime) -> str:
        """``HH:MM`` text for window matching."""
        return now.strftime("%H:%M")


def build_clock(config: dict) -> tuple[CycleClock, str | None]:
    """Build a clock from the ``limits`` config section.

    Args:
        config: The plugin ``limits`` mapping.

    Returns:
        ``(clock, warning)`` where ``warning`` is a short English message
        when the configured reset time was invalid and ``00:00`` was
        substituted, else ``None``.
    """
    raw = config.get("daily_reset_time", "00:00")
    parsed = parse_reset_time(raw)
    if parsed is None:
        return CycleClock(datetime.time(0, 0)), (
            f"Invalid daily_reset_time {raw!r}, falling back to 00:00"
        )
    return CycleClock(parsed), None

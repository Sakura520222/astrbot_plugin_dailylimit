"""Anti-abuse detection with bounded memory and persisted blocks.

Semantics (refactor plan 3.2.5):

- Short-window detection state (rapid/consecutive request timestamps) is
  bounded in-memory state; it does not survive a restart and that is
  documented behaviour, not a bug.
- *Effective blocks* are persisted with an expiry timestamp, so a block
  survives reloads. Disabling anti-abuse stops **new** blocks; blocks that
  already exist keep denying until they expire or an admin removes them.
- Detection internals failing must not block users: detection errors
  degrade to "no abuse detected", while persisted-block enforcement stays
  independent of the detector.
"""

from __future__ import annotations

import time
from collections import deque
from dataclasses import dataclass

from .rules import SecuritySettings
from .storage import Store

_MAX_TRACKED_USERS = 4096
_MAX_TIMESTAMPS_PER_USER = 256


@dataclass(frozen=True)
class BlockInfo:
    """One effective block."""

    user_id: str
    block_until: float
    reason: str
    duration: float


@dataclass(frozen=True)
class AbuseVerdict:
    """Outcome of one detection pass."""

    is_abuse: bool
    reason: str = "正常使用"
    abuse_type: str = ""
    count: int = 0


class _UserState:
    __slots__ = (
        "timestamps",
        "consecutive_count",
        "last_request_time",
        "total_abuse_count",
        "last_abuse_time",
    )

    def __init__(self) -> None:
        self.timestamps: deque[float] = deque()
        self.consecutive_count = 0
        self.last_request_time = 0.0
        self.total_abuse_count = 0
        self.last_abuse_time = 0.0


class AbuseGuard:
    """Detection plus persisted block enforcement."""

    def __init__(self, store: Store) -> None:
        self._store = store
        self._states: dict[str, _UserState] = {}

    # ------------------------------------------------------------------
    # persisted block enforcement
    # ------------------------------------------------------------------

    async def active_block(self, user_id: str, now_ts: float) -> BlockInfo | None:
        """Return the effective block for a user, if any."""
        row = await self._store.get_block(user_id, now_ts)
        if row is None:
            return None
        return BlockInfo(
            user_id=user_id,
            block_until=float(row["block_until"]),
            reason=str(row["reason"]),
            duration=max(0.0, float(row["block_until"]) - now_ts),
        )

    async def block_user(
        self, user_id: str, reason: str, duration: float, now_ts: float
    ) -> BlockInfo:
        """Persist one block and update in-memory abuse statistics."""
        block_until = now_ts + max(1.0, float(duration))
        await self._store.set_block(user_id, now_ts, block_until, reason)
        state = self._states.get(user_id)
        if state is not None:
            state.total_abuse_count += 1
            state.last_abuse_time = now_ts
        return BlockInfo(
            user_id=user_id,
            block_until=block_until,
            reason=reason,
            duration=block_until - now_ts,
        )

    async def unblock(self, user_id: str) -> bool:
        """Admin action: remove a persisted block and reset the user's
        in-memory detection windows, so an unblock gives a fresh start
        instead of instantly re-triggering on the accumulated window."""
        removed = await self._store.clear_block(user_id)
        self._states.pop(user_id, None)
        return removed

    async def list_blocks(self) -> list[dict]:
        """All effective blocks."""
        return await self._store.list_blocks(time.time())

    async def user_stats(self, user_id: str) -> dict:
        """In-memory abuse statistics for one user."""
        state = self._states.get(user_id)
        if state is None:
            return {"total_abuse_count": 0, "last_abuse_time": 0.0}
        return {
            "total_abuse_count": state.total_abuse_count,
            "last_abuse_time": state.last_abuse_time,
        }

    # ------------------------------------------------------------------
    # detection
    # ------------------------------------------------------------------

    async def observe(
        self, user_id: str, settings: SecuritySettings, now_ts: float
    ) -> AbuseVerdict:
        """Record one request and run detection rules.

        Detection failures never block: they return "no abuse" so a broken
        detector cannot lock users out (enforcement of already-persisted
        blocks happens in :meth:`active_block`, independent of this).
        """
        try:
            return self._observe_inner(user_id, settings, now_ts)
        except Exception:  # noqa: BLE001 - detection must not deny requests
            return AbuseVerdict(is_abuse=False, reason="检测过程异常，允许使用")

    def _observe_inner(
        self, user_id: str, settings: SecuritySettings, now_ts: float
    ) -> AbuseVerdict:
        state = self._states.get(user_id)
        if state is None:
            state = _UserState()
            self._states[user_id] = state
            self._evict_overflow()

        # Record this request, keep at most one hour and a bounded count.
        state.timestamps.append(now_ts)
        cutoff = now_ts - 3600
        while state.timestamps and state.timestamps[0] <= cutoff:
            state.timestamps.popleft()
        while len(state.timestamps) > _MAX_TIMESTAMPS_PER_USER:
            state.timestamps.popleft()

        recent = [
            ts for ts in state.timestamps if ts > now_ts - settings.rapid_request_window
        ]
        if len(recent) >= settings.rapid_request_threshold:
            reason = f"快速请求异常：{len(recent)}次/{settings.rapid_request_window}秒"
            return AbuseVerdict(True, reason, "rapid_request", len(recent))

        gap = now_ts - state.last_request_time if state.last_request_time > 0 else None
        if gap is not None and gap <= settings.consecutive_request_window:
            state.consecutive_count += 1
        else:
            state.consecutive_count = 1
        state.last_request_time = now_ts

        if state.consecutive_count >= settings.consecutive_request_threshold:
            reason = f"连续请求异常：{state.consecutive_count}次连续请求"
            return AbuseVerdict(
                True, reason, "consecutive_request", state.consecutive_count
            )
        return AbuseVerdict(is_abuse=False, reason="正常使用")

    def _evict_overflow(self) -> None:
        """Keep the tracked-user map bounded (drop oldest first)."""
        while len(self._states) > _MAX_TRACKED_USERS:
            oldest = next(iter(self._states))
            self._states.pop(oldest, None)

"""Quota admission: scope + limit resolution and the atomic admit call.

One request = one clock reading + one rules snapshot + one
:meth:`Store.admit` transaction. Decisions carry enough context (bucket,
limit source, window) for the message layer to render honest status text —
including the shared-group case where a priority user's personal threshold
is compared against the group counter (legacy semantics, preserved and
labelled).
"""

from __future__ import annotations

import datetime
from dataclasses import dataclass

from .cycles import CycleClock
from .rules import RulesSnapshot, TimeWindow
from .storage import AdmitResult, BucketKey, Store

# Decision outcomes consumed by main.py's message layer.
ALLOW = "allow"
EXEMPT = "exempt"
SKIP = "skip"
EXCEEDED = "exceeded"
STORAGE_ERROR = "storage_error"

_LIMIT_SOURCE_TEXT = {
    "time_period": "时间段限制",
    "priority": "优先用户限制",
    "user": "用户专属限制",
    "group": "群组专属限制",
    "default": "默认限制",
}


def limit_source_text(source: str) -> str:
    """Chinese label for a limit source."""
    return _LIMIT_SOURCE_TEXT.get(source, source)


@dataclass(frozen=True)
class Decision:
    """Result of one admit or status evaluation."""

    outcome: str
    user_id: str
    group_id: str | None
    limit: int | None = None
    limit_source: str = "default"
    usage: int = 0
    remaining: int | None = None
    window: TimeWindow | None = None
    bucket_scope: str = ""
    in_shared_group: bool = False

    @property
    def limit_source_text(self) -> str:
        return limit_source_text(self.limit_source)


@dataclass(frozen=True)
class StatusView:
    """Read-only quota status for one user in one context."""

    exempt: bool
    user_id: str
    group_id: str | None
    group_mode: str
    cycle: str
    reset_time_text: str
    next_reset: datetime.datetime
    limit: int | None
    limit_source: str
    usage: int
    remaining: int | None
    window: TimeWindow | None
    window_usage: int | None
    bucket_desc: str
    in_shared_group: bool
    # Exempt users in a shared group additionally see the group's public
    # budget: (usage, limit, source).
    shared_budget: tuple[int, int, str] | None = None

    @property
    def limit_source_text(self) -> str:
        return limit_source_text(self.limit_source)


def resolve_bucket(
    rules: RulesSnapshot,
    cycle: str,
    user_id: str,
    group_id: str | None,
    window: TimeWindow | None,
) -> BucketKey:
    """Resolve the quota bucket for one request (old counting semantics).

    Shared groups count the group bucket; individual groups and private
    chats count per-user buckets. An active window switches to that
    window's bucket instead of charging an extra daily deduction.
    """
    window_id = window.window_id if window is not None else ""
    if not group_id:
        return BucketKey(
            cycle=cycle, scope="private", window_id=window_id, user_id=user_id
        )
    mode = rules.group_mode(group_id)
    if mode == "shared":
        return BucketKey(
            cycle=cycle,
            scope="shared",
            window_id=window_id,
            group_id=str(group_id),
        )
    return BucketKey(
        cycle=cycle,
        scope="individual",
        window_id=window_id,
        group_id=str(group_id),
        user_id=user_id,
    )


def _group_budget(rules: RulesSnapshot, group_id: str) -> tuple[int, str]:
    """Group budget without a window: group limit, else the default."""
    if group_id in rules.group_limits:
        return rules.group_limits[group_id], "group"
    return rules.default_daily_limit, "default"


class QuotaService:
    """Admission and read-only status on top of one :class:`Store`."""

    def __init__(self, store: Store) -> None:
        self._store = store

    async def admit_request(
        self,
        rules: RulesSnapshot,
        user_id: str,
        group_id: str | None,
        now: datetime.datetime,
    ) -> Decision:
        """Admit one request against the snapshot.

        Raises:
            StorageError: The admit transaction failed; nothing was
                counted and the caller must fail closed.
        """
        clock: CycleClock = rules.clock
        now_text = clock.current_time_text(now)
        cycle = clock.cycle_date(now)
        hour_key = now.strftime("%Y-%m-%d-%H")

        limit, source, window = rules.daily_limit_for(user_id, group_id, now_text)
        bucket = resolve_bucket(rules, cycle, user_id, group_id, window)
        in_shared = bool(group_id) and rules.group_mode(group_id) == "shared"

        used = await self._store.bucket_used(bucket)
        if used >= limit:
            return Decision(
                outcome=EXCEEDED,
                user_id=user_id,
                group_id=group_id,
                limit=limit,
                limit_source=source,
                usage=used,
                remaining=0,
                window=window,
                bucket_scope=bucket.scope,
                in_shared_group=in_shared,
            )

        result: AdmitResult = await self._store.admit(
            bucket=bucket,
            limit=limit,
            cycle=cycle,
            hour_key=hour_key,
            requester_user_id=user_id,
            group_id=group_id,
        )
        return Decision(
            outcome=ALLOW if result.admitted else EXCEEDED,
            user_id=user_id,
            group_id=group_id,
            limit=limit,
            limit_source=source,
            usage=result.used,
            remaining=max(0, limit - result.used),
            window=window,
            bucket_scope=bucket.scope,
            in_shared_group=in_shared,
        )

    async def status_view(
        self,
        rules: RulesSnapshot,
        user_id: str,
        group_id: str | None,
        now: datetime.datetime,
    ) -> StatusView:
        """Build the read-only status for ``/limit_status``.

        Exempt users get their exempt status plus, in a shared group, the
        group's public budget (independent of their personal exemption).
        Status queries never write counters.
        """
        clock = rules.clock
        now_text = clock.current_time_text(now)
        cycle = clock.cycle_date(now)
        group_mode = rules.group_mode(group_id)
        in_shared = bool(group_id) and group_mode == "shared"
        exempt = rules.is_exempt(user_id)

        window = rules.window_at(now_text)
        window_usage: int | None = None
        if window is not None:
            window_bucket = resolve_bucket(rules, cycle, user_id, group_id, window)
            window_usage = await self._store.bucket_used(window_bucket)

        shared_budget: tuple[int, int, str] | None = None
        if exempt:
            if in_shared:
                # Group budget shown to exempt users: window limit wins over
                # the group/default limit (same resolution as non-exempt).
                group_limit, group_source = (
                    (window.limit, "time_period")
                    if window is not None
                    else _group_budget(rules, str(group_id))
                )
                group_bucket = resolve_bucket(
                    rules,
                    cycle,
                    user_id,
                    group_id,
                    window if window is not None else None,
                )
                shared_usage = await self._store.bucket_used(group_bucket)
                shared_budget = (shared_usage, group_limit, group_source)
            return StatusView(
                exempt=True,
                user_id=user_id,
                group_id=group_id,
                group_mode=group_mode,
                cycle=cycle,
                reset_time_text=clock.reset_time_text,
                next_reset=clock.next_reset(now),
                limit=None,
                limit_source="default",
                usage=0,
                remaining=None,
                window=window,
                window_usage=window_usage,
                bucket_desc="豁免（不计数）",
                in_shared_group=in_shared,
                shared_budget=shared_budget,
            )

        limit, source, daily_window = rules.daily_limit_for(user_id, group_id, now_text)
        # The displayed bucket follows the active window first: inside a
        # window the window bucket is authoritative, otherwise the daily
        # bucket of the resolved scope.
        bucket_window = window if window is not None else None
        bucket = resolve_bucket(rules, cycle, user_id, group_id, bucket_window)
        usage = await self._store.bucket_used(bucket)
        remaining = max(0, limit - usage)

        if bucket.scope == "shared":
            bucket_desc = f"群组共享桶（阈值来源：{limit_source_text(source)}）"
        elif bucket.scope == "individual":
            bucket_desc = f"个人独立桶（阈值来源：{limit_source_text(source)}）"
        else:
            bucket_desc = f"私聊个人桶（阈值来源：{limit_source_text(source)}）"

        return StatusView(
            exempt=False,
            user_id=user_id,
            group_id=group_id,
            group_mode=group_mode,
            cycle=cycle,
            reset_time_text=clock.reset_time_text,
            next_reset=clock.next_reset(now),
            limit=limit,
            limit_source=source,
            usage=usage,
            remaining=remaining,
            window=window,
            window_usage=window_usage,
            bucket_desc=bucket_desc,
            in_shared_group=in_shared,
        )

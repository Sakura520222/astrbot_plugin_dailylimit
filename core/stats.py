"""The single statistics query layer consumed by chat commands and Page.

Two families of metrics are kept apart (refactor plan 2.2/3.3):

- *Quota*: current-cycle bucket counters — resettable, shown as ``used/limit``.
- *Usage accounting*: admitted-request summaries — history, not affected by
  ``reset``.

Missing data is an explicit empty result; errors raise :class:`QueryError`
so the Page layer can render a generic failure without leaking details.
Week/month ranges aggregate the daily rows; distinct identities are never
summed across days.
"""

from __future__ import annotations

import csv
import datetime
import io
from dataclasses import dataclass

from .quota import limit_source_text
from .rules import RulesSnapshot
from .storage import Store

MAX_HISTORY_DAYS = 90
MAX_PAGE_SIZE = 100
VALID_RANGES = (7, 28, 90)


class QueryError(RuntimeError):
    """Raised when a stats query fails; messages stay generic."""


@dataclass
class StatsService:
    """Read-only analytics over one store, bound to one rules snapshot.

    ``rebind`` swaps in a fresh snapshot after config saves; queries stay
    consistent with what the request path uses.
    """

    store: Store
    rules: RulesSnapshot

    def rebind(self, rules: RulesSnapshot) -> None:
        """Swap the rules snapshot used for limit resolution."""
        self.rules = rules

    def cycle_list(
        self,
        days: int,
        now: datetime.datetime,
        *,
        max_days: int = MAX_HISTORY_DAYS,
    ) -> list[str]:
        """The last ``days`` cycle dates, oldest first, anchored to the
        active reset-period cycle."""
        days = max(1, min(int(days), max_days))
        clock_date = datetime.date.fromisoformat(self.rules.clock.cycle_date(now))
        return [
            (clock_date - datetime.timedelta(days=offset)).strftime("%Y-%m-%d")
            for offset in range(days - 1, -1, -1)
        ]

    async def overview(self, cycle: str, migration_state: str) -> dict:
        """Overview payload for the Page and ``/limit status``."""
        rules = self.rules
        try:
            totals = await self.store.today_totals(cycle, rules.clock.reset_time_text)
            blocks = await self.store.list_blocks(datetime.datetime.now().timestamp())
        except Exception as exc:  # noqa: BLE001 - keep the message generic
            raise QueryError("统计查询失败") from exc
        warnings = list(rules.warnings)
        return {
            "cycle": cycle,
            "reset_time": rules.clock.reset_time_text,
            "default_daily_limit": rules.default_daily_limit,
            "exempt_users": len(rules.exempt_users),
            "priority_users": len(rules.priority_users),
            "user_limits": len(rules.user_limits),
            "group_limits": len(rules.group_limits),
            "group_modes": len(rules.group_modes),
            "time_windows": [w.as_dict() for w in rules.time_windows],
            "skip_patterns": list(rules.skip_patterns),
            "anti_abuse_enabled": rules.security.anti_abuse_enabled,
            "migration_state": migration_state,
            "totals": totals,
            "blocks": blocks,
            "warnings": warnings,
        }

    async def bucket_rows(self, cycle: str) -> list[dict]:
        """Current-cycle quota rows with resolved limits.

        ``limit`` is ``None`` when no specific/default threshold can be
        attached confidently (e.g. an unknown user bucket); the Page shows
        this as "无阈值数据" instead of inventing a number.
        """
        try:
            rows = await self.store.cycle_bucket_rows(cycle)
        except Exception as exc:
            raise QueryError("额度查询失败") from exc
        user_limit_map = dict(self.rules.user_limits)
        group_limit_map = dict(self.rules.group_limits)
        window_limit_map = {w.window_id: w.limit for w in self.rules.time_windows}
        default_limit = self.rules.default_daily_limit
        results = []
        for row in rows:
            scope = row["scope"]
            window_id = row["window_id"]
            user_id = row["user_id"]
            group_id = row["group_id"]
            limit = None
            source = ""
            if window_id:
                if window_id in window_limit_map:
                    limit = window_limit_map[window_id]
                    source = "time_period"
            elif scope == "private" and user_id:
                if self.rules.is_priority(user_id):
                    limit = user_limit_map.get(user_id, default_limit)
                    source = "priority"
                elif user_id in user_limit_map:
                    limit = user_limit_map[user_id]
                    source = "user"
                else:
                    limit = default_limit
                    source = "default"
            elif scope == "individual" and user_id:
                if self.rules.is_priority(user_id):
                    limit = user_limit_map.get(user_id, default_limit)
                    source = "priority"
                elif user_id in user_limit_map:
                    limit = user_limit_map[user_id]
                    source = "user"
                elif group_id in group_limit_map:
                    limit = group_limit_map[group_id]
                    source = "group"
                else:
                    limit = default_limit
                    source = "default"
            elif scope == "shared" and group_id:
                if group_id in group_limit_map:
                    limit = group_limit_map[group_id]
                    source = "group"
                else:
                    limit = default_limit
                    source = "default"
            results.append(
                {
                    "cycle": row["cycle"],
                    "scope": scope,
                    "window_id": window_id,
                    "group_id": group_id,
                    "user_id": user_id,
                    "used": int(row["used"]),
                    "limit": limit,
                    "limit_source": limit_source_text(source) if source else "",
                }
            )
        return results

    async def daily_trend(self, days: int, now: datetime.datetime) -> list[dict]:
        """Per-cycle totals with true distinct identity counts."""
        cycles = self.cycle_list(days, now)
        try:
            totals = await self.store.usage_by_day_total(cycles)
            actives = await self.store.daily_active_counts(cycles)
        except Exception as exc:
            raise QueryError("趋势查询失败") from exc
        return [
            {
                "date": date,
                "total": totals.get(date, 0),
                "active_users": actives.get(date, {}).get("users", 0),
                "active_groups": actives.get(date, {}).get("groups", 0),
            }
            for date in cycles
        ]

    async def user_history(
        self, user_id: str, days: int, now: datetime.datetime
    ) -> dict[str, int]:
        """One user's admitted requests per cycle across all scopes."""
        cycles = self.cycle_list(days, now)
        try:
            rows = await self.store.user_daily_totals(cycles, user_id)
        except Exception as exc:
            raise QueryError("历史查询失败") from exc
        return rows

    async def global_history(self, days: int, now: datetime.datetime) -> dict[str, int]:
        """Total admitted requests per cycle."""
        cycles = self.cycle_list(days, now)
        try:
            rows = await self.store.usage_by_day_total(cycles)
        except Exception as exc:
            raise QueryError("历史查询失败") from exc
        return rows

    async def ranking(self, cycle: str, count: int) -> list[dict]:
        """Top requesters of one cycle (admitted requests)."""
        count = max(1, min(int(count), 20))
        try:
            rows = await self.store.user_ranking(cycle, count)
        except Exception as exc:
            raise QueryError("排行查询失败") from exc
        return [{"user_id": row["user_id"], "total": int(row["total"])} for row in rows]

    async def analytics(self, cycle: str) -> dict:
        """Multi-dimension view of one cycle from real recorded rows."""
        try:
            rows = await self.store.usage_daily_rows([cycle])
            totals = await self.store.today_totals(
                cycle, self.rules.clock.reset_time_text
            )
        except Exception as exc:
            raise QueryError("分析查询失败") from exc
        user_usage: dict[str, int] = {}
        group_usage: dict[str, int] = {}
        for row in rows:
            user_usage[row["user_id"]] = user_usage.get(row["user_id"], 0) + int(
                row["count"]
            )
            if row["group_id"]:
                group_usage[row["group_id"]] = group_usage.get(
                    row["group_id"], 0
                ) + int(row["count"])
        return {
            "cycle": cycle,
            "total": totals["total"],
            "active_users": totals["active_users"],
            "active_groups": totals["active_groups"],
            "user_usage": user_usage,
            "group_usage": group_usage,
        }

    def render_csv(self, trend_rows: list[dict]) -> str:
        """CSV export with formula-prefix safety for spreadsheets."""
        buffer = io.StringIO()
        writer = csv.writer(buffer, lineterminator="\n")
        writer.writerow(["日期", "请求数", "活跃用户", "活跃群组"])
        for row in trend_rows:
            writer.writerow(
                [
                    _csv_safe(row["date"]),
                    row["total"],
                    row["active_users"],
                    row["active_groups"],
                ]
            )
        return buffer.getvalue()


def _csv_safe(value: str) -> str:
    """Prevent spreadsheet formula injection for leading operators."""
    if isinstance(value, str) and value[:1] in ("=", "+", "-", "@"):
        return "'" + value
    return value

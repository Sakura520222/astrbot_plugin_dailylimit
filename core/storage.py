"""SQLite persistence for quotas, usage accounting, blocks and migration.

Storage contract (refactor plan 3.3 / 4.2):

- One ``aiosqlite`` connection; a single ``asyncio.Lock`` owns every write
  transaction (aiosqlite serializes single statements but does not isolate
  multi-statement transactions).
- :meth:`Store.admit` is one transaction: a conditional bucket update
  decides whether the increment really happened, then usage summaries are
  appended; all statements commit together or roll back. The caller never
  infers admission from a returned counter.
- A corrupted or too-new database raises :class:`StorageError` on open; the
  original file is preserved, never renamed or wiped.
- Retention and expired-block cleanup run in bounded batches, never on the
  request hot path.

Table roles:

- ``quota_bucket``: current-cycle counters (daily or time-window buckets).
- ``usage_daily`` / ``usage_hourly`` / ``active_identity``: accounting of
  admitted requests, keyed by reset-period cycle date.
- ``blocks``: effective abuse blocks with expiry timestamps.
- ``migration_ledger``: one row per imported snapshot (idempotency).
- ``meta``: schema version and migration state.
"""

from __future__ import annotations

import asyncio
import datetime
import json
from dataclasses import dataclass
from pathlib import Path

import aiosqlite

SCHEMA_VERSION = 1

_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS quota_bucket (
    cycle     TEXT NOT NULL,
    scope     TEXT NOT NULL,
    window_id TEXT NOT NULL DEFAULT '',
    group_id  TEXT NOT NULL DEFAULT '',
    user_id   TEXT NOT NULL DEFAULT '',
    used      INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (cycle, scope, window_id, group_id, user_id)
);
CREATE TABLE IF NOT EXISTS usage_daily (
    cycle    TEXT NOT NULL,
    scope    TEXT NOT NULL,
    group_id TEXT NOT NULL DEFAULT '',
    user_id  TEXT NOT NULL DEFAULT '',
    count    INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (cycle, scope, group_id, user_id)
);
CREATE TABLE IF NOT EXISTS usage_hourly (
    hour  TEXT PRIMARY KEY,
    count INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS active_identity (
    day       TEXT NOT NULL,
    kind      TEXT NOT NULL,
    identity  TEXT NOT NULL,
    PRIMARY KEY (day, kind, identity)
);
CREATE TABLE IF NOT EXISTS blocks (
    user_id     TEXT PRIMARY KEY,
    blocked_at  REAL NOT NULL,
    block_until REAL NOT NULL,
    reason      TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS migration_ledger (
    snapshot_id TEXT PRIMARY KEY,
    digest      TEXT NOT NULL,
    imported_at TEXT NOT NULL,
    result      TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS audit_log (
    id       INTEGER PRIMARY KEY AUTOINCREMENT,
    at       TEXT NOT NULL,
    username TEXT NOT NULL,
    action   TEXT NOT NULL,
    ok       INTEGER NOT NULL DEFAULT 1,
    detail   TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_audit_id ON audit_log (id DESC);
"""


class StorageError(RuntimeError):
    """Raised for open failures, integrity problems and write errors."""


@dataclass(frozen=True)
class BucketKey:
    """Address of one quota bucket. ``window_id=''`` is the daily bucket."""

    cycle: str
    scope: str  # private | individual | shared
    window_id: str = ""
    group_id: str = ""
    user_id: str = ""


@dataclass(frozen=True)
class AdmitResult:
    """Outcome of one admit attempt.

    ``admitted`` is the only admission signal; ``used`` is informational
    (after the increment when admitted, the stored value otherwise).
    """

    admitted: bool
    used: int
    limit: int


@dataclass(frozen=True)
class ImportCounts:
    """Row counts produced by a snapshot import."""

    quota_buckets: int = 0
    usage_daily: int = 0
    usage_hourly: int = 0
    identities: int = 0


class Store:
    """Async SQLite store. One instance per plugin lifetime."""

    def __init__(self, db_path: Path) -> None:
        self._path = Path(db_path)
        self._db: aiosqlite.Connection | None = None
        self._write_lock = asyncio.Lock()
        self._opened = False

    @property
    def path(self) -> Path:
        return self._path

    async def open(self) -> None:
        """Connect, verify integrity and ensure the schema.

        Raises:
            StorageError: The file is corrupt, unreadable, or written by a
                newer schema. The original file is left untouched.
        """
        if self._opened:
            return
        self._path.parent.mkdir(parents=True, exist_ok=True)
        try:
            db = await aiosqlite.connect(str(self._path))
        except Exception as exc:  # noqa: BLE001 - report as storage failure
            raise StorageError(f"无法打开数据库 {self._path}: {exc}") from exc
        try:
            db.row_factory = aiosqlite.Row
            try:
                await db.execute("PRAGMA busy_timeout=5000")
                # These pragmas touch the file: a corrupt/non-database file
                # fails here, which is exactly the integrity report to raise.
                await db.execute("PRAGMA journal_mode=WAL")
                await db.execute("PRAGMA synchronous=NORMAL")
                row = await (await db.execute("PRAGMA quick_check")).fetchone()
                check = row[0] if row else "ok"
            except Exception as exc:  # noqa: BLE001 - not a database / locked
                await db.close()
                raise StorageError(
                    f"数据库完整性检查失败，已保留原文件: {self._path}（{exc}）"
                ) from exc
            if check != "ok":
                await db.close()
                raise StorageError(
                    f"数据库完整性检查失败（{check}），已保留原文件: {self._path}"
                )
            await db.executescript(_SCHEMA)
            stored_version = await self._get_meta(db, "schema_version")
            if stored_version is None:
                await self._set_meta(db, "schema_version", str(SCHEMA_VERSION))
                await db.commit()
            elif int(stored_version) > SCHEMA_VERSION:
                await db.close()
                raise StorageError(
                    f"数据库 schema 版本过新（{stored_version} > {SCHEMA_VERSION}），"
                    "请升级插件后再使用；原文件已保留"
                )
        except StorageError:
            raise
        except Exception as exc:  # noqa: BLE001
            try:
                await db.close()
            except Exception:  # noqa: S110 - best effort close
                pass
            raise StorageError(f"数据库初始化失败: {exc}") from exc
        self._db = db
        self._opened = True

    async def close(self) -> None:
        """Close the connection; safe to call twice."""
        if self._db is not None:
            db, self._db = self._db, None
            self._opened = False
            try:
                await db.close()
            except Exception:  # noqa: S110 - closing must never raise upward
                pass

    def _conn(self) -> aiosqlite.Connection:
        if self._db is None:
            raise StorageError("存储尚未打开")
        return self._db

    # ------------------------------------------------------------------
    # meta / ledger
    # ------------------------------------------------------------------

    async def _get_meta(self, db: aiosqlite.Connection, key: str) -> str | None:
        async with db.execute("SELECT value FROM meta WHERE key = ?", (key,)) as cursor:
            row = await cursor.fetchone()
        return row[0] if row else None

    async def _set_meta(self, db: aiosqlite.Connection, key: str, value: str) -> None:
        await db.execute(
            "INSERT INTO meta (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )

    async def get_meta(self, key: str) -> str | None:
        """Read one metadata value."""
        async with self._conn().execute(
            "SELECT value FROM meta WHERE key = ?", (key,)
        ) as cursor:
            row = await cursor.fetchone()
        return row[0] if row else None

    async def set_meta(self, key: str, value: str) -> None:
        """Persist one metadata value in its own transaction."""
        async with self._write_lock:
            db = self._conn()
            try:
                await db.execute(
                    "INSERT INTO meta (key, value) VALUES (?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                    (key, value),
                )
                await db.commit()
            except Exception as exc:
                await db.rollback()
                raise StorageError(f"写入 meta {key} 失败: {exc}") from exc

    async def get_imported_snapshot(self, snapshot_id: str) -> str | None:
        """Return the recorded result JSON for a snapshot id, if any."""
        async with self._conn().execute(
            "SELECT result FROM migration_ledger WHERE snapshot_id = ?",
            (snapshot_id,),
        ) as cursor:
            row = await cursor.fetchone()
        return row[0] if row else None

    # ------------------------------------------------------------------
    # audit log
    # ------------------------------------------------------------------

    async def record_audit(
        self, at: str, username: str, action: str, ok: bool, detail: str
    ) -> None:
        """Append one audited config/ops action (bounded by prune below)."""
        async with self._write_lock:
            db = self._conn()
            try:
                await db.execute("BEGIN IMMEDIATE")
                await db.execute(
                    "INSERT INTO audit_log (at, username, action, ok, detail) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (at, username, action, 1 if ok else 0, detail),
                )
                await db.commit()
            except Exception as exc:
                await db.rollback()
                raise StorageError(f"写入审计失败: {exc}") from exc

    async def recent_audit(self, limit: int = 20) -> list[dict]:
        """Latest audit entries, newest first."""
        limit = max(1, min(int(limit), 100))
        async with self._conn().execute(
            "SELECT at, username, action, ok, detail FROM audit_log "
            "ORDER BY id DESC LIMIT ?",
            (limit,),
        ) as cursor:
            rows = await cursor.fetchall()
        return [dict(row) for row in rows]

    async def prune_audit(self, keep: int = 500) -> int:
        """Keep only the newest ``keep`` audit rows (maintenance batch)."""
        async with self._write_lock:
            db = self._conn()
            try:
                await db.execute("BEGIN IMMEDIATE")
                cursor = await db.execute(
                    "DELETE FROM audit_log WHERE id NOT IN ("
                    "SELECT id FROM audit_log ORDER BY id DESC LIMIT ?)",
                    (keep,),
                )
                await db.commit()
                return cursor.rowcount
            except asyncio.CancelledError:
                await db.rollback()
                raise
            except Exception as exc:
                await db.rollback()
                raise StorageError(f"清理审计日志失败: {exc}") from exc

    # ------------------------------------------------------------------
    # quota reads
    # ------------------------------------------------------------------

    async def bucket_used(self, bucket: BucketKey) -> int:
        """Current usage of one bucket; missing bucket means zero used."""
        async with self._conn().execute(
            "SELECT used FROM quota_bucket WHERE cycle = ? AND scope = ? "
            "AND window_id = ? AND group_id = ? AND user_id = ?",
            (
                bucket.cycle,
                bucket.scope,
                bucket.window_id,
                bucket.group_id,
                bucket.user_id,
            ),
        ) as cursor:
            row = await cursor.fetchone()
        return int(row[0]) if row else 0

    async def cycle_bucket_rows(self, cycle: str) -> list[dict]:
        """All quota buckets of one cycle (for page listings)."""
        async with self._conn().execute(
            "SELECT cycle, scope, window_id, group_id, user_id, used "
            "FROM quota_bucket WHERE cycle = ?",
            (cycle,),
        ) as cursor:
            rows = await cursor.fetchall()
        return [dict(row) for row in rows]

    # ------------------------------------------------------------------
    # admit (single write transaction)
    # ------------------------------------------------------------------

    async def admit(
        self,
        bucket: BucketKey,
        limit: int,
        cycle: str,
        hour_key: str,
        requester_user_id: str,
        group_id: str | None,
    ) -> AdmitResult:
        """Reserve one request atomically.

        Args:
            bucket: Target quota bucket.
            limit: Effective limit for this request (``> 0``).
            cycle: Reset-period date from the caller's single clock reading.
            hour_key: ``YYYY-MM-DD-HH`` from the same reading.
            requester_user_id: The user to attribute the request to.
            group_id: Group id when this request happened in a group chat.

        Steps inside one ``BEGIN IMMEDIATE`` transaction, all-or-nothing:

        1. Conditional bucket increment — the ``used < limit`` predicate is
           the admission decision, not a post-hoc counter comparison.
        2. Daily usage summary for the requesting identity.
        3. Hourly total and active-identity rows.

        Raises:
            StorageError: The transaction failed; nothing was committed and
                the request must be treated as not admitted.
        """
        db = self._conn()
        async with self._write_lock:
            try:
                await db.execute("BEGIN IMMEDIATE")
                cursor = await db.execute(
                    "UPDATE quota_bucket SET used = used + 1 "
                    "WHERE cycle = ? AND scope = ? AND window_id = ? "
                    "AND group_id = ? AND user_id = ? AND used < ?",
                    (
                        bucket.cycle,
                        bucket.scope,
                        bucket.window_id,
                        bucket.group_id,
                        bucket.user_id,
                        limit,
                    ),
                )
                if cursor.rowcount == 1:
                    row = await (
                        await db.execute(
                            "SELECT used FROM quota_bucket WHERE cycle = ? "
                            "AND scope = ? AND window_id = ? AND group_id = ? "
                            "AND user_id = ?",
                            (
                                bucket.cycle,
                                bucket.scope,
                                bucket.window_id,
                                bucket.group_id,
                                bucket.user_id,
                            ),
                        )
                    ).fetchone()
                    used = int(row[0])
                else:
                    existing = await (
                        await db.execute(
                            "SELECT used FROM quota_bucket WHERE cycle = ? "
                            "AND scope = ? AND window_id = ? AND group_id = ? "
                            "AND user_id = ?",
                            (
                                bucket.cycle,
                                bucket.scope,
                                bucket.window_id,
                                bucket.group_id,
                                bucket.user_id,
                            ),
                        )
                    ).fetchone()
                    if existing is None:
                        # First request of the cycle: the bucket is created
                        # WITH this admission (used = 1). limit <= 0 denies
                        # without creating anything.
                        if limit <= 0:
                            await db.rollback()
                            return AdmitResult(False, 0, limit)
                        await db.execute(
                            "INSERT INTO quota_bucket "
                            "(cycle, scope, window_id, group_id, user_id, used) "
                            "VALUES (?, ?, ?, ?, ?, 1)",
                            (
                                bucket.cycle,
                                bucket.scope,
                                bucket.window_id,
                                bucket.group_id,
                                bucket.user_id,
                            ),
                        )
                        used = 1
                    else:
                        used = int(existing[0])
                        await db.commit()
                        return AdmitResult(False, used, limit)

                # Accounting for the admitted request.
                await db.execute(
                    "INSERT INTO usage_daily (cycle, scope, group_id, user_id, count) "
                    "VALUES (?, ?, ?, ?, 1) "
                    "ON CONFLICT(cycle, scope, group_id, user_id) "
                    "DO UPDATE SET count = count + 1",
                    (cycle, bucket.scope, bucket.group_id, requester_user_id),
                )
                hour = hour_key
                await db.execute(
                    "INSERT INTO usage_hourly (hour, count) VALUES (?, 1) "
                    "ON CONFLICT(hour) DO UPDATE SET count = count + 1",
                    (hour,),
                )
                await db.execute(
                    "INSERT OR IGNORE INTO active_identity (day, kind, identity) "
                    "VALUES (?, 'user', ?)",
                    (cycle, requester_user_id),
                )
                if group_id:
                    await db.execute(
                        "INSERT OR IGNORE INTO active_identity (day, kind, identity) "
                        "VALUES (?, 'group', ?)",
                        (cycle, str(group_id)),
                    )
                await db.commit()
                return AdmitResult(True, used, limit)
            except Exception as exc:
                try:
                    await db.rollback()
                except Exception:  # noqa: S110 - rollback failure already fatal
                    pass
                raise StorageError(f"记账事务失败: {exc}") from exc

    # ------------------------------------------------------------------
    # resets
    # ------------------------------------------------------------------

    async def reset_user_day(
        self, cycle: str, user_id: str, include_windows: bool = False
    ) -> int:
        """Reset one user's daily buckets (private + individual) for a cycle.

        Shared-group buckets that happen to carry the same numeric id are
        never touched. With ``include_windows`` the user's time-window
        buckets are reset too.
        """
        async with self._write_lock:
            db = self._conn()
            try:
                await db.execute("BEGIN IMMEDIATE")
                cursor = await db.execute(
                    "DELETE FROM quota_bucket WHERE cycle = ? AND window_id = '' "
                    "AND user_id = ? AND scope IN ('private', 'individual')",
                    (cycle, user_id),
                )
                deleted = cursor.rowcount
                if include_windows:
                    cursor = await db.execute(
                        "DELETE FROM quota_bucket WHERE cycle = ? "
                        "AND window_id != '' AND user_id = ? "
                        "AND scope IN ('private', 'individual')",
                        (cycle, user_id),
                    )
                    deleted += cursor.rowcount
                await db.commit()
                return deleted
            except Exception as exc:
                await db.rollback()
                raise StorageError(f"重置用户 {user_id} 失败: {exc}") from exc

    async def reset_user_windows(self, cycle: str, user_id: str) -> int:
        """Reset only the user's time-window buckets for a cycle.

        Daily quota buckets are never touched here — window resets must not
        refill the daily budget (plan 3.2.4).
        """
        async with self._write_lock:
            db = self._conn()
            try:
                await db.execute("BEGIN IMMEDIATE")
                cursor = await db.execute(
                    "DELETE FROM quota_bucket WHERE cycle = ? "
                    "AND window_id != '' AND user_id = ? "
                    "AND scope IN ('private', 'individual')",
                    (cycle, user_id),
                )
                deleted = cursor.rowcount
                await db.commit()
                return deleted
            except Exception as exc:
                await db.rollback()
                raise StorageError(f"重置用户 {user_id} 时段计数失败: {exc}") from exc

    async def reset_group_day(
        self, cycle: str, group_id: str, include_windows: bool = False
    ) -> tuple[int, int]:
        """Reset a group's shared bucket plus its members' individual buckets.

        Returns:
            ``(shared_deleted, member_deleted)``.
        """
        async with self._write_lock:
            db = self._conn()
            try:
                await db.execute("BEGIN IMMEDIATE")
                cursor = await db.execute(
                    "DELETE FROM quota_bucket WHERE cycle = ? AND window_id = '' "
                    "AND group_id = ? AND scope = 'shared'",
                    (cycle, group_id),
                )
                shared_deleted = cursor.rowcount
                cursor = await db.execute(
                    "DELETE FROM quota_bucket WHERE cycle = ? AND window_id = '' "
                    "AND group_id = ? AND scope = 'individual'",
                    (cycle, group_id),
                )
                member_deleted = cursor.rowcount
                if include_windows:
                    cursor = await db.execute(
                        "DELETE FROM quota_bucket WHERE cycle = ? "
                        "AND window_id != '' AND group_id = ? "
                        "AND scope IN ('shared', 'individual')",
                        (cycle, group_id),
                    )
                    member_deleted += cursor.rowcount
                await db.commit()
                return shared_deleted, member_deleted
            except Exception as exc:
                await db.rollback()
                raise StorageError(f"重置群组 {group_id} 失败: {exc}") from exc

    async def reset_all_day(self, cycle: str, include_windows: bool = False) -> int:
        """Reset every bucket of the cycle (daily, optionally windows too)."""
        async with self._write_lock:
            db = self._conn()
            try:
                await db.execute("BEGIN IMMEDIATE")
                if include_windows:
                    cursor = await db.execute(
                        "DELETE FROM quota_bucket WHERE cycle = ?", (cycle,)
                    )
                else:
                    cursor = await db.execute(
                        "DELETE FROM quota_bucket WHERE cycle = ? AND window_id = ''",
                        (cycle,),
                    )
                deleted = cursor.rowcount
                await db.commit()
                return deleted
            except Exception as exc:
                await db.rollback()
                raise StorageError(f"全量重置失败: {exc}") from exc

    # ------------------------------------------------------------------
    # blocks
    # ------------------------------------------------------------------

    async def get_block(self, user_id: str, now_ts: float) -> dict | None:
        """Return the effective block for a user, or ``None``.

        Expired rows are deleted lazily by :meth:`cleanup_expired`.
        """
        async with self._conn().execute(
            "SELECT user_id, blocked_at, block_until, reason FROM blocks "
            "WHERE user_id = ? AND block_until > ?",
            (user_id, now_ts),
        ) as cursor:
            row = await cursor.fetchone()
        return dict(row) if row else None

    async def list_blocks(self, now_ts: float) -> list[dict]:
        """All effective blocks, soonest to expire first."""
        async with self._conn().execute(
            "SELECT user_id, blocked_at, block_until, reason FROM blocks "
            "WHERE block_until > ? ORDER BY block_until",
            (now_ts,),
        ) as cursor:
            rows = await cursor.fetchall()
        return [dict(row) for row in rows]

    async def set_block(
        self, user_id: str, blocked_at: float, block_until: float, reason: str
    ) -> None:
        """Insert or replace one block."""
        async with self._write_lock:
            db = self._conn()
            try:
                await db.execute("BEGIN IMMEDIATE")
                await db.execute(
                    "INSERT INTO blocks (user_id, blocked_at, block_until, reason) "
                    "VALUES (?, ?, ?, ?) "
                    "ON CONFLICT(user_id) DO UPDATE SET blocked_at = excluded.blocked_at, "
                    "block_until = excluded.block_until, reason = excluded.reason",
                    (user_id, blocked_at, block_until, reason),
                )
                await db.commit()
            except Exception as exc:
                await db.rollback()
                raise StorageError(f"写入封禁状态失败: {exc}") from exc

    async def clear_block(self, user_id: str) -> bool:
        """Remove a block; returns whether one existed."""
        async with self._write_lock:
            db = self._conn()
            try:
                await db.execute("BEGIN IMMEDIATE")
                cursor = await db.execute(
                    "DELETE FROM blocks WHERE user_id = ?", (user_id,)
                )
                await db.commit()
                return cursor.rowcount > 0
            except Exception as exc:
                await db.rollback()
                raise StorageError(f"解除封禁失败: {exc}") from exc

    # ------------------------------------------------------------------
    # stats queries (read-only)
    # ------------------------------------------------------------------

    async def usage_daily_rows(
        self,
        cycles: list[str],
        user_id: str | None = None,
    ) -> list[dict]:
        """Daily usage rows for the given cycles, optionally one user."""
        if not cycles:
            return []
        placeholders = ",".join("?" for _ in cycles)
        sql = (
            "SELECT cycle, scope, group_id, user_id, count FROM usage_daily "
            f"WHERE cycle IN ({placeholders})"
        )
        params: list = list(cycles)
        if user_id is not None:
            sql += " AND user_id = ?"
            params.append(user_id)
        sql += " ORDER BY cycle DESC"
        async with self._conn().execute(sql, params) as cursor:
            rows = await cursor.fetchall()
        return [dict(row) for row in rows]

    async def usage_by_day_total(self, cycles: list[str]) -> dict[str, int]:
        """Total admitted requests per cycle date."""
        if not cycles:
            return {}
        placeholders = ",".join("?" for _ in cycles)
        async with self._conn().execute(
            "SELECT cycle, SUM(count) AS total FROM usage_daily "
            f"WHERE cycle IN ({placeholders}) GROUP BY cycle",
            cycles,
        ) as cursor:
            rows = await cursor.fetchall()
        return {row["cycle"]: int(row["total"] or 0) for row in rows}

    async def today_totals(self, cycle: str, reset_time: str = "00:00") -> dict:
        """Today's totals: requests, distinct users, distinct groups, peak hour.

        The hourly table stores natural wall-clock hours, so a cycle that
        starts before midnight spans two calendar dates; the peak query
        covers exactly that window.
        """
        async with self._conn().execute(
            "SELECT COALESCE(SUM(count), 0) FROM usage_daily WHERE cycle = ?",
            (cycle,),
        ) as cursor:
            row = await cursor.fetchone()
            total = int(row[0] or 0)
        async with self._conn().execute(
            "SELECT COUNT(*) FROM active_identity WHERE day = ? AND kind = 'user'",
            (cycle,),
        ) as cursor:
            row = await cursor.fetchone()
            users = int(row[0] or 0)
        async with self._conn().execute(
            "SELECT COUNT(*) FROM active_identity WHERE day = ? AND kind = 'group'",
            (cycle,),
        ) as cursor:
            row = await cursor.fetchone()
            groups = int(row[0] or 0)
        next_day = (
            datetime.date.fromisoformat(cycle) + datetime.timedelta(days=1)
        ).strftime("%Y-%m-%d")
        from .cycles import parse_reset_time

        parsed_reset = parse_reset_time(reset_time) or datetime.time(0, 0)
        reset_hour = f"{parsed_reset.hour:02d}"
        next_day_op = "<=" if parsed_reset.minute > 0 else "<"
        async with self._conn().execute(
            "SELECT count FROM usage_hourly WHERE "
            "(hour LIKE ? AND substr(hour, 12, 2) >= ?) "
            f"OR (hour LIKE ? AND substr(hour, 12, 2) {next_day_op} ?) "
            "ORDER BY count DESC LIMIT 1",
            (cycle + "-%", reset_hour, next_day + "-%", reset_hour),
        ) as cursor:
            row = await cursor.fetchone()
            peak = int(row[0]) if row else 0
        return {
            "total": total,
            "active_users": users,
            "active_groups": groups,
            "peak_hour": peak,
        }

    async def user_daily_totals(
        self, cycles: list[str], user_id: str
    ) -> dict[str, int]:
        """One user's admitted requests per cycle across all scopes."""
        if not cycles:
            return {}
        placeholders = ",".join("?" for _ in cycles)
        async with self._conn().execute(
            "SELECT cycle, SUM(count) AS total FROM usage_daily "
            f"WHERE cycle IN ({placeholders}) AND user_id = ? GROUP BY cycle",
            [*cycles, user_id],
        ) as cursor:
            rows = await cursor.fetchall()
        return {row["cycle"]: int(row["total"] or 0) for row in rows}

    async def daily_active_counts(self, cycles: list[str]) -> dict[str, dict[str, int]]:
        """Distinct active users/groups per cycle date (true dedup, never a
        sum of per-day numbers across days)."""
        if not cycles:
            return {}
        placeholders = ",".join("?" for _ in cycles)
        async with self._conn().execute(
            "SELECT day, kind, COUNT(*) AS n FROM active_identity "
            f"WHERE day IN ({placeholders}) GROUP BY day, kind",
            cycles,
        ) as cursor:
            rows = await cursor.fetchall()
        result: dict[str, dict[str, int]] = {}
        for row in rows:
            result.setdefault(row["day"], {})[
                "users" if row["kind"] == "user" else "groups"
            ] = int(row["n"])
        return result

    async def user_ranking(self, cycle: str, count: int) -> list[dict]:
        """Top requesters of a cycle by admitted requests."""
        async with self._conn().execute(
            "SELECT user_id, SUM(count) AS total FROM usage_daily "
            "WHERE cycle = ? GROUP BY user_id ORDER BY total DESC LIMIT ?",
            (cycle, count),
        ) as cursor:
            rows = await cursor.fetchall()
        return [dict(row) for row in rows]

    async def user_scope_usage(self, cycle: str, user_id: str) -> list[dict]:
        """Per-scope daily usage rows of one user for the cycle."""
        async with self._conn().execute(
            "SELECT scope, group_id, count FROM usage_daily "
            "WHERE cycle = ? AND user_id = ?",
            (cycle, user_id),
        ) as cursor:
            rows = await cursor.fetchall()
        return [dict(row) for row in rows]

    # ------------------------------------------------------------------
    # migration import
    # ------------------------------------------------------------------

    async def import_snapshot_payload(
        self,
        snapshot_id: str,
        digest: str,
        imported_at: str,
        quota_rows: list[dict],
        usage_rows: list[dict],
        hourly_rows: list[dict],
        identity_rows: list[dict],
    ) -> ImportCounts:
        """Import a verified snapshot in one transaction (all or nothing).

        The caller must have checked the ledger (idempotent replay) and the
        payload digest. Any conflict raises and rolls back: a running store
        never silently merges two baselines (plan 4.2.3).
        """
        db = self._conn()
        async with self._write_lock:
            try:
                await db.execute("BEGIN IMMEDIATE")
                for row in quota_rows:
                    await db.execute(
                        "INSERT INTO quota_bucket "
                        "(cycle, scope, window_id, group_id, user_id, used) "
                        "VALUES (?, ?, ?, ?, ?, ?)",
                        (
                            row["cycle"],
                            row["scope"],
                            row.get("window_id", ""),
                            row.get("group_id", ""),
                            row.get("user_id", ""),
                            int(row["used"]),
                        ),
                    )
                for row in usage_rows:
                    await db.execute(
                        "INSERT INTO usage_daily "
                        "(cycle, scope, group_id, user_id, count) "
                        "VALUES (?, ?, ?, ?, ?)",
                        (
                            row["cycle"],
                            row["scope"],
                            row.get("group_id", ""),
                            row.get("user_id", ""),
                            int(row["count"]),
                        ),
                    )
                for row in hourly_rows:
                    await db.execute(
                        "INSERT INTO usage_hourly (hour, count) VALUES (?, ?)",
                        (row["hour"], int(row["count"])),
                    )
                for row in identity_rows:
                    await db.execute(
                        "INSERT OR IGNORE INTO active_identity "
                        "(day, kind, identity) VALUES (?, ?, ?)",
                        (row["day"], row["kind"], row["identity"]),
                    )
                counts = ImportCounts(
                    quota_buckets=len(quota_rows),
                    usage_daily=len(usage_rows),
                    usage_hourly=len(hourly_rows),
                    identities=len(identity_rows),
                )
                await db.execute(
                    "INSERT INTO migration_ledger "
                    "(snapshot_id, digest, imported_at, result) "
                    "VALUES (?, ?, ?, ?)",
                    (
                        snapshot_id,
                        digest,
                        imported_at,
                        json.dumps(
                            {
                                "quota_buckets": counts.quota_buckets,
                                "usage_daily": counts.usage_daily,
                                "usage_hourly": counts.usage_hourly,
                                "identities": counts.identities,
                            },
                            ensure_ascii=False,
                        ),
                    ),
                )
                await db.commit()
                return counts
            except Exception as exc:
                await db.rollback()
                raise StorageError(f"导入快照失败（已回滚）: {exc}") from exc

    # ------------------------------------------------------------------
    # retention cleanup
    # ------------------------------------------------------------------

    async def cleanup_expired_blocks(self, now_ts: float, batch: int = 200) -> int:
        """Delete expired block rows in one bounded batch."""
        async with self._write_lock:
            db = self._conn()
            try:
                await db.execute("BEGIN IMMEDIATE")
                cursor = await db.execute(
                    "DELETE FROM blocks WHERE rowid IN ("
                    "SELECT rowid FROM blocks WHERE block_until <= ? LIMIT ?)",
                    (now_ts, batch),
                )
                await db.commit()
                return cursor.rowcount
            except asyncio.CancelledError:
                await db.rollback()
                raise
            except Exception as exc:
                await db.rollback()
                raise StorageError(f"清理过期封禁失败: {exc}") from exc

    async def cleanup_quota_buckets(
        self, keep_cycles: list[str], batch: int = 500
    ) -> int:
        """Delete quota buckets outside the retained cycles (batched).

        Usage history in ``usage_daily`` is untouched: counters expire, the
        accounting does not (it is governed by retention cleanup below).
        """
        if not keep_cycles:
            return 0
        placeholders = ",".join("?" for _ in keep_cycles)
        async with self._write_lock:
            db = self._conn()
            try:
                await db.execute("BEGIN IMMEDIATE")
                cursor = await db.execute(
                    "DELETE FROM quota_bucket WHERE rowid IN ("
                    f"SELECT rowid FROM quota_bucket WHERE cycle NOT IN "
                    f"({placeholders}) LIMIT ?)",
                    [*keep_cycles, batch],
                )
                await db.commit()
                return cursor.rowcount
            except asyncio.CancelledError:
                await db.rollback()
                raise
            except Exception as exc:
                await db.rollback()
                raise StorageError(f"清理过期额度桶失败: {exc}") from exc

    async def cleanup_usage_history(
        self,
        keep_cycles: list[str],
        batch: int = 500,
        keep_hourly_dates: list[str] | None = None,
    ) -> dict[str, int]:
        """Delete usage summaries older than the retention window (batched).

        Args:
            keep_cycles: Cycle dates to retain in ``usage_daily`` and
                ``active_identity``.
            batch: Maximum rows deleted per table in one batch.
            keep_hourly_dates: Optional calendar dates to retain in
                ``usage_hourly`` (defaults to ``keep_cycles``; callers with
                a non-midnight reset pass the current wall-clock date too so
                post-midnight hours of the active cycle are not pruned).

        Returns:
            Deleted row counts per table.
        """
        if not keep_cycles:
            return {}
        hourly_dates = (
            keep_hourly_dates if keep_hourly_dates is not None else keep_cycles
        )
        placeholders = ",".join("?" for _ in keep_cycles)
        hourly_placeholders = ",".join("?" for _ in hourly_dates)
        async with self._write_lock:
            db = self._conn()
            counts = {"usage_daily": 0, "usage_hourly": 0, "active_identity": 0}
            try:
                await db.execute("BEGIN IMMEDIATE")
                cursor = await db.execute(
                    "DELETE FROM usage_daily WHERE rowid IN ("
                    "SELECT rowid FROM usage_daily WHERE cycle NOT IN "
                    f"({placeholders}) LIMIT ?)",
                    [*keep_cycles, batch],
                )
                counts["usage_daily"] = cursor.rowcount
                cursor = await db.execute(
                    "DELETE FROM usage_hourly WHERE rowid IN ("
                    "SELECT rowid FROM usage_hourly WHERE substr(hour, 1, 10) "
                    f"NOT IN ({hourly_placeholders}) LIMIT ?)",
                    [*hourly_dates, batch],
                )
                counts["usage_hourly"] = cursor.rowcount
                cursor = await db.execute(
                    "DELETE FROM active_identity WHERE rowid IN ("
                    "SELECT rowid FROM active_identity WHERE day NOT IN "
                    f"({placeholders}) LIMIT ?)",
                    [*keep_cycles, batch],
                )
                counts["active_identity"] = cursor.rowcount
                await db.commit()
                return counts
            except asyncio.CancelledError:
                await db.rollback()
                raise
            except Exception as exc:
                await db.rollback()
                raise StorageError(f"清理历史统计失败: {exc}") from exc

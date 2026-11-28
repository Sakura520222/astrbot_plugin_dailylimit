"""Migration: neutral snapshot verification and idempotent import.

The transitional export tool (``tools/export_snapshot.py``) reads the old
Redis namespace offline and writes a neutral JSON snapshot. The plugin only
consumes that file — it never probes Redis at runtime (plan 4).

Migration state machine (``meta.migration_state``):

- ``pending``        : fresh store, no confirmation yet. Quota requests are
  refused with an explicit notice; nothing is silently counted (plan 4.2.5).
- ``imported``       : a snapshot was imported and verified.
- ``fresh_confirmed``: an admin explicitly confirmed a fresh start.

Imports are all-or-nothing (one transaction in :class:`Store`) and
idempotent per ``snapshot_id`` via the ledger. A different snapshot over an
already-populated store is refused — no ``MAX(old, new)`` merging, no
double-write (plan 4.2.3).
"""

from __future__ import annotations

import datetime
import hashlib
import json
from dataclasses import dataclass, field

from .storage import ImportCounts, Store

VALID_SCOPES = ("private", "individual", "shared")
VALID_KINDS = ("user", "group")
STATE_PENDING = "pending"
STATE_IMPORTED = "imported"
STATE_FRESH = "fresh_confirmed"


class SnapshotError(ValueError):
    """Snapshot payload is invalid or conflicts with the current store."""


@dataclass
class SnapshotData:
    """A verified snapshot payload."""

    snapshot_id: str
    digest: str
    created_at: str
    source: dict
    cycle_hint: str
    quota: list[dict] = field(default_factory=list)
    usage_daily: list[dict] = field(default_factory=list)
    usage_hourly: list[dict] = field(default_factory=list)
    identities: list[dict] = field(default_factory=list)
    issues: list[dict] = field(default_factory=list)

    @property
    def has_blockers(self) -> bool:
        return any(issue.get("severity") == "blocker" for issue in self.issues)

    @property
    def affected_cycles(self) -> set[str]:
        """Cycles whose current quota this snapshot would change."""
        return {row["cycle"] for row in self.quota}


def compute_digest(payload: dict) -> str:
    """Stable digest over the row payload (everything except the digest)."""
    rows = {
        key: payload.get(key)
        for key in ("quota", "usage_daily", "usage_hourly", "identities")
    }
    canonical = json.dumps(rows, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def verify_snapshot(payload: object) -> SnapshotData:
    """Validate structure, types and self-consistency of a snapshot.

    Raises:
        SnapshotError: Any structural problem. Ambiguous rows must stop the
            switch, never be skipped or zeroed (plan 4.1).
    """
    if not isinstance(payload, dict):
        raise SnapshotError("快照必须是 JSON 对象")
    if payload.get("format") != "daily_limit_snapshot":
        raise SnapshotError("快照格式标识不正确")
    version = payload.get("version")
    if type(version) is not int or version != 1:
        raise SnapshotError("快照版本不支持")
    snapshot_id = payload.get("snapshot_id")
    if not isinstance(snapshot_id, str) or not snapshot_id:
        raise SnapshotError("快照缺少 snapshot_id")
    created_at = payload.get("created_at")
    if not isinstance(created_at, str) or not created_at:
        raise SnapshotError("快照缺少 created_at")
    source = payload.get("source")
    if not isinstance(source, dict):
        raise SnapshotError("快照缺少 source 描述")
    cycle_hint = payload.get("cycle_hint")
    if not isinstance(cycle_hint, str) or not _is_date(cycle_hint):
        raise SnapshotError("快照缺少有效的 cycle_hint")

    quota = _verify_quota_rows(payload.get("quota"))
    usage_daily = _verify_usage_rows(payload.get("usage_daily"))
    hourly = _verify_hourly_rows(payload.get("usage_hourly"))
    identities = _verify_identity_rows(payload.get("identities"))
    issues = payload.get("issues")
    if not isinstance(issues, list):
        issues = []

    # Structural problems above report first; the digest only guards against
    # silent modification of otherwise-valid rows.
    digest = compute_digest(payload)
    expected = payload.get("digest")
    if isinstance(expected, str) and expected != digest:
        raise SnapshotError("快照摘要校验失败：文件可能被修改")

    return SnapshotData(
        snapshot_id=snapshot_id,
        digest=digest,
        created_at=created_at,
        source=source,
        cycle_hint=cycle_hint,
        quota=quota,
        usage_daily=usage_daily,
        usage_hourly=hourly,
        identities=identities,
        issues=issues,
    )


def _is_date(value: str) -> bool:
    if len(value) != 10 or value[4] != "-" or value[7] != "-":
        return False
    try:
        datetime.date.fromisoformat(value)
    except ValueError:
        return False
    return True


def _is_hour(value: str) -> bool:
    if len(value) != 13 or value[10] != "-":
        return False
    if not _is_date(value[:10]):
        return False
    hour_text = value[11:13]
    return hour_text.isdigit() and 0 <= int(hour_text) <= 23


def _verify_quota_rows(raw: object) -> list[dict]:
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise SnapshotError("quota 必须是列表")
    rows = []
    for row in raw:
        if not isinstance(row, dict):
            raise SnapshotError("quota 行必须是对象")
        scope = row.get("scope")
        if scope not in VALID_SCOPES:
            raise SnapshotError(f"quota 行 scope 非法: {scope!r}")
        cycle = row.get("cycle")
        if not isinstance(cycle, str) or not _is_date(cycle):
            raise SnapshotError(f"quota 行 cycle 非法: {cycle!r}")
        used = row.get("used")
        if not isinstance(used, int) or isinstance(used, bool) or used < 0:
            raise SnapshotError(f"quota 行 used 非法: {used!r}")
        for key in ("window_id", "group_id", "user_id"):
            value = row.get(key, "")
            if not isinstance(value, str):
                raise SnapshotError(f"quota 行 {key} 必须是字符串: {value!r}")
        if scope == "shared" and not row.get("group_id"):
            raise SnapshotError("共享桶缺少 group_id")
        if scope in ("private", "individual") and not row.get("user_id"):
            raise SnapshotError(f"{scope} 桶缺少 user_id")
        if scope == "private" and row.get("group_id"):
            raise SnapshotError("私聊桶不应带 group_id")
        rows.append(row)
    return rows


def _verify_usage_rows(raw: object) -> list[dict]:
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise SnapshotError("usage_daily 必须是列表")
    for row in raw:
        if not isinstance(row, dict):
            raise SnapshotError("usage_daily 行必须是对象")
        # "legacy" marks rows imported from old aggregate hashes that had no
        # scope information; the live path never writes it.
        if row.get("scope") not in (*VALID_SCOPES, "legacy"):
            raise SnapshotError(f"usage_daily 行 scope 非法: {row.get('scope')!r}")
        if not isinstance(row.get("cycle"), str) or not _is_date(row["cycle"]):
            raise SnapshotError("usage_daily 行 cycle 非法")
        count = row.get("count")
        if not isinstance(count, int) or isinstance(count, bool) or count < 0:
            raise SnapshotError(f"usage_daily 行 count 非法: {count!r}")
    return list(raw)


def _verify_hourly_rows(raw: object) -> list[dict]:
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise SnapshotError("usage_hourly 必须是列表")
    for row in raw:
        if not isinstance(row, dict):
            raise SnapshotError("usage_hourly 行必须是对象")
        hour = row.get("hour")
        if not isinstance(hour, str) or not _is_hour(hour):
            raise SnapshotError(f"usage_hourly 行 hour 非法: {hour!r}")
        count = row.get("count")
        if not isinstance(count, int) or isinstance(count, bool) or count < 0:
            raise SnapshotError(f"usage_hourly 行 count 非法: {count!r}")
    return list(raw)


def _verify_identity_rows(raw: object) -> list[dict]:
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise SnapshotError("identities 必须是列表")
    for row in raw:
        if not isinstance(row, dict):
            raise SnapshotError("identities 行必须是对象")
        if not isinstance(row.get("day"), str) or not _is_date(row["day"]):
            raise SnapshotError("identities 行 day 非法")
        if row.get("kind") not in VALID_KINDS:
            raise SnapshotError(f"identities 行 kind 非法: {row.get('kind')!r}")
        if not isinstance(row.get("identity"), str) or not row["identity"]:
            raise SnapshotError("identities 行 identity 非法")
    return list(raw)


async def import_snapshot(
    store: Store, data: SnapshotData, imported_at: str
) -> tuple[ImportCounts, bool]:
    """Import one verified snapshot; idempotent per snapshot id.

    Returns:
        ``(counts, duplicated)`` — ``duplicated`` means this snapshot was
        already applied and nothing changed.

    Raises:
        SnapshotError: The snapshot carries blockers, or the store already
            holds quota/history from a different baseline.
        StorageError: The import transaction failed (rolled back).
    """
    if data.has_blockers:
        raise SnapshotError(
            "快照包含阻断问题（未知映射或类型错误），拒绝导入；请先解决再重试"
        )

    previous = await store.get_imported_snapshot(data.snapshot_id)
    if previous is not None:
        counts = ImportCounts(**json.loads(previous))
        return counts, True

    # Refuse to overwrite an existing baseline with a different snapshot.
    existing_buckets = await store.cycle_bucket_rows(data.cycle_hint)
    existing_history = await store.usage_by_day_total(
        list(data.affected_cycles) or [data.cycle_hint]
    )
    if existing_buckets or any(existing_history.values()):
        raise SnapshotError(
            "当前数据库已存在另一份基线数据；为避免少算或重复计数，拒绝导入。"
            "如确认需要替换，请先在新库上明确清理后再执行"
        )

    counts = await store.import_snapshot_payload(
        snapshot_id=data.snapshot_id,
        digest=data.digest,
        imported_at=imported_at,
        quota_rows=data.quota,
        usage_rows=data.usage_daily,
        hourly_rows=data.usage_hourly,
        identity_rows=data.identities,
    )
    await store.set_meta("migration_state", STATE_IMPORTED)
    await store.set_meta("migration_snapshot_id", data.snapshot_id)
    return counts, False


async def confirm_fresh_start(store: Store, operator: str, now_iso: str) -> None:
    """Record an explicit fresh start (operator + time are mandatory)."""
    await store.set_meta(
        "migration_fresh_confirmed",
        json.dumps({"operator": operator, "at": now_iso}, ensure_ascii=False),
    )
    await store.set_meta("migration_state", STATE_FRESH)


async def migration_state(store: Store) -> str:
    """Current migration state (defaults to ``pending``)."""
    state = await store.get_meta("migration_state")
    return state if state else STATE_PENDING

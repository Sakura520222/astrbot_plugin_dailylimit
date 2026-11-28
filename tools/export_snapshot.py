"""Transitional export tool: old Redis namespace → neutral snapshot JSON.

Run OFFLINE against the 2.8.x deployment's Redis (read-only; the tool never
writes or deletes Redis keys). Stop the old plugin first so counters are
quiescent, then:

    python tools/export_snapshot.py \
        --redis-host localhost --redis-port 6379 --redis-db 0 \
        [--redis-password ...] [--reset-time 06:00] \
        [--window-order "09:00-12:00:10:true\n14:00-18:00:20:false"] \
        --output dailylimit-snapshot.json

Output is a snapshot per the migration contract (plan 4.1): current-cycle
quota + time-window buckets, per-identity daily usage, hourly totals and
dedup identities. Ambiguous or mistyped current-cycle rows become
``blocker`` issues and the plugin will refuse the import until resolved.
Values, IDs (leading zeros included) and window identities are preserved
verbatim; the snapshot contains no passwords, message content or tokens.
"""

from __future__ import annotations

import argparse
import datetime
import hashlib
import json
import sys
import uuid
from pathlib import Path

DAILY_PREFIX = "astrbot:daily_limit:"
PERIOD_PREFIX = "astrbot:time_period_limit:"
LEGACY_IDS_KEY = "astrbot:time_period_limit:legacy_ids:v2"
TREND_DAILY_PREFIX = "astrbot:trend:daily:"
TREND_HOURLY_PREFIX = "astrbot:trend:hourly:"
USAGE_RECORD_PREFIX = "astrbot:usage_record:"
USAGE_STATS_PREFIX = "astrbot:usage_stats:"
SNAPSHOT_FORMAT = "daily_limit_snapshot"
SNAPSHOT_VERSION = 1
MAX_HISTORY_DAYS = 90
MAX_SCAN_KEYS = 200_000


def decode(value) -> str:
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="strict")
    return str(value)


def cycle_date_for(now: datetime.datetime, reset_time: str) -> str:
    parts = reset_time.split(":")
    if len(parts) != 2:
        raise ValueError(f"invalid reset_time: {reset_time!r}")
    hour, minute = int(parts[0]), int(parts[1])
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise ValueError(f"invalid reset_time: {reset_time!r}")
    boundary = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if now >= boundary:
        return now.strftime("%Y-%m-%d")
    return (now - datetime.timedelta(days=1)).strftime("%Y-%m-%d")


def parse_window_order(window_order: str | None) -> dict[int, str]:
    """Derive legacy index → window id from the trusted original order."""
    import re

    mapping: dict[int, str] = {}
    if not window_order:
        return mapping
    for index, line in enumerate(
        stripped
        for stripped in (raw.strip() for raw in window_order.splitlines())
        if stripped
    ):
        match = re.fullmatch(
            r"(\d{1,2}:\d{1,2})\s*-\s*(\d{1,2}:\d{1,2})\s*:\s*([+-]?\d+)"
            r"(?:\s*:\s*([^:]*))?",
            line,
        )
        if not match:
            continue
        start = f"{int(match.group(1).split(':')[0]):02d}:{int(match.group(1).split(':')[1]):02d}"
        end = f"{int(match.group(2).split(':')[0]):02d}:{int(match.group(2).split(':')[1]):02d}"
        digest = hashlib.sha256(f"{start}-{end}".encode()).hexdigest()[:24]
        mapping[index] = f"v2_{digest}"
    return mapping


def map_scope(group_seg: str, user_seg: str) -> tuple[str, str, str]:
    """Map an old key's group segment to (scope, group_id, user_id)."""
    if group_seg == "private_chat":
        return "private", "", user_seg
    return "individual", group_seg, user_seg


def main() -> int:
    parser = argparse.ArgumentParser(description="Export old DailyLimit Redis data")
    parser.add_argument("--redis-host", default="localhost")
    parser.add_argument("--redis-port", type=int, default=6379)
    parser.add_argument("--redis-db", type=int, default=0)
    parser.add_argument("--redis-password", default="")
    parser.add_argument(
        "--reset-time", default="00:00", help="old daily_reset_time HH:MM"
    )
    parser.add_argument(
        "--window-order",
        default="",
        help="The exact old time_period_limits text (used to derive legacy "
        "window indexes when the sidecar key is missing)",
    )
    parser.add_argument("--max-history-days", type=int, default=MAX_HISTORY_DAYS)
    parser.add_argument("--output", required=True)
    args = parser.parse_args()

    try:
        import redis  # noqa: PLC0415 - only the transitional tool needs it
    except ImportError:
        print("需要 redis 库：pip install 'redis>=4.5.0'", file=sys.stderr)
        return 2

    client = redis.Redis(
        host=args.redis_host,
        port=args.redis_port,
        db=args.redis_db,
        password=args.redis_password or None,
        socket_timeout=10,
        decode_responses=False,
    )
    try:
        client.ping()
    except Exception as exc:
        print(f"无法连接 Redis: {exc}", file=sys.stderr)
        return 2

    now = datetime.datetime.now()
    try:
        cycle = cycle_date_for(now, args.reset_time)
    except ValueError:
        print(
            f"--reset-time 格式无效: {args.reset_time!r}（请使用 24 小时制 HH:MM）",
            file=sys.stderr,
        )
        return 2
    issues: list[dict] = []
    quota_rows: list[dict] = []
    usage_rows: list[dict] = []
    hourly_rows: list[dict] = []
    identity_rows: list[dict] = []
    history_sources: dict[str, str] = {}

    # ------------------------------------------------------------------
    # 1. current-cycle quota keys
    # ------------------------------------------------------------------
    scan_quota(client, f"{DAILY_PREFIX}{cycle}:*", cycle, quota_rows, issues)

    # ------------------------------------------------------------------
    # 2. current-cycle time-window buckets
    # ------------------------------------------------------------------
    sidecar = client.get(LEGACY_IDS_KEY)
    sidecar_map = {}
    if sidecar is not None:
        try:
            sidecar_map = {str(k): v for k, v in json.loads(decode(sidecar)).items()}
        except (ValueError, TypeError):
            issues.append(
                {
                    "severity": "blocker",
                    "key": LEGACY_IDS_KEY,
                    "reason": "旧时段迁移映射 sidecar 损坏，无法解析",
                }
            )
            sidecar_map = {}
    order_map = parse_window_order(args.window_order)

    scan_windows(
        client,
        f"{PERIOD_PREFIX}{cycle}:*",
        cycle,
        sidecar_map,
        order_map,
        quota_rows,
        issues,
    )

    # ------------------------------------------------------------------
    # 3. history: usage_record lists (per-identity counts, preferred)
    # ------------------------------------------------------------------
    seen_dates: set[str] = set()
    for key in sorted(scan_keys(client, f"{USAGE_RECORD_PREFIX}*", issues)):
        parts = decode(key).split(":")
        if len(parts) != 5:
            issues.append(
                {
                    "severity": "warning",
                    "key": decode(key),
                    "reason": "usage_record 键段数异常，已跳过",
                }
            )
            continue
        _, _, date_str, group_seg, user_seg = parts
        if not _is_date(date_str):
            continue
        length = client.llen(key)
        if not isinstance(length, int) or length <= 0:
            continue
        scope, group_id, user_id = map_scope(group_seg, user_seg)
        usage_rows.append(
            {
                "cycle": date_str,
                "scope": scope,
                "group_id": group_id,
                "user_id": user_id,
                "count": int(length),
            }
        )
        seen_dates.add(date_str)
        history_sources[date_str] = "usage_record"

    # ------------------------------------------------------------------
    # 4. history: trend daily hashes (identities; totals when no lists)
    # ------------------------------------------------------------------
    for key in sorted(scan_keys(client, f"{TREND_DAILY_PREFIX}*", issues)):
        date_str = decode(key).rsplit(":", 1)[-1]
        if not _is_date(date_str):
            continue
        fields = client.hgetall(key)
        if not fields:
            continue
        user_fields = {}
        group_fields = {}
        for raw_field, raw_value in fields.items():
            field = decode(raw_field)
            try:
                value = int(decode(raw_value))
            except ValueError:
                continue
            if field.startswith("user:"):
                user_fields[field[5:]] = value
            elif field.startswith("group:"):
                group_fields[field[6:]] = value
        for user_id in user_fields:
            identity_rows.append(
                {
                    "day": date_str,
                    "kind": "user",
                    "identity": user_id,
                }
            )
        for group_id in group_fields:
            identity_rows.append(
                {
                    "day": date_str,
                    "kind": "group",
                    "identity": group_id,
                }
            )
        if date_str not in history_sources and user_fields:
            # No per-identity lists for this date: fall back to the daily
            # hash, marked legacy (scope unknown), never summed with lists.
            for user_id, count in user_fields.items():
                usage_rows.append(
                    {
                        "cycle": date_str,
                        "scope": "legacy",
                        "group_id": "",
                        "user_id": user_id,
                        "count": count,
                    }
                )
            history_sources[date_str] = "trend_daily"
        elif date_str in history_sources and user_fields:
            issues.append(
                {
                    "severity": "warning",
                    "date": date_str,
                    "reason": "同日存在 usage_record 与 trend:daily，身份明细已按 "
                    "usage_record 采纳，trend:daily 仅用于活跃身份与核对",
                }
            )

    # ------------------------------------------------------------------
    # 5. hourly totals (count field only; peak_count is not a peak)
    # ------------------------------------------------------------------
    for key in sorted(scan_keys(client, f"{TREND_HOURLY_PREFIX}*", issues)):
        hour = decode(key).rsplit(":", 1)[-1]
        if len(hour) != 13:
            continue
        raw_count = client.hget(key, "count")
        if raw_count is None:
            continue
        try:
            count = int(decode(raw_count))
        except ValueError:
            issues.append(
                {
                    "severity": "warning",
                    "key": decode(key),
                    "reason": "hourly count 字段非整数，已跳过",
                }
            )
            continue
        hourly_rows.append({"hour": hour, "count": count})

    # ------------------------------------------------------------------
    # 6. usage_stats cross-check (totals only; never inverted into quota)
    # ------------------------------------------------------------------
    for key in sorted(scan_keys(client, f"{USAGE_STATS_PREFIX}*:global", issues)):
        date_str = decode(key).split(":")[2]
        if not _is_date(date_str):
            continue
        raw_total = client.hget(key, "total_requests")
        if raw_total is None:
            continue
        try:
            reported = int(decode(raw_total))
        except ValueError:
            continue
        actual = sum(row["count"] for row in usage_rows if row["cycle"] == date_str)
        if actual != reported and date_str in history_sources:
            issues.append(
                {
                    "severity": "warning",
                    "date": date_str,
                    "reason": f"日总量核对不一致：usage_stats={reported}，"
                    f"导入明细合计={actual}（以明细为准）",
                }
            )

    stale = [
        row
        for row in usage_rows
        if abs(days_ago(row["cycle"], now)) > args.max_history_days
    ]
    if stale:
        issues.append(
            {
                "severity": "warning",
                "reason": f"{len(stale)} 条历史记录超过 {args.max_history_days} 天，已包含但建议审阅",
            }
        )

    payload = {
        "format": SNAPSHOT_FORMAT,
        "version": SNAPSHOT_VERSION,
        "snapshot_id": f"exp-{uuid.uuid4().hex[:12]}",
        "created_at": now.isoformat(timespec="seconds"),
        "source": {
            "kind": "redis_export",
            "host_hint": f"{args.redis_host}:{args.redis_port}/db{args.redis_db}",
            "exported_at": now.isoformat(timespec="seconds"),
            "reset_time": args.reset_time,
            "cycle": cycle,
        },
        "cycle_hint": cycle,
        "history_sources": history_sources,
        "quota": quota_rows,
        "usage_daily": usage_rows,
        "usage_hourly": hourly_rows,
        "identities": identity_rows,
        "issues": issues,
    }
    payload["digest"] = compute_digest(payload)

    output_path = Path(args.output)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    blockers = [i for i in issues if i.get("severity") == "blocker"]
    print(f"快照已写入: {output_path}")
    print(f"  额度桶 {len(quota_rows)} 条（当前周期 {cycle}）")
    print(
        f"  日用量 {len(usage_rows)} 条, 小时 {len(hourly_rows)} 条, "
        f"身份 {len(identity_rows)} 条"
    )
    print(f"  警告 {len(issues) - len(blockers)} 条, 阻断 {len(blockers)} 条")
    for issue in blockers:
        print(
            f"  [阻断] {issue.get('key', issue.get('date', ''))}: {issue.get('reason')}"
        )
    if blockers:
        print("存在阻断问题：插件将拒绝导入该快照，请先解决后再试。")
    return 0 if not blockers else 1


def days_ago(date_str: str, now: datetime.datetime) -> int:
    delta = now.date() - datetime.date.fromisoformat(date_str)
    return delta.days


def scan_keys(client, pattern: str, issues: list[dict]) -> set[bytes]:
    """Collect unique Redis keys and flag an incomplete scan as blocking.

    Args:
        client: Redis client configured to return raw bytes.
        pattern: Redis glob to match.
        issues: Export issues to include in the snapshot.

    Returns:
        At most MAX_SCAN_KEYS distinct keys.
    """
    keys: set[bytes] = set()
    cursor = 0
    while True:
        cursor, batch = client.scan(cursor=cursor, match=pattern, count=200)
        for key in batch:
            if key in keys:
                continue
            if len(keys) == MAX_SCAN_KEYS:
                issues.append(
                    {
                        "severity": "blocker",
                        "key": pattern,
                        "reason": f"匹配的 Redis 键超过 {MAX_SCAN_KEYS:,} 个，导出不完整",
                    }
                )
                return keys
            keys.add(key)
        if cursor in (0, b"0"):
            break
    return keys


def _is_date(value: str) -> bool:
    if len(value) != 10 or value[4] != "-" or value[7] != "-":
        return False
    try:
        datetime.date.fromisoformat(value)
    except ValueError:
        return False
    return True


def scan_quota(client, pattern: str, cycle: str, rows: list, issues: list) -> None:
    for key in sorted(scan_keys(client, pattern, issues)):
        key_text = decode(key)
        parts = key_text.split(":")
        if len(parts) != 5:
            issues.append(
                {
                    "severity": "blocker",
                    "key": key_text,
                    "reason": "额度键段数异常，影响当期额度，无法安全映射",
                }
            )
            continue
        _, _, date_str, group_seg, user_seg = parts
        if date_str != cycle:
            continue  # expired-cycle keys are ignored, not imported
        raw_value = client.get(key)
        try:
            used = int(decode(raw_value))
        except (ValueError, TypeError):
            issues.append(
                {
                    "severity": "blocker",
                    "key": key_text,
                    "reason": f"额度值非法: {raw_value!r}",
                }
            )
            continue
        if used < 0:
            issues.append(
                {
                    "severity": "blocker",
                    "key": key_text,
                    "reason": f"额度值为负数: {used}",
                }
            )
            continue
        if group_seg == "group":
            rows.append(
                {
                    "cycle": cycle,
                    "scope": "shared",
                    "window_id": "",
                    "group_id": user_seg,
                    "user_id": "",
                    "used": used,
                }
            )
        else:
            scope, group_id, user_id = map_scope(group_seg, user_seg)
            rows.append(
                {
                    "cycle": cycle,
                    "scope": scope,
                    "window_id": "",
                    "group_id": group_id,
                    "user_id": user_id,
                    "used": used,
                }
            )


def scan_windows(
    client,
    pattern: str,
    cycle: str,
    sidecar_map: dict,
    order_map: dict[int, str],
    rows: list,
    issues: list,
) -> None:
    for key in sorted(scan_keys(client, pattern, issues)):
        key_text = decode(key)
        parts = key_text.split(":")
        if len(parts) != 6:
            issues.append(
                {
                    "severity": "blocker",
                    "key": key_text,
                    "reason": "时段键段数异常，影响当期额度，无法安全映射",
                }
            )
            continue
        _, _, date_str, window_seg, group_seg, user_seg = parts
        if date_str != cycle:
            continue
        if window_seg.startswith("v2_"):
            window_id = window_seg
        else:
            window_id = sidecar_map.get(window_seg) or order_map.get(
                int(window_seg) if window_seg.isdigit() else -1, ""
            )
            if not window_id:
                issues.append(
                    {
                        "severity": "blocker",
                        "key": key_text,
                        "reason": (
                            f"旧时段索引 {window_seg} 无法映射（sidecar 缺失且未提供 "
                            "--window-order），拒绝猜测"
                        ),
                    }
                )
                continue
        raw_value = client.get(key)
        try:
            used = int(decode(raw_value))
        except (ValueError, TypeError):
            issues.append(
                {
                    "severity": "blocker",
                    "key": key_text,
                    "reason": f"时段计数非法: {raw_value!r}",
                }
            )
            continue
        if used < 0:
            issues.append(
                {
                    "severity": "blocker",
                    "key": key_text,
                    "reason": f"时段计数为负数: {used}",
                }
            )
            continue
        if user_seg == "None":
            if group_seg == "private_chat" or not group_seg:
                issues.append(
                    {
                        "severity": "blocker",
                        "key": key_text,
                        "reason": "时段共享桶缺少有效群组 ID，无法安全映射",
                    }
                )
                continue
            scope, group_id, user_id = "shared", group_seg, ""
        else:
            scope, group_id, user_id = map_scope(group_seg, user_seg)
        rows.append(
            {
                "cycle": cycle,
                "scope": scope,
                "window_id": window_id,
                "group_id": group_id,
                "user_id": user_id,
                "used": used,
            }
        )


def compute_digest(payload: dict) -> str:
    rows = {
        key: payload.get(key)
        for key in ("quota", "usage_daily", "usage_hourly", "identities")
    }
    canonical = json.dumps(rows, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


if __name__ == "__main__":
    sys.exit(main())

"""Plugin Page Web API: fixed routes + instance-agnostic dispatcher.

The host keeps ``register_web_api`` entries after unload and replaces same
route+method bindings silently, so the plugin registers **fixed routes once**
with handlers that never capture an instance. Every request resolves the
current active instance through the public
``Context.get_registered_star("daily_limit")``; unavailable instances get an
explicit 503, never stale data (refactor plan 5).

Auth is the host's job (Dashboard session or plugin-scope token); handlers
only re-check activation/readiness. Reads are bounded queries; the single
write endpoint ``POST /config`` funnels every mutation through
:mod:`core.actions` (whitelist validation + audit log) and the plugin's one
config-edit path shared with chat commands.
"""

from __future__ import annotations

import datetime

from astrbot.api.web import error_response, json_response, request  # type: ignore

PLUGIN_NAME = "daily_limit"

# endpoint -> HTTP methods; absent entries default to GET-only.
PAGE_METHODS: dict[str, list[str]] = {
    "config": ["POST"],
}

_PAGE_ENDPOINTS = (
    "overview",
    "users",
    "groups",
    "trends",
    "export",
    "settings",
    "config",
)

VALID_TREND_RANGES = (7, 28, 90)


def register_page_routes(context) -> None:
    """Register one fixed route per endpoint on the shared ``Context``."""
    for endpoint in _PAGE_ENDPOINTS:
        context.register_web_api(
            f"/{PLUGIN_NAME}/{endpoint}",
            _make_dispatcher(context, endpoint),
            PAGE_METHODS.get(endpoint, ["GET"]),
            f"DailyLimit page API: {endpoint}",
        )


def _make_dispatcher(context, endpoint: str):
    """Build an instance-free handler for one endpoint."""

    async def handler():
        star = context.get_registered_star(PLUGIN_NAME)
        plugin = getattr(star, "star_cls", None) if star is not None else None
        if star is None or not getattr(star, "activated", False) or plugin is None:
            return error_response("插件未启用", status_code=503)
        if not getattr(plugin, "ready", False):
            return error_response("插件未就绪", status_code=503)
        return await plugin.handle_page_request(endpoint)

    return handler


def _query_get(name: str, default: str) -> str:
    try:
        return str(request.query.get(name, default))
    except Exception:  # noqa: BLE001 - malformed query falls back
        return default


def parse_paging() -> tuple[int, int, str, str]:
    """Parse bounded paging/filter params: page, page_size, scope, group."""
    try:
        page = int(_query_get("page", "1"))
    except ValueError:
        page = 1
    page = max(1, page)
    try:
        page_size = int(_query_get("page_size", "20"))
    except ValueError:
        page_size = 20
    page_size = max(1, min(page_size, 100))
    scope = _query_get("scope", "").strip().lower()
    if scope not in ("", "shared", "individual", "private"):
        scope = ""
    group = _query_get("group", "").strip()
    return page, page_size, scope, group


def parse_days() -> int:
    """Parse the trend range; only 7/28/90 are offered (labelled legacy
    views over one dataset, not three counters)."""
    try:
        days = int(_query_get("days", "28"))
    except ValueError:
        return 28
    return days if days in VALID_TREND_RANGES else 28


def paginate(rows: list[dict], page: int, page_size: int) -> dict:
    """Slice rows into one page with stable ordering guaranteed by caller."""
    total = len(rows)
    start = (page - 1) * page_size
    return {
        "rows": rows[start : start + page_size],
        "total": total,
        "page": page,
        "page_size": page_size,
        "pages": max(1, (total + page_size - 1) // page_size),
    }


async def dispatch_page_request(plugin, endpoint: str):
    """Route a request to the live plugin's data. Errors are generic."""
    if endpoint not in _PAGE_ENDPOINTS:
        return error_response("未知接口", status_code=404)
    try:
        if endpoint == "overview":
            data = await page_overview(plugin)
        elif endpoint == "users":
            data = await page_users(plugin)
        elif endpoint == "groups":
            data = await page_groups(plugin)
        elif endpoint == "trends":
            data = await page_trends(plugin)
        elif endpoint == "export":
            data = await page_export(plugin)
        elif endpoint == "config":
            return await dispatch_config_action(plugin)
        else:
            data = await page_settings(plugin)
    except Exception:  # noqa: BLE001 - never leak internals to the page
        from astrbot.api import logger  # type: ignore

        logger.warning(f"Page API {endpoint} 查询失败", exc_info=True)
        return error_response("查询失败，请稍后重试", status_code=500)
    return json_response(data)


async def dispatch_config_action(plugin):
    """POST /config: one audited mutation through core.actions."""
    try:
        payload = await request.json(default={})
    except Exception:  # noqa: BLE001 - malformed body falls back to empty
        payload = {}
    username = str(getattr(request, "username", "") or "unknown")
    ok, message = await plugin.actions.dispatch(payload, username)
    if not ok:
        return error_response(message, status_code=400)
    return json_response({"ok": True, "message": message})


def _sort_bucket_rows(rows: list[dict]) -> list[dict]:
    """Sort by used desc, then IDs as strings (never numeric casts)."""
    return sorted(
        rows,
        key=lambda row: (
            -row["used"],
            row["group_id"],
            row["user_id"],
            row["window_id"],
        ),
    )


async def page_overview(plugin) -> dict:
    """Overview: cycle, next reset, quota vs usage, storage/migration state."""
    rules = plugin.rules
    stats = plugin.stats
    now = datetime.datetime.now()
    cycle = rules.clock.cycle_date(now)
    data = await stats.overview(cycle, plugin.migration_state)
    data["next_reset"] = rules.clock.next_reset(now).strftime("%Y-%m-%d %H:%M")
    data["plugin_version"] = plugin.plugin_version
    data["ready"] = plugin.ready
    return data


async def page_users(plugin) -> dict:
    """User-visible buckets: private + individual rows of the cycle."""
    page, page_size, scope, group = parse_paging()
    now = datetime.datetime.now()
    cycle = plugin.rules.clock.cycle_date(now)
    rows = await plugin.stats.bucket_rows(cycle)
    wanted = {"private", "individual"}
    if scope:
        wanted = {scope} if scope in wanted else set()
    rows = [
        row
        for row in rows
        if row["scope"] in wanted and (not group or row["group_id"] == group)
    ]
    result = paginate(_sort_bucket_rows(rows), page, page_size)
    result["cycle"] = cycle
    return result


async def page_groups(plugin) -> dict:
    """Group rows: shared buckets of the cycle plus configured modes."""
    page, page_size, scope, group = parse_paging()
    now = datetime.datetime.now()
    rows = await plugin.stats.bucket_rows(plugin.rules.clock.cycle_date(now))
    group_rows = [row for row in rows if row["scope"] == "shared"]
    if scope and scope != "shared":
        group_rows = []
    if group:
        group_rows = [row for row in group_rows if row["group_id"] == group]
    result = paginate(_sort_bucket_rows(group_rows), page, page_size)
    result["cycle"] = plugin.rules.clock.cycle_date(now)
    result["modes"] = dict(plugin.rules.group_modes)
    return result


async def page_trends(plugin) -> dict:
    """Daily series for one labelled range (7/28/90)."""
    days = parse_days()
    rows = await plugin.stats.daily_trend(days, datetime.datetime.now())
    return {
        "days": days,
        "note": f"最近 {days} 天的日请求数与去重活跃数（同一数据集的视野）",
        "rows": rows,
    }


async def page_export(plugin) -> dict:
    """CSV text of the daily trend for client-side download."""
    days = parse_days()
    rows = await plugin.stats.daily_trend(days, datetime.datetime.now())
    return {
        "filename": f"dailylimit-trend-{days}d.csv",
        "csv": plugin.stats.render_csv(rows),
    }


async def page_settings(plugin) -> dict:
    """Editable settings payload: whitelisted fields, parsed rules and the
    recent audit trail. Secrets, paths and the full config stay excluded."""
    rules = plugin.rules
    from .actions import FIELD_SECTION, FIELD_SPECS, LIST_KEYS, PRESETS

    limits_config = plugin.config.get("limits", {})
    security_config = plugin.config.get("security", {})
    effective_defaults = {
        "default_daily_limit": rules.default_daily_limit,
        "stats_retention_days": plugin._retention_days(),
        "daily_reset_time": rules.clock.reset_time_text,
        "usage_tip": rules.display.usage_tip,
        "show_remaining_count": rules.display.show_remaining_count,
        "show_progress_bar": rules.display.show_progress_bar,
        "allow_normal_users_check_limit": bool(
            limits_config.get("allow_normal_users_check_limit", True)
        ),
        "anti_abuse_enabled": rules.security.anti_abuse_enabled,
        "admin_notification_enabled": rules.security.admin_notification_enabled,
        "rapid_request_threshold": rules.security.rapid_request_threshold,
        "rapid_request_window": rules.security.rapid_request_window,
        "consecutive_request_threshold": rules.security.consecutive_request_threshold,
        "consecutive_request_window": rules.security.consecutive_request_window,
        "auto_block_duration": rules.security.auto_block_duration,
        "notification_cooldown": rules.security.notification_cooldown,
    }
    fields = {}
    for key in FIELD_SPECS:
        section = limits_config if FIELD_SECTION[key] == "limits" else security_config
        value = section.get(key) if isinstance(section, dict) else None
        if value is None or key == "daily_reset_time":
            value = effective_defaults[key]
        fields[key] = value
    try:
        audit = await plugin.store.recent_audit(20)
    except Exception:  # noqa: BLE001 - settings must render even without audit
        audit = []
    return {
        # legacy read-only summary keys (kept for compatibility)
        "default_daily_limit": rules.default_daily_limit,
        "reset_time": rules.clock.reset_time_text,
        "exempt_users_count": len(rules.exempt_users),
        "priority_users_count": len(rules.priority_users),
        "user_limits_count": len(rules.user_limits),
        "group_limits_count": len(rules.group_limits),
        "group_modes": dict(rules.group_modes),
        "time_windows": [w.as_dict() for w in rules.time_windows],
        "skip_patterns": list(rules.skip_patterns),
        "anti_abuse_enabled": rules.security.anti_abuse_enabled,
        "migration_state": plugin.migration_state,
        "warnings": list(rules.warnings),
        # editable payload
        "fields": fields,
        "field_specs": {
            key: {
                "label": spec["label"],
                "type": spec["type"],
                **({k: spec[k] for k in ("min", "max") if k in spec}),
            }
            for key, spec in FIELD_SPECS.items()
        },
        "exempt_users": list(rules.exempt_users),
        "priority_users": list(rules.priority_users),
        "user_limits": dict(rules.user_limits),
        "group_limits": dict(rules.group_limits),
        "list_keys": list(LIST_KEYS.keys()),
        "presets": PRESETS,
        "recent_audit": audit,
        "config_hint": "模板与高级项请在框架插件配置页编辑；本页修改即时生效并审计。",
    }

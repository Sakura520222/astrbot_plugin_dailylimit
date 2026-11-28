"""Config write actions shared by the Page and chat commands.

Every mutation goes through the plugin's single config-edit path (candidate
validation → save → atomic snapshot publish), so the Page and commands can
never diverge. The Page dispatcher feeds untrusted JSON here; this module is
the security boundary:

- Actions are a fixed whitelist; unknown actions and keys are rejected.
- Values are typed, range-checked and charset-checked server-side (IDs must
  never contain ``:`` — it would corrupt the ``ID:count`` line format).
- Every dispatch attempt is written to the store's audit log with the
  Dashboard username (auth itself remains the host's job).
"""

from __future__ import annotations

import json
import re
from collections.abc import Awaitable, Callable
from typing import Any

from .cycles import parse_reset_time
from .rules import TimeWindow

_ID_RE = re.compile(r"^[A-Za-z0-9_@#.\-]{1,32}$")

# Scalar fields the Page may set directly: validator + human label.
FIELD_SPECS: dict[str, dict[str, Any]] = {
    "default_daily_limit": {
        "label": "默认每日限制",
        "type": "int",
        "min": 0,
        "max": 1_000_000,
    },
    "stats_retention_days": {
        "label": "统计保留天数",
        "type": "int",
        "min": 1,
        "max": 365,
    },
    "rapid_request_threshold": {
        "label": "快速请求阈值",
        "type": "int",
        "min": 1,
        "max": 1000,
    },
    "rapid_request_window": {
        "label": "快速请求窗口(秒)",
        "type": "int",
        "min": 1,
        "max": 3600,
    },
    "consecutive_request_threshold": {
        "label": "连续请求阈值",
        "type": "int",
        "min": 1,
        "max": 1000,
    },
    "consecutive_request_window": {
        "label": "连续请求窗口(秒)",
        "type": "int",
        "min": 1,
        "max": 3600,
    },
    "auto_block_duration": {
        "label": "自动限制时长(秒)",
        "type": "int",
        "min": 1,
        "max": 7 * 86400,
    },
    "notification_cooldown": {
        "label": "通知冷却(秒)",
        "type": "int",
        "min": 0,
        "max": 86400,
    },
    "daily_reset_time": {"label": "每日重置时间", "type": "reset_time"},
    "usage_tip": {"label": "使用提示文本", "type": "text", "max": 200},
    "show_remaining_count": {"label": "显示剩余次数", "type": "bool"},
    "show_progress_bar": {"label": "显示进度条", "type": "bool"},
    "allow_normal_users_check_limit": {
        "label": "允许普通用户查询",
        "type": "bool",
    },
    "anti_abuse_enabled": {"label": "启用防刷", "type": "bool"},
    "admin_notification_enabled": {"label": "通知管理员", "type": "bool"},
}

# List keys and the charset their items must satisfy.
LIST_KEYS: dict[str, str | None] = {
    "exempt_users": _ID_RE.pattern,
    "priority_users": _ID_RE.pattern,
    "skip_patterns": None,  # free text prefixes
}

# One-click presets: conservative scalar sets only (never touch lists or
# windows silently). Exposed to the Page via ``GET settings``.
PRESETS: dict[str, dict[str, Any]] = {
    "default": {
        "label": "默认",
        "description": "默认限额 20 次，00:00 重置，关闭防刷",
        "fields": {
            "default_daily_limit": 20,
            "daily_reset_time": "00:00",
            "anti_abuse_enabled": False,
            "auto_block_duration": 300,
        },
    },
    "strict": {
        "label": "严格",
        "description": "限额 10 次，开启防刷，限制时长 600 秒",
        "fields": {
            "default_daily_limit": 10,
            "anti_abuse_enabled": True,
            "rapid_request_threshold": 8,
            "rapid_request_window": 10,
            "consecutive_request_threshold": 4,
            "consecutive_request_window": 30,
            "auto_block_duration": 600,
        },
    },
    "relaxed": {
        "label": "宽松",
        "description": "限额 50 次，关闭防刷",
        "fields": {
            "default_daily_limit": 50,
            "anti_abuse_enabled": False,
            "auto_block_duration": 300,
        },
    },
}

INT_FIELDS = {k for k, v in FIELD_SPECS.items() if v["type"] == "int"}

# Explicit config-section routing: guessing by value type silently writes
# security thresholds into the limits section (and vice versa).
FIELD_SECTION = {
    "default_daily_limit": "limits",
    "stats_retention_days": "limits",
    "daily_reset_time": "limits",
    "usage_tip": "limits",
    "show_remaining_count": "limits",
    "show_progress_bar": "limits",
    "allow_normal_users_check_limit": "limits",
    "anti_abuse_enabled": "security",
    "admin_notification_enabled": "security",
    "rapid_request_threshold": "security",
    "rapid_request_window": "security",
    "consecutive_request_threshold": "security",
    "consecutive_request_window": "security",
    "auto_block_duration": "security",
    "notification_cooldown": "security",
}


def _write_field(config, key: str, value: Any) -> None:
    section = (
        config.setdefault("limits", {})
        if FIELD_SECTION[key] == "limits"
        else config.setdefault("security", {})
    )
    section[key] = value


class ActionError(ValueError):
    """Rejected action; message is safe to show the operator."""


def _require(payload: dict, key: str, types: tuple[type, ...]) -> Any:
    value = payload.get(key)
    if not isinstance(value, types) or isinstance(value, bool) and bool not in types:
        raise ActionError(f"缺少或非法参数: {key}")
    return value


def _clean_id(value: str, label: str) -> str:
    value = value.strip()
    if not _ID_RE.fullmatch(value):
        raise ActionError(
            f"{label} 只能为 1-32 位的字母/数字/._@#-（不能包含冒号或空白）"
        )
    return value


def _validate_field(key: str, value: Any) -> Any:
    spec = FIELD_SPECS.get(key)
    if spec is None:
        raise ActionError(f"不支持直接修改的字段: {key}")
    kind = spec["type"]
    if kind == "int":
        if isinstance(value, bool) or not isinstance(value, int):
            raise ActionError(f"{spec['label']} 必须是整数")
        if not (spec["min"] <= value <= spec["max"]):
            raise ActionError(f"{spec['label']} 需在 {spec['min']}-{spec['max']} 之间")
        return value
    if kind == "bool":
        if not isinstance(value, bool):
            raise ActionError(f"{spec['label']} 必须是 true/false")
        return value
    if kind == "text":
        if not isinstance(value, str):
            raise ActionError(f"{spec['label']} 必须是文本")
        value = value.strip()
        if len(value) > spec["max"]:
            raise ActionError(f"{spec['label']} 最长 {spec['max']} 字")
        return value
    # reset_time
    if parse_reset_time(value) is None or value != parse_reset_time(value).strftime(
        "%H:%M"
    ):
        raise ActionError("重置时间必须为 HH:MM（24小时制，如 06:00）")
    return value


class ConfigActions:
    """Dispatch table for Page-driven config writes."""

    def __init__(self, plugin) -> None:
        self._plugin = plugin
        self._handlers: dict[str, Callable[[dict], Awaitable[tuple[bool, str]]]] = {
            "set_field": self._set_field,
            "add_list_item": self._add_list_item,
            "remove_list_item": self._remove_list_item,
            "set_user_limit": self._set_user_limit,
            "remove_user_limit": self._remove_user_limit,
            "set_group_limit": self._set_group_limit,
            "remove_group_limit": self._remove_group_limit,
            "set_group_mode": self._set_group_mode,
            "add_window": self._add_window,
            "remove_window": self._remove_window,
            "set_window_enabled": self._set_window_enabled,
            "apply_preset": self._apply_preset,
            "migration_fresh": self._migration_fresh,
            "security_unblock": self._security_unblock,
            "reset_quota_user": self._reset_quota_user,
            "reset_quota_group": self._reset_quota_group,
            "reset_quota_all": self._reset_quota_all,
        }

    # ------------------------------------------------------------------
    # dispatch + audit
    # ------------------------------------------------------------------

    async def dispatch(self, payload: Any, username: str) -> tuple[bool, str]:
        """Validate, apply and audit one action. Never raises."""
        action = ""
        ok = False
        safe_username = str(username or "unknown")
        try:
            if not isinstance(payload, dict):
                raise ActionError("请求体必须是 JSON 对象")
            raw_action = payload.get("action")
            if isinstance(raw_action, str):
                action = raw_action[:64]
            if not action or action not in self._handlers:
                raise ActionError("未知操作")
            if not self._plugin.ready:
                raise ActionError("插件未就绪")
            clean_payload = {k: v for k, v in payload.items() if k != "_username"}
            clean_payload["_username"] = safe_username
            ok, message = await self._handlers[action](clean_payload)
            return ok, message
        except ActionError as exc:
            ok, message = False, str(exc)
        except Exception as exc:  # noqa: BLE001 - report, never crash the API
            ok, message = False, f"操作失败：{exc}"
        finally:
            await self._audit(
                action,
                safe_username,
                ok,
                payload if isinstance(payload, dict) else {},
            )
        return ok, message

    async def _audit(self, action: str, username: str, ok: bool, payload: dict) -> None:
        if not action:
            return
        safe_detail = {
            key: value
            for key, value in payload.items()
            if key not in ("action", "_username") and isinstance(key, str)
        }
        try:
            await self._plugin.store.record_audit(
                at=self._now_iso(),
                username=str(username or "unknown")[:64],
                action=action,
                ok=ok,
                detail=json.dumps(safe_detail, ensure_ascii=False)[:500],
            )
        except Exception:  # noqa: BLE001 - audit is best-effort
            from astrbot.api import logger  # type: ignore

            logger.warning("[daily_limit] 写入操作审计失败")

    def _now_iso(self) -> str:
        import datetime

        return datetime.datetime.now().isoformat(timespec="seconds")

    # ------------------------------------------------------------------
    # field / list actions
    # ------------------------------------------------------------------

    async def _set_field(self, payload: dict) -> tuple[bool, str]:
        key = payload.get("key")
        if not isinstance(key, str) or key not in FIELD_SPECS:
            raise ActionError(f"不支持直接修改的字段: {key}")
        value = _validate_field(key, payload.get("value"))
        spec = FIELD_SPECS[key]

        def mutate(config):
            _write_field(config, key, value)

        return await self._plugin._apply_config_edit(
            mutate, f"✅ 已更新 {spec['label']}"
        )

    def _list_mutator(self, key: str, item: str, add: bool):
        def mutate(config):
            limits = config.setdefault("limits", {})
            if key not in limits or limits[key] is None:
                seed = (
                    list(self._plugin.rules.skip_patterns)
                    if key == "skip_patterns"
                    else []
                )
            else:
                seed = limits[key]
            current = [str(entry).strip() for entry in seed if str(entry).strip()]
            if add and item not in current:
                current.append(item)
            elif not add and item in current:
                current.remove(item)
            limits[key] = current

        return mutate

    async def _add_list_item(self, payload: dict) -> tuple[bool, str]:
        key = payload.get("key")
        if key not in LIST_KEYS:
            raise ActionError(f"不支持的列表: {key}")
        raw = payload.get("item")
        if not isinstance(raw, str):
            raise ActionError("缺少列表项")
        item = raw.strip()
        if not item:
            raise ActionError("列表项不能为空")
        pattern = LIST_KEYS[key]
        if pattern is not None:
            item = _clean_id(item, "用户 ID")
        elif len(item) > 32:
            raise ActionError("忽略模式最长 32 字")
        label = {
            "exempt_users": "豁免名单",
            "priority_users": "优先名单",
            "skip_patterns": "忽略模式",
        }[key]
        return await self._plugin._apply_config_edit(
            self._list_mutator(key, item, True), f"✅ 已将 {item} 加入{label}"
        )

    async def _remove_list_item(self, payload: dict) -> tuple[bool, str]:
        key = payload.get("key")
        if key not in LIST_KEYS:
            raise ActionError(f"不支持的列表: {key}")
        raw = payload.get("item")
        if not isinstance(raw, str):
            raise ActionError("缺少列表项")
        item = raw.strip()
        label = {
            "exempt_users": "豁免名单",
            "priority_users": "优先名单",
            "skip_patterns": "忽略模式",
        }[key]
        return await self._plugin._apply_config_edit(
            self._list_mutator(key, item, False), f"✅ 已将 {item} 移出{label}"
        )

    # ------------------------------------------------------------------
    # per-entity limit / mode rules
    # ------------------------------------------------------------------

    async def _set_user_limit(self, payload: dict) -> tuple[bool, str]:
        user_id = _clean_id(str(payload.get("user_id", "")), "用户 ID")
        limit = _require(payload, "limit", (int,))
        if isinstance(limit, bool) or not (0 <= limit <= 1_000_000):
            raise ActionError("限制次数需在 0-1000000 之间")

        def mutate(config):
            from .rules import parse_id_limit_lines, serialize_id_limit_lines

            limits_cfg = config.setdefault("limits", {})
            limits, _ = parse_id_limit_lines(
                limits_cfg.get("user_limits", ""), "用户限制"
            )
            limits[user_id] = int(limit)
            limits_cfg["user_limits"] = serialize_id_limit_lines(limits)

        return await self._plugin._apply_config_edit(
            mutate, f"✅ 已设置用户 {user_id} 的限额为 {limit} 次"
        )

    async def _remove_user_limit(self, payload: dict) -> tuple[bool, str]:
        user_id = _clean_id(str(payload.get("user_id", "")), "用户 ID")

        def mutate(config):
            from .rules import parse_id_limit_lines, serialize_id_limit_lines

            limits_cfg = config.setdefault("limits", {})
            limits, _ = parse_id_limit_lines(
                limits_cfg.get("user_limits", ""), "用户限制"
            )
            limits.pop(user_id, None)
            limits_cfg["user_limits"] = serialize_id_limit_lines(limits)

        return await self._plugin._apply_config_edit(
            mutate, f"✅ 已移除用户 {user_id} 的专属限额"
        )

    async def _set_group_limit(self, payload: dict) -> tuple[bool, str]:
        group_id = _clean_id(str(payload.get("group_id", "")), "群组 ID")
        limit = _require(payload, "limit", (int,))
        if isinstance(limit, bool) or not (0 <= limit <= 1_000_000):
            raise ActionError("限制次数需在 0-1000000 之间")

        def mutate(config):
            from .rules import parse_id_limit_lines, serialize_id_limit_lines

            limits_cfg = config.setdefault("limits", {})
            limits, _ = parse_id_limit_lines(
                limits_cfg.get("group_limits", ""), "群组限制"
            )
            limits[group_id] = int(limit)
            limits_cfg["group_limits"] = serialize_id_limit_lines(limits)

        return await self._plugin._apply_config_edit(
            mutate, f"✅ 已设置群组 {group_id} 的限额为 {limit} 次"
        )

    async def _remove_group_limit(self, payload: dict) -> tuple[bool, str]:
        group_id = _clean_id(str(payload.get("group_id", "")), "群组 ID")

        def mutate(config):
            from .rules import parse_id_limit_lines, serialize_id_limit_lines

            limits_cfg = config.setdefault("limits", {})
            limits, _ = parse_id_limit_lines(
                limits_cfg.get("group_limits", ""), "群组限制"
            )
            limits.pop(group_id, None)
            limits_cfg["group_limits"] = serialize_id_limit_lines(limits)

        return await self._plugin._apply_config_edit(
            mutate, f"✅ 已移除群组 {group_id} 的专属限额"
        )

    async def _set_group_mode(self, payload: dict) -> tuple[bool, str]:
        group_id = _clean_id(str(payload.get("group_id", "")), "群组 ID")
        mode = payload.get("mode")
        if mode not in ("shared", "individual"):
            raise ActionError("模式必须是 shared 或 individual")

        def mutate(config):
            from .rules import parse_group_mode_lines, serialize_group_mode_lines

            limits_cfg = config.setdefault("limits", {})
            modes, _ = parse_group_mode_lines(limits_cfg.get("group_mode_settings", ""))
            modes[group_id] = mode
            limits_cfg["group_mode_settings"] = serialize_group_mode_lines(modes)

        text = "共享" if mode == "shared" else "独立"
        return await self._plugin._apply_config_edit(
            mutate, f"✅ 群组 {group_id} 已设为{text}模式"
        )

    # ------------------------------------------------------------------
    # time windows
    # ------------------------------------------------------------------

    async def _add_window(self, payload: dict) -> tuple[bool, str]:
        start = payload.get("start_time")
        end = payload.get("end_time")
        limit = _require(payload, "limit", (int,))
        for label, value in (("开始时间", start), ("结束时间", end)):
            if parse_reset_time(value) is None or value != parse_reset_time(
                value
            ).strftime("%H:%M"):
                raise ActionError(f"{label}必须为 HH:MM（如 09:00）")
        if isinstance(limit, bool) or not (1 <= limit <= 1_000_000):
            raise ActionError("时段限制次数需在 1-1000000 之间")

        def mutate(config):
            from .rules import parse_time_window_lines, serialize_time_window_lines

            limits_cfg = config.setdefault("limits", {})
            windows, _ = parse_time_window_lines(
                limits_cfg.get("time_period_limits", "")
            )
            windows.append(TimeWindow(start_time=start, end_time=end, limit=limit))
            limits_cfg["time_period_limits"] = serialize_time_window_lines(windows)

        return await self._plugin._apply_config_edit(
            mutate, f"✅ 已添加时段 {start}-{end}（{limit} 次）"
        )

    def _window_index(self, payload: dict, windows: list) -> int:
        index = payload.get("index")
        if isinstance(index, bool) or not isinstance(index, int):
            raise ActionError("缺少有效的 index")
        if not windows:
            raise ActionError("索引无效：当前没有配置任何时间段")
        if not (1 <= index <= len(windows)):
            raise ActionError(f"索引无效，请使用 1-{len(windows)} 之间的数字")
        return index - 1

    async def _remove_window(self, payload: dict) -> tuple[bool, str]:
        from .rules import parse_time_window_lines, serialize_time_window_lines

        removed_label: list[str] = []

        def mutate(config):
            limits_cfg = config.setdefault("limits", {})
            windows, _ = parse_time_window_lines(
                limits_cfg.get("time_period_limits", "")
            )
            position = self._window_index(payload, windows)
            window = windows.pop(position)
            removed_label.append(f"{window.start_time}-{window.end_time}")
            limits_cfg["time_period_limits"] = serialize_time_window_lines(windows)

        ok, message = await self._plugin._apply_config_edit(mutate, "")
        if not ok:
            return False, message
        return True, f"✅ 已移除时段 {removed_label[0]}"

    async def _set_window_enabled(self, payload: dict) -> tuple[bool, str]:
        from .rules import parse_time_window_lines, serialize_time_window_lines

        enabled = payload.get("enabled")
        if not isinstance(enabled, bool):
            raise ActionError("缺少 enabled 布尔值")
        target_label: list[str] = []

        def mutate(config):
            limits_cfg = config.setdefault("limits", {})
            windows, _ = parse_time_window_lines(
                limits_cfg.get("time_period_limits", "")
            )
            position = self._window_index(payload, windows)
            window = windows[position]
            target_label.append(f"{window.start_time}-{window.end_time}")
            windows[position] = TimeWindow(
                window.start_time, window.end_time, window.limit, enabled
            )
            limits_cfg["time_period_limits"] = serialize_time_window_lines(windows)

        verb = "启用" if enabled else "禁用"
        ok, message = await self._plugin._apply_config_edit(mutate, "")
        if not ok:
            return False, message
        return True, f"✅ 已{verb}时段 {target_label[0]}"

    # ------------------------------------------------------------------
    # presets and quick ops
    # ------------------------------------------------------------------

    async def _apply_preset(self, payload: dict) -> tuple[bool, str]:
        preset = payload.get("preset")
        if preset not in PRESETS:
            raise ActionError("未知预设")
        fields = PRESETS[preset]["fields"]
        label = PRESETS[preset]["label"]

        def mutate(config):
            for key, value in fields.items():
                _write_field(config, key, value)

        return await self._plugin._apply_config_edit(
            mutate, f"✅ 已应用「{label}」预设（{PRESETS[preset]['description']}）"
        )

    async def _migration_fresh(self, payload: dict) -> tuple[bool, str]:
        from . import migration as migration_mod

        if self._plugin.migration_state == migration_mod.STATE_IMPORTED:
            raise ActionError("当前已完成历史快照导入，不可覆盖为全新开始状态")
        await migration_mod.confirm_fresh_start(
            self._plugin.store,
            str(payload.get("_username", "page")),
            self._now_iso(),
        )
        self._plugin.migration_state = migration_mod.STATE_FRESH
        return True, "✅ 已确认全新开始（操作已审计）"

    async def _security_unblock(self, payload: dict) -> tuple[bool, str]:
        user_id = _clean_id(str(payload.get("user_id", "")), "用户 ID")
        removed = await self._plugin.guard.unblock(user_id)
        if removed:
            return True, f"✅ 已解除用户 {user_id} 的限制"
        return True, f"用户 {user_id} 当前没有生效限制"

    async def _reset_quota_user(self, payload: dict) -> tuple[bool, str]:
        user_id = _clean_id(str(payload.get("user_id", "")), "用户 ID")
        import datetime

        cycle = self._plugin.rules.clock.cycle_date(datetime.datetime.now())
        deleted = await self._plugin.store.reset_user_day(cycle, user_id)
        if deleted == 0:
            return True, f"用户 {user_id} 当期没有额度记录需要重置"
        return True, f"✅ 已重置用户 {user_id} 的当期额度（{deleted} 条）"

    async def _reset_quota_group(self, payload: dict) -> tuple[bool, str]:
        group_id = _clean_id(str(payload.get("group_id", "")), "群组 ID")
        import datetime

        cycle = self._plugin.rules.clock.cycle_date(datetime.datetime.now())
        shared, members = await self._plugin.store.reset_group_day(cycle, group_id)
        total = shared + members
        if total == 0:
            return True, f"群组 {group_id} 当期没有额度记录需要重置"
        return True, (
            f"✅ 已重置群组 {group_id} 的当期额度（共享 {shared}，成员 {members}）"
        )

    async def _reset_quota_all(self, payload: dict) -> tuple[bool, str]:
        import datetime

        cycle = self._plugin.rules.clock.cycle_date(datetime.datetime.now())
        deleted = await self._plugin.store.reset_all_day(cycle)
        if deleted == 0:
            return True, "当期没有额度记录需要重置"
        return True, f"✅ 已重置全部当期额度（{deleted} 条）"

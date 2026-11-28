"""DailyLimit 3.0 — per-user/group LLM quota plugin (native AstrBot Page).

Assembly-only constructor; real work happens in ``initialize()`` (open the
SQLite store, check migration state, publish the rules snapshot). The old
Flask server, Redis client and version poller are gone: storage is local
SQLite under ``data/plugin_data/daily_limit/``, the management UI is the
host-native plugin Page, and updates come from the framework.

Command surface (all management commands are ADMIN — regression for the
``/limit set`` permission gap):

- ``/limit_status``, ``/限制帮助`` — everyone (status gated by config + admin)
- ``/limit`` group: help, set, setgroup, setmode, getmode, exempt, unexempt,
  priority, unpriority, list_*, messages, skip_patterns, resettime,
  security, timeperiod, stats, history, trends, trends_api, analytics, top,
  status, reset, migration, domain, checkupdate, version
"""

from __future__ import annotations

import asyncio
import copy
import datetime
import json
import time
from pathlib import Path

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import (
    AstrMessageEvent,
    MessageChain,
    MessageEventResult,
    filter,
)
from astrbot.api.event.filter import PermissionType
from astrbot.api.platform import MessageType
from astrbot.api.provider import ProviderRequest
from astrbot.api.star import Context, Star, StarTools

from .core import migration as migration_mod
from .core import page as page_mod
from .core import render
from .core.actions import ActionError, ConfigActions
from .core.cycles import parse_reset_time
from .core.notify import (
    NotificationThrottle,
    build_block_notice,
    notify_admins,
)
from .core.quota import EXCEEDED, QuotaService
from .core.rules import (
    RulesSnapshot,
    TimeWindow,
    build_rules_snapshot,
    parse_group_mode_lines,
    parse_id_limit_lines,
    parse_time_window_lines,
    serialize_group_mode_lines,
    serialize_id_limit_lines,
    serialize_time_window_lines,
)
from .core.security import AbuseGuard
from .core.stats import QueryError, StatsService
from .core.storage import StorageError, Store

PLUGIN_NAME = "daily_limit"
PAGE_HINT = "WebUI → 插件页（/plugin-view/daily_limit/dashboard）"
REMAINDER_ALERTS = (1, 3, 5)
_PAGE_LEASE_TIMEOUT = 5.0


class DailyLimitPlugin(Star):
    """限制群组成员每日调用大模型的次数（3.0 原生版）。"""

    def __init__(self, context: Context, config: AstrBotConfig) -> None:
        super().__init__(context)
        self.context = context
        self.config = config

        # The host loads metadata before construction; the version is part of
        # the plugin identity and must be present.
        metadata = next(
            (
                item
                for item in context.get_all_stars()
                if item.module_path == self.__class__.__module__
            ),
            None,
        )
        if metadata is None or not metadata.version:
            raise ValueError("Installed plugin metadata must include a version")
        self.plugin_version = f"v{metadata.version.removeprefix('v')}"

        # Assembly only: no I/O, no threads, no network here.
        self._rules: RulesSnapshot = build_rules_snapshot(
            config.get("limits", {}), config.get("security", {})
        )
        self.store = Store(self._resolve_data_dir() / "dailylimit.sqlite3")
        self.quota = QuotaService(self.store)
        self.guard = AbuseGuard(self.store)
        self.stats = StatsService(store=self.store, rules=self._rules)
        self.actions = ConfigActions(self)
        self._notice_throttle = NotificationThrottle()
        self._exceed_throttle = NotificationThrottle()
        self._edit_lock = asyncio.Lock()
        self._maintenance_task: asyncio.Task | None = None
        self._page_leases = 0
        self._leases_drained = asyncio.Event()
        self._leases_drained.set()
        self.migration_state = migration_mod.STATE_PENDING
        self.ready = False

        # Fixed Page routes bind to the shared Context, never to this
        # instance; the dispatcher resolves the live instance per request.
        page_mod.register_page_routes(context)

    # ------------------------------------------------------------------
    # lifecycle
    # ------------------------------------------------------------------

    def _resolve_data_dir(self) -> Path:
        """Plugin data dir under the framework-managed ``plugin_data`` root."""
        data_dir = Path(StarTools.get_data_dir(PLUGIN_NAME))
        data_dir.mkdir(parents=True, exist_ok=True)
        return data_dir

    async def initialize(self) -> None:
        """Open storage and publish rules; failures leave the plugin not
        ready (fail closed) with partial resources closed."""
        self._publish_rules()
        try:
            await self.store.open()
            self.migration_state = await migration_mod.migration_state(self.store)
            await self.store.cleanup_expired_blocks(time.time())
        except Exception as exc:  # noqa: BLE001 - init must not raise half-open
            logger.error(f"[daily_limit] 初始化失败: {exc}")
            await self.store.close()
            self.ready = False
            return
        self.ready = True
        self._maintenance_task = asyncio.create_task(
            self._maintenance_loop(), name="daily_limit_maintenance"
        )
        logger.info(
            f"[daily_limit] {self.plugin_version} 已就绪 "
            f"(迁移状态: {self.migration_state}; "
            f"规则警告 {len(self._rules.warnings)} 条)"
        )

    async def terminate(self) -> None:
        """Revoke readiness first, then close resources with a bound."""
        self.ready = False
        if self._maintenance_task is not None:
            self._maintenance_task.cancel()
            try:
                await self._maintenance_task
            except asyncio.CancelledError:
                pass
            self._maintenance_task = None
        # Drain in-flight Page requests without waiting forever: a held
        # lease keeps the store open only up to the timeout.
        try:
            await asyncio.wait_for(
                self._leases_drained.wait(), timeout=_PAGE_LEASE_TIMEOUT
            )
        except asyncio.TimeoutError:
            logger.warning("[daily_limit] Page 请求未在期限内结束，强制关闭存储")
        await self.store.close()
        logger.info("[daily_limit] 插件已终止")

    async def _maintenance_loop(self) -> None:
        """Batch cleanup of expired blocks and stale buckets/history."""
        while self.ready:
            try:
                await self.store.cleanup_expired_blocks(time.time())
                if self.migration_state != migration_mod.STATE_PENDING:
                    now = datetime.datetime.now()
                    keep_cycles = self.stats.cycle_list(
                        self._retention_days(), now, max_days=365
                    )
                    current_cycle = self._rules.clock.cycle_date(now)
                    if current_cycle not in keep_cycles:
                        keep_cycles.append(current_cycle)
                    keep_hourly_dates = list(
                        dict.fromkeys([*keep_cycles, now.date().strftime("%Y-%m-%d")])
                    )
                    await self.store.cleanup_quota_buckets(keep_cycles)
                    await self.store.cleanup_usage_history(
                        keep_cycles, keep_hourly_dates=keep_hourly_dates
                    )
                await self.store.prune_audit(500)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - maintenance is best-effort
                logger.warning(f"[daily_limit] 维护清理失败: {exc}")
            await asyncio.sleep(6 * 3600)

    def _retention_days(self) -> int:
        raw = self.config.get("limits", {}).get("stats_retention_days", 30)
        try:
            days = int(raw)
        except (TypeError, ValueError):
            days = 30
        return max(1, min(days, 365))

    # ------------------------------------------------------------------
    # rules snapshot
    # ------------------------------------------------------------------

    def _publish_rules(self) -> None:
        """Rebuild and publish the immutable snapshot from current config."""
        snapshot = build_rules_snapshot(
            self.config.get("limits", {}), self.config.get("security", {})
        )
        self._rules = snapshot
        self.stats.rebind(snapshot)
        for warning in snapshot.warnings:
            logger.warning(f"[daily_limit] 规则解析: {warning}")

    @property
    def rules(self) -> RulesSnapshot:
        return self._rules

    # ------------------------------------------------------------------
    # config editing (commands share one candidate-validate-save-publish path)
    # ------------------------------------------------------------------

    async def _apply_config_edit(self, mutator, success_text: str) -> tuple[bool, str]:
        """Apply one config edit atomically: mutate, revalidate, save,
        publish. On any failure both ``self.config`` and ``self._rules``
        are restored to their previous state.

        Returns:
            ``(ok, message)`` — chat commands render ``message`` either way.
        """
        async with self._edit_lock:
            backup = copy.deepcopy(dict(self.config))
            try:
                mutator(self.config)
                candidate = build_rules_snapshot(
                    self.config.get("limits", {}), self.config.get("security", {})
                )
                self.config.save_config()
            except ActionError as exc:
                self.config.clear()
                self.config.update(backup)
                return False, str(exc)
            except Exception as exc:  # noqa: BLE001 - report, restore old config
                self.config.clear()
                self.config.update(backup)
                logger.error(f"[daily_limit] 配置保存失败: {exc}")
                return False, f"❌ 保存失败，已保留原配置：{exc}"
            self._rules = candidate
            self.stats.rebind(candidate)
            return True, success_text

    # ------------------------------------------------------------------
    # LLM request hook — the core quota path
    # ------------------------------------------------------------------

    @filter.on_llm_request()
    async def on_llm_request(self, event: AstrMessageEvent, req: ProviderRequest):
        """One decision per request: exempt → skip → block → admit.

        Note: an empty ``req.prompt`` (image/attachment messages) no longer
        blocks the event — the framework decides whether media is worth a
        model call; it still counts against quota once admitted.
        """
        if not self.ready:
            event.stop_event()
            return
        rules = self.rules
        now = datetime.datetime.now()
        now_ts = time.time()
        user_id = str(event.get_sender_id())

        if rules.is_exempt(user_id):
            return

        if rules.skip_message(event.message_str):
            # Preserved semantics: intercepted and not counted.
            event.stop_event()
            return

        if self.migration_state == migration_mod.STATE_PENDING:
            event.stop_event()
            await self._safe_send_plain(
                event,
                "📅 每日调用限制插件已升级，但历史额度数据尚未迁移确认。\n"
                "请联系管理员执行 /limit migration status 查看迁移指引；"
                "在完成确认前请求不会被记账放行。",
            )
            return

        group_id = None
        if event.get_message_type() == MessageType.GROUP_MESSAGE:
            group_id = str(event.get_group_id())

        # 1. Persisted block enforcement (independent of the detector).
        try:
            block = await self.guard.active_block(user_id, now_ts)
        except StorageError as exc:
            logger.error(f"[daily_limit] 封禁状态读取失败，拒绝请求: {exc}")
            event.stop_event()
            await self._safe_send_plain(
                event,
                "⚠️ 额度存储暂不可用，本次请求未记账，已按安全策略拒绝。请稍后再试。",
            )
            return
        if block is not None:
            event.stop_event()
            remaining = max(0.0, block.block_until - now_ts)
            await self._send_to_event(
                event,
                user_id,
                render.build_block_notification(
                    rules.security.block_notification_template,
                    event.get_sender_name(),
                    block.reason,
                    rules.security.auto_block_duration,
                    remaining,
                ),
            )
            return

        # 2. Detection (only when enabled; failures never deny).
        if rules.security.anti_abuse_enabled:
            verdict = await self.guard.observe(user_id, rules.security, now_ts)
            if verdict.is_abuse:
                event.stop_event()
                try:
                    block_info = await self.guard.block_user(
                        user_id,
                        verdict.reason,
                        rules.security.auto_block_duration,
                        now_ts,
                    )
                except StorageError as exc:
                    logger.error(f"[daily_limit] 写入封禁状态失败，仍拦截请求: {exc}")
                    await self._safe_send_plain(
                        event,
                        "⚠️ 检测到异常请求，当前存储暂不可用，已按安全策略拒绝本次请求。",
                    )
                    return
                await self._send_to_event(
                    event,
                    user_id,
                    render.build_block_notification(
                        rules.security.block_notification_template,
                        event.get_sender_name(),
                        verdict.reason,
                        block_info.duration,
                        block_info.duration,
                    ),
                )
                await self._notify_abuse(user_id, verdict.reason, block_info, rules)
                return

        # 3. Atomic admit; storage failures fail closed with a clear notice.
        try:
            decision = await self.quota.admit_request(rules, user_id, group_id, now)
        except StorageError as exc:
            logger.error(f"[daily_limit] 记账失败，拒绝请求: {exc}")
            event.stop_event()
            await self._safe_send_plain(
                event,
                "⚠️ 额度存储暂不可用，本次请求未记账，已按安全策略拒绝。请稍后再试。",
            )
            return

        if decision.outcome == EXCEEDED:
            await self._handle_exceeded(event, decision, user_id, group_id, rules)
            return

        if decision.remaining in REMAINDER_ALERTS:
            await self._send_to_event(
                event,
                user_id,
                render.build_reminder_text(
                    decision.in_shared_group, decision.remaining
                ),
            )

    async def _handle_exceeded(
        self,
        event: AstrMessageEvent,
        decision,
        user_id: str,
        group_id: str | None,
        rules: RulesSnapshot,
    ) -> None:
        """Deny with the configured template and a cooldown per target."""
        event.stop_event()
        throttle_key = f"{user_id}_{group_id}" if group_id else f"{user_id}_private"
        cooldown_enabled = rules.display.zero_usage_reminder_enabled
        cooldown = rules.display.zero_usage_reminder_cooldown
        now_ts = time.time()
        if cooldown_enabled and not self._exceed_throttle.ready(
            throttle_key, cooldown, now_ts
        ):
            return

        await self._send_to_event(
            event,
            user_id,
            render.build_exceeded_message(rules, decision, event.get_sender_name()),
        )
        if cooldown_enabled:
            self._exceed_throttle.mark(throttle_key, now_ts)

    async def _safe_send_plain(self, event: AstrMessageEvent, text: str) -> None:
        """Send a plain notice inside a hook without letting send failures escape."""
        try:
            await event.send(MessageChain().message(text))
        except Exception as exc:  # noqa: BLE001 - denial already happened
            logger.warning(f"[daily_limit] 发送提示失败（拦截仍生效）: {exc}")

    async def _send_to_event(
        self, event: AstrMessageEvent, user_id: str, text: str
    ) -> None:
        """Send inside a hook: group messages @mention the user."""
        try:
            if event.get_message_type() == MessageType.GROUP_MESSAGE:
                await event.send(
                    MessageChain().at(event.get_sender_name(), user_id).message(text)
                )
            else:
                await event.send(MessageChain().message(text))
        except Exception as exc:  # noqa: BLE001 - denial already happened
            logger.warning(f"[daily_limit] 发送提示失败（拦截仍生效）: {exc}")

    async def _notify_abuse(
        self, user_id: str, reason: str, block_info, rules: RulesSnapshot
    ) -> None:
        """Admin notice with cooldown over explicit UMOs only."""
        security = rules.security
        if not security.admin_notification_enabled or not security.admin_notify_umos:
            return
        if not self._notice_throttle.ready(
            user_id, security.notification_cooldown, time.time()
        ):
            return
        await notify_admins(
            self.context,
            security.admin_notify_umos,
            build_block_notice(user_id, reason, block_info.duration),
        )
        self._notice_throttle.mark(user_id, time.time())

    # ------------------------------------------------------------------
    # Page API lease
    # ------------------------------------------------------------------

    async def handle_page_request(self, endpoint: str):
        """Serve one Page request while holding a lifecycle lease."""
        self._page_leases += 1
        self._leases_drained.clear()
        try:
            return await page_mod.dispatch_page_request(self, endpoint)
        finally:
            self._page_leases -= 1
            if self._page_leases == 0:
                self._leases_drained.set()

    # ------------------------------------------------------------------
    # user commands
    # ------------------------------------------------------------------

    @filter.command("limit_status")
    async def limit_status(self, event: AstrMessageEvent):
        """查看当前使用状态"""
        if not self.ready:
            event.set_result(MessageEventResult().message("插件尚未就绪，请稍后再试"))
            return
        rules = self.rules
        user_id = str(event.get_sender_id())
        group_id = (
            str(event.get_group_id())
            if event.get_message_type() == MessageType.GROUP_MESSAGE
            else None
        )
        allow_normal = self.config.get("limits", {}).get(
            "allow_normal_users_check_limit", True
        )
        if not allow_normal and not event.is_admin():
            event.set_result(MessageEventResult().message("您没有权限查询使用限制"))
            return
        if self.migration_state == migration_mod.STATE_PENDING:
            event.set_result(
                MessageEventResult().message(
                    "历史额度数据尚未迁移确认，暂无法显示状态。"
                    "管理员可执行 /limit migration status 查看指引。"
                )
            )
            return
        try:
            view = await self.quota.status_view(
                rules, user_id, group_id, datetime.datetime.now()
            )
        except StorageError:
            event.set_result(MessageEventResult().message("存储暂不可用，请稍后再试"))
            return
        event.set_result(
            MessageEventResult().message(render.build_status_message(rules, view))
        )

    @filter.command("限制帮助")
    async def limit_help_all(self, event: AstrMessageEvent):
        """显示本插件所有指令及其帮助信息"""
        event.set_result(
            MessageEventResult().message(
                f"🚀 日调用限制插件 {self.plugin_version} - 指令帮助\n"
                "═════════════════════════\n\n"
                "👤 用户指令（所有人可用）：\n"
                "├── /limit_status - 查看您当前的使用状态和剩余次数\n"
                "└── /限制帮助 - 显示本帮助信息\n\n"
                "👨‍💼 管理指令（/limit help 查看完整管理列表）：\n"
                f"└── 管理界面：{PAGE_HINT}\n"
                "（配置编辑请在 WebUI 的插件配置页进行）\n\n"
                "🎯 优先级规则：豁免 > 时间段 > 优先用户 > 用户专属 > 群组专属 > 默认\n"
                "📊 共享模式按群计数；独立模式按成员计数；私聊按个人计数。"
            )
        )

    # ------------------------------------------------------------------
    # admin command group
    # ------------------------------------------------------------------

    @filter.command_group("limit")
    def limit_command_group(self):
        """限制管理命令组"""

    @filter.permission_type(PermissionType.ADMIN)
    @limit_command_group.command("help")
    async def limit_help(self, event: AstrMessageEvent):
        """显示详细管理帮助信息（仅管理员）"""
        event.set_result(
            MessageEventResult().message(
                "🛠️ 管理指令一览\n"
                "══════════════\n"
                "规则设置：set <用户ID> <次数> | setgroup <次数>\n"
                "  setmode <shared|individual> | getmode\n"
                "名单：exempt/unexempt/priority/unpriority <用户ID>\n"
                "列表：list_user/list_group/list_exempt/list_priority\n"
                "文本规则：skip_patterns list|add|remove|reset\n"
                "  timeperiod list/add/remove/enable/disable/resetperiod\n"
                "  resettime get/set/reset | messages list/set/reset/reset_all\n"
                "统计：stats | history [用户ID] [天数] | trends day|week|month\n"
                "  analytics [日期] | top [数量] | status\n"
                "重置：reset all | reset <用户ID> [period] | reset group <群组ID>\n"
                "防刷：security status/enable/disable/config/blocklist/unblock/stats\n"
                "迁移：migration status/fresh/import <快照路径>\n"
                "其他：version | checkupdate | domain\n\n"
                f"配置编辑页：{PAGE_HINT}"
            )
        )

    @filter.permission_type(PermissionType.ADMIN)
    @limit_command_group.command("set")
    async def limit_set(
        self, event: AstrMessageEvent, user_id: str = None, limit: int = None
    ):
        """设置特定用户的每日限制（仅管理员）"""
        if user_id is None or limit is None:
            event.set_result(
                MessageEventResult().message("用法: /limit set <用户ID> <次数>")
            )
            return
        uid = str(user_id).strip()
        if not uid or ":" in uid or any(c.isspace() for c in uid):
            event.set_result(
                MessageEventResult().message("用户ID格式无效（不能包含冒号或空白）")
            )
            return
        if limit < 0:
            event.set_result(MessageEventResult().message("限制次数必须大于或等于0"))
            return

        def mutate(config):
            limits = self._limits_text_map(config, "user_limits")
            limits[uid] = int(limit)
            config.setdefault("limits", {})["user_limits"] = serialize_id_limit_lines(
                limits
            )

        _ok, message = await self._apply_config_edit(
            mutate, f"✅ 已设置用户 {uid} 的每日调用限制为 {limit} 次"
        )
        event.set_result(MessageEventResult().message(message))

    @filter.permission_type(PermissionType.ADMIN)
    @limit_command_group.command("setgroup")
    async def limit_setgroup(self, event: AstrMessageEvent, limit: int = None):
        """设置当前群组的每日限制（仅管理员）"""
        if event.get_message_type() != MessageType.GROUP_MESSAGE:
            event.set_result(MessageEventResult().message("此命令只能在群聊中使用"))
            return
        if limit is None:
            event.set_result(
                MessageEventResult().message("用法: /limit setgroup <次数>")
            )
            return
        if limit < 0:
            event.set_result(MessageEventResult().message("限制次数必须大于或等于0"))
            return
        group_id = str(event.get_group_id())

        def mutate(config):
            limits = self._limits_text_map(config, "group_limits")
            limits[group_id] = int(limit)
            config.setdefault("limits", {})["group_limits"] = serialize_id_limit_lines(
                limits
            )

        _ok, message = await self._apply_config_edit(
            mutate, f"✅ 已设置当前群组的每日调用限制为 {limit} 次"
        )
        event.set_result(MessageEventResult().message(message))

    @filter.permission_type(PermissionType.ADMIN)
    @limit_command_group.command("setmode")
    async def limit_setmode(self, event: AstrMessageEvent, mode: str = None):
        """设置当前群组的使用模式（仅管理员）"""
        if event.get_message_type() != MessageType.GROUP_MESSAGE:
            event.set_result(MessageEventResult().message("此命令只能在群聊中使用"))
            return
        if mode not in ("shared", "individual"):
            event.set_result(
                MessageEventResult().message(
                    "模式必须是 'shared'（共享）或 'individual'（独立）"
                )
            )
            return
        group_id = str(event.get_group_id())

        def mutate(config):
            modes = self._limits_mode_map(config)
            modes[group_id] = mode
            config.setdefault("limits", {})["group_mode_settings"] = (
                serialize_group_mode_lines(modes)
            )

        text = "共享" if mode == "shared" else "独立"
        _ok, message = await self._apply_config_edit(
            mutate, f"✅ 已设置当前群组的使用模式为 {text} 模式"
        )
        event.set_result(MessageEventResult().message(message))

    @filter.permission_type(PermissionType.ADMIN)
    @limit_command_group.command("getmode")
    async def limit_getmode(self, event: AstrMessageEvent):
        """查看当前群组的使用模式（仅管理员）"""
        if event.get_message_type() != MessageType.GROUP_MESSAGE:
            event.set_result(MessageEventResult().message("此命令只能在群聊中使用"))
            return
        mode = self.rules.group_mode(str(event.get_group_id()))
        text = "共享" if mode == "shared" else "独立"
        event.set_result(
            MessageEventResult().message(f"当前群组的使用模式为 {text} 模式")
        )

    def _limits_text_map(self, config, key: str) -> dict[str, int]:
        parsed, _ = parse_id_limit_lines(
            config.setdefault("limits", {}).get(key, ""), key
        )
        return parsed

    def _limits_mode_map(self, config) -> dict[str, str]:
        parsed, _ = parse_group_mode_lines(
            config.setdefault("limits", {}).get("group_mode_settings", "")
        )
        return parsed

    def _limits_window_list(self, config) -> list[TimeWindow]:
        windows, _ = parse_time_window_lines(
            config.setdefault("limits", {}).get("time_period_limits", "")
        )
        return windows

    # -- exempt / priority ------------------------------------------------

    async def _edit_id_list(self, key: str, user_id: str, add: bool) -> str:
        def mutate(config):
            limits_cfg = config.setdefault("limits", {})
            current = [
                str(item).strip()
                for item in limits_cfg.get(key, [])
                if str(item).strip()
            ]
            if add and user_id not in current:
                current.append(user_id)
            elif not add and user_id in current:
                current.remove(user_id)
            limits_cfg[key] = current

        action = "加入" if add else "移除"
        noun = {
            "exempt_users": "豁免列表",
            "priority_users": "优先级列表",
        }[key]
        return await self._apply_config_edit(
            mutate, f"✅ 已将用户 {user_id} {action}{noun}"
        )

    @filter.permission_type(PermissionType.ADMIN)
    @limit_command_group.command("exempt")
    async def limit_exempt(self, event: AstrMessageEvent, user_id: str = None):
        """将用户加入豁免列表（仅管理员）"""
        if user_id is None:
            event.set_result(
                MessageEventResult().message("用法: /limit exempt <用户ID>")
            )
            return
        _ok, message = await self._edit_id_list("exempt_users", str(user_id), True)
        event.set_result(MessageEventResult().message(message))

    @filter.permission_type(PermissionType.ADMIN)
    @limit_command_group.command("unexempt")
    async def limit_unexempt(self, event: AstrMessageEvent, user_id: str = None):
        """将用户移出豁免列表（仅管理员）"""
        if user_id is None:
            event.set_result(
                MessageEventResult().message("用法: /limit unexempt <用户ID>")
            )
            return
        _ok, message = await self._edit_id_list("exempt_users", str(user_id), False)
        event.set_result(MessageEventResult().message(message))

    @filter.permission_type(PermissionType.ADMIN)
    @limit_command_group.command("priority")
    async def limit_priority(self, event: AstrMessageEvent, user_id: str = None):
        """将用户加入优先级列表（仅管理员）"""
        if user_id is None:
            event.set_result(
                MessageEventResult().message("用法: /limit priority <用户ID>")
            )
            return
        _ok, message = await self._edit_id_list("priority_users", str(user_id), True)
        event.set_result(MessageEventResult().message(message))

    @filter.permission_type(PermissionType.ADMIN)
    @limit_command_group.command("unpriority")
    async def limit_unpriority(self, event: AstrMessageEvent, user_id: str = None):
        """将用户移出优先级列表（仅管理员）"""
        if user_id is None:
            event.set_result(
                MessageEventResult().message("用法: /limit unpriority <用户ID>")
            )
            return
        _ok, message = await self._edit_id_list("priority_users", str(user_id), False)
        event.set_result(MessageEventResult().message(message))

    # -- listings ---------------------------------------------------------

    @filter.permission_type(PermissionType.ADMIN)
    @limit_command_group.command("list_exempt")
    async def limit_list_exempt(self, event: AstrMessageEvent):
        """列出豁免用户（仅管理员）"""
        users = self.rules.exempt_users
        if not users:
            event.set_result(MessageEventResult().message("当前没有设置任何豁免用户"))
            return
        event.set_result(
            MessageEventResult().message(
                "豁免用户列表：\n" + "\n".join(f"- 用户 {u}" for u in users)
            )
        )

    @filter.permission_type(PermissionType.ADMIN)
    @limit_command_group.command("list_priority")
    async def limit_list_priority(self, event: AstrMessageEvent):
        """列出优先级用户（仅管理员）"""
        users = self.rules.priority_users
        if not users:
            event.set_result(MessageEventResult().message("当前没有设置任何优先级用户"))
            return
        event.set_result(
            MessageEventResult().message(
                "优先级用户列表：\n" + "\n".join(f"- 用户 {u}" for u in users)
            )
        )

    @filter.permission_type(PermissionType.ADMIN)
    @limit_command_group.command("list_user")
    async def limit_list_user(self, event: AstrMessageEvent):
        """列出用户特定限制（仅管理员）"""
        limits = self.rules.user_limits
        if not limits:
            event.set_result(
                MessageEventResult().message("当前没有设置任何用户特定限制")
            )
            return
        event.set_result(
            MessageEventResult().message(
                "用户特定限制列表：\n"
                + "\n".join(
                    f"- 用户 {uid}: {count} 次/天" for uid, count in limits.items()
                )
            )
        )

    @filter.permission_type(PermissionType.ADMIN)
    @limit_command_group.command("list_group")
    async def limit_list_group(self, event: AstrMessageEvent):
        """列出群组特定限制（仅管理员）"""
        limits = self.rules.group_limits
        if not limits:
            event.set_result(
                MessageEventResult().message("当前没有设置任何群组特定限制")
            )
            return
        event.set_result(
            MessageEventResult().message(
                "群组特定限制列表：\n"
                + "\n".join(
                    f"- 群组 {gid}: {count} 次/天" for gid, count in limits.items()
                )
            )
        )

    # -- skip patterns ----------------------------------------------------

    @filter.permission_type(PermissionType.ADMIN)
    @limit_command_group.command("skip_patterns")
    async def limit_skip_patterns(self, event: AstrMessageEvent):
        """管理忽略模式配置（仅管理员）"""
        args = event.message_str.strip().split()
        action = args[2] if len(args) > 2 else ""
        default_patterns = ["#", "*"]

        if action in ("", "list"):
            patterns = (
                ", ".join(f'"{p}"' for p in self.rules.skip_patterns)
                if self.rules.skip_patterns
                else "无"
            )
            event.set_result(
                MessageEventResult().message(
                    f"当前忽略模式：{patterns}\n"
                    "用法：/limit skip_patterns list|add <模式>|remove <模式>|reset"
                )
            )
            return

        if action == "add" and len(args) > 3:
            pattern = args[3]

            def mutate(config):
                limits_cfg = config.setdefault("limits", {})
                seed = (
                    limits_cfg["skip_patterns"]
                    if "skip_patterns" in limits_cfg
                    and limits_cfg["skip_patterns"] is not None
                    else list(self.rules.skip_patterns)
                )
                current = [str(item) for item in seed]
                if pattern not in current:
                    current.append(pattern)
                limits_cfg["skip_patterns"] = current

            _ok, message = await self._apply_config_edit(
                mutate, f"✅ 已添加忽略模式：'{pattern}'"
            )
            event.set_result(MessageEventResult().message(message))
            return

        if action == "remove" and len(args) > 3:
            pattern = args[3]

            def mutate(config):
                limits_cfg = config.setdefault("limits", {})
                seed = (
                    limits_cfg["skip_patterns"]
                    if "skip_patterns" in limits_cfg
                    and limits_cfg["skip_patterns"] is not None
                    else list(self.rules.skip_patterns)
                )
                current = [str(item) for item in seed]
                if pattern in current:
                    current.remove(pattern)
                limits_cfg["skip_patterns"] = current

            _ok, message = await self._apply_config_edit(
                mutate, f"✅ 已移除忽略模式：'{pattern}'"
            )
            event.set_result(MessageEventResult().message(message))
            return

        if action == "reset":

            def mutate(config):
                config.setdefault("limits", {})["skip_patterns"] = list(
                    default_patterns
                )

            _ok, message = await self._apply_config_edit(
                mutate,
                "✅ 已重置忽略模式为默认值：'#', '*'",
            )
            event.set_result(MessageEventResult().message(message))
            return

        event.set_result(
            MessageEventResult().message(
                "无效的命令格式，请使用 /limit skip_patterns 查看帮助"
            )
        )

    # -- reset time ---------------------------------------------------------

    @limit_command_group.group("resettime")
    def limit_resettime_group(self):
        """每日重置时间管理"""

    @filter.permission_type(PermissionType.ADMIN)
    @limit_resettime_group.command("get")
    async def limit_resettime_get(self, event: AstrMessageEvent):
        """查看当前重置时间（仅管理员）"""
        now = datetime.datetime.now()
        clock = self.rules.clock
        seconds = clock.seconds_until_reset(now)
        hours, minutes = seconds // 3600, (seconds % 3600) // 60
        event.set_result(
            MessageEventResult().message(
                f"🕐 当前重置时间：{clock.reset_time_text}\n"
                f"• 下次重置：{clock.next_reset(now).strftime('%Y-%m-%d %H:%M')}\n"
                f"• 距离下次重置：{hours}小时{minutes}分钟\n"
                "注意：修改重置时刻会使当期额度桶在下个周期生效切换，"
                "不会因保存配置立即恢复额度。"
            )
        )

    @filter.permission_type(PermissionType.ADMIN)
    @limit_resettime_group.command("set")
    async def limit_resettime_set(self, event: AstrMessageEvent, value: str = None):
        """设置每日重置时间 HH:MM（仅管理员）"""
        if value is None:
            event.set_result(
                MessageEventResult().message(
                    "用法: /limit resettime set HH:MM（24小时制，如 06:00）"
                )
            )
            return
        if parse_reset_time(value) is None or value != parse_reset_time(value).strftime(
            "%H:%M"
        ):
            event.set_result(
                MessageEventResult().message(
                    f"❌ 时间格式错误：{value}\n请使用 HH:MM 格式（24小时制）"
                )
            )
            return

        def mutate(config):
            config.setdefault("limits", {})["daily_reset_time"] = value

        _ok, message = await self._apply_config_edit(
            mutate,
            f"✅ 已设置每日重置时间为 {value}；建议从下一周期生效，当期桶保持不变。",
        )
        event.set_result(MessageEventResult().message(message))

    @filter.permission_type(PermissionType.ADMIN)
    @limit_resettime_group.command("reset")
    async def limit_resettime_reset(self, event: AstrMessageEvent):
        """恢复默认重置时间 00:00（仅管理员）"""

        def mutate(config):
            config.setdefault("limits", {})["daily_reset_time"] = "00:00"

        _ok, message = await self._apply_config_edit(
            mutate, "✅ 已重置每日重置时间为默认值 00:00"
        )
        event.set_result(MessageEventResult().message(message))

    # -- custom messages ----------------------------------------------------

    @filter.permission_type(PermissionType.ADMIN)
    @limit_command_group.command("messages")
    async def limit_messages(self, event: AstrMessageEvent):
        """管理自定义提醒消息（仅管理员）"""
        args = event.message_str.strip().split(None, 4)
        if len(args) < 3 or args[2] in ("", "list"):
            keys = "\n".join(f"• {name}" for name in self._message_template_keys())
            event.set_result(
                MessageEventResult().message(
                    "📝 自定义消息管理\n用法：\n"
                    "/limit messages list - 列出全部模板及当前值\n"
                    "/limit messages set <键> <内容...> - 设置（内容可含空格）\n"
                    "/limit messages reset <键> - 恢复默认\n"
                    "/limit messages reset_all - 全部恢复默认\n\n"
                    f"可用键：\n{keys}"
                )
            )
            return

        action = args[2]
        valid_keys = self._message_template_keys()

        if action == "set" and len(args) > 4:
            key = args[3]
            content = args[4]
            if key not in valid_keys:
                event.set_result(
                    MessageEventResult().message(
                        f"未知模板键：{key}（/limit messages list 查看）"
                    )
                )
                return

            def mutate(config):
                messages = config.setdefault("limits", {}).setdefault(
                    "custom_messages", {}
                )
                messages[key] = content

            _ok, message = await self._apply_config_edit(
                mutate, f"✅ 已设置消息模板 {key}"
            )
            event.set_result(MessageEventResult().message(message))
            return

        if action == "reset" and len(args) > 3:
            key = args[3]
            if key not in valid_keys:
                event.set_result(
                    MessageEventResult().message(
                        f"未知模板键：{key}（/limit messages list 查看）"
                    )
                )
                return

            def mutate(config):
                messages = config.setdefault("limits", {}).get("custom_messages", {})
                if isinstance(messages, dict) and key in messages:
                    del messages[key]

            _ok, message = await self._apply_config_edit(
                mutate, f"✅ 已恢复消息模板 {key} 为默认值"
            )
            event.set_result(MessageEventResult().message(message))
            return

        if action == "reset_all":

            def mutate(config):
                config.setdefault("limits", {})["custom_messages"] = {}

            _ok, message = await self._apply_config_edit(
                mutate, "✅ 已将全部消息模板恢复为默认值"
            )
            event.set_result(MessageEventResult().message(message))
            return

        event.set_result(
            MessageEventResult().message(
                "无效的命令格式，请使用 /limit messages 查看帮助"
            )
        )

    def _message_template_keys(self) -> tuple[str, ...]:
        return (
            "zero_usage_message",
            "zero_usage_group_shared_message",
            "zero_usage_group_individual_message",
            "limit_status_private_message",
            "limit_status_group_shared_message",
            "limit_status_group_individual_message",
            "limit_status_exempt_message",
            "limit_status_time_period_message",
        )

    # -- time periods ---------------------------------------------------------

    @limit_command_group.group("timeperiod")
    def limit_timeperiod_group(self):
        """时间段限制管理"""

    @filter.permission_type(PermissionType.ADMIN)
    @limit_timeperiod_group.command("list")
    async def limit_timeperiod_list(self, event: AstrMessageEvent):
        """列出所有时间段限制（仅管理员）"""
        windows = self.rules.time_windows
        if not windows:
            event.set_result(MessageEventResult().message("当前没有设置任何时间段限制"))
            return
        lines = []
        for index, window in enumerate(windows, 1):
            status = "✅ 启用" if window.enabled else "❌ 禁用"
            lines.append(
                f"{index}. {window.start_time} - {window.end_time}: "
                f"{window.limit} 次 ({status})"
            )
        event.set_result(
            MessageEventResult().message("⏰ 时间段限制配置列表：\n" + "\n".join(lines))
        )

    @filter.permission_type(PermissionType.ADMIN)
    @limit_timeperiod_group.command("add")
    async def limit_timeperiod_add(
        self,
        event: AstrMessageEvent,
        start_time: str = None,
        end_time: str = None,
        limit: int = None,
    ):
        """添加时间段限制（仅管理员）"""
        if start_time is None or end_time is None or limit is None:
            event.set_result(
                MessageEventResult().message(
                    "用法: /limit timeperiod add <开始时间> <结束时间> <限制次数>"
                )
            )
            return
        parsed_start = parse_reset_time(start_time)
        parsed_end = parse_reset_time(end_time)
        if parsed_start is None or parsed_end is None:
            event.set_result(
                MessageEventResult().message(
                    "时间格式错误，请使用 HH:MM 格式（如 09:00）"
                )
            )
            return
        if limit < 1:
            event.set_result(MessageEventResult().message("限制次数必须大于0"))
            return
        norm_start = parsed_start.strftime("%H:%M")
        norm_end = parsed_end.strftime("%H:%M")

        def mutate(config):
            windows = self._limits_window_list(config)
            windows.append(
                TimeWindow(start_time=norm_start, end_time=norm_end, limit=limit)
            )
            config.setdefault("limits", {})["time_period_limits"] = (
                serialize_time_window_lines(windows)
            )

        _ok, message = await self._apply_config_edit(
            mutate,
            f"✅ 已添加时间段限制: {norm_start} - {norm_end}: {limit} 次",
        )
        event.set_result(MessageEventResult().message(message))

    def _mutate_window(self, config, index: int, action: str) -> str | None:
        """Apply enable/disable/remove to a 1-based window index."""
        windows = self._limits_window_list(config)
        if not windows:
            return "索引无效：当前没有配置任何时间段"
        if index < 1 or index > len(windows):
            return f"索引无效，请使用 1-{len(windows)} 之间的数字"
        window = windows[index - 1]
        if action == "remove":
            windows.pop(index - 1)
        elif action == "enable":
            windows[index - 1] = TimeWindow(
                window.start_time, window.end_time, window.limit, True
            )
        else:
            windows[index - 1] = TimeWindow(
                window.start_time, window.end_time, window.limit, False
            )
        config.setdefault("limits", {})["time_period_limits"] = (
            serialize_time_window_lines(windows)
        )
        return None

    async def _window_edit(self, index: int, action: str, ok_text: str) -> str:
        # Returns the rendered message; _apply_config_edit yields (ok, message).
        def mutate(config):
            error = self._mutate_window(config, index, action)
            if error:
                raise ActionError(error)

        _ok, message = await self._apply_config_edit(mutate, ok_text)
        return message

    @filter.permission_type(PermissionType.ADMIN)
    @limit_timeperiod_group.command("remove")
    async def limit_timeperiod_remove(self, event: AstrMessageEvent, index: int = None):
        """删除时间段限制（仅管理员）"""
        if index is None:
            event.set_result(
                MessageEventResult().message("用法: /limit timeperiod remove <索引>")
            )
            return
        message = await self._window_edit(
            index, "remove", f"✅ 已删除第 {index} 个时间段限制"
        )
        event.set_result(MessageEventResult().message(message))

    @filter.permission_type(PermissionType.ADMIN)
    @limit_timeperiod_group.command("enable")
    async def limit_timeperiod_enable(self, event: AstrMessageEvent, index: int = None):
        """启用时间段限制（仅管理员）"""
        if index is None:
            event.set_result(
                MessageEventResult().message("用法: /limit timeperiod enable <索引>")
            )
            return
        message = await self._window_edit(
            index, "enable", f"✅ 已启用第 {index} 个时间段限制"
        )
        event.set_result(MessageEventResult().message(message))

    @filter.permission_type(PermissionType.ADMIN)
    @limit_timeperiod_group.command("disable")
    async def limit_timeperiod_disable(
        self, event: AstrMessageEvent, index: int = None
    ):
        """禁用时间段限制（仅管理员）"""
        if index is None:
            event.set_result(
                MessageEventResult().message("用法: /limit timeperiod disable <索引>")
            )
            return
        message = await self._window_edit(
            index, "disable", f"✅ 已禁用第 {index} 个时间段限制"
        )
        event.set_result(MessageEventResult().message(message))

    @filter.permission_type(PermissionType.ADMIN)
    @limit_timeperiod_group.command("resetperiod")
    async def limit_timeperiod_resetperiod(
        self, event: AstrMessageEvent, user_id: str = None
    ):
        """重置用户（或所在群）的当前时段计数（仅管理员）"""
        if not self._guard_ready_for_write(event):
            return
        if user_id is None:
            event.set_result(
                MessageEventResult().message(
                    "用法: /limit timeperiod resetperiod <用户ID>\n"
                    "说明：清除该用户在当前周期所有时段桶中的计数（私聊与所在群）。"
                )
            )
            return
        user_id = str(user_id)
        now = datetime.datetime.now()
        cycle = self.rules.clock.cycle_date(now)
        try:
            deleted = await self.store.reset_user_windows(cycle, user_id)
        except StorageError as exc:
            event.set_result(MessageEventResult().message(f"❌ 重置失败：{exc}"))
            return
        if deleted == 0:
            event.set_result(
                MessageEventResult().message(f"用户 {user_id} 当前没有时段计数需要重置")
            )
        else:
            event.set_result(
                MessageEventResult().message(
                    f"✅ 已重置用户 {user_id} 的时段计数，共清理 {deleted} 个时段桶；"
                    "当日额度桶未受影响。"
                )
            )

    # -- stats / history / trends / analytics / top / status -----------------

    def _guard_ready(self, event: AstrMessageEvent) -> bool:
        if not self.ready:
            event.set_result(MessageEventResult().message("插件尚未就绪，请稍后再试"))
            return False
        if self.migration_state == migration_mod.STATE_PENDING:
            event.set_result(
                MessageEventResult().message(
                    "历史数据尚未迁移确认，统计暂不可用（/limit migration status）"
                )
            )
            return False
        return True

    @filter.permission_type(PermissionType.ADMIN)
    @limit_command_group.command("stats")
    async def limit_stats(self, event: AstrMessageEvent):
        """显示今日使用统计（仅管理员）"""
        if not self._guard_ready(event):
            return
        now = datetime.datetime.now()
        cycle = self.rules.clock.cycle_date(now)
        try:
            data = await self.stats.overview(cycle, self.migration_state)
        except QueryError:
            event.set_result(
                MessageEventResult().message("获取统计信息失败，请稍后重试")
            )
            return
        totals = data["totals"]
        event.set_result(
            MessageEventResult().message(
                "📊 今日统计信息：\n"
                f"• 活跃用户数: {totals['active_users']}\n"
                f"• 活跃群组数: {totals['active_groups']}\n"
                f"• 放行请求总数: {totals['total']}\n"
                f"• 单小时峰值: {totals['peak_hour']}\n"
                f"• 用户特定限制数: {data['user_limits']}\n"
                f"• 群组特定限制数: {data['group_limits']}\n"
                f"• 豁免用户数: {data['exempt_users']}\n"
                f"• 生效封禁数: {len(data['blocks'])}"
            )
        )

    @filter.permission_type(PermissionType.ADMIN)
    @limit_command_group.command("history")
    async def limit_history(
        self, event: AstrMessageEvent, user_id: str = None, days: int = 7
    ):
        """查询使用历史（仅管理员）"""
        if not self._guard_ready(event):
            return
        days = max(1, min(int(days), 30))
        now = datetime.datetime.now()
        try:
            if user_id:
                records = await self.stats.user_history(str(user_id), days, now)
                records = {k: v for k, v in records.items() if v > 0}
                if not records:
                    event.set_result(
                        MessageEventResult().message(
                            f"用户 {user_id} 在最近{days}天内没有使用记录"
                        )
                    )
                    return
                lines = "\n".join(
                    f"• {date}: {count}次"
                    for date, count in sorted(records.items(), reverse=True)
                )
                event.set_result(
                    MessageEventResult().message(
                        f"📊 用户 {user_id} 最近{days}天使用历史（按记账周期）：\n{lines}"
                    )
                )
            else:
                totals = await self.stats.global_history(days, now)
                totals = {k: v for k, v in totals.items() if v > 0}
                if not totals:
                    event.set_result(
                        MessageEventResult().message(f"最近{days}天内没有使用记录")
                    )
                    return
                lines = "\n".join(
                    f"• {date}: {count}次"
                    for date, count in sorted(totals.items(), reverse=True)
                )
                event.set_result(
                    MessageEventResult().message(
                        f"📊 最近{days}天全局使用统计：\n{lines}"
                    )
                )
        except QueryError:
            event.set_result(
                MessageEventResult().message("查询历史记录失败，请稍后重试")
            )

    @filter.permission_type(PermissionType.ADMIN)
    @limit_command_group.command("trends")
    async def limit_trends(self, event: AstrMessageEvent, period: str = "day"):
        """使用趋势分析（仅管理员）"""
        if not self._guard_ready(event):
            return
        days_map = {"day": 7, "week": 28, "month": 90}
        days = days_map.get(period)
        if days is None:
            event.set_result(
                MessageEventResult().message("无效的分析周期，支持：day、week、month")
            )
            return
        try:
            rows = await self.stats.daily_trend(days, datetime.datetime.now())
        except QueryError:
            event.set_result(
                MessageEventResult().message("获取趋势数据失败，请稍后重试")
            )
            return
        active_rows = [row for row in rows if row["total"] > 0]
        if not active_rows:
            event.set_result(
                MessageEventResult().message(f"暂无{period}周期的趋势数据")
            )
            return
        lines = [
            f"• {row['date']}: {row['total']}次, 活跃用户 {row['active_users']}"
            for row in active_rows
        ]
        event.set_result(
            MessageEventResult().message(
                f"📈 最近{days}天使用趋势（按记账周期，去重活跃数）：\n"
                + "\n".join(lines)
            )
        )

    @filter.permission_type(PermissionType.ADMIN)
    @limit_command_group.command("trends_api")
    async def limit_trends_api(self, event: AstrMessageEvent, period: str = "week"):
        """趋势 API 数据（同一查询层，仅管理员）"""
        if not self._guard_ready(event):
            return
        days_map = {"day": 7, "week": 28, "month": 90}
        days = days_map.get(period)
        if days is None:
            event.set_result(
                MessageEventResult().message("无效的分析周期，支持：day、week、month")
            )
            return
        try:
            rows = await self.stats.daily_trend(days, datetime.datetime.now())
        except QueryError:
            event.set_result(
                MessageEventResult().message("获取趋势数据失败，请稍后重试")
            )
            return
        payload = {
            "success": True,
            "period": period,
            "days": days,
            "data": rows,
            "summary": {
                "total_periods": len(rows),
                "total_requests": sum(row["total"] for row in rows),
                "max_active_users": max(
                    (row["active_users"] for row in rows), default=0
                ),
                "max_active_groups": max(
                    (row["active_groups"] for row in rows), default=0
                ),
            },
        }
        event.set_result(
            MessageEventResult().message(
                f"📊 {period} 趋势数据：\n```json\n"
                + json.dumps(payload, ensure_ascii=False)
                + "\n```"
            )
        )

    @filter.permission_type(PermissionType.ADMIN)
    @limit_command_group.command("analytics")
    async def limit_analytics(self, event: AstrMessageEvent, date_str: str = None):
        """多维度统计分析（仅管理员）"""
        if not self._guard_ready(event):
            return
        if date_str is None:
            date_str = self.rules.clock.cycle_date(datetime.datetime.now())
        try:
            if len(date_str) != 10:
                raise ValueError("invalid length")
            datetime.date.fromisoformat(date_str)
        except ValueError:
            event.set_result(MessageEventResult().message("日期格式应为 YYYY-MM-DD"))
            return
        try:
            data = await self.stats.analytics(date_str)
        except QueryError:
            event.set_result(
                MessageEventResult().message("获取分析数据失败，请稍后重试")
            )
            return
        user_usage = data["user_usage"]
        group_usage = data["group_usage"]
        message = f"📈 {date_str} 多维度统计分析：\n\n"
        message += f"🌍 全局统计：\n• 放行请求总数: {data['total']}次\n"
        if user_usage:
            average = sum(user_usage.values()) / len(user_usage)
            message += f"\n👤 用户统计：\n• 活跃用户数: {len(user_usage)}人\n• 平均使用: {average:.1f}次\n"
        if group_usage:
            average = sum(group_usage.values()) / len(group_usage)
            message += f"\n👥 群组统计：\n• 活跃群组数: {len(group_usage)}个\n• 群组平均: {average:.1f}次\n"
        event.set_result(MessageEventResult().message(message))

    @filter.permission_type(PermissionType.ADMIN)
    @limit_command_group.command("top")
    async def limit_top(self, event: AstrMessageEvent, count: int = 10):
        """使用次数排行榜（仅管理员）"""
        if not self._guard_ready(event):
            return
        count = max(1, min(int(count), 20))
        cycle = self.rules.clock.cycle_date(datetime.datetime.now())
        try:
            ranking = await self.stats.ranking(cycle, count)
        except QueryError:
            event.set_result(MessageEventResult().message("获取排行榜失败，请稍后重试"))
            return
        if not ranking:
            event.set_result(MessageEventResult().message("📊 本期暂无使用记录"))
            return
        lines = [
            f"{i}. 用户 {row['user_id']} - {row['total']}次"
            for i, row in enumerate(ranking, 1)
        ]
        event.set_result(
            MessageEventResult().message(
                f"🏆 本期使用次数排行榜（前{len(ranking)}名）：\n" + "\n".join(lines)
            )
        )

    @filter.permission_type(PermissionType.ADMIN)
    @limit_command_group.command("status")
    async def limit_status_admin(self, event: AstrMessageEvent):
        """检查插件状态（仅管理员）"""
        if not self.ready:
            event.set_result(
                MessageEventResult().message("❌ 插件未就绪（初始化失败）")
            )
            return
        now = datetime.datetime.now()
        cycle = self.rules.clock.cycle_date(now)
        try:
            data = await self.stats.overview(cycle, self.migration_state)
        except QueryError:
            event.set_result(MessageEventResult().message("❌ 存储查询失败"))
            return
        totals = data["totals"]
        event.set_result(
            MessageEventResult().message(
                "🔍 插件状态监控报告\n\n"
                f"💾 存储状态: ✅ SQLite 已连接\n"
                f"🔀 迁移状态: {self._migration_state_text()}\n\n"
                f"⚙️ 配置信息:\n"
                f"• 默认限制: {data['default_daily_limit']} 次/天\n"
                f"• 豁免用户数: {data['exempt_users']} 个\n"
                f"• 群组限制数: {data['group_limits']} 个\n"
                f"• 用户限制数: {data['user_limits']} 个\n\n"
                f"📈 本期统计: 活跃用户 {totals['active_users']}, "
                f"放行请求 {totals['total']}\n"
                f"🛡️ 生效封禁: {len(data['blocks'])} 个\n"
                f"⚠️ 规则警告: {len(data['warnings'])} 条"
            )
        )

    def _migration_state_text(self) -> str:
        return {
            migration_mod.STATE_PENDING: "⚠️ 待迁移确认（请求暂不放行）",
            migration_mod.STATE_IMPORTED: "✅ 已导入历史快照",
            migration_mod.STATE_FRESH: "✅ 已确认全新开始",
        }.get(self.migration_state, self.migration_state)

    # -- reset ---------------------------------------------------------------

    @filter.permission_type(PermissionType.ADMIN)
    @limit_command_group.command("reset")
    async def limit_reset(
        self, event: AstrMessageEvent, target: str = "", argument: str = ""
    ):
        """重置当期日额度（仅管理员）；period 选项同时清时段桶"""
        if not self._guard_ready_for_write(event):
            return
        if not target:
            event.set_result(
                MessageEventResult().message(
                    "🔄 重置当期日额度：\n"
                    "• /limit reset all - 重置所有当期额度\n"
                    "• /limit reset <用户ID> [period] - 重置该用户当期日额度，附加 period 同时清时段额度\n"
                    "• /limit reset group <群组ID> - 重置群组共享与成员额度\n"
                    "• /limit timeperiod resetperiod <用户ID> - 只清该用户时段计数\n"
                    "说明：只清额度桶，不影响使用统计。"
                )
            )
            return
        target = str(target)
        operation = target.lower()
        argument = str(argument or "")
        include_windows = target.isdigit() and argument.lower() == "period"
        if argument and operation != "group" and not include_windows:
            event.set_result(
                MessageEventResult().message(
                    "用法: /limit reset all、/limit reset <用户ID> [period] 或 /limit reset group <群组ID>"
                )
            )
            return

        cycle = self.rules.clock.cycle_date(datetime.datetime.now())
        if operation == "all":
            try:
                deleted = await self.store.reset_all_day(cycle)
            except StorageError as exc:
                event.set_result(MessageEventResult().message(f"❌ 重置失败：{exc}"))
                return
            if deleted == 0:
                event.set_result(
                    MessageEventResult().message("✅ 当期没有额度记录需要重置")
                )
            else:
                event.set_result(
                    MessageEventResult().message(
                        f"✅ 已重置所有当期额度，共清理 {deleted} 条额度记录（使用统计不受影响）"
                    )
                )
            return

        if operation == "group":
            group_id = argument
            if not group_id:
                event.set_result(
                    MessageEventResult().message("用法: /limit reset group <群组ID>")
                )
                return
            if not group_id.isdigit():
                event.set_result(
                    MessageEventResult().message("❌ 群组ID格式错误，请输入数字ID")
                )
                return
            try:
                shared, members = await self.store.reset_group_day(cycle, group_id)
            except StorageError as exc:
                event.set_result(MessageEventResult().message(f"❌ 重置失败：{exc}"))
                return
            total = shared + members
            if total == 0:
                event.set_result(
                    MessageEventResult().message(
                        f"❌ 未找到群组 {group_id} 的当期额度记录"
                    )
                )
            else:
                event.set_result(
                    MessageEventResult().message(
                        f"✅ 已重置群组 {group_id} 的当期额度（共享桶 {shared}，成员桶 {members}）；"
                        "使用统计不受影响。"
                    )
                )
            return

        if operation == "period":
            event.set_result(
                MessageEventResult().message(
                    "用法: /limit reset <用户ID> period（period 前需要用户ID）"
                )
            )
            return

        if not target.isdigit():
            event.set_result(
                MessageEventResult().message("❌ 用户ID格式错误，请输入数字ID")
            )
            return
        try:
            deleted = await self.store.reset_user_day(
                cycle, target, include_windows=include_windows
            )
        except StorageError as exc:
            event.set_result(MessageEventResult().message(f"❌ 重置失败：{exc}"))
            return
        if deleted == 0:
            event.set_result(
                MessageEventResult().message(f"❌ 未找到用户 {target} 的当期额度记录")
            )
            return
        quota_label = "日额度和时段额度" if include_windows else "日额度"
        event.set_result(
            MessageEventResult().message(
                f"✅ 已重置用户 {target} 的当期{quota_label}，共清理 {deleted} 条记录；"
                "使用统计不受影响。"
            )
        )

    def _guard_ready_for_write(self, event: AstrMessageEvent) -> bool:
        """Reset-like writes need an importable, ready store."""
        return self._guard_ready(event)

    # -- security subgroup ---------------------------------------------------

    @limit_command_group.group("security")
    def limit_security_group(self):
        """防刷机制管理"""

    @filter.permission_type(PermissionType.ADMIN)
    @limit_security_group.command("status")
    async def limit_security_status(self, event: AstrMessageEvent):
        """查看防刷状态（仅管理员）"""
        if not self.ready:
            event.set_result(MessageEventResult().message("插件尚未就绪，请稍后再试"))
            return
        security = self.rules.security
        try:
            blocks = await self.guard.list_blocks()
        except StorageError:
            event.set_result(MessageEventResult().message("存储暂不可用，请稍后再试"))
            return
        event.set_result(
            MessageEventResult().message(
                "🛡️ 防刷机制状态\n"
                f"• 当前状态：{'已启用' if security.anti_abuse_enabled else '未启用'}\n"
                f"• 快速请求阈值：{security.rapid_request_threshold}次/"
                f"{security.rapid_request_window}秒\n"
                f"• 连续请求阈值：{security.consecutive_request_threshold}次/"
                f"{security.consecutive_request_window}秒\n"
                f"• 自动限制时长：{security.auto_block_duration}秒\n"
                f"• 生效封禁数：{len(blocks)}\n"
                "说明：关闭防刷只停止新的封禁，已生效封禁仍按到期时间执行。"
            )
        )

    @filter.permission_type(PermissionType.ADMIN)
    @limit_security_group.command("enable")
    async def limit_security_enable(self, event: AstrMessageEvent):
        """启用防刷机制（仅管理员）"""

        def mutate(config):
            config.setdefault("security", {})["anti_abuse_enabled"] = True

        _ok, message = await self._apply_config_edit(mutate, "✅ 防刷机制已启用")
        event.set_result(MessageEventResult().message(message))

    @filter.permission_type(PermissionType.ADMIN)
    @limit_security_group.command("disable")
    async def limit_security_disable(self, event: AstrMessageEvent):
        """禁用防刷机制（仅管理员，已生效封禁保留）"""

        def mutate(config):
            config.setdefault("security", {})["anti_abuse_enabled"] = False

        _ok, message = await self._apply_config_edit(
            mutate, "✅ 防刷机制已关闭（不再产生新封禁；已生效封禁仍按到期执行）"
        )
        event.set_result(MessageEventResult().message(message))

    @filter.permission_type(PermissionType.ADMIN)
    @limit_security_group.command("config")
    async def limit_security_config(self, event: AstrMessageEvent):
        """查看防刷配置（仅管理员）"""
        security = self.rules.security
        event.set_result(
            MessageEventResult().message(
                "🛡️ 防刷配置（与显示同源）\n"
                f"• anti_abuse_enabled: {security.anti_abuse_enabled}\n"
                f"• rapid_request_threshold: {security.rapid_request_threshold}\n"
                f"• rapid_request_window: {security.rapid_request_window}\n"
                f"• consecutive_request_threshold: {security.consecutive_request_threshold}\n"
                f"• consecutive_request_window: {security.consecutive_request_window}\n"
                f"• auto_block_duration: {security.auto_block_duration}\n"
                f"• notification_cooldown: {security.notification_cooldown}\n"
                f"• admin_notification_enabled: {security.admin_notification_enabled}\n"
                f"• admin_notify UMO 数: {len(security.admin_notify_umos)}\n"
                "阈值调整请在框架插件配置页编辑。"
            )
        )

    @filter.permission_type(PermissionType.ADMIN)
    @limit_security_group.command("blocklist")
    async def limit_security_blocklist(self, event: AstrMessageEvent):
        """查看被限制用户列表（仅管理员）"""
        if not self.ready:
            event.set_result(MessageEventResult().message("插件尚未就绪，请稍后再试"))
            return
        try:
            blocks = await self.guard.list_blocks()
        except StorageError:
            event.set_result(MessageEventResult().message("存储暂不可用，请稍后再试"))
            return
        if not blocks:
            event.set_result(MessageEventResult().message("当前没有生效的用户限制"))
            return
        lines = []
        for row in blocks:
            until = time.strftime("%H:%M:%S", time.localtime(row["block_until"]))
            lines.append(f"- 用户 {row['user_id']}：至 {until}（{row['reason']}）")
        event.set_result(
            MessageEventResult().message("当前生效的用户限制：\n" + "\n".join(lines))
        )

    @filter.permission_type(PermissionType.ADMIN)
    @limit_security_group.command("unblock")
    async def limit_security_unblock(
        self, event: AstrMessageEvent, user_id: str = None
    ):
        """解除用户限制（仅管理员）"""
        if not self.ready:
            event.set_result(MessageEventResult().message("插件尚未就绪，请稍后再试"))
            return
        if user_id is None:
            event.set_result(
                MessageEventResult().message("用法: /limit security unblock <用户ID>")
            )
            return
        try:
            removed = await self.guard.unblock(str(user_id))
        except StorageError as exc:
            event.set_result(MessageEventResult().message(f"❌ 解除封禁失败：{exc}"))
            return
        if removed:
            event.set_result(
                MessageEventResult().message(f"✅ 已解除用户 {user_id} 的限制")
            )
        else:
            event.set_result(
                MessageEventResult().message(f"用户 {user_id} 当前没有生效限制")
            )

    @filter.permission_type(PermissionType.ADMIN)
    @limit_security_group.command("stats")
    async def limit_security_stats(self, event: AstrMessageEvent, user_id: str = None):
        """查看用户异常统计（仅管理员）"""
        if not self.ready:
            event.set_result(MessageEventResult().message("插件尚未就绪，请稍后再试"))
            return
        if user_id is None:
            event.set_result(
                MessageEventResult().message("用法: /limit security stats <用户ID>")
            )
            return
        stats = await self.guard.user_stats(str(user_id))
        try:
            block = await self.guard.active_block(str(user_id), time.time())
        except StorageError:
            event.set_result(MessageEventResult().message("存储暂不可用，请稍后再试"))
            return
        lines = [
            f"用户 {user_id} 异常行为统计：",
            f"• 累计触发次数: {stats['total_abuse_count']}",
        ]
        if stats["last_abuse_time"]:
            lines.append(
                "• 最近触发: "
                + time.strftime(
                    "%Y-%m-%d %H:%M:%S", time.localtime(stats["last_abuse_time"])
                )
            )
        if block is not None:
            lines.append(
                f"• 当前限制中，至 {time.strftime('%H:%M:%S', time.localtime(block.block_until))}"
            )
        else:
            lines.append("• 当前无生效限制")
        event.set_result(MessageEventResult().message("\n".join(lines)))

    # -- migration -------------------------------------------------------------

    @limit_command_group.group("migration")
    def limit_migration_group(self):
        """数据迁移管理"""

    @filter.permission_type(PermissionType.ADMIN)
    @limit_migration_group.command("status")
    async def limit_migration_status(self, event: AstrMessageEvent):
        """查看迁移状态与指引（仅管理员）"""
        state = self._migration_state_text()
        if self.migration_state == migration_mod.STATE_PENDING:
            guide = (
                "📋 迁移指引：\n"
                "1. 在旧版（2.8.x）插件上运行导出工具生成快照 JSON\n"
                "2. /limit migration import <快照JSON路径> 导入\n"
                "3. 确认无误后请求自动恢复放行\n"
                "若确定不需要旧数据：/limit migration fresh 确认全新开始\n"
                "注意：迁移完成前，非豁免请求不会被放行记账。"
            )
        else:
            guide = "如需重新评估历史数据，请备份后联系维护者；不要重复导入不同快照。"
        event.set_result(
            MessageEventResult().message(f"🔀 迁移状态：{state}\n\n{guide}")
        )

    @filter.permission_type(PermissionType.ADMIN)
    @limit_migration_group.command("fresh")
    async def limit_migration_fresh(self, event: AstrMessageEvent):
        """确认全新开始（仅管理员，记录操作者）"""
        if not self.ready:
            event.set_result(MessageEventResult().message("插件尚未就绪，请稍后再试"))
            return
        if self.migration_state == migration_mod.STATE_IMPORTED:
            event.set_result(
                MessageEventResult().message(
                    "❌ 当前已完成历史快照导入，不可覆盖为全新开始状态。"
                )
            )
            return
        operator = str(event.get_sender_id())
        try:
            await migration_mod.confirm_fresh_start(
                self.store,
                operator,
                datetime.datetime.now().isoformat(timespec="seconds"),
            )
        except StorageError as exc:
            event.set_result(MessageEventResult().message(f"❌ 确认失败：{exc}"))
            return
        self.migration_state = migration_mod.STATE_FRESH
        event.set_result(
            MessageEventResult().message(
                f"✅ 已确认全新开始（操作者 {operator}，时间已记录）。"
                "此操作不会删除任何数据，仅标记迁移状态。"
            )
        )

    @filter.permission_type(PermissionType.ADMIN)
    @limit_migration_group.command("import")
    async def limit_migration_import(self, event: AstrMessageEvent, path: str = None):
        """导入旧数据快照 JSON（仅管理员）"""
        if not self.ready:
            event.set_result(MessageEventResult().message("插件尚未就绪，请稍后再试"))
            return
        if not path:
            event.set_result(
                MessageEventResult().message(
                    "用法: /limit migration import <快照JSON绝对路径>"
                )
            )
            return
        snapshot_path = Path(path.strip().strip('"'))
        if not snapshot_path.is_file():
            event.set_result(
                MessageEventResult().message(f"❌ 找不到快照文件：{snapshot_path}")
            )
            return
        try:
            payload = json.loads(snapshot_path.read_text(encoding="utf-8"))
            data = migration_mod.verify_snapshot(payload)
        except (json.JSONDecodeError, ValueError, OSError) as exc:
            event.set_result(MessageEventResult().message(f"❌ 快照校验失败：{exc}"))
            return
        if data.has_blockers:
            blocker_lines = [
                f"- {issue.get('reason', '未知问题')}"
                for issue in data.issues
                if issue.get("severity") == "blocker"
            ]
            event.set_result(
                MessageEventResult().message(
                    "❌ 快照包含阻断问题，拒绝导入：\n" + "\n".join(blocker_lines[:10])
                )
            )
            return
        try:
            counts, duplicated = await migration_mod.import_snapshot(
                self.store,
                data,
                datetime.datetime.now().isoformat(timespec="seconds"),
            )
        except migration_mod.SnapshotError as exc:
            event.set_result(MessageEventResult().message(f"❌ 导入被拒绝：{exc}"))
            return
        except StorageError as exc:
            event.set_result(
                MessageEventResult().message(f"❌ 导入失败（已回滚）：{exc}")
            )
            return
        self.migration_state = migration_mod.STATE_IMPORTED
        if duplicated:
            event.set_result(
                MessageEventResult().message(
                    "ℹ️ 该快照此前已导入，本次为幂等重放，无变更。"
                )
            )
            return
        event.set_result(
            MessageEventResult().message(
                "✅ 快照导入完成：\n"
                f"• 额度桶 {counts.quota_buckets} 条\n"
                f"• 日用量 {counts.usage_daily} 条\n"
                f"• 小时汇总 {counts.usage_hourly} 条\n"
                f"• 活跃身份 {counts.identities} 条\n"
                "请求已恢复放行；建议检查 /limit_status 与 Page 概览。"
            )
        )

    # -- misc ------------------------------------------------------------------

    @filter.permission_type(PermissionType.ADMIN)
    @limit_command_group.command("domain")
    async def limit_domain(self, event: AstrMessageEvent):
        """查看管理界面入口（仅管理员）"""
        event.set_result(
            MessageEventResult().message(
                "🌐 管理界面入口（3.0 起随宿主 WebUI 提供，不再开放独立端口）\n"
                f"• 插件页面：{PAGE_HINT}\n"
                "• 配置编辑：WebUI → 插件 → 每日调用限制 → 配置\n"
                "认证由宿主 Dashboard 会话负责。"
            )
        )

    @filter.permission_type(PermissionType.ADMIN)
    @limit_command_group.command("checkupdate")
    async def limit_checkupdate(self, event: AstrMessageEvent):
        """插件更新指引（仅管理员）"""
        event.set_result(
            MessageEventResult().message(
                "🔄 插件更新已交由框架插件市场/插件管理页处理：\n"
                f"• 打开 WebUI → 插件管理，检查「每日调用限制」是否有可用更新\n"
                f"• 当前版本：{self.plugin_version}\n"
                "插件不再自行联网检查版本。"
            )
        )

    @filter.permission_type(PermissionType.ADMIN)
    @limit_command_group.command("version")
    async def limit_version(self, event: AstrMessageEvent):
        """查看当前插件版本（仅管理员）"""
        event.set_result(
            MessageEventResult().message(
                "📦 日调用限制插件版本信息\n"
                "══════════════\n\n"
                f"• 当前版本：{self.plugin_version}\n"
                "• 原作者：left666\n"
                "• 维护：车厘子小樱 (Sakura520222)\n\n"
                "💡 更新请使用框架插件管理页（/limit checkupdate 查看指引）"
            )
        )

    @filter.on_astrbot_loaded()
    async def on_astrbot_loaded(self):
        """AstrBot 初始化完成"""
        logger.info(f"[daily_limit] {self.plugin_version} 已加载（SQLite + 原生 Page）")

"""End-to-end plugin flows through the REAL import path: hooks, commands,
quota counting, migration gate, storage failure handling.

Each scenario runs inside one ``asyncio.run`` (a store's asyncio primitives
bind to the loop that first uses them).
"""

from __future__ import annotations

import asyncio
import datetime
import shutil
import time
import unittest
from pathlib import Path

try:
    import aiosqlite  # noqa: F401

    HAS_AIOSQLITE = True
except ImportError:
    HAS_AIOSQLITE = False

from fake_astrbot import ProviderRequest
from fake_astrbot import request as fake_request
from helpers import (
    FakeEvent,
    build_plugin,
    isolated_data_root,
    plugin_module,
)

# Import through the plugin's own package instance so exception classes are
# identical to the ones main.py catches (dual-import would create a second,
# incompatible StorageError).
_rules = plugin_module("core.rules")
_storage = plugin_module("core.storage")
window_id_for = _rules.window_id_for
BucketKey = _storage.BucketKey
StorageError = _storage.StorageError

TEST_ROOT = Path(__file__).resolve().parents[1] / ".test_runtime"


def cycle_today() -> str:
    return datetime.datetime.now().strftime("%Y-%m-%d")


def admin_event(user="1", text=""):
    return FakeEvent(user=user, admin=True, text=text)


@unittest.skipUnless(HAS_AIOSQLITE, "aiosqlite is required for plugin flow tests")
class PluginFlowCase(unittest.TestCase):
    def setUp(self):
        isolated_data_root(self._testMethodName)

    def tearDown(self):
        shutil.rmtree(TEST_ROOT, ignore_errors=True)


class TestRequestFlow(PluginFlowCase):
    def test_migration_pending_blocks_and_reports(self):
        async def scenario():
            plugin = build_plugin()
            await plugin.initialize()
            event = FakeEvent(user="20")
            await plugin.on_llm_request(event, ProviderRequest("hi"))
            await plugin.terminate()
            return event

        event = asyncio.run(scenario())
        self.assertEqual(plugin_state(), "plugin terminated")
        self.assertTrue(event.stopped)
        self.assertTrue(any("迁移" in text for text in event.sent))

    def test_basic_private_flow_counts_and_exhausts(self):
        async def scenario():
            plugin = build_plugin()
            await plugin.initialize()
            await plugin.limit_migration_fresh(admin_event())
            events = []
            for _ in range(5):
                event = FakeEvent(user="20")
                await plugin.on_llm_request(event, ProviderRequest("hi"))
                events.append(event)
            exhausted = FakeEvent(user="20")
            await plugin.on_llm_request(exhausted, ProviderRequest("hi"))
            exempt = FakeEvent(user="99")
            await plugin.on_llm_request(exempt, ProviderRequest("hi"))
            used = await plugin.store.bucket_used(
                BucketKey(cycle_today(), "private", "", "", "20")
            )
            await plugin.terminate()
            return events, exhausted, exempt, used

        events, exhausted, exempt, used = asyncio.run(scenario())
        self.assertFalse(events[0].stopped)
        self.assertTrue(exhausted.stopped, "6th request must be denied (limit 5)")
        self.assertTrue(any("已达上限" in t for t in exhausted.sent))
        self.assertFalse(exempt.stopped, "exempt user passes without counting")
        self.assertEqual(used, 5)

    def test_skip_pattern_intercepts_without_counting(self):
        async def scenario():
            plugin = build_plugin()
            await plugin.initialize()
            await plugin.limit_migration_fresh(admin_event())
            event = FakeEvent(user="20", text="#ignored")
            await plugin.on_llm_request(event, ProviderRequest("hi"))
            used = await plugin.store.bucket_used(
                BucketKey(cycle_today(), "private", "", "", "20")
            )
            await plugin.terminate()
            return event, used

        event, used = asyncio.run(scenario())
        self.assertTrue(event.stopped)
        self.assertEqual(used, 0)

    def test_empty_prompt_no_longer_blocks(self):
        """Regression: image/attachment requests with an empty prompt must
        not be treated as invalid input (plan 3.2.1, upstream #55)."""

        async def scenario():
            plugin = build_plugin()
            await plugin.initialize()
            await plugin.limit_migration_fresh(admin_event())
            event = FakeEvent(user="20", text="")
            await plugin.on_llm_request(event, ProviderRequest(""))
            await plugin.terminate()
            return event

        event = asyncio.run(scenario())
        self.assertFalse(event.stopped, "empty prompt alone must not stop the event")
        self.assertEqual(event.sent, [])


class TestGroupModes(PluginFlowCase):
    def test_shared_group_counts_group_bucket(self):
        async def scenario():
            plugin = build_plugin(
                updates={"group_limits": "100:2", "group_mode_settings": ""}
            )
            await plugin.initialize()
            await plugin.limit_migration_fresh(admin_event())
            first = FakeEvent(user="20", group_id="100")
            second = FakeEvent(user="21", group_id="100")
            third = FakeEvent(user="22", group_id="100")
            for event in (first, second, third):
                await plugin.on_llm_request(event, ProviderRequest("hi"))
            shared_used = await plugin.store.bucket_used(
                BucketKey(cycle_today(), "shared", "", "100", "")
            )
            await plugin.terminate()
            return first, second, third, shared_used

        first, second, third, shared_used = asyncio.run(scenario())
        self.assertFalse(first.stopped)
        self.assertFalse(second.stopped)
        self.assertTrue(third.stopped, "third request exhausts the shared pool")
        self.assertEqual(shared_used, 2)

    def test_individual_group_counts_member_buckets(self):
        async def scenario():
            plugin = build_plugin(
                updates={"group_mode_settings": "100:individual", "group_limits": ""}
            )
            await plugin.initialize()
            await plugin.limit_migration_fresh(admin_event())
            for _ in range(5):
                await plugin.on_llm_request(
                    FakeEvent(user="20", group_id="100"), ProviderRequest("hi")
                )
            other = FakeEvent(user="21", group_id="100")
            await plugin.on_llm_request(other, ProviderRequest("hi"))
            member_used = await plugin.store.bucket_used(
                BucketKey(cycle_today(), "individual", "", "100", "20")
            )
            other_used = await plugin.store.bucket_used(
                BucketKey(cycle_today(), "individual", "", "100", "21")
            )
            await plugin.terminate()
            return member_used, other_used

        member_used, other_used = asyncio.run(scenario())
        self.assertEqual(member_used, 5)
        self.assertEqual(other_used, 1)


class TestTimeWindows(PluginFlowCase):
    def test_active_window_uses_window_bucket_and_limit(self):
        async def scenario():
            plugin = build_plugin(updates={"time_period_limits": "00:00-23:59:2:true"})
            await plugin.initialize()
            await plugin.limit_migration_fresh(admin_event())
            events = []
            for _ in range(3):
                event = FakeEvent(user="20")
                await plugin.on_llm_request(event, ProviderRequest("hi"))
                events.append(event)
            window_used = await plugin.store.bucket_used(
                BucketKey(
                    cycle_today(),
                    "private",
                    window_id_for("00:00", "23:59"),
                    "",
                    "20",
                )
            )
            daily_used = await plugin.store.bucket_used(
                BucketKey(cycle_today(), "private", "", "", "20")
            )
            await plugin.terminate()
            return events, window_used, daily_used

        events, window_used, daily_used = asyncio.run(scenario())
        self.assertTrue(events[2].stopped, "window limit 2 denies the 3rd request")
        self.assertEqual(window_used, 2)
        self.assertEqual(daily_used, 0, "window admits never charge the daily bucket")


class TestAbuse(PluginFlowCase):
    def test_rapid_requests_block_then_persist(self):
        security_updates = {
            "anti_abuse_enabled": True,
            "rapid_request_threshold": 3,
            "rapid_request_window": 60,
            "consecutive_request_threshold": 50,
            "auto_block_duration": 300,
        }

        async def scenario():
            plugin = build_plugin(security_updates=security_updates)
            await plugin.initialize()
            await plugin.limit_migration_fresh(admin_event())
            events = []
            for _ in range(4):
                event = FakeEvent(user="20")
                await plugin.on_llm_request(event, ProviderRequest("hi"))
                events.append(event)
            block = await plugin.store.get_block("20", time.time())
            # Reload with the same data root: the block must persist.
            plugin2 = build_plugin(security_updates=security_updates)
            await plugin2.initialize()
            after_restart = FakeEvent(user="20")
            await plugin2.on_llm_request(after_restart, ProviderRequest("hi"))
            await plugin.terminate()
            await plugin2.terminate()
            return events, block, after_restart

        events, block, after_restart = asyncio.run(scenario())
        self.assertFalse(events[0].stopped)
        self.assertFalse(events[1].stopped)
        self.assertTrue(events[2].stopped, "3rd rapid request triggers the block")
        self.assertIsNotNone(block)
        self.assertTrue(after_restart.stopped, "block must survive a reload")
        self.assertTrue(
            any("临时限制" in t for t in after_restart.sent),
            "block notification mentions the restriction",
        )

    def test_unblock_command_restores_access(self):
        security_updates = {
            "anti_abuse_enabled": True,
            "rapid_request_threshold": 2,
            "rapid_request_window": 60,
            "consecutive_request_threshold": 50,
        }

        async def scenario():
            plugin = build_plugin(security_updates=security_updates)
            await plugin.initialize()
            await plugin.limit_migration_fresh(admin_event())
            for _ in range(2):
                await plugin.on_llm_request(FakeEvent(user="20"), ProviderRequest("hi"))
            unblock_event = admin_event()
            await plugin.limit_security_unblock(unblock_event, user_id="20")
            recovered = FakeEvent(user="20")
            await plugin.on_llm_request(recovered, ProviderRequest("hi"))
            await plugin.terminate()
            return unblock_event.result, recovered

        result, recovered = asyncio.run(scenario())
        self.assertIn("已解除", result)
        self.assertFalse(recovered.stopped)


class TestStatusCommand(PluginFlowCase):
    def test_limit_status_renders_and_respects_toggle(self):
        async def scenario():
            plugin = build_plugin()
            await plugin.initialize()
            await plugin.limit_migration_fresh(admin_event())
            normal = FakeEvent(user="20")
            await plugin.limit_status(normal)
            plugin.config["limits"]["allow_normal_users_check_limit"] = False
            blocked = FakeEvent(user="20", admin=False)
            await plugin.limit_status(blocked)
            allowed = FakeEvent(user="20", admin=True)
            await plugin.limit_status(allowed)
            await plugin.terminate()
            return normal.result, blocked.result, allowed.result

        normal_result, blocked_result, allowed_result = asyncio.run(scenario())
        self.assertIn("个人使用状态", normal_result)
        self.assertIn("没有权限", blocked_result)
        self.assertIn("个人使用状态", allowed_result)

    def test_exceeded_cooldown_suppresses_repeat_notices(self):
        async def scenario():
            plugin = build_plugin(
                updates={
                    "custom_messages": {
                        "zero_usage_reminder_enabled": True,
                        "zero_usage_reminder_cooldown": 300,
                    }
                }
            )
            await plugin.initialize()
            await plugin.limit_migration_fresh(admin_event())
            for _ in range(5):
                await plugin.on_llm_request(FakeEvent(user="20"), ProviderRequest("hi"))
            first = FakeEvent(user="20")
            await plugin.on_llm_request(first, ProviderRequest("hi"))
            second = FakeEvent(user="20")
            await plugin.on_llm_request(second, ProviderRequest("hi"))
            await plugin.terminate()
            return first.sent, second.sent

        first_sent, second_sent = asyncio.run(scenario())
        self.assertTrue(first_sent, "first denial notifies the user")
        self.assertEqual(second_sent, [], "cooldown suppresses the repeat notice")


class TestConfigEdits(PluginFlowCase):
    def test_limit_set_updates_config_and_snapshot(self):
        async def scenario():
            plugin = build_plugin()
            await plugin.initialize()
            event = admin_event(text="/limit set 42 10")
            await plugin.limit_set(event, user_id="42", limit=10)
            saved = len(plugin.config.saved)
            resolved = plugin.rules.user_limits.get("42")
            await plugin.terminate()
            return event.result, saved, resolved

        result, saved, resolved = asyncio.run(scenario())
        self.assertIn("42", result)
        self.assertGreaterEqual(saved, 1)
        self.assertEqual(resolved, 10)

    def test_save_failure_keeps_old_snapshot(self):
        def _boom():
            raise OSError("disk full")

        async def scenario():
            plugin = build_plugin()
            await plugin.initialize()
            plugin.config.save_config = _boom  # type: ignore[method-assign]
            event = admin_event()
            await plugin.limit_set(event, user_id="42", limit=10)
            resolved = plugin.rules.user_limits.get("42")
            await plugin.terminate()
            return event.result, resolved

        result, resolved = asyncio.run(scenario())
        self.assertIn("保存失败", result)
        self.assertIsNone(resolved, "old snapshot must remain active")

    def test_save_failure_rolls_back_in_memory_config(self):
        def _boom():
            raise OSError("disk full")

        async def scenario():
            plugin = build_plugin()
            await plugin.initialize()
            original = plugin.config["limits"]["user_limits"]
            plugin.config.save_config = _boom  # type: ignore[method-assign]
            event = admin_event()
            await plugin.limit_set(event, user_id="42", limit=10)
            after_fail = plugin.config["limits"]["user_limits"]
            await plugin.terminate()
            return original, after_fail

        original, after_fail = asyncio.run(scenario())
        self.assertEqual(after_fail, original, "in-memory config must roll back")

    def test_command_input_validation_and_ready_guards(self):
        async def scenario():
            plugin = build_plugin()
            # Before initialize(): ready is False
            sec_ev = admin_event()
            await plugin.limit_security_status(sec_ev)
            tp_ev = admin_event()
            await plugin.limit_timeperiod_resetperiod(tp_ev, user_id="20")

            await plugin.initialize()
            await plugin.limit_migration_fresh(admin_event())

            colon_ev = admin_event()
            await plugin.limit_set(colon_ev, user_id="bad:id", limit=5)

            zero_tp = admin_event()
            await plugin.limit_timeperiod_add(
                zero_tp, start_time="09:00", end_time="12:00", limit=0
            )

            bad_date = admin_event()
            await plugin.limit_analytics(bad_date, date_str="2026-99-99")

            multiline = admin_event(
                text="/limit messages set zero_usage_message 第一行\n第二行"
            )
            await plugin.limit_messages(multiline)
            saved_msg = plugin.rules.custom_messages.get("zero_usage_message")

            await plugin.terminate()
            return (
                sec_ev.result,
                tp_ev.result,
                colon_ev.result,
                zero_tp.result,
                bad_date.result,
                saved_msg,
            )

        sec_res, tp_res, colon_res, zero_res, bad_date_res, saved_msg = asyncio.run(
            scenario()
        )
        self.assertIn("尚未就绪", sec_res)
        self.assertIn("尚未就绪", tp_res)
        self.assertIn("冒号", colon_res)
        self.assertIn("大于0", zero_res)
        self.assertIn("YYYY-MM-DD", bad_date_res)
        self.assertEqual(saved_msg, "第一行\n第二行")

    def test_timeperiod_add_and_list(self):
        async def scenario():
            plugin = build_plugin()
            await plugin.initialize()
            add_event = admin_event()
            await plugin.limit_timeperiod_add(
                add_event, start_time="09:00", end_time="12:00", limit=3
            )
            list_event = admin_event()
            await plugin.limit_timeperiod_list(list_event)
            windows = plugin.rules.time_windows
            await plugin.terminate()
            return add_event.result, list_event.result, windows

        add_result, list_result, windows = asyncio.run(scenario())
        self.assertIn("已添加", add_result)
        self.assertIn("09:00 - 12:00", list_result)
        self.assertEqual(len(windows), 1)
        self.assertEqual(windows[0].limit, 3)

    def test_timeperiod_resetperiod_clears_windows_only(self):
        async def scenario():
            plugin = build_plugin(updates={"time_period_limits": "00:00-23:59:50:true"})
            await plugin.initialize()
            await plugin.limit_migration_fresh(admin_event())
            await plugin.on_llm_request(FakeEvent(user="20"), ProviderRequest("hi"))
            window_bucket = BucketKey(
                cycle_today(), "private", window_id_for("00:00", "23:59"), "", "20"
            )
            daily_bucket = BucketKey(cycle_today(), "private", "", "", "20")
            event = admin_event()
            await plugin.limit_timeperiod_resetperiod(event, user_id="20")
            window_after = await plugin.store.bucket_used(window_bucket)
            daily_after = await plugin.store.bucket_used(daily_bucket)
            await plugin.terminate()
            return event.result, window_after, daily_after

        result, window_after, daily_after = asyncio.run(scenario())
        self.assertIn("时段桶", result)
        self.assertEqual(window_after, 0)
        self.assertEqual(daily_after, 0, "window admits never create a daily bucket")


class TestResetCommand(PluginFlowCase):
    def test_period_option_clears_both_user_buckets(self):
        async def scenario():
            plugin = build_plugin()
            await plugin.initialize()
            try:
                await plugin.limit_migration_fresh(admin_event())
                cycle = plugin.rules.clock.cycle_date(datetime.datetime.now())
                daily = BucketKey(cycle, "private", "", "", "20")
                window = BucketKey(cycle, "individual", "window", "100", "20")
                shared = BucketKey(cycle, "shared", "window", "20", "")
                other = BucketKey(cycle, "individual", "window", "100", "21")
                for bucket in (daily, window, shared, other):
                    await plugin.store.admit(
                        bucket,
                        5,
                        cycle,
                        f"{cycle}-12",
                        bucket.user_id or "20",
                        bucket.group_id or None,
                    )

                invalid = admin_event()
                await plugin.limit_reset(invalid, "all", "period")
                self.assertIn("用法", invalid.result)
                self.assertEqual(await plugin.store.bucket_used(daily), 1)

                event = admin_event()
                await plugin.limit_reset(event, "20")
                self.assertIn("当期日额度", event.result)
                self.assertEqual(await plugin.store.bucket_used(daily), 0)
                self.assertEqual(await plugin.store.bucket_used(window), 1)
                await plugin.store.admit(daily, 5, cycle, f"{cycle}-12", "20", None)

                await plugin.limit_reset(event, "20", "period")
                self.assertIn("日额度和时段额度", event.result)
                self.assertEqual(await plugin.store.bucket_used(daily), 0)
                self.assertEqual(await plugin.store.bucket_used(window), 0)
                self.assertEqual(await plugin.store.bucket_used(shared), 1)
                self.assertEqual(await plugin.store.bucket_used(other), 1)
                self.assertEqual(
                    (await plugin.store.usage_by_day_total([cycle]))[cycle], 5
                )
            finally:
                await plugin.terminate()

        asyncio.run(scenario())


class TestMaintenance(PluginFlowCase):
    def test_restart_prunes_expired_history_without_waiting_six_hours(self):
        async def scenario():
            plugin = build_plugin()
            old_cycle = "2000-01-01"
            old_bucket = BucketKey(old_cycle, "private", "", "", "20")
            migration = plugin_module("core.migration")
            await plugin.store.open()
            try:
                await migration.confirm_fresh_start(plugin.store, "1", "now")
                await plugin.store.admit(
                    old_bucket, 5, old_cycle, f"{old_cycle}-12", "20", None
                )
            finally:
                await plugin.store.close()

            plugin = build_plugin()
            cleaned = asyncio.Event()
            prune_audit = plugin.store.prune_audit

            async def notify_after_cleanup(keep):
                result = await prune_audit(keep)
                cleaned.set()
                return result

            plugin.store.prune_audit = notify_after_cleanup
            await plugin.initialize()
            try:
                await asyncio.wait_for(cleaned.wait(), timeout=3)
                self.assertEqual(await plugin.store.bucket_used(old_bucket), 0)
                self.assertEqual(await plugin.store.usage_daily_rows([old_cycle]), [])
            finally:
                await plugin.terminate()

        asyncio.run(scenario())


class TestStorageFailure(PluginFlowCase):
    def test_admit_failure_fails_closed(self):
        async def boom(*args, **kwargs):
            raise StorageError("db locked")

        async def scenario():
            plugin = build_plugin()
            await plugin.initialize()
            await plugin.limit_migration_fresh(admin_event())
            plugin.quota._store.admit = boom  # type: ignore[method-assign]
            event = FakeEvent(user="20")
            await plugin.on_llm_request(event, ProviderRequest("hi"))
            await plugin.terminate()
            return event

        event = asyncio.run(scenario())
        self.assertTrue(event.stopped, "storage failure must deny the request")
        self.assertTrue(any("未记账" in t for t in event.sent))

    def test_block_check_storage_failure_fails_closed(self):
        async def boom(*args, **kwargs):
            raise StorageError("db unavailable")

        async def scenario():
            plugin = build_plugin()
            await plugin.initialize()
            await plugin.limit_migration_fresh(admin_event())
            plugin.guard._store.get_block = boom  # type: ignore[method-assign]
            event = FakeEvent(user="20")
            await plugin.on_llm_request(event, ProviderRequest("hi"))
            await plugin.terminate()
            return event

        event = asyncio.run(scenario())
        self.assertTrue(event.stopped, "block lookup failure must fail closed")
        self.assertTrue(any("暂不可用" in t for t in event.sent))

    def test_exempt_user_in_shared_group_renders_schema_template(self):
        async def scenario():
            plugin = build_plugin(
                updates={
                    "custom_messages": {
                        "limit_status_group_shared_message": (
                            "SHARED-{limit_type}:{usage}/{limit}"
                        )
                    }
                }
            )
            await plugin.initialize()
            await plugin.limit_migration_fresh(admin_event())
            ev = FakeEvent(user="99", group_id="100")
            await plugin.limit_status(ev)
            await plugin.terminate()
            return ev.result

        result = asyncio.run(scenario())
        self.assertIn("SHARED-群组专属限制:0/2", result)

    def test_cycle_list_and_bucket_rows_with_windows_and_priority(self):
        async def scenario():
            plugin = build_plugin(
                updates={
                    "daily_reset_time": "06:00",
                    "time_period_limits": "00:00-23:59:7:true",
                    "stats_retention_days": 180,
                }
            )
            await plugin.initialize()
            await plugin.limit_migration_fresh(admin_event())
            now = datetime.datetime(2026, 4, 17, 3, 0)
            cycles_7 = plugin.stats.cycle_list(7, now)
            cycles_180 = plugin.stats.cycle_list(180, now, max_days=365)
            # Admit one window bucket and one priority individual bucket
            wid = window_id_for("00:00", "23:59")
            await plugin.store.admit(
                BucketKey("2026-04-16", "private", wid, "", "20"),
                7,
                "2026-04-16",
                "2026-04-17-03",
                "20",
                None,
            )
            await plugin.store.admit(
                BucketKey("2026-04-16", "individual", "", "200", "12"),
                3,
                "2026-04-16",
                "2026-04-17-03",
                "12",
                "200",
            )
            rows = await plugin.stats.bucket_rows("2026-04-16")
            await plugin.terminate()
            return cycles_7, cycles_180, rows

        cycles_7, cycles_180, rows = asyncio.run(scenario())
        self.assertEqual(cycles_7[-1], "2026-04-16")
        self.assertEqual(len(cycles_180), 180)
        by_user = {r["user_id"]: r for r in rows}
        self.assertEqual(by_user["20"]["limit"], 7)
        self.assertEqual(by_user["20"]["limit_source"], "时间段限制")
        self.assertEqual(by_user["12"]["limit"], 3)
        self.assertEqual(by_user["12"]["limit_source"], "优先用户限制")


class TestPageApi(PluginFlowCase):
    def test_overview_users_trends_settings_endpoints(self):
        async def scenario():
            plugin = build_plugin()
            await plugin.initialize()
            await plugin.limit_migration_fresh(admin_event())
            await plugin.on_llm_request(FakeEvent(user="20"), ProviderRequest("hi"))
            fake_request.query = type(fake_request.query)({})
            overview = await plugin.handle_page_request("overview")
            fake_request.query = type(fake_request.query)({"scope": "private"})
            users = await plugin.handle_page_request("users")
            fake_request.query = type(fake_request.query)({"days": "90"})
            trends = await plugin.handle_page_request("trends")
            fake_request.query = type(fake_request.query)({})
            settings = await plugin.handle_page_request("settings")
            await plugin.terminate()
            return overview, users, trends, settings

        overview, users, trends, settings = asyncio.run(scenario())
        self.assertEqual(overview.status_code, 200)
        self.assertEqual(overview.data["totals"]["total"], 1)
        self.assertEqual(users.data["total"], 1)
        self.assertEqual(users.data["rows"][0]["scope"], "private")
        self.assertEqual(len(trends.data["rows"]), 90)
        self.assertIn("config_hint", settings.data)

    def test_unbounded_paging_is_clamped(self):
        async def scenario():
            plugin = build_plugin()
            await plugin.initialize()
            await plugin.limit_migration_fresh(admin_event())
            fake_request.query = type(fake_request.query)(
                {
                    "page": "0",
                    "page_size": "99999",
                }
            )
            response = await plugin.handle_page_request("users")
            await plugin.terminate()
            return response.data

        data = asyncio.run(scenario())
        self.assertEqual(data["page"], 1)
        self.assertEqual(data["page_size"], 100)

    def test_dispatcher_requires_ready_instance(self):
        """The module-level dispatcher resolves the live instance per request."""
        from core.page import _make_dispatcher

        async def scenario():
            plugin = build_plugin()
            # Not initialized: star_cls not wired, ready False.
            plugin.context._stars[0].star_cls = plugin
            dispatcher = _make_dispatcher(plugin.context, "overview")
            fake_request.query = type(fake_request.query)({})
            response = await dispatcher()
            await plugin.terminate()
            return response

        response = asyncio.run(scenario())
        self.assertEqual(response.status_code, 503)


def plugin_state():
    return "plugin terminated"


if __name__ == "__main__":
    unittest.main()

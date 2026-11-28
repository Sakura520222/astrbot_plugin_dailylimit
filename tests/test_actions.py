"""Page-driven config actions: whitelist validation, shared edit path,
audit trail and quick ops."""

from __future__ import annotations

import asyncio
import datetime
import shutil
import unittest
from pathlib import Path

try:
    import aiosqlite  # noqa: F401

    HAS_AIOSQLITE = True
except ImportError:
    HAS_AIOSQLITE = False

from fake_astrbot import ProviderRequest
from fake_astrbot import request as fake_request
from helpers import FakeEvent, build_plugin, isolated_data_root, plugin_module

_storage = plugin_module("core.storage")
TEST_ROOT = Path(__file__).resolve().parents[1] / ".test_runtime"


@unittest.skipUnless(HAS_AIOSQLITE, "aiosqlite is required for action tests")
class ActionsCase(unittest.TestCase):
    def setUp(self):
        isolated_data_root(self._testMethodName)

    def tearDown(self):
        shutil.rmtree(TEST_ROOT, ignore_errors=True)

    def run_scenario(self, coro_fn, updates=None, security_updates=None):
        """One loop per scenario: build → initialize → fresh → run → close."""

        async def wrapper():
            plugin = build_plugin(updates, security_updates)
            await plugin.initialize()
            await plugin.actions.dispatch({"action": "migration_fresh"}, "tester")
            try:
                return await coro_fn(plugin)
            finally:
                await plugin.terminate()

        return asyncio.run(wrapper())


class TestFieldValidation(ActionsCase):
    def test_set_field_updates_config_and_snapshot(self):
        async def scenario(plugin):
            ok, message = await plugin.actions.dispatch(
                {"action": "set_field", "key": "default_daily_limit", "value": 42},
                "tester",
            )
            saved = len(plugin.config.saved)
            snapshot_value = plugin.rules.default_daily_limit
            return (
                ok,
                message,
                saved,
                snapshot_value,
                plugin.config["limits"]["default_daily_limit"],
            )

        ok, message, saved, snapshot_value, config_value = self.run_scenario(scenario)
        self.assertTrue(ok)
        self.assertIn("默认", message)
        self.assertGreaterEqual(saved, 1)
        self.assertEqual(snapshot_value, 42)
        self.assertEqual(config_value, 42)

    def test_unknown_field_rejected(self):
        async def scenario(plugin):
            return await plugin.actions.dispatch(
                {"action": "set_field", "key": "redis_password", "value": "x"},
                "tester",
            )

        ok, message = self.run_scenario(scenario)
        self.assertFalse(ok)
        self.assertIn("不支持", message)

    def test_out_of_range_rejected(self):
        async def scenario(plugin):
            return await plugin.actions.dispatch(
                {"action": "set_field", "key": "default_daily_limit", "value": -1},
                "tester",
            )

        ok, message = self.run_scenario(scenario)
        self.assertFalse(ok)
        self.assertIn("需在", message)

    def test_bool_type_enforced(self):
        async def scenario(plugin):
            return await plugin.actions.dispatch(
                {"action": "set_field", "key": "anti_abuse_enabled", "value": "yes"},
                "tester",
            )

        ok, _message = self.run_scenario(scenario)
        self.assertFalse(ok)

    def test_reset_time_validated(self):
        async def scenario(plugin):
            bad = await plugin.actions.dispatch(
                {"action": "set_field", "key": "daily_reset_time", "value": "25:00"},
                "tester",
            )
            good = await plugin.actions.dispatch(
                {"action": "set_field", "key": "daily_reset_time", "value": "06:30"},
                "tester",
            )
            return bad, good, plugin.rules.clock.reset_time_text

        bad, good, reset_text = self.run_scenario(scenario)
        self.assertFalse(bad[0])
        self.assertTrue(good[0])
        self.assertEqual(reset_text, "06:30")


class TestListAndEntityActions(ActionsCase):
    def test_exempt_list_add_remove(self):
        async def scenario(plugin):
            ok1, _ = await plugin.actions.dispatch(
                {"action": "add_list_item", "key": "exempt_users", "item": "888"},
                "tester",
            )
            ok2, _ = await plugin.actions.dispatch(
                {"action": "remove_list_item", "key": "exempt_users", "item": "888"},
                "tester",
            )
            return ok1, ok2, list(plugin.rules.exempt_users)

        ok1, ok2, exempt = self.run_scenario(scenario)
        self.assertTrue(ok1 and ok2)
        self.assertNotIn("888", exempt)

    def test_id_charset_rejects_colon(self):
        async def scenario(plugin):
            return await plugin.actions.dispatch(
                {"action": "add_list_item", "key": "exempt_users", "item": "12:34"},
                "tester",
            )

        ok, message = self.run_scenario(scenario)
        self.assertFalse(ok)
        self.assertIn("不能包含冒号", message)

    def test_user_limit_set_remove(self):
        async def scenario(plugin):
            ok1, _ = await plugin.actions.dispatch(
                {"action": "set_user_limit", "user_id": "777", "limit": 9},
                "tester",
            )
            value = plugin.rules.user_limits.get("777")
            ok2, _ = await plugin.actions.dispatch(
                {"action": "remove_user_limit", "user_id": "777"},
                "tester",
            )
            return ok1, value, ok2, plugin.rules.user_limits.get("777")

        ok1, value, ok2, after = self.run_scenario(scenario)
        self.assertTrue(ok1 and ok2)
        self.assertEqual(value, 9)
        self.assertIsNone(after)

    def test_group_mode_and_limit(self):
        async def scenario(plugin):
            await plugin.actions.dispatch(
                {"action": "set_group_limit", "group_id": "555", "limit": 7},
                "tester",
            )
            await plugin.actions.dispatch(
                {"action": "set_group_mode", "group_id": "555", "mode": "individual"},
                "tester",
            )
            return (
                plugin.rules.group_limits.get("555"),
                plugin.rules.group_modes.get("555"),
            )

        limit, mode = self.run_scenario(scenario)
        self.assertEqual(limit, 7)
        self.assertEqual(mode, "individual")

    def test_window_add_toggle_remove(self):
        async def scenario(plugin):
            ok1, _ = await plugin.actions.dispatch(
                {
                    "action": "add_window",
                    "start_time": "09:00",
                    "end_time": "12:00",
                    "limit": 4,
                },
                "tester",
            )
            ok2, _ = await plugin.actions.dispatch(
                {"action": "set_window_enabled", "index": 1, "enabled": False},
                "tester",
            )
            disabled = plugin.rules.time_windows[-1].enabled
            ok3, _ = await plugin.actions.dispatch(
                {"action": "remove_window", "index": 1},
                "tester",
            )
            return ok1, ok2, disabled, ok3, len(plugin.rules.time_windows)

        ok1, ok2, disabled, ok3, count = self.run_scenario(scenario)
        self.assertTrue(ok1 and ok2 and ok3)
        self.assertFalse(disabled)
        self.assertEqual(count, 0)

    def test_window_index_out_of_range(self):
        async def scenario(plugin):
            return await plugin.actions.dispatch(
                {"action": "remove_window", "index": 5},
                "tester",
            )

        ok, message = self.run_scenario(scenario)
        self.assertFalse(ok)
        self.assertIn("索引无效", message)


class TestPresetsAndQuickOps(ActionsCase):
    def test_apply_preset_updates_fields(self):
        async def scenario(plugin):
            ok, message = await plugin.actions.dispatch(
                {"action": "apply_preset", "preset": "strict"}, "tester"
            )
            return (
                ok,
                message,
                plugin.rules.default_daily_limit,
                plugin.rules.security.anti_abuse_enabled,
                plugin.rules.security.auto_block_duration,
            )

        ok, message, default_limit, anti_abuse, duration = self.run_scenario(scenario)
        self.assertTrue(ok)
        self.assertIn("严格", message)
        self.assertEqual(default_limit, 10)
        self.assertTrue(anti_abuse)
        self.assertEqual(duration, 600)

    def test_unknown_preset_rejected(self):
        async def scenario(plugin):
            return await plugin.actions.dispatch(
                {"action": "apply_preset", "preset": "turbo"}, "tester"
            )

        ok, message = self.run_scenario(scenario)
        self.assertFalse(ok)
        self.assertIn("未知预设", message)

    def test_reset_quota_user_and_audit(self):
        async def scenario(plugin):
            await plugin.on_llm_request(FakeEvent(user="20"), ProviderRequest("hi"))
            ok, message = await plugin.actions.dispatch(
                {"action": "reset_quota_user", "user_id": "20"}, "tester"
            )
            cycle = plugin.rules.clock.cycle_date(datetime.datetime.now())
            used = await plugin.store.bucket_used(
                _storage.BucketKey(cycle, "private", "", "", "20")
            )
            audit = await plugin.store.recent_audit(5)
            return ok, message, used, audit

        ok, message, used, audit = self.run_scenario(scenario)
        self.assertTrue(ok)
        self.assertEqual(used, 0)
        self.assertTrue(audit)
        self.assertEqual(audit[0]["action"], "reset_quota_user")
        self.assertEqual(audit[0]["username"], "tester")
        self.assertEqual(audit[0]["ok"], 1)

    def test_unblock_and_migration_fresh_audited(self):
        async def scenario(plugin):
            await plugin.actions.dispatch(
                {"action": "security_unblock", "user_id": "31"}, "boss"
            )
            ok, message = await plugin.actions.dispatch(
                {"action": "migration_fresh"}, "boss"
            )
            state = await plugin.store.get_meta("migration_state")
            audit = await plugin.store.recent_audit(2)
            return ok, message, state, audit

        ok, message, state, audit = self.run_scenario(scenario)
        self.assertTrue(ok)
        self.assertIn("全新开始", message)
        self.assertEqual(state, "fresh_confirmed")
        self.assertEqual(audit[0]["username"], "boss")

    def test_rejected_actions_are_audited_too(self):
        async def scenario(plugin):
            await plugin.actions.dispatch(
                {"action": "set_field", "key": "nope", "value": 1}, "tester"
            )
            return await plugin.store.recent_audit(1)

        audit = self.run_scenario(scenario)
        self.assertEqual(audit[0]["ok"], 0)

    def test_unknown_action_rejected(self):
        async def scenario(plugin):
            return await plugin.actions.dispatch({"action": "rm_rf"}, "tester")

        ok, message = self.run_scenario(scenario)
        self.assertFalse(ok)
        self.assertIn("未知操作", message)

    def test_non_dict_payload_rejected(self):
        async def scenario(plugin):
            return await plugin.actions.dispatch(["not", "a", "dict"], "tester")

        ok, message = self.run_scenario(scenario)
        self.assertFalse(ok)


class TestPageConfigEndpoint(ActionsCase):
    def test_post_config_endpoint_end_to_end(self):
        async def scenario(plugin):
            fake_request._json_body = {
                "action": "set_user_limit",
                "user_id": "900",
                "limit": 12,
            }
            response = await plugin.handle_page_request("config")
            fake_request._json_body = {"action": "set_field", "key": "nope"}
            rejected = await plugin.handle_page_request("config")
            fake_request._json_body = None
            settings = await plugin.handle_page_request("settings")
            return response, rejected, settings

        response, rejected, settings = self.run_scenario(scenario)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.data["ok"])
        self.assertIn("900", response.data["message"])
        self.assertEqual(rejected.status_code, 400)
        self.assertEqual(rejected.data["status"], "error")
        # settings exposes the editable payload for the control panel
        self.assertIn("fields", settings.data)
        self.assertIn("presets", settings.data)
        self.assertIn("recent_audit", settings.data)
        self.assertEqual(settings.data["user_limits"].get("900"), 12)
        # field_specs exposes min/max bounds and fields never leak None defaults
        self.assertEqual(
            settings.data["field_specs"]["rapid_request_threshold"]["min"], 1
        )
        self.assertEqual(settings.data["fields"]["rapid_request_threshold"], 10)

    def test_client_cannot_spoof_username_or_overwrite_imported_state(self):
        async def scenario(plugin):
            fake_request.username = "real_admin"
            fake_request._json_body = {
                "action": "migration_fresh",
                "_username": "spoofed_attacker",
            }
            resp = await plugin.handle_page_request("config")
            record = await plugin.store.get_meta("migration_fresh_confirmed")
            audit = await plugin.store.recent_audit(1)
            # Mark imported and confirm migration_fresh is rejected
            plugin.migration_state = "imported"
            rejected = await plugin.handle_page_request("config")
            fake_request._json_body = None
            return resp, record, audit, rejected

        resp, record, audit, rejected = self.run_scenario(scenario)
        self.assertEqual(resp.status_code, 200)
        self.assertIn("real_admin", record)
        self.assertNotIn("spoofed_attacker", record)
        self.assertEqual(audit[0]["username"], "real_admin")
        self.assertNotIn("spoofed_attacker", audit[0]["detail"])
        self.assertEqual(rejected.status_code, 400)
        self.assertIn("不可覆盖", rejected.data["message"])

    def test_clear_all_skip_patterns_keeps_empty_and_add_preserves_defaults(self):
        async def scenario(plugin):
            # Remove default key to verify adding seeds from defaults
            plugin.config["limits"].pop("skip_patterns", None)
            await plugin.actions.dispatch(
                {"action": "add_list_item", "key": "skip_patterns", "item": "!"},
                "tester",
            )
            after_add = plugin.rules.skip_patterns
            for pat in list(after_add):
                await plugin.actions.dispatch(
                    {"action": "remove_list_item", "key": "skip_patterns", "item": pat},
                    "tester",
                )
            return after_add, plugin.rules.skip_patterns

        after_add, after_clear = self.run_scenario(scenario)
        self.assertEqual(after_add, ("#", "*", "!"))
        self.assertEqual(after_clear, ())

    def test_post_route_registered(self):
        from fake_astrbot import Context
        from helpers import FakeStarMetadata, import_plugin_main

        main = import_plugin_main()
        context = Context()
        context._stars = [FakeStarMetadata(main.__name__)]
        config = {
            "limits": {"default_daily_limit": 5, "daily_reset_time": "00:00"},
            "security": {},
        }
        main.DailyLimitPlugin(context, config)
        methods = {entry[0]: entry[2] for entry in context.registered_web_apis}
        self.assertEqual(methods.get("/daily_limit/config"), ["POST"])
        self.assertEqual(methods.get("/daily_limit/overview"), ["GET"])


if __name__ == "__main__":
    unittest.main()

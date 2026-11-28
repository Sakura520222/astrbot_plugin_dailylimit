"""Negative-permission regression on REAL decorator registration.

The v2.8.x release shipped ``/limit set`` without an ADMIN filter (P0 in the
refactor plan). These tests import main.py with real decorator mechanics and
assert every management command carries the permission filter, while the two
user commands stay unfiltered.
"""

from __future__ import annotations

import unittest

from fake_astrbot import REGISTRY, PermissionType
from helpers import import_plugin_main, registered_commands


class TestRealRegistration(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.main = import_plugin_main()

    def test_management_commands_require_admin(self):
        """Every /limit subcommand must carry the ADMIN permission filter."""
        managed = [
            reg for reg in registered_commands() if reg.path.startswith("limit.")
        ]
        self.assertGreater(len(managed), 20, "sanity: the limit group must be loaded")
        missing = [
            reg.path
            for reg in managed
            if not any(
                ann.get("kind") == "permission"
                and ann.get("value") == PermissionType.ADMIN
                for ann in reg.annotations
            )
        ]
        self.assertEqual(missing, [], f"commands missing ADMIN filter: {missing}")

    def test_user_commands_stay_open(self):
        """limit_status and 限制帮助 remain available to everyone."""
        paths = {reg.path for reg in registered_commands()}
        self.assertIn("limit_status", paths)
        self.assertIn("限制帮助", paths)
        for reg in registered_commands():
            if reg.path in ("limit_status", "限制帮助"):
                permissions = [
                    ann for ann in reg.annotations if ann.get("kind") == "permission"
                ]
                self.assertEqual(permissions, [], reg.path)

    def test_limit_set_is_registered_with_admin(self):
        """Explicit regression for the shipped ``/limit set`` permission gap."""
        target = next(reg for reg in registered_commands() if reg.path == "limit.set")
        values = [
            ann.get("value")
            for ann in target.annotations
            if ann.get("kind") == "permission"
        ]
        self.assertIn(PermissionType.ADMIN, values)

    def test_real_subgroups_registered(self):
        """security/resettime/timeperiod/migration are real subgroups."""
        paths = {reg.path for reg in REGISTRY if reg.kind == "group"}
        for expected in (
            "limit.security",
            "limit.resettime",
            "limit.timeperiod",
            "limit.migration",
        ):
            self.assertIn(expected, paths)

    def test_llm_hook_registered(self):
        hooks = [
            reg
            for reg in REGISTRY
            if any(
                ann.get("kind") == "hook" and ann.get("value") == "on_llm_request"
                for ann in reg.annotations
            )
        ]
        self.assertEqual(len(hooks), 1)
        self.assertEqual(hooks[0].func.__name__, "on_llm_request")

    def test_page_routes_registered_once(self):
        """Six fixed GET routes under /daily_limit/ are registered at build."""
        from fake_astrbot import Context
        from helpers import isolated_data_root

        isolated_data_root("registration_routes")
        context = Context()
        from helpers import FakeStarMetadata

        context._stars = [FakeStarMetadata(self.main.__name__)]
        config = {
            "limits": {
                "default_daily_limit": 5,
                "skip_patterns": ["#"],
                "daily_reset_time": "00:00",
                "custom_messages": {},
            },
            "security": {},
        }
        self.main.DailyLimitPlugin(context, config)
        routes = {entry[0] for entry in context.registered_web_apis}
        for endpoint in (
            "overview",
            "users",
            "groups",
            "trends",
            "export",
            "settings",
        ):
            self.assertIn(f"/daily_limit/{endpoint}", routes)
        methods = {entry[0]: entry[2] for entry in context.registered_web_apis}
        get_routes = {
            endpoint: methods.get(f"/daily_limit/{endpoint}")
            for endpoint in (
                "overview",
                "users",
                "groups",
                "trends",
                "export",
                "settings",
            )
        }
        self.assertTrue(all(m == ["GET"] for m in get_routes.values()))
        self.assertEqual(methods.get("/daily_limit/config"), ["POST"])


if __name__ == "__main__":
    unittest.main()

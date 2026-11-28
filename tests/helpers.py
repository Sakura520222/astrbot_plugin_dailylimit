"""Shared helpers: real import of main.py through the fake astrbot package."""

from __future__ import annotations

import asyncio
import importlib
import sys
import time
import types
from pathlib import Path

from fake_astrbot import REGISTRY, Context, StarTools, install, request

ROOT = Path(__file__).resolve().parents[1]
PKG_NAME = "dlplugin_under_test"

METADATA_VERSION = "3.0.0"

DEFAULT_CONFIG = {
    "limits": {
        "default_daily_limit": 5,
        "exempt_users": ["99"],
        "priority_users": ["12"],
        "user_limits": "11:4\n12:3",
        "group_limits": "100:2\n200:3",
        "group_mode_settings": "200:individual",
        "time_period_limits": "",
        "skip_patterns": ["#", "*"],
        "daily_reset_time": "00:00",
        "allow_normal_users_check_limit": True,
        "custom_messages": {"zero_usage_reminder_enabled": False},
        "stats_retention_days": 30,
    },
    "security": {"anti_abuse_enabled": False},
}


class FakeEvent:
    """Test double for AstrMessageEvent with the members main.py uses."""

    def __init__(self, user="20", group_id=None, text="hello", admin=False):
        self.user_id = str(user)
        self.group_id = group_id
        self.message_str = text
        self.admin = admin
        self.stopped = False
        self.sent: list = []
        self.result: str | None = None

    def get_sender_id(self):
        return self.user_id

    def get_group_id(self):
        return self.group_id

    def get_message_type(self):
        from fake_astrbot import MessageType

        return (
            MessageType.GROUP_MESSAGE
            if self.group_id is not None
            else MessageType.PRIVATE_MESSAGE
        )

    def get_sender_name(self):
        return "tester"

    def is_admin(self):
        return self.admin

    def stop_event(self):
        self.stopped = True

    async def send(self, message_chain):
        self.sent.append(message_chain.text)

    def set_result(self, result):
        self.result = result.text


class FakeStarMetadata:
    def __init__(self, module_path: str, name="daily_limit", version=METADATA_VERSION):
        self.module_path = module_path
        self.name = name
        self.version = version
        self.activated = True
        self.star_cls = None


def ensure_fake_astrbot() -> None:
    install()
    StarTools.data_root = ROOT / ".test_runtime" / "plugin_data"
    StarTools.data_root.mkdir(parents=True, exist_ok=True)


def import_plugin_main():
    """Import main.py as a package submodule with relative imports active."""
    ensure_fake_astrbot()
    if PKG_NAME in sys.modules and f"{PKG_NAME}.main" in sys.modules:
        return sys.modules[f"{PKG_NAME}.main"]
    package = types.ModuleType(PKG_NAME)
    package.__path__ = [str(ROOT)]
    sys.modules[PKG_NAME] = package
    module = importlib.import_module(f"{PKG_NAME}.main")
    return module


def plugin_module(submodule: str):
    """Import one ``core`` submodule through the SAME package instance the
    plugin uses, so exception classes and isinstance checks match."""
    import_plugin_main()
    return importlib.import_module(f"{PKG_NAME}.{submodule}")


def build_plugin(updates=None, security_updates=None):
    """Construct a real DailyLimitPlugin against fakes (assembly only)."""
    from fake_astrbot import AstrBotConfig

    main = import_plugin_main()
    config = AstrBotConfig(_deep_copy_config(DEFAULT_CONFIG))
    if updates:
        config["limits"].update(updates)
    if security_updates:
        config["security"].update(security_updates)
    context = Context()
    context._stars = [FakeStarMetadata(main.__name__)]
    plugin = main.DailyLimitPlugin(context, config)
    return plugin


def ready_plugin(plugin):
    """initialize() against the current StarTools.data_root; returns plugin."""
    run(plugin.initialize())
    return plugin


def isolated_data_root(name: str) -> None:
    """Point StarTools at a fresh data dir (call before build_plugin)."""
    ensure_fake_astrbot()
    StarTools.data_root = ROOT / ".test_runtime" / name
    StarTools.data_root.mkdir(parents=True, exist_ok=True)


def run(coro):
    return asyncio.run(coro)


def make_request_event(*, user="20", group=None, text="hello", prompt="hello", admin=False):
    return FakeEvent(user, group, text, admin)


def set_query(values: dict) -> None:
    request.query = type(request.query)(values)


def _deep_copy_config(base):
    import copy

    return copy.deepcopy(base)


def registered_commands() -> list:
    return [reg for reg in REGISTRY if reg.kind == "command"]

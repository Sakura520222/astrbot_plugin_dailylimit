"""Real-host smoke check: import the plugin through actual AstrBot sources.

Run against a real ``astrbot`` package (CI checks out upstream AstrBot and
points ``ASTRBOT_SOURCE`` at it). This validates the surface the fake
package cannot: real decorator mechanics, metadata/ViewSpec validation,
the config schema loader and the host registration registry.

Usage:
    python tests/real_host_smoke.py [repo_root]

Exit code 0 means the plugin loads under the real host contract.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def main() -> int:
    repo_root = Path(sys.argv[1]) if len(sys.argv) > 1 else ROOT
    astrbot_source = os.environ.get("ASTRBOT_SOURCE")
    if astrbot_source:
        sys.path.insert(0, astrbot_source)
    else:
        # Walk up from the plugin dir looking for the host repo (the plugin
        # usually lives at <host>/data/plugins/<name>).
        host_root = next(
            (
                parent
                for parent in (repo_root, *repo_root.parents)
                if (parent / "astrbot").is_dir()
            ),
            None,
        )
        if host_root is None:
            print(
                "No astrbot sources found (set ASTRBOT_SOURCE or run inside "
                "the host repo); skipping real-host smoke."
            )
            return 0
        sys.path.insert(0, str(host_root))

    import astrbot  # noqa: F401 - proves the host package resolves

    # 1) metadata validation through the host's own loader
    from astrbot.core.star.star_manager import PluginManager

    metadata = PluginManager._load_plugin_metadata(str(repo_root))
    assert metadata is not None, "metadata.yaml failed to load"
    assert metadata.name == "daily_limit", metadata.name

    # The plugin page is served via the host's views/ auto-discovery on all
    # supported hosts; the metadata `views` declaration is an optional
    # enhancement that older hosts (e.g. 4.27.x) simply do not parse. Verify
    # the declaration only when the host supports it.
    entry = Path(repo_root) / "views" / "dashboard" / "index.html"
    assert entry.is_file(), f"view entry missing: {entry}"
    views = getattr(metadata, "views", None)
    if views:
        assert views[0].name == "dashboard", metadata.views
        declared_entry = Path(repo_root) / views[0].entry
        assert declared_entry.is_file(), f"declared entry missing: {declared_entry}"
        print(
            f"metadata OK: {metadata.name} {metadata.version} "
            f"({metadata.astrbot_version}); views declaration parsed: "
            f"{views[0].name}/{views[0].target}"
        )
    else:
        print(
            f"metadata OK: {metadata.name} {metadata.version} "
            f"({metadata.astrbot_version}); no views declaration parsing on "
            f"this host — page resolves via views/ auto-discovery"
        )

    # 2) config schema acceptance (types and structure)
    from astrbot.core.config.astrbot_config import AstrBotConfig

    schema = json.loads((repo_root / "_conf_schema.json").read_text(encoding="utf-8"))
    config_path = repo_root / ".smoke_config_tmp.json"
    try:
        AstrBotConfig(config_path=str(config_path), schema=schema)
    finally:
        config_path.unlink(missing_ok=True)
    print("config schema OK")

    # 3) real import: decorators execute against host registration.
    # The host imports plugins as ``data.plugins.<name>.main``; in CI the
    # plugin checkout is not under the host tree, so register a namespace
    # shim that maps that module path onto this repo (locally the real
    # layout exists and the shim simply shadows it identically).
    import importlib
    import types

    plugin_pkg = "data.plugins.astrbot_plugin_dailylimit"
    for parent in ("data", "data.plugins"):
        if parent not in sys.modules:
            stub = types.ModuleType(parent)
            stub.__path__ = []
            sys.modules[parent] = stub
    shim = types.ModuleType(plugin_pkg)
    shim.__path__ = [str(repo_root)]
    sys.modules[plugin_pkg] = shim
    module = importlib.import_module(plugin_pkg + ".main")
    print(f"import OK: {module.DailyLimitPlugin.__module__}")

    # 4) every limit subcommand carries a real ADMIN permission filter
    from astrbot.core.star.filter.command import CommandFilter
    from astrbot.core.star.filter.permission import (
        PermissionType,
        PermissionTypeFilter,
    )
    from astrbot.core.star.star_handler import star_handlers_registry

    handlers = star_handlers_registry.get_handlers_by_module_name(module.__name__)
    assert handlers, "no handlers registered with the real host"
    commands = {}
    for handler in handlers:
        for command_filter in handler.event_filters:
            if not isinstance(command_filter, CommandFilter):
                continue
            names = command_filter.get_complete_command_names()
            if not any(name.startswith("limit ") for name in names):
                continue
            assert any(
                isinstance(f, PermissionTypeFilter)
                and f.permission_type == PermissionType.ADMIN
                for f in handler.event_filters
            ), f"subcommand missing ADMIN: {handler.handler_name}"
            commands[handler.handler_name] = command_filter
    assert len(commands) > 20, "limit subcommands missing from real registry"
    print(
        f"registration OK: {len(handlers)} handlers, "
        f"{len(commands)} limit subcommands ADMIN-filtered"
    )

    # 5) bind reset arguments through the registered host command filter.
    reset_filter = commands["limit_reset"]
    for command, expected in (
        ("limit reset all", {"target": "all", "argument": ""}),
        ("limit reset 0020", {"target": "0020", "argument": ""}),
        ("limit reset 0020 period", {"target": "0020", "argument": "period"}),
        ("limit reset group 0100", {"target": "group", "argument": "0100"}),
    ):
        extras = {}
        event = types.SimpleNamespace(
            is_at_or_wake_command=True,
            get_message_str=lambda: command,
            set_extra=extras.__setitem__,
        )
        assert reset_filter.filter(event, {}), command
        assert extras["parsed_params"] == expected, extras
    print("reset command argument binding OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())

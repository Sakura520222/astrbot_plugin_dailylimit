"""A fake ``astrbot`` package with REAL decorator registration semantics.

The refactor plan explicitly rejects the old AST-based fixtures (they strip
decorators, so they cannot prove real registration). These fakes implement
the same decorator mechanics the host uses — ``filter.command_group`` returns
a registrar object whose ``command``/``group`` record child handlers, and
``permission_type`` annotates the same function object — so tests can assert
the actual decorator stack, including the ``/limit set`` ADMIN regression.
"""

from __future__ import annotations

import sys
import types
from dataclasses import dataclass, field
from pathlib import Path

# ---------------------------------------------------------------------------
# registration records
# ---------------------------------------------------------------------------


@dataclass
class Registration:
    kind: str  # command | group | hook
    path: str  # e.g. "limit" or "limit.set"
    func: object

    @property
    def annotations(self) -> list:
        # Read live: decorators apply bottom-up, so permission/hook
        # annotations land on the func after the command decorator ran.
        return getattr(self.func, "_dl_annotations", [])


REGISTRY: list[Registration] = []


def _annotate(func, annotation) -> None:
    if not hasattr(func, "_dl_annotations"):
        func._dl_annotations = []
    func._dl_annotations.append(annotation)


class PermissionType:
    ADMIN = "admin"
    MEMBER = "member"


def permission_type(permission):
    def decorator(func):
        # Host semantics: the group decorators replace the method with a
        # registrar object, which cannot carry a permission handler.
        if isinstance(func, _GroupRegistrar):
            raise TypeError(
                "permission_type cannot be applied to a command group; "
                "decorate each subcommand instead"
            )
        _annotate(func, {"kind": "permission", "value": permission})
        return func

    return decorator


def event_message_type(event_type):
    def decorator(func):
        _annotate(func, {"kind": "event_message_type", "value": event_type})
        return func

    return decorator


def command(name, alias=None, **kwargs):
    def decorator(func):
        REGISTRY.append(
            Registration("command", name, func)
        )
        return func

    return decorator


class _GroupRegistrar:
    """Mimics the host's RegisteringCommandable."""

    def __init__(self, path: str) -> None:
        self.path = path

    def command(self, name, alias=None, **kwargs):
        def decorator(func):
            REGISTRY.append(
                Registration(
                    "command",
                    f"{self.path}.{name}",
                    func,
                )
            )
            return func

        return decorator

    def group(self, name, alias=None):
        sub = _GroupRegistrar(f"{self.path}.{name}")

        def decorator(func):
            REGISTRY.append(
                Registration(
                    "group",
                    sub.path,
                    func,
                )
            )
            return sub

        return decorator


def command_group(name, alias=None, **kwargs):
    """Top-level group: decorator that replaces the method with a registrar
    (matching the host's RegisteringCommandable behaviour)."""
    registrar = _GroupRegistrar(name)

    def decorator(func):
        REGISTRY.append(
            Registration(
                "group",
                name,
                func,
            )
        )
        return registrar

    return decorator


def on_llm_request(**kwargs):
    def decorator(func):
        _annotate(func, {"kind": "hook", "value": "on_llm_request"})
        REGISTRY.append(Registration("hook", "on_llm_request", func))
        return func

    return decorator


def on_astrbot_loaded(**kwargs):
    def decorator(func):
        _annotate(func, {"kind": "hook", "value": "on_astrbot_loaded"})
        REGISTRY.append(Registration("hook", "on_astrbot_loaded", func))
        return func

    return decorator


# ---------------------------------------------------------------------------
# runtime doubles
# ---------------------------------------------------------------------------


class _Logger:
    def __init__(self) -> None:
        self.entries: list[tuple[str, str]] = []

    def info(self, message, *args):
        self.entries.append(("info", str(message) % args if args else str(message)))

    def warning(self, message, *args):
        self.entries.append(("warning", str(message) % args if args else str(message)))

    def error(self, message, *args):
        self.entries.append(("error", str(message) % args if args else str(message)))


logger = _Logger()


class AstrBotConfig(dict):
    def __init__(self, contents=None):
        super().__init__(contents or {})
        self.saved: list[dict] = []

    def save_config(self):
        import copy

        self.saved.append(copy.deepcopy(dict(self)))


class Star:
    def __init__(self, context) -> None:
        self.context = context


class StarTools:
    data_root = Path(".dl_test_data")

    @classmethod
    def get_data_dir(cls, plugin_name=None) -> Path:
        path = Path(cls.data_root) / (plugin_name or "unknown")
        path.mkdir(parents=True, exist_ok=True)
        return path


class Context:
    """Minimal Context double: records web API registrations."""

    def __init__(self) -> None:
        self.registered_web_apis: list[tuple] = []
        self.sent: list[tuple[str, object]] = []

    def register_web_api(self, route, view_handler, methods, desc) -> None:
        for idx, api in enumerate(self.registered_web_apis):
            if api[0] == route and methods == api[2]:
                self.registered_web_apis[idx] = (route, view_handler, methods, desc)
                return
        self.registered_web_apis.append((route, view_handler, methods, desc))

    def get_all_stars(self):
        return self._stars

    def get_registered_star(self, name):
        for star in self._stars:
            if star.name == name:
                return star
        return None

    def get_platform_inst(self, platform_id):
        return getattr(self, "platforms", {}).get(platform_id)

    async def send_message(self, session, message_chain):
        self.sent.append((session, message_chain))
        return True


class MessageType:
    GROUP_MESSAGE = "GroupMessageEvent"
    PRIVATE_MESSAGE = "FriendMessageEvent"


class MessageChain:
    def __init__(self) -> None:
        self.chain: list[tuple] = []

    def message(self, text):
        self.chain.append(("message", text))
        return self

    def at(self, name, user_id):
        self.chain.append(("at", name, user_id))
        return self

    @property
    def text(self):
        return "".join(str(item[1]) for item in self.chain if item[0] == "message")


class MessageEventResult(MessageChain):
    pass


class AstrMessageEvent:
    pass


class ProviderRequest:
    def __init__(self, prompt: str = "hello") -> None:
        self.prompt = prompt


class _Query:
    def __init__(self, values=None) -> None:
        self.values = dict(values or {})

    def get(self, name, default=None, type=None):
        value = self.values.get(name, default)
        if type is not None and not isinstance(value, type):
            try:
                return type(value)
            except (TypeError, ValueError):
                return default
        return value


class RequestProxy:
    """Stands in for astrbot.api.web.request (handler-scoped)."""

    query = _Query()
    username = "tester"
    _json_body: object = None

    async def json(self, default=None):
        if self._json_body is not None:
            return self._json_body
        return default


request = RequestProxy()


def json_response(data=None, *, status_code=200, headers=None):
    import types

    return types.SimpleNamespace(
        kind="json", data=data, status_code=status_code, headers=headers
    )


def error_response(message, *, status_code=400, data=None, headers=None):
    import types

    return types.SimpleNamespace(
        kind="error",
        data={"status": "error", "message": message, "data": data},
        status_code=status_code,
        headers=headers,
    )


def get_astrbot_plugin_data_path() -> str:
    return str(StarTools.data_root)


# ---------------------------------------------------------------------------
# installer
# ---------------------------------------------------------------------------


def install() -> None:
    """Populate ``sys.modules`` with the fake ``astrbot`` package tree."""
    if "astrbot" in sys.modules and getattr(
        sys.modules["astrbot"], "_dl_fake", False
    ):
        return

    astrbot = types.ModuleType("astrbot")
    astrbot._dl_fake = True

    api = types.ModuleType("astrbot.api")
    api.AstrBotConfig = AstrBotConfig
    api.logger = logger

    event = types.ModuleType("astrbot.api.event")
    event.AstrMessageEvent = AstrMessageEvent
    event.MessageChain = MessageChain
    event.MessageEventResult = MessageEventResult

    event_filter_mod = types.ModuleType("astrbot.api.event.filter")
    event_filter_mod.filter = event_filter_mod
    event_filter_mod.PermissionType = PermissionType
    event_filter_mod.permission_type = permission_type
    event_filter_mod.event_message_type = event_message_type
    event_filter_mod.command = command
    event_filter_mod.command_group = command_group
    event_filter_mod.on_llm_request = on_llm_request
    event_filter_mod.on_astrbot_loaded = on_astrbot_loaded

    platform = types.ModuleType("astrbot.api.platform")
    platform.MessageType = MessageType

    provider = types.ModuleType("astrbot.api.provider")
    provider.ProviderRequest = ProviderRequest

    star = types.ModuleType("astrbot.api.star")
    star.Context = Context
    star.Star = Star
    star.StarTools = StarTools

    util = types.ModuleType("astrbot.api.util")
    util.get_astrbot_plugin_data_path = get_astrbot_plugin_data_path

    web = types.ModuleType("astrbot.api.web")
    web.request = request
    web.json_response = json_response
    web.error_response = error_response

    modules = {
        "astrbot": astrbot,
        "astrbot.api": api,
        "astrbot.api.event": event,
        "astrbot.api.event.filter": event_filter_mod,
        "astrbot.api.platform": platform,
        "astrbot.api.provider": provider,
        "astrbot.api.star": star,
        "astrbot.api.util": util,
        "astrbot.api.web": web,
    }
    for name, module in modules.items():
        sys.modules[name] = module
    astrbot.api = api

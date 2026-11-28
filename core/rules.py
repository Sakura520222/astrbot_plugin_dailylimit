"""Rule parsing and the immutable runtime snapshot.

The historical multi-line text formats are preserved verbatim (plan 3.1):

- ``ID:count``            → user/group specific daily limit (0 means zero
  quota, never "unlimited")
- ``ID:shared|individual``→ group counting mode
- ``HH:MM-HH:MM:count[:enabled]`` → time window with per-window budget

Parsing keeps the old reader semantics exactly: IDs stay strings (leading
zeros preserved), the last duplicate wins, invalid lines are skipped with a
warning, and disabled windows keep their position in the list. A ``#``
prefix is *not* a comment: ``# 123:50`` parses as ID ``"# 123"`` just like
the old parser did; editors that want comment semantics must rewrite the
config explicitly.

``RulesSnapshot`` is immutable and published atomically; chat-command
edits go through :func:`serialize_id_limit_lines` /
:func:`serialize_time_window_lines` so saved text stays canonical.
"""

from __future__ import annotations

import datetime
import hashlib
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from types import MappingProxyType

from .cycles import CycleClock, build_clock, parse_reset_time

_TRUE_FLAGS = {"true", "1", "yes", "y"}
_WINDOW_LINE_RE = re.compile(
    r"\s*(\d{1,2}:\d{1,2})\s*-\s*(\d{1,2}:\d{1,2})\s*:\s*([+-]?\d+)"
    r"(?:\s*:\s*([^:]*))?\s*"
)


def _config_lines(value: object) -> list[str]:
    """Split a config value into stripped non-empty lines (str or list)."""
    if isinstance(value, str):
        text = value.strip()
        return [line.strip() for line in text.split("\n") if line.strip()]
    if isinstance(value, (list, tuple)):
        return [str(item).strip() for item in value if str(item).strip()]
    if value is None:
        return []
    text = str(value).strip()
    return [line.strip() for line in text.split("\n") if line.strip()]


def parse_id_limit_lines(
    value: object,
    label: str,
) -> tuple[dict[str, int], list[str]]:
    """Parse ``ID:count`` lines into a dict plus parse warnings.

    Duplicates keep the last value (old behavior) and emit a warning.
    """
    limits: dict[str, int] = {}
    warnings: list[str] = []
    for index, line in enumerate(_config_lines(value), start=1):
        if ":" not in line:
            warnings.append(f"{label} 第 {index} 行格式错误（缺少冒号）: {line}")
            continue
        entity_id, _, count_text = line.partition(":")
        entity_id = entity_id.strip()
        try:
            count = int(count_text.strip())
        except ValueError:
            warnings.append(f"{label} 第 {index} 行次数不是整数: {line}")
            continue
        if not entity_id:
            warnings.append(f"{label} 第 {index} 行缺少 ID: {line}")
            continue
        if entity_id in limits:
            warnings.append(
                f"{label} 第 {index} 行 ID {entity_id} 重复，保留最后一次设置"
            )
        limits[entity_id] = count
    return limits, warnings


def parse_group_mode_lines(
    value: object,
) -> tuple[dict[str, str], list[str]]:
    """Parse ``ID:shared|individual`` lines with old reader semantics."""
    modes: dict[str, str] = {}
    warnings: list[str] = []
    for index, line in enumerate(_config_lines(value), start=1):
        if ":" not in line:
            warnings.append(f"群组模式 第 {index} 行格式错误（缺少冒号）: {line}")
            continue
        group_id, _, mode = line.partition(":")
        group_id = group_id.strip()
        mode = mode.strip()
        if not group_id or mode not in ("shared", "individual"):
            warnings.append(f"群组模式 第 {index} 行格式错误: {line}")
            continue
        if group_id in modes:
            warnings.append(
                f"群组模式 第 {index} 行群组 {group_id} 重复，保留最后一次设置"
            )
        modes[group_id] = mode
    return modes, warnings


def window_id_for(start_time: str, end_time: str) -> str:
    """Stable identity for a window: reordering, enabling or budget edits
    keep it; changing the start or end creates a new one."""
    start = _normalize_clock_text(start_time)
    end = _normalize_clock_text(end_time)
    digest = hashlib.sha256(f"{start}-{end}".encode()).hexdigest()[:24]
    return f"v2_{digest}"


def _normalize_clock_text(time_text: str) -> str:
    hour, minute = (int(part) for part in time_text.split(":"))
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise ValueError(f"invalid time: {time_text}")
    return f"{hour:02d}:{minute:02d}"


def _time_in_window(now_text: str, start_text: str, end_text: str) -> bool:
    """Boundary-inclusive window check with cross-midnight wrap (old rules)."""
    now = datetime.datetime.strptime(now_text, "%H:%M")
    start = datetime.datetime.strptime(start_text, "%H:%M")
    end = datetime.datetime.strptime(end_text, "%H:%M")
    if start <= end:
        return start <= now <= end
    return now >= start or now <= end


@dataclass(frozen=True)
class TimeWindow:
    """One configured time window with its own budget."""

    start_time: str
    end_time: str
    limit: int
    enabled: bool = True
    window_id: str = field(default="", compare=False)

    def __post_init__(self) -> None:
        if not self.window_id:
            object.__setattr__(
                self, "window_id", window_id_for(self.start_time, self.end_time)
            )

    def covers(self, now_text: str) -> bool:
        """Whether ``now_text`` (``HH:MM``) falls inside this window."""
        return _time_in_window(now_text, self.start_time, self.end_time)

    def as_dict(self) -> dict:
        """Plain dict for rendering and the Page API."""
        return {
            "start_time": self.start_time,
            "end_time": self.end_time,
            "limit": self.limit,
            "enabled": self.enabled,
            "window_id": self.window_id,
        }


def parse_time_window_lines(
    value: object,
) -> tuple[list[TimeWindow], list[str]]:
    """Parse ``HH:MM-HH:MM:count[:enabled]`` lines, keeping disabled ones
    in their saved order (legacy index compatibility)."""
    windows: list[TimeWindow] = []
    warnings: list[str] = []
    for index, line in enumerate(_config_lines(value), start=1):
        match = _WINDOW_LINE_RE.fullmatch(line)
        if match is None:
            warnings.append(f"时间段限制 第 {index} 行格式错误: {line}")
            continue
        start_text, end_text, count_text, flag = match.groups()
        if parse_reset_time(start_text) is None or parse_reset_time(end_text) is None:
            warnings.append(f"时间段限制 第 {index} 行时间格式错误: {line}")
            continue
        enabled = True if flag is None else flag.strip().lower() in _TRUE_FLAGS
        windows.append(
            TimeWindow(
                start_time=start_text,
                end_time=end_text,
                limit=int(count_text),
                enabled=enabled,
            )
        )
    return windows, warnings


def serialize_id_limit_lines(limits: Mapping[str, int]) -> str:
    """Serialize ``ID:count`` pairs back to canonical text."""
    return "\n".join(f"{entity_id}:{count}" for entity_id, count in limits.items())


def serialize_group_mode_lines(modes: Mapping[str, str]) -> str:
    """Serialize ``ID:mode`` pairs back to canonical text."""
    return "\n".join(f"{group_id}:{mode}" for group_id, mode in modes.items())


def serialize_time_window_lines(windows: list[TimeWindow]) -> str:
    """Serialize windows back to canonical ``HH:MM-HH:MM:count:flag`` text."""
    lines = []
    for window in windows:
        lines.append(
            f"{window.start_time}-{window.end_time}:{window.limit}:"
            f"{'true' if window.enabled else 'false'}"
        )
    return "\n".join(lines)


@dataclass(frozen=True)
class SecuritySettings:
    """Anti-abuse settings read from the ``security`` config section."""

    anti_abuse_enabled: bool = False
    rapid_request_threshold: int = 10
    rapid_request_window: int = 10
    consecutive_request_threshold: int = 5
    consecutive_request_window: int = 30
    auto_block_duration: int = 300
    block_notification_template: str = (
        "检测到异常使用行为，您已被临时限制使用{auto_block_duration}秒"
    )
    admin_notification_enabled: bool = True
    admin_notify_umos: tuple[str, ...] = ()
    notification_cooldown: int = 300


@dataclass(frozen=True)
class DisplaySettings:
    """Chat display switches, exceeded-reminder cooldown, and usage tip."""

    show_remaining_count: bool = True
    show_progress_bar: bool = True
    usage_tip: str = "每日限制次数会在重置时间自动恢复"
    zero_usage_reminder_enabled: bool = True
    zero_usage_reminder_cooldown: int = 300


@dataclass(frozen=True)
class RulesSnapshot:
    """One complete, immutable view of the effective rules."""

    default_daily_limit: int
    exempt_users: tuple[str, ...]
    priority_users: tuple[str, ...]
    user_limits: Mapping[str, int]
    group_limits: Mapping[str, int]
    group_modes: Mapping[str, str]
    time_windows: tuple[TimeWindow, ...]
    skip_patterns: tuple[str, ...]
    clock: CycleClock
    display: DisplaySettings
    custom_messages: Mapping[str, str]
    security: SecuritySettings
    warnings: tuple[str, ...] = ()

    def is_exempt(self, user_id: str) -> bool:
        """Exempt users are unlimited, uncounted, and never blocked."""
        return user_id in self.exempt_users

    def is_priority(self, user_id: str) -> bool:
        return user_id in self.priority_users

    def group_mode(self, group_id: str | None) -> str:
        """Counting mode for a group chat; ``individual`` for private chats."""
        if not group_id:
            return "individual"
        return self.group_modes.get(str(group_id), "shared")

    def window_at(self, now_text: str) -> TimeWindow | None:
        """First enabled window covering ``now_text`` (order preserved)."""
        for window in self.time_windows:
            if window.enabled and window.covers(now_text):
                return window
        return None

    def daily_limit_for(
        self,
        user_id: str,
        group_id: str | None,
        now_text: str,
    ) -> tuple[int, str, TimeWindow | None]:
        """Resolve the effective budget, its source label and active window.

        Precedence (old contract): time window > priority user > user
        specific > group specific > default. Priority users fall back to
        their personal limit (or the default) instead of the group limit.

        Args:
            now_text: One ``HH:MM`` reading taken once per request.
        """
        window = self.window_at(now_text)
        if window is not None:
            return window.limit, "time_period", window
        if self.is_priority(user_id):
            return (
                self.user_limits.get(user_id, self.default_daily_limit),
                "priority",
                None,
            )
        if user_id in self.user_limits:
            return self.user_limits[user_id], "user", None
        if group_id and str(group_id) in self.group_limits:
            return self.group_limits[str(group_id)], "group", None
        return self.default_daily_limit, "default", None

    def skip_message(self, message_str: str) -> bool:
        """Whether the message text starts with any skip pattern."""
        if not message_str or not self.skip_patterns:
            return False
        return any(message_str.startswith(p) for p in self.skip_patterns)

    def custom_message(self, key: str, default: str) -> str:
        return self.custom_messages.get(key, default)


def _as_bool(value: object, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    return default


def _as_int(value: object, default: int) -> int:
    if isinstance(value, bool):
        return default
    if isinstance(value, int):
        return value
    try:
        return int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return default


def _as_str_list(value: object) -> tuple[str, ...]:
    if isinstance(value, str):
        items = [item.strip() for item in value.split("\n")]
    elif isinstance(value, (list, tuple)):
        items = [str(item).strip() for item in value]
    else:
        items = []
    return tuple(item for item in items if item)


def build_rules_snapshot(limits: Mapping, security: Mapping | None) -> RulesSnapshot:
    """Parse the config sections into one snapshot, collecting warnings.

    The snapshot never mutates the config; a later save publishes a whole
    new snapshot (plan 3.1: atomic snapshot publishing).
    """
    warnings: list[str] = []

    user_limits, user_warnings = parse_id_limit_lines(
        limits.get("user_limits", ""), "用户限制"
    )
    group_limits, group_warnings = parse_id_limit_lines(
        limits.get("group_limits", ""), "群组限制"
    )
    group_modes, mode_warnings = parse_group_mode_lines(
        limits.get("group_mode_settings", "")
    )
    windows, window_warnings = parse_time_window_lines(
        limits.get("time_period_limits", "")
    )

    warnings.extend(user_warnings)
    warnings.extend(group_warnings)
    warnings.extend(mode_warnings)
    warnings.extend(window_warnings)

    clock, clock_warning = build_clock(limits)
    if clock_warning:
        warnings.append(clock_warning)

    security = security or {}

    def _clamped_sec_int(key: str, default: int, minimum: int) -> int:
        val = _as_int(security.get(key), default)
        if val < minimum:
            warnings.append(f"security.{key} 小于 {minimum}，已按 {minimum} 处理")
            return minimum
        return val

    security_settings = SecuritySettings(
        anti_abuse_enabled=_as_bool(security.get("anti_abuse_enabled"), False),
        rapid_request_threshold=_clamped_sec_int("rapid_request_threshold", 10, 1),
        rapid_request_window=_clamped_sec_int("rapid_request_window", 10, 1),
        consecutive_request_threshold=_clamped_sec_int(
            "consecutive_request_threshold", 5, 1
        ),
        consecutive_request_window=_clamped_sec_int(
            "consecutive_request_window", 30, 1
        ),
        auto_block_duration=_clamped_sec_int("auto_block_duration", 300, 1),
        block_notification_template=str(
            security.get(
                "block_notification_template",
                SecuritySettings.block_notification_template,
            )
            if not isinstance(security.get("block_notification_template"), dict)
            else SecuritySettings.block_notification_template
        ),
        admin_notification_enabled=_as_bool(
            security.get("admin_notification_enabled"), True
        ),
        admin_notify_umos=_as_str_list(security.get("admin_notify")),
        notification_cooldown=_clamped_sec_int("notification_cooldown", 300, 0),
    )

    custom_messages_raw = limits.get("custom_messages", {})
    custom_messages = (
        {
            str(key): str(value)
            for key, value in custom_messages_raw.items()
            if isinstance(value, str)
        }
        if isinstance(custom_messages_raw, dict)
        else {}
    )
    zero_reminder_enabled = _as_bool(
        custom_messages_raw.get("zero_usage_reminder_enabled")
        if isinstance(custom_messages_raw, dict)
        else None,
        True,
    )
    zero_reminder_cooldown = max(
        0,
        _as_int(
            custom_messages_raw.get("zero_usage_reminder_cooldown")
            if isinstance(custom_messages_raw, dict)
            else None,
            300,
        ),
    )

    default_limit = _as_int(limits.get("default_daily_limit"), 20)
    if default_limit < 0:
        warnings.append("default_daily_limit 为负数，已按 0 处理")
        default_limit = 0

    raw_skip = limits.get("skip_patterns")
    skip_patterns = (
        ("#", "*")
        if "skip_patterns" not in limits or raw_skip is None
        else _as_str_list(raw_skip)
    )

    return RulesSnapshot(
        default_daily_limit=default_limit,
        exempt_users=_as_str_list(limits.get("exempt_users")),
        priority_users=_as_str_list(limits.get("priority_users")),
        user_limits=MappingProxyType(user_limits),
        group_limits=MappingProxyType(group_limits),
        group_modes=MappingProxyType(group_modes),
        time_windows=tuple(windows),
        skip_patterns=skip_patterns,
        clock=clock,
        display=DisplaySettings(
            show_remaining_count=_as_bool(limits.get("show_remaining_count"), True),
            show_progress_bar=_as_bool(limits.get("show_progress_bar"), True),
            usage_tip=str(limits.get("usage_tip", DisplaySettings.usage_tip)),
            zero_usage_reminder_enabled=zero_reminder_enabled,
            zero_usage_reminder_cooldown=zero_reminder_cooldown,
        ),
        custom_messages=MappingProxyType(custom_messages),
        security=security_settings,
        warnings=tuple(warnings),
    )

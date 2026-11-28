"""Chat message rendering: progress bars, status texts, exceeded notices.

Pure functions over :class:`StatusView` / :class:`Decision` and the rules
snapshot — no I/O, no clocks. Templates come from the config's
``custom_messages`` section with the historical defaults as fallbacks.
"""

from __future__ import annotations

from .quota import Decision, StatusView, limit_source_text
from .rules import DisplaySettings, RulesSnapshot


def generate_progress_bar(usage: int, limit: int, bar_length: int = 10) -> str:
    """Text progress bar; empty string for a zero limit (old behaviour)."""
    if limit <= 0:
        return ""
    percentage = (usage / limit) * 100
    filled_length = min(bar_length, max(0, int(bar_length * usage // limit)))
    bar = "█" * filled_length + "░" * (bar_length - filled_length)
    return f"[{bar}] {percentage:.1f}%"


def _usage_tip(display: DisplaySettings, remaining: int | None, limit: int) -> str:
    if display.usage_tip:
        return display.usage_tip
    if remaining is None:
        return "✅ 次数充足"
    if remaining <= 0:
        return "⚠️ 今日次数已用完，请明天再试"
    if limit > 0 and remaining <= limit * 0.2:
        return "⚠️ 剩余次数较少，请谨慎使用"
    if limit > 0 and remaining <= limit * 0.5:
        return "💡 剩余次数适中，可继续使用"
    return "✅ 剩余次数充足，可放心使用"


def _render_template(
    rules: RulesSnapshot, key: str, default: str, **kwargs: object
) -> str:
    template = rules.custom_message(key, default)
    try:
        return template.format(**kwargs)
    except (KeyError, IndexError, ValueError):
        # A broken custom template must never hide the status; fall back to
        # the built-in default.
        try:
            return default.format(**kwargs)
        except Exception:  # noqa: BLE001 - last resort: raw default
            return default


def build_exceeded_message(
    rules: RulesSnapshot,
    view: StatusView | Decision,
    user_name: str,
) -> str:
    """Message sent when a request is denied for an exhausted bucket."""
    usage = view.usage
    limit = view.limit if view.limit is not None else 0
    group_name = f"群组({view.group_id})" if view.group_id else "群组"
    in_shared = view.in_shared_group
    if view.group_id and in_shared:
        key = "zero_usage_group_shared_message"
        default = (
            "本群组AI访问次数已达上限（{usage}/{limit}），"
            "请稍后再试或联系管理员提升限额。"
        )
    elif view.group_id:
        key = "zero_usage_group_individual_message"
        default = (
            "您在本群组的AI访问次数已达上限（{usage}/{limit}），"
            "请稍后再试或联系管理员提升限额。"
        )
    else:
        key = "zero_usage_message"
        default = (
            "您的AI访问次数已达上限（{usage}/{limit}），"
            "请稍后再试或联系管理员提升限额。"
        )
    return _render_template(
        rules,
        key,
        default,
        usage=usage,
        limit=limit,
        remaining=max(0, limit - usage),
        user_name=user_name or "用户",
        group_name=group_name,
    )


def build_status_message(rules: RulesSnapshot, view: StatusView) -> str:
    """Build the ``/limit_status`` reply for one user context."""
    display = rules.display
    clock_text = view.reset_time_text

    if view.exempt:
        group_context = "在本群组" if view.group_id else ""
        message = _render_template(
            rules,
            "limit_status_exempt_message",
            "🎉 您{group_context}没有调用次数限制（豁免用户）",
            group_context=group_context,
        )
        if view.group_id and view.group_mode == "shared":
            # Exempt users may still inspect the group's public budget.
            shared_usage, shared_limit, shared_source = view.shared_budget or (
                0,
                0,
                "default",
            )
            shared_remaining = max(0, shared_limit - shared_usage)
            shared_bar = (
                generate_progress_bar(shared_usage, shared_limit)
                if display.show_progress_bar
                else ""
            )
            message += "\n\n" + _render_template(
                rules,
                "limit_status_group_shared_message",
                "👥 群组共享模式\n📊 本期已使用：{usage}/{limit} 次"
                + (f"\n📈 {shared_bar}" if display.show_progress_bar else "")
                + (
                    f"\n🎯 剩余次数：{shared_remaining} 次"
                    if display.show_remaining_count
                    else ""
                )
                + f"\n\n💡 使用提示：{display.usage_tip}"
                + f"\n🔄 每日重置时间：{clock_text}",
                limit_type=limit_source_text(shared_source),
                usage=shared_usage,
                limit=shared_limit,
                remaining=shared_remaining,
                progress_bar=shared_bar,
                usage_tip=display.usage_tip,
                reset_time=clock_text,
            )
        message += _render_window_block(rules, view)
        return message

    limit = view.limit if view.limit is not None else 0
    usage = view.usage
    remaining = view.remaining
    progress_bar = (
        generate_progress_bar(usage, limit) if display.show_progress_bar else ""
    )
    remaining_text = remaining if display.show_remaining_count else None
    tip = _usage_tip(display, remaining, limit)

    if view.group_id and view.group_mode == "shared":
        base = f"👥 群组共享模式\n📊 本期已使用：{usage}/{limit} 次"
        if display.show_progress_bar:
            base += f"\n📈 {progress_bar}"
        if remaining_text is not None:
            base += f"\n🎯 剩余次数：{remaining_text} 次"
        base += (
            f"\n\n💡 使用提示：{tip}\n🔄 每日重置时间：{clock_text}"
            f"\n📦 统计口径：{view.bucket_desc}"
        )
        message = _render_template(
            rules,
            "limit_status_group_shared_message",
            base,
            limit_type="群组限制",
            usage=usage,
            limit=limit,
            progress_bar=progress_bar,
            remaining=remaining_text if remaining_text is not None else remaining,
            usage_tip=tip,
            reset_time=clock_text,
        )
    elif view.group_id:
        base = f"👤 个人独立模式\n📊 本期已使用：{usage}/{limit} 次"
        if display.show_progress_bar:
            base += f"\n📈 {progress_bar}"
        if remaining_text is not None:
            base += f"\n🎯 剩余次数：{remaining_text} 次"
        base += (
            f"\n\n💡 使用提示：{tip}\n🔄 每日重置时间：{clock_text}"
            f"\n📦 统计口径：{view.bucket_desc}"
        )
        message = _render_template(
            rules,
            "limit_status_group_individual_message",
            base,
            limit_type="用户限制",
            usage=usage,
            limit=limit,
            progress_bar=progress_bar,
            remaining=remaining_text if remaining_text is not None else remaining,
            usage_tip=tip,
            reset_time=clock_text,
        )
    else:
        base = f"👤 个人使用状态\n📊 本期已使用：{usage}/{limit} 次"
        if display.show_progress_bar:
            base += f"\n📈 {progress_bar}"
        if remaining_text is not None:
            base += f"\n🎯 剩余次数：{remaining_text} 次"
        base += (
            f"\n\n💡 使用提示：{tip}\n🔄 每日重置时间：{clock_text}"
            f"\n📦 统计口径：{view.bucket_desc}"
        )
        message = _render_template(
            rules,
            "limit_status_private_message",
            base,
            usage=usage,
            limit=limit,
            progress_bar=progress_bar,
            remaining=remaining_text if remaining_text is not None else remaining,
            usage_tip=tip,
            reset_time=clock_text,
        )

    message += _render_window_block(rules, view)
    return message


def _render_window_block(rules: RulesSnapshot, view: StatusView) -> str:
    """Append active-window information when a window is in effect."""
    window = view.window
    if window is None:
        return ""
    window_usage = view.window_usage if view.window_usage is not None else 0
    window_remaining = max(0, window.limit - window_usage)
    progress = generate_progress_bar(window_usage, window.limit)
    return "\n" + _render_template(
        rules,
        "limit_status_time_period_message",
        "\n⏰ 当前处于时间段限制：{start_time}-{end_time}"
        "\n📋 时间段限制：{time_period_limit} 次"
        "\n📊 时间段内已使用：{time_period_usage}/{time_period_limit} 次"
        "\n📈 {time_period_progress}"
        "\n🎯 时间段内剩余：{time_period_remaining} 次"
        "\nℹ️ 时段结束后按当日额度重新判定；不保证日额度仍有余量",
        start_time=window.start_time,
        end_time=window.end_time,
        time_period_limit=window.limit,
        time_period_usage=window_usage,
        time_period_progress=progress,
        time_period_remaining=window_remaining,
    )


def build_reminder_text(view_in_shared: bool, remaining: int) -> str:
    """Remaining-count reminder at 1/3/5 (old thresholds preserved)."""
    if view_in_shared:
        return f"💡 提醒：本群组剩余AI调用次数为 {remaining} 次"
    return f"💡 提醒：您剩余AI调用次数为 {remaining} 次"


def build_block_notification(
    template: str,
    user_name: str,
    reason: str,
    duration: float,
    remaining_seconds: float,
) -> str:
    """User-facing block notification rendered from the configured template."""
    minutes = int(remaining_seconds // 60)
    seconds = int(remaining_seconds % 60)
    for key, value in (
        ("{user_name}", user_name),
        ("{reason}", reason),
        ("{auto_block_duration}", str(int(duration))),
        ("{duration}", str(int(duration))),
        ("{remaining_time}", f"{minutes}分{seconds}秒"),
    ):
        template = template.replace(key, value)
    return template

"""Admin notifications through explicitly configured UMOs.

Contract (refactor plan 3.2.5): notifications go only to explicitly
configured unified message origins (``security.admin_notify``); the plugin
never guesses a platform instance name. Failures are logged and retried no
earlier than after the notification cooldown — a failed notification never
changes an enforcement decision (blocks are applied before notifying).
"""

from __future__ import annotations

import time

from astrbot.api.event import MessageChain  # type: ignore


class NotificationThrottle:
    """Per-key cooldown bookkeeping (bounded)."""

    def __init__(self, max_entries: int = 1024) -> None:
        self._last: dict[str, float] = {}
        self._max_entries = max_entries

    def ready(self, key: str, cooldown: float, now_ts: float) -> bool:
        """Whether ``key`` may notify again."""
        last = self._last.get(key)
        return last is None or (now_ts - last) >= cooldown

    def mark(self, key: str, now_ts: float) -> None:
        """Record that ``key`` was just notified."""
        self._last[key] = now_ts
        if len(self._last) > self._max_entries:
            for stale_key in list(self._last.keys()):
                self._last.pop(stale_key, None)
                if len(self._last) <= self._max_entries // 2:
                    break


def build_block_notice(user_id: str, reason: str, duration: float) -> str:
    """Admin-facing notice text for one abuse block."""
    blocked_at = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime())
    return (
        "🛡️ 防刷机制通知\n"
        "══════════\n"
        f"• 用户ID：{user_id}\n"
        f"• 限制原因：{reason}\n"
        f"• 限制时长：{int(duration)}秒\n"
        f"• 限制时间：{blocked_at}\n"
        "\n💡 如需解除限制，请使用命令：\n"
        f"/limit security unblock {user_id}"
    )


async def notify_admins(
    context,
    umos: tuple[str, ...],
    text: str,
) -> int:
    """Send one notice to every configured UMO.

    Args:
        context: AstrBot ``Context`` (used for platform verification).
        umos: Explicit admin UMOs from the snapshot settings.
        text: Notice text.

    Returns:
        Number of successful sends. Failures are logged, never raised:
        notification is best-effort and must not affect enforcement.
    """
    from astrbot.api import logger  # type: ignore

    delivered = 0
    for umo in umos:
        try:
            # Verify the platform instance exists before sending so a
            # misconfigured UMO logs a clear warning instead of a stack trace.
            platform_name = umo.split(":", 1)[0] if ":" in umo else umo
            if context.get_platform_inst(platform_name) is None:
                logger.warning(
                    "通知 UMO %s 的平台实例 %s 不存在，跳过", umo, platform_name
                )
                continue
            ok = await context.send_message(umo, MessageChain().message(text))
            if ok:
                delivered += 1
            else:
                logger.warning("通知 UMO %s 发送失败（未匹配平台会话）", umo)
        except Exception as exc:  # noqa: BLE001 - notify is best-effort
            logger.warning("向 %s 发送管理员通知失败: %s", umo, exc)
    return delivered

"""Rule parsing semantics: the historical formats preserved verbatim."""

from __future__ import annotations

import unittest

from core.rules import (
    TimeWindow,
    build_rules_snapshot,
    parse_group_mode_lines,
    parse_id_limit_lines,
    parse_time_window_lines,
    serialize_id_limit_lines,
    window_id_for,
)


class TestIdLimitLines(unittest.TestCase):
    def test_basic_and_duplicate_last_wins(self):
        limits, warnings = parse_id_limit_lines("123:10\n456:20\n123:30", "用户限制")
        self.assertEqual(limits, {"123": 30, "456": 20})
        self.assertEqual(len(warnings), 1)
        self.assertIn("重复", warnings[0])

    def test_leading_zeros_preserved(self):
        limits, _ = parse_id_limit_lines("000123:5", "用户限制")
        self.assertIn("000123", limits)
        self.assertNotIn("123", limits)

    def test_zero_means_zero_quota(self):
        limits, _ = parse_id_limit_lines("123:0", "用户限制")
        self.assertEqual(limits["123"], 0)

    def test_negative_count_is_a_valid_parse(self):
        # Negative values parse (old reader accepted them); the snapshot
        # clamp only guards the default limit. Editors must validate.
        limits, _ = parse_id_limit_lines("123:-5", "用户限制")
        self.assertEqual(limits["123"], -5)

    def test_invalid_lines_warn_with_line_numbers(self):
        limits, warnings = parse_id_limit_lines("abc\n123:x\n:5\nok:7", "用户限制")
        self.assertEqual(limits, {"ok": 7})
        self.assertEqual(len(warnings), 3)
        self.assertIn("第 1 行", warnings[0])
        self.assertIn("第 2 行", warnings[1])
        self.assertIn("第 3 行", warnings[2])

    def test_list_config_value_supported(self):
        limits, _ = parse_id_limit_lines(["123:4", " 456:8 "], "用户限制")
        self.assertEqual(limits, {"123": 4, "456": 8})

    def test_hash_prefixed_lines_are_not_comments(self):
        """``# 123:50`` parses as ID "# 123" exactly like the old reader."""
        limits, _ = parse_id_limit_lines("# 123:50", "用户限制")
        self.assertEqual(limits, {"# 123": 50})

    def test_serialize_roundtrip(self):
        limits = {"123": 5, "000456": 0}
        text = serialize_id_limit_lines(limits)
        parsed, warnings = parse_id_limit_lines(text, "用户限制")
        self.assertEqual(parsed, limits)
        self.assertEqual(warnings, [])


class TestGroupModeLines(unittest.TestCase):
    def test_valid_modes(self):
        modes, warnings = parse_group_mode_lines("100:shared\n200:individual")
        self.assertEqual(modes, {"100": "shared", "200": "individual"})
        self.assertEqual(warnings, [])

    def test_invalid_mode_warns(self):
        modes, warnings = parse_group_mode_lines("100:shared_or_not")
        self.assertEqual(modes, {})
        self.assertEqual(len(warnings), 1)


class TestTimeWindows(unittest.TestCase):
    def test_parse_keeps_disabled_in_order(self):
        windows, warnings = parse_time_window_lines(
            "09:00-12:00:10:true\n14:00-18:00:20:false\n22:00-02:00:5"
        )
        self.assertEqual(len(windows), 3)
        self.assertFalse(windows[1].enabled)
        self.assertTrue(windows[2].enabled)
        self.assertEqual(warnings, [])

    def test_cross_midnight_window_matches(self):
        windows, _ = parse_time_window_lines("22:00-02:00:5")
        self.assertTrue(windows[0].covers("23:30"))
        self.assertTrue(windows[0].covers("01:15"))
        self.assertFalse(windows[0].covers("12:00"))

    def test_boundary_inclusive(self):
        windows, _ = parse_time_window_lines("09:00-12:00:10")
        self.assertTrue(windows[0].covers("09:00"))
        self.assertTrue(windows[0].covers("12:00"))
        self.assertFalse(windows[0].covers("12:01"))

    def test_window_id_stable_across_edits(self):
        base = window_id_for("09:00", "12:00")
        self.assertEqual(window_id_for("9:00", "12:00"), base)  # normalization
        self.assertEqual(TimeWindow("09:00", "12:00", 10, True).window_id, base)
        self.assertEqual(TimeWindow("09:00", "12:00", 99, False).window_id, base)
        self.assertNotEqual(window_id_for("09:01", "12:00"), base)

    def test_invalid_line_warns(self):
        windows, warnings = parse_time_window_lines("25:00-26:00:5")
        self.assertEqual(windows, [])
        self.assertEqual(len(warnings), 1)


class TestSnapshot(unittest.TestCase):
    def _snapshot(self, limits_overrides=None, security=None):
        limits = {
            "default_daily_limit": 5,
            "exempt_users": ["99"],
            "priority_users": ["12"],
            "user_limits": "11:4\n12:3",
            "group_limits": "100:2",
            "group_mode_settings": "200:individual",
            "time_period_limits": "",
            "skip_patterns": ["#", "*"],
            "daily_reset_time": "00:00",
        }
        limits.update(limits_overrides or {})
        return build_rules_snapshot(limits, security or {})

    def test_limit_precedence(self):
        snapshot = self._snapshot()
        now_text = "15:00"
        # user specific beats group specific
        limit, source, window = snapshot.daily_limit_for("11", "100", now_text)
        self.assertEqual((limit, source), (4, "user"))
        # group specific for unknown user
        limit, source, window = snapshot.daily_limit_for("20", "100", now_text)
        self.assertEqual((limit, source), (2, "group"))
        # default fallback
        limit, source, window = snapshot.daily_limit_for("20", None, now_text)
        self.assertEqual((limit, source), (5, "default"))
        # priority user uses personal limit, ignoring the group limit
        limit, source, window = snapshot.daily_limit_for("12", "100", now_text)
        self.assertEqual((limit, source), (3, "priority"))
        # priority user without a personal limit falls back to default
        snapshot2 = self._snapshot({"priority_users": ["77"]})
        limit, source, _ = snapshot2.daily_limit_for("77", "100", now_text)
        self.assertEqual((limit, source), (5, "priority"))

    def test_window_overrides_everything(self):
        snapshot = self._snapshot({"time_period_limits": "09:00-12:00:10:true"})
        limit, source, window = snapshot.daily_limit_for("11", "100", "10:00")
        self.assertEqual((limit, source), (10, "time_period"))
        self.assertIsNotNone(window)

    def test_exempt_check(self):
        snapshot = self._snapshot()
        self.assertTrue(snapshot.is_exempt("99"))
        self.assertFalse(snapshot.is_exempt("11"))

    def test_group_mode_default_shared(self):
        snapshot = self._snapshot()
        self.assertEqual(snapshot.group_mode("100"), "shared")
        self.assertEqual(snapshot.group_mode("200"), "individual")
        self.assertEqual(snapshot.group_mode(None), "individual")

    def test_skip_message(self):
        snapshot = self._snapshot()
        self.assertTrue(snapshot.skip_message("#你好"))
        self.assertTrue(snapshot.skip_message("*test"))
        self.assertFalse(snapshot.skip_message("hello"))
        self.assertFalse(snapshot.skip_message(""))

    def test_invalid_reset_time_falls_back_with_warning(self):
        snapshot = self._snapshot({"daily_reset_time": "24:99"})
        self.assertEqual(snapshot.clock.reset_time_text, "00:00")
        self.assertTrue(any("daily_reset_time" in w for w in snapshot.warnings))

    def test_negative_default_clamped(self):
        snapshot = self._snapshot({"default_daily_limit": -3})
        self.assertEqual(snapshot.default_daily_limit, 0)

    def test_explicit_empty_skip_patterns_stays_empty(self):
        snapshot = self._snapshot({"skip_patterns": []})
        self.assertEqual(snapshot.skip_patterns, ())
        self.assertFalse(snapshot.skip_message("#hello"))
        # Omitted skip_patterns still falls back to defaults.
        limits = {"default_daily_limit": 5, "daily_reset_time": "00:00"}
        default_snapshot = build_rules_snapshot(limits, {})
        self.assertEqual(default_snapshot.skip_patterns, ("#", "*"))

    def test_non_positive_security_thresholds_clamped_with_warning(self):
        snapshot = self._snapshot(
            security={
                "anti_abuse_enabled": True,
                "rapid_request_threshold": 0,
                "rapid_request_window": -5,
                "consecutive_request_threshold": 0,
                "consecutive_request_window": 0,
                "auto_block_duration": 0,
                "notification_cooldown": -1,
            }
        )
        self.assertEqual(snapshot.security.rapid_request_threshold, 1)
        self.assertEqual(snapshot.security.rapid_request_window, 1)
        self.assertEqual(snapshot.security.consecutive_request_threshold, 1)
        self.assertEqual(snapshot.security.consecutive_request_window, 1)
        self.assertEqual(snapshot.security.auto_block_duration, 1)
        self.assertEqual(snapshot.security.notification_cooldown, 0)
        self.assertGreaterEqual(len(snapshot.warnings), 6)


if __name__ == "__main__":
    unittest.main()

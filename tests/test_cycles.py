"""Reset-period clock semantics (cycle dates and boundaries)."""

from __future__ import annotations

import datetime
import unittest

from core.cycles import CycleClock, build_clock, parse_reset_time


class TestParseResetTime(unittest.TestCase):
    def test_valid(self):
        self.assertEqual(parse_reset_time("06:30"), datetime.time(6, 30))
        self.assertEqual(parse_reset_time("00:00"), datetime.time(0, 0))
        # Historical reader accepted non-padded values; they keep working.
        self.assertEqual(parse_reset_time("6:5"), datetime.time(6, 5))

    def test_invalid(self):
        for value in ("24:00", "6", "06:60", "", None, "06:00:00", "6:x", "-1:00"):
            self.assertIsNone(parse_reset_time(value), value)


class TestCycleClock(unittest.TestCase):
    def setUp(self):
        self.clock = CycleClock(datetime.time(6, 0))

    def test_cycle_before_reset_belongs_to_yesterday(self):
        now = datetime.datetime(2026, 1, 10, 5, 30)
        self.assertEqual(self.clock.cycle_date(now), "2026-01-09")

    def test_cycle_at_or_after_reset_is_today(self):
        at_boundary = datetime.datetime(2026, 1, 10, 6, 0)
        after = datetime.datetime(2026, 1, 10, 23, 59)
        self.assertEqual(self.clock.cycle_date(at_boundary), "2026-01-10")
        self.assertEqual(self.clock.cycle_date(after), "2026-01-10")

    def test_next_reset_and_seconds(self):
        now = datetime.datetime(2026, 1, 10, 7, 0)
        self.assertEqual(
            self.clock.next_reset(now),
            datetime.datetime(2026, 1, 11, 6, 0),
        )
        self.assertEqual(self.clock.seconds_until_reset(now), 23 * 3600)

    def test_seconds_never_zero(self):
        now = datetime.datetime(2026, 1, 10, 6, 0, 0, 1)
        self.assertGreaterEqual(self.clock.seconds_until_reset(now), 1)

    def test_build_clock_reports_invalid_config(self):
        clock, warning = build_clock({"daily_reset_time": "99:00"})
        self.assertEqual(clock.reset_time_text, "00:00")
        self.assertIsNotNone(warning)
        clock2, warning2 = build_clock({"daily_reset_time": "06:30"})
        self.assertEqual(clock2.reset_time_text, "06:30")
        self.assertIsNone(warning2)


if __name__ == "__main__":
    unittest.main()

"""Storage contract tests: admit atomicity, resets, blocks, migration import.

Concurrency assertion per plan gate B: racing for the last slot admits
exactly one request.
"""

from __future__ import annotations

import asyncio
import shutil
import tempfile
import unittest
from pathlib import Path

try:
    import aiosqlite  # noqa: F401

    HAS_AIOSQLITE = True
except ImportError:
    HAS_AIOSQLITE = False

from core.storage import (
    BucketKey,
    StorageError,
    Store,
)


def temp_store(test_name):
    root = Path(tempfile.mkdtemp(prefix=f"dl_store_{test_name}_"))
    return Store(root / "dailylimit.sqlite3"), root


class AsyncTestCase(unittest.TestCase):
    def setUp(self):
        self.store, self.root = temp_store(self._testMethodName)
        asyncio.run(self.store.open())

    def tearDown(self):
        asyncio.run(self.store.close())
        shutil.rmtree(self.root, ignore_errors=True)


@unittest.skipUnless(HAS_AIOSQLITE, "aiosqlite is required for storage tests")
class TestAdmit(AsyncTestCase):
    def bucket(self, used_limit_cycle="2026-01-10", scope="private", **kwargs):
        return BucketKey(
            cycle=used_limit_cycle,
            scope=scope,
            window_id=kwargs.get("window_id", ""),
            group_id=kwargs.get("group_id", ""),
            user_id=kwargs.get("user_id", "20"),
        )

    def test_admit_increments_and_reports(self):
        result = asyncio.run(
            self.store.admit(
                self.bucket(),
                limit=5,
                cycle="2026-01-10",
                hour_key="2026-01-10-12",
                requester_user_id="20",
                group_id=None,
            )
        )
        self.assertTrue(result.admitted)
        self.assertEqual(result.used, 1)

    def test_exhausted_bucket_denies_without_increment(self):
        for _ in range(3):
            asyncio.run(
                self.store.admit(
                    self.bucket(),
                    limit=3,
                    cycle="2026-01-10",
                    hour_key="2026-01-10-12",
                    requester_user_id="20",
                    group_id=None,
                )
            )
        result = asyncio.run(
            self.store.admit(
                self.bucket(),
                limit=3,
                cycle="2026-01-10",
                hour_key="2026-01-10-12",
                requester_user_id="20",
                group_id=None,
            )
        )
        self.assertFalse(result.admitted)
        self.assertEqual(result.used, 3)

    def test_zero_limit_never_admits_or_creates_bucket(self):
        result = asyncio.run(
            self.store.admit(
                self.bucket(),
                limit=0,
                cycle="2026-01-10",
                hour_key="2026-01-10-12",
                requester_user_id="20",
                group_id=None,
            )
        )
        self.assertFalse(result.admitted)
        rows = asyncio.run(self.store.cycle_bucket_rows("2026-01-10"))
        self.assertEqual(rows, [])

    def test_racing_for_last_slot_admits_exactly_one(self):
        async def race():
            tasks = [
                self.store.admit(
                    self.bucket(),
                    limit=5,
                    cycle="2026-01-10",
                    hour_key="2026-01-10-12",
                    requester_user_id=str(i),
                    group_id=None,
                )
                for i in range(8)
            ]
            return await asyncio.gather(*tasks)

        results = asyncio.run(race())
        admitted = [r for r in results if r.admitted]
        self.assertEqual(len(admitted), 5)
        self.assertEqual(len(results) - len(admitted), 3)
        final = asyncio.run(self.store.bucket_used(self.bucket()))
        self.assertEqual(final, 5)

    def test_admit_records_usage_summaries(self):
        async def scenario():
            await self.store.admit(
                BucketKey("2026-01-10", "shared", "", "100", ""),
                limit=10,
                cycle="2026-01-10",
                hour_key="2026-01-10-12",
                requester_user_id="20",
                group_id="100",
            )
            daily = await self.store.usage_daily_rows(["2026-01-10"])
            totals = await self.store.today_totals("2026-01-10", "00:00")
            return daily, totals

        daily, totals = asyncio.run(scenario())
        self.assertEqual(len(daily), 1)
        self.assertEqual(daily[0]["scope"], "shared")
        self.assertEqual(daily[0]["user_id"], "20")
        self.assertEqual(totals["total"], 1)
        self.assertEqual(totals["active_users"], 1)
        self.assertEqual(totals["active_groups"], 1)

    def test_today_totals_peak_hour_across_midnight_reset(self):
        async def scenario():
            # Cycle 2026-01-10 with reset_time 06:00 covers:
            # 2026-01-10 hours 06..23 AND 2026-01-11 hours 00..05.
            # Hour 2026-01-11-02 (inside cycle) has 4 hits;
            # Hour 2026-01-11-08 (next cycle) has 9 hits and must be excluded.
            bucket = self.bucket("2026-01-10")
            for _ in range(4):
                await self.store.admit(
                    bucket, 20, "2026-01-10", "2026-01-11-02", "20", None
                )
            for _ in range(2):
                await self.store.admit(
                    bucket, 20, "2026-01-10", "2026-01-10-14", "20", None
                )
            next_bucket = self.bucket("2026-01-11")
            for _ in range(9):
                await self.store.admit(
                    next_bucket, 20, "2026-01-11", "2026-01-11-08", "20", None
                )
            totals_0600 = await self.store.today_totals("2026-01-10", "06:00")
            totals_0630 = await self.store.today_totals("2026-01-10", "06:30")
            return totals_0600, totals_0630

        totals_0600, totals_0630 = asyncio.run(scenario())
        self.assertEqual(totals_0600["peak_hour"], 4)
        self.assertEqual(totals_0630["peak_hour"], 4)

    def test_cleanup_usage_history_respects_keep_hourly_dates(self):
        async def scenario():
            bucket = self.bucket("2026-01-10")
            await self.store.admit(
                bucket, 10, "2026-01-10", "2026-01-11-03", "20", None
            )
            await self.store.admit(
                self.bucket("2026-01-01"),
                10,
                "2026-01-01",
                "2026-01-01-10",
                "20",
                None,
            )
            await self.store.cleanup_usage_history(
                ["2026-01-10"],
                keep_hourly_dates=["2026-01-10", "2026-01-11"],
            )
            totals = await self.store.today_totals("2026-01-10", "06:00")
            old_daily = await self.store.usage_daily_rows(["2026-01-01"])
            return totals, old_daily

        totals, old_daily = asyncio.run(scenario())
        self.assertEqual(totals["peak_hour"], 1)
        self.assertEqual(old_daily, [])


@unittest.skipUnless(HAS_AIOSQLITE, "aiosqlite is required for storage tests")
class TestResets(AsyncTestCase):
    def test_user_reset_excludes_shared_bucket_with_same_id(self):
        async def scenario():
            user_bucket = BucketKey("2026-01-10", "private", "", "", "777")
            shared_bucket = BucketKey("2026-01-10", "shared", "", "777", "")
            await self.store.admit(
                user_bucket, 5, "2026-01-10", "2026-01-10-12", "777", None
            )
            await self.store.admit(
                shared_bucket, 5, "2026-01-10", "2026-01-10-12", "88", "777"
            )
            deleted = await self.store.reset_user_day("2026-01-10", "777")
            return deleted, (
                await self.store.bucket_used(user_bucket),
                await self.store.bucket_used(shared_bucket),
            )

        deleted, (user_used, shared_used) = asyncio.run(scenario())
        self.assertEqual(deleted, 1)
        self.assertEqual(user_used, 0)
        self.assertEqual(shared_used, 1, "same-number group must survive")

    def test_group_reset_covers_shared_and_members(self):
        async def scenario():
            shared = BucketKey("2026-01-10", "shared", "", "100", "")
            member = BucketKey("2026-01-10", "individual", "", "100", "20")
            other = BucketKey("2026-01-10", "individual", "", "100", "21")
            private_other = BucketKey("2026-01-10", "private", "", "", "20")
            for bucket, user, group in (
                (shared, "1", "100"),
                (member, "20", "100"),
                (other, "21", "100"),
                (private_other, "20", None),
            ):
                await self.store.admit(
                    bucket, 10, "2026-01-10", "2026-01-10-12", user, group
                )
            shared_del, member_del = await self.store.reset_group_day(
                "2026-01-10", "100"
            )
            return (
                shared_del,
                member_del,
                await self.store.bucket_used(shared),
                await self.store.bucket_used(member),
                await self.store.bucket_used(private_other),
            )

        result = asyncio.run(scenario())
        shared_del, member_del, shared_used, member_used, private_used = result
        self.assertEqual((shared_del, member_del), (1, 2))
        self.assertEqual(shared_used, 0)
        self.assertEqual(member_used, 0)
        self.assertEqual(private_used, 1, "private chat unaffected")

    def test_reset_user_windows_spares_daily_bucket(self):
        async def scenario():
            daily = BucketKey("2026-01-10", "private", "", "", "20")
            window = BucketKey("2026-01-10", "private", "v2_abc", "", "20")
            for bucket in (daily, window):
                await self.store.admit(
                    bucket, 10, "2026-01-10", "2026-01-10-12", "20", None
                )
            deleted = await self.store.reset_user_windows("2026-01-10", "20")
            return deleted, (
                await self.store.bucket_used(daily),
                await self.store.bucket_used(window),
            )

        deleted, (daily_used, window_used) = asyncio.run(scenario())
        self.assertEqual(deleted, 1)
        self.assertEqual(daily_used, 1, "daily bucket untouched")
        self.assertEqual(window_used, 0)


@unittest.skipUnless(HAS_AIOSQLITE, "aiosqlite is required for storage tests")
class TestBlocks(AsyncTestCase):
    def test_block_roundtrip_and_expiry(self):
        async def scenario():
            await self.store.set_block("20", 100.0, 200.0, "rapid_request")
            active = await self.store.get_block("20", 150.0)
            expired = await self.store.get_block("20", 250.0)
            return active, expired

        active, expired = asyncio.run(scenario())
        self.assertIsNotNone(active)
        self.assertEqual(active["reason"], "rapid_request")
        self.assertIsNone(expired)

    def test_clear_block(self):
        async def scenario():
            await self.store.set_block("20", 100.0, 200.0, "rapid")
            removed = await self.store.clear_block("20")
            again = await self.store.clear_block("20")
            return removed, again

        removed, again = asyncio.run(scenario())
        self.assertTrue(removed)
        self.assertFalse(again)


@unittest.skipUnless(HAS_AIOSQLITE, "aiosqlite is required for storage tests")
class TestOpenFailures(AsyncTestCase):
    def test_corrupt_database_is_preserved_and_reported(self):
        root = Path(tempfile.mkdtemp(prefix="dl_corrupt_"))
        db_path = root / "dailylimit.sqlite3"
        db_path.write_bytes(b"this is not sqlite" * 100)
        store = Store(db_path)
        with self.assertRaises(StorageError) as ctx:
            asyncio.run(store.open())
        self.assertIn("完整性", str(ctx.exception))
        self.assertTrue(db_path.exists(), "original file must be preserved")
        self.assertEqual(db_path.read_bytes(), b"this is not sqlite" * 100)
        shutil.rmtree(root, ignore_errors=True)

    def test_schema_version_too_new_refused(self):
        async def scenario():
            store, root = temp_store("toonew")
            await store.open()
            await store.set_meta("schema_version", "99")
            await store.close()
            store2 = Store(store.path)
            try:
                await store2.open()
                return None
            except StorageError as exc:
                return str(exc)
            finally:
                await store2.close()
                shutil.rmtree(root, ignore_errors=True)

        message = asyncio.run(scenario())
        self.assertIsNotNone(message)
        self.assertIn("版本过新", message)


if __name__ == "__main__":
    unittest.main()

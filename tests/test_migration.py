"""Migration snapshot verification and import contract tests."""

from __future__ import annotations

import asyncio
import json
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

try:
    import aiosqlite  # noqa: F401

    HAS_AIOSQLITE = True
except ImportError:
    HAS_AIOSQLITE = False

from core import migration as migration_mod
from core.storage import BucketKey, Store
from tools import export_snapshot


def sample_payload(**overrides):
    payload = {
        "format": "daily_limit_snapshot",
        "version": 1,
        "snapshot_id": "exp-test0001",
        "created_at": "2026-01-10T12:00:00",
        "source": {"kind": "redis_export", "host_hint": "127.0.0.1:6379/db0"},
        "cycle_hint": "2026-01-10",
        "history_sources": {"2026-01-09": "usage_record"},
        "quota": [
            {
                "cycle": "2026-01-10",
                "scope": "private",
                "window_id": "",
                "group_id": "",
                "user_id": "20",
                "used": 3,
            },
            {
                "cycle": "2026-01-10",
                "scope": "shared",
                "window_id": "",
                "group_id": "100",
                "user_id": "",
                "used": 5,
            },
        ],
        "usage_daily": [
            {
                "cycle": "2026-01-09",
                "scope": "private",
                "group_id": "",
                "user_id": "20",
                "count": 4,
            },
        ],
        "usage_hourly": [
            {"hour": "2026-01-09-12", "count": 3},
        ],
        "identities": [
            {"day": "2026-01-09", "kind": "user", "identity": "20"},
            {"day": "2026-01-09", "kind": "group", "identity": "100"},
        ],
        "issues": [],
    }
    payload.update(overrides)
    payload.pop("digest", None)
    payload["digest"] = migration_mod.compute_digest(payload)
    return payload


@unittest.skipUnless(HAS_AIOSQLITE, "aiosqlite is required for migration tests")
class TestVerifySnapshot(unittest.TestCase):
    def test_valid_snapshot_verifies(self):
        data = migration_mod.verify_snapshot(sample_payload())
        self.assertEqual(data.snapshot_id, "exp-test0001")
        self.assertEqual(len(data.quota), 2)
        self.assertFalse(data.has_blockers)
        self.assertEqual(data.affected_cycles, {"2026-01-10"})

    def test_wrong_format_rejected(self):
        payload = sample_payload()
        payload["format"] = "something_else"
        with self.assertRaises(migration_mod.SnapshotError):
            migration_mod.verify_snapshot(payload)

    def test_wrong_version_type_rejected(self):
        for version in (None, {}, [], True, "1", 1.0, 2):
            with self.subTest(version=version):
                with self.assertRaisesRegex(migration_mod.SnapshotError, "快照版本"):
                    migration_mod.verify_snapshot(sample_payload(version=version))

    def test_tampered_digest_rejected(self):
        payload = sample_payload()
        payload["quota"][0]["used"] = 99  # digest now stale
        with self.assertRaises(migration_mod.SnapshotError) as ctx:
            migration_mod.verify_snapshot(payload)
        self.assertIn("摘要", str(ctx.exception))

    def test_bad_scope_rejected(self):
        payload = sample_payload()
        payload["quota"][0]["scope"] = "weird"
        with self.assertRaises(migration_mod.SnapshotError):
            migration_mod.verify_snapshot(payload)

    def test_shared_bucket_without_group_rejected(self):
        payload = sample_payload()
        payload["quota"][1]["group_id"] = ""
        with self.assertRaises(migration_mod.SnapshotError):
            migration_mod.verify_snapshot(payload)

    def test_private_bucket_with_group_rejected(self):
        payload = sample_payload()
        payload["quota"][0]["group_id"] = "100"
        with self.assertRaises(migration_mod.SnapshotError):
            migration_mod.verify_snapshot(payload)

    def test_negative_used_rejected(self):
        payload = sample_payload()
        payload["quota"][0]["used"] = -1
        with self.assertRaises(migration_mod.SnapshotError):
            migration_mod.verify_snapshot(payload)

    def test_legacy_scope_allowed_for_usage_rows_only(self):
        payload = sample_payload()
        payload["usage_daily"][0]["scope"] = "legacy"
        payload["digest"] = migration_mod.compute_digest(payload)
        data = migration_mod.verify_snapshot(payload)
        self.assertEqual(data.usage_daily[0]["scope"], "legacy")
        payload["quota"][0]["scope"] = "legacy"
        with self.assertRaises(migration_mod.SnapshotError):
            migration_mod.verify_snapshot(payload)

    def test_blockers_reported(self):
        payload = sample_payload(
            issues=[
                {
                    "severity": "blocker",
                    "key": "astrbot:time_period_limit:...",
                    "reason": "旧时段索引无法映射",
                },
                {"severity": "warning", "reason": "小问题"},
            ]
        )
        data = migration_mod.verify_snapshot(payload)
        self.assertTrue(data.has_blockers)

    def test_invalid_calendar_date_and_hour_rejected(self):
        bad_date = sample_payload(cycle_hint="2026-99-99")
        with self.assertRaises(migration_mod.SnapshotError):
            migration_mod.verify_snapshot(bad_date)
        bad_hour = sample_payload(usage_hourly=[{"hour": "2026-01-09-25", "count": 1}])
        with self.assertRaises(migration_mod.SnapshotError):
            migration_mod.verify_snapshot(bad_hour)


@unittest.skipUnless(HAS_AIOSQLITE, "aiosqlite is required for migration tests")
class TestImport(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="dl_migration_"))
        self.store = Store(self.root / "dailylimit.sqlite3")
        asyncio.run(self.store.open())

    def tearDown(self):
        asyncio.run(self.store.close())
        shutil.rmtree(self.root, ignore_errors=True)

    def test_import_then_idempotent_replay(self):
        async def scenario():
            data = migration_mod.verify_snapshot(sample_payload())
            counts, duplicated = await migration_mod.import_snapshot(
                self.store, data, "2026-01-10T12:01:00"
            )
            replay_counts, replay_duplicated = await migration_mod.import_snapshot(
                self.store, data, "2026-01-10T12:02:00"
            )
            state = await migration_mod.migration_state(self.store)
            used = await self.store.bucket_used(
                BucketKey("2026-01-10", "private", "", "", "20")
            )
            return counts, duplicated, replay_counts, replay_duplicated, state, used

        counts, duplicated, replay_counts, replay_duplicated, state, used = asyncio.run(
            scenario()
        )
        self.assertFalse(duplicated)
        self.assertEqual(counts.quota_buckets, 2)
        self.assertTrue(replay_duplicated, "same snapshot replay must be a no-op")
        self.assertEqual(replay_counts, counts)
        self.assertEqual(state, migration_mod.STATE_IMPORTED)
        self.assertEqual(used, 3)

    def test_blocker_snapshot_refused(self):
        async def scenario():
            payload = sample_payload(
                issues=[
                    {"severity": "blocker", "reason": "旧时段索引无法映射"},
                ]
            )
            payload["digest"] = migration_mod.compute_digest(payload)
            data = migration_mod.verify_snapshot(payload)
            await migration_mod.import_snapshot(self.store, data, "now")
            return None

        with self.assertRaises(migration_mod.SnapshotError):
            asyncio.run(scenario())

    def test_conflicting_baseline_refused(self):
        async def scenario():
            first = migration_mod.verify_snapshot(sample_payload())
            await migration_mod.import_snapshot(self.store, first, "now")
            second_payload = sample_payload(snapshot_id="exp-test0002")
            second_payload["quota"][0]["used"] = 4
            second_payload["digest"] = migration_mod.compute_digest(second_payload)
            second = migration_mod.verify_snapshot(second_payload)
            await migration_mod.import_snapshot(self.store, second, "now")
            return None

        with self.assertRaises(migration_mod.SnapshotError) as ctx:
            asyncio.run(scenario())
        self.assertIn("基线", str(ctx.exception))

    def test_fresh_start_records_operator(self):
        async def scenario():
            await migration_mod.confirm_fresh_start(
                self.store, "admin42", "2026-01-10T12:00:00"
            )
            state = await migration_mod.migration_state(self.store)
            record = await self.store.get_meta("migration_fresh_confirmed")
            return state, json.loads(record)

        state, record = asyncio.run(scenario())
        self.assertEqual(state, migration_mod.STATE_FRESH)
        self.assertEqual(record["operator"], "admin42")


class TestExportScan(unittest.TestCase):
    @patch.object(export_snapshot, "MAX_SCAN_KEYS", 2)
    def test_scan_reports_only_a_distinct_key_beyond_the_limit(self):
        pattern = "astrbot:usage_record:*"
        for last_batch, expected_blocker in (([b"a"], False), ([b"a", b"c"], True)):
            with self.subTest(last_batch=last_batch):
                redis = Mock()
                redis.scan.side_effect = [(7, [b"a", b"b"]), (0, last_batch)]
                issues = []
                keys = export_snapshot.scan_keys(redis, pattern, issues)
                self.assertEqual(keys, {b"a", b"b"})
                self.assertEqual(redis.scan.call_count, 2)
                self.assertEqual(bool(issues), expected_blocker)
                if expected_blocker:
                    self.assertEqual(issues[0]["severity"], "blocker")
                    self.assertEqual(issues[0]["key"], pattern)

    def test_scan_windows_maps_shared_group_none_and_rejects_negative(self):
        redis = Mock()
        shared_key = b"astrbot:time_period_limit:2026-01-10:v2_abc:100:None"
        indiv_key = b"astrbot:time_period_limit:2026-01-10:v2_abc:200:42"
        priv_key = b"astrbot:time_period_limit:2026-01-10:v2_abc:private_chat:77"
        neg_key = b"astrbot:time_period_limit:2026-01-10:v2_abc:private_chat:88"
        bad_shared = b"astrbot:time_period_limit:2026-01-10:v2_abc:private_chat:None"
        redis.scan.return_value = (
            0,
            [shared_key, indiv_key, priv_key, neg_key, bad_shared],
        )
        values = {
            shared_key: b"3",
            indiv_key: b"2",
            priv_key: b"1",
            neg_key: b"-4",
            bad_shared: b"1",
        }
        redis.get.side_effect = values.get
        rows, issues = [], []
        export_snapshot.scan_windows(
            redis,
            "astrbot:time_period_limit:2026-01-10:*",
            "2026-01-10",
            {},
            {},
            rows,
            issues,
        )
        by_scope = {row["scope"]: row for row in rows}
        self.assertEqual(
            by_scope["shared"],
            {
                "cycle": "2026-01-10",
                "scope": "shared",
                "window_id": "v2_abc",
                "group_id": "100",
                "user_id": "",
                "used": 3,
            },
        )
        self.assertEqual(by_scope["individual"]["user_id"], "42")
        self.assertEqual(by_scope["private"]["user_id"], "77")
        self.assertEqual(len(issues), 2)
        self.assertTrue(all(i["severity"] == "blocker" for i in issues))


if __name__ == "__main__":
    unittest.main()

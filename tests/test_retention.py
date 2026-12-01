import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from bastion import retention
from bastion.core import BastionError
from bastion.runtime import Runtime
from bastion.store import Store


class StorageTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.workspace = Path(temp.name)
        self.runtime = Runtime(Store(self.workspace))

    def test_default_policy_measures_unique_evidence_without_reading_or_deleting(self):
        evidence = self.runtime.store.root / "evidence.log"
        evidence.write_bytes(b"unique outcome\n" * 100)
        before = self.runtime.store.verify_events()
        value = retention.status(self.runtime)
        self.assertEqual(value["policySource"], "default")
        self.assertGreaterEqual(value["stateBytes"], evidence.stat().st_size)
        self.assertFalse(value["compactionImplemented"])
        self.assertEqual(evidence.read_bytes(), b"unique outcome\n" * 100)
        self.assertEqual(before, self.runtime.store.verify_events())

    def test_reviewed_policy_exact_digest_persists_and_reapplication_is_idempotent(self):
        desired = {"maxStateBytes": 2 * 1024 ** 2, "minFreeBytes": 0}
        p = retention.plan(self.runtime, desired)
        self.assertEqual(retention.status(self.runtime)["policySource"], "default")
        with self.assertRaisesRegex(BastionError, "digest mismatch"):
            retention.apply(self.runtime, "0" * 64)
        result = retention.apply(self.runtime, p["digest"])
        self.assertFalse(result["reused"])
        self.assertTrue(retention.apply(self.runtime, p["digest"])["reused"])
        recovered = Runtime(Store(self.workspace))
        self.assertEqual(retention.status(recovered)["policy"], desired)
        self.assertEqual(retention.guard(recovered)["policyDigest"], result["digest"])

    def test_exhaustion_and_reservation_refuse_without_deleting_evidence(self):
        evidence = self.runtime.store.root / "unique.bin"
        evidence.write_bytes(b"x" * (2 * 1024 ** 2))
        p = retention.plan(self.runtime, {"maxStateBytes": 1024 ** 2, "minFreeBytes": 0})
        retention.apply(self.runtime, p["digest"])
        with self.assertRaisesRegex(BastionError, "ceiling reached"):
            retention.guard(self.runtime)
        self.assertEqual(evidence.stat().st_size, 2 * 1024 ** 2)
        p = retention.plan(self.runtime, {"maxStateBytes": 4 * 1024 ** 2, "minFreeBytes": 0})
        retention.apply(self.runtime, p["digest"])
        with self.assertRaisesRegex(BastionError, "ceiling reached"):
            retention.guard(self.runtime, 3 * 1024 ** 2)
        self.runtime.store.verify_events()

    def test_disk_free_floor_and_reservation_fail_closed(self):
        p = retention.plan(self.runtime, {"maxStateBytes": 1024 ** 3, "minFreeBytes": 1024})
        retention.apply(self.runtime, p["digest"])
        usage = type("Usage", (), {"free": 2048})()
        with patch.object(retention.shutil, "disk_usage", return_value=usage):
            self.assertEqual(retention.guard(self.runtime, 1024)["reservedBytes"], 1024)
            with self.assertRaisesRegex(BastionError, "free-space floor"):
                retention.guard(self.runtime, 1025)
        for invalid in (-1, True, 1.5, "1"):
            with self.assertRaises(BastionError):
                retention.guard(self.runtime, invalid)

    def test_symlink_or_hardlink_state_refused(self):
        outside = self.workspace / "outside.txt"
        outside.write_text("keep")
        link = self.runtime.store.root / "link"
        link.symlink_to(outside)
        with self.assertRaisesRegex(BastionError, "regular unlinked"):
            retention.status(self.runtime)
        link.unlink()
        import os
        os.link(outside, link)
        with self.assertRaisesRegex(BastionError, "regular unlinked"):
            retention.guard(self.runtime)
        self.assertEqual(outside.read_text(), "keep")

    def test_invalid_policy_and_copied_foreign_plan_refused(self):
        for spec in ({}, {"maxStateBytes": True, "minFreeBytes": 0},
                     {"maxStateBytes": 1, "minFreeBytes": 0},
                     {"maxStateBytes": 1024 ** 3, "minFreeBytes": -1},
                     {"maxStateBytes": 1024 ** 3, "minFreeBytes": 0, "extra": 1}):
            with self.assertRaises(BastionError):
                retention.plan(self.runtime, spec)
        p = retention.plan(self.runtime, {"maxStateBytes": 1024 ** 3, "minFreeBytes": 0})
        otherdir = self.workspace / "other"
        otherdir.mkdir()
        other = Runtime(Store(otherdir))
        with other.store.connect(write=True) as db:
            db.execute("INSERT INTO settings VALUES('storage-policy-plan',?)", (json.dumps(p["plan"]),))
        with self.assertRaisesRegex(BastionError, "identity mismatch"):
            retention.apply(other, p["digest"])

    def test_rehashed_invalid_active_policy_refused(self):
        p = retention.plan(self.runtime, {"maxStateBytes": 1024 ** 3, "minFreeBytes": 0})
        retention.apply(self.runtime, p["digest"])
        with self.runtime.store.connect(write=True) as db:
            row = db.execute("SELECT value FROM settings WHERE key='storage-policy'").fetchone()
            saved = json.loads(row["value"])
            saved["policy"]["minFreeBytes"] = -1
            db.execute("UPDATE settings SET value=? WHERE key='storage-policy'", (json.dumps(saved),))
        with self.assertRaises(BastionError):
            retention.guard(self.runtime)

    def test_earlier_review_cannot_replace_a_newer_active_policy(self):
        first = retention.plan(self.runtime, {"maxStateBytes": 2 * 1024 ** 2, "minFreeBytes": 0})
        second = retention.plan(self.runtime, {"maxStateBytes": 4 * 1024 ** 2, "minFreeBytes": 0})
        retention.apply(self.runtime, second["digest"])
        # Model a retained old draft presented after a different review was applied.
        with self.runtime.store.connect(write=True) as db:
            db.execute("UPDATE settings SET value=? WHERE key='storage-policy-plan'", (json.dumps(first["plan"]),))
        with self.assertRaisesRegex(BastionError, "changed; review a new plan"):
            retention.apply(self.runtime, first["digest"])
        self.assertEqual(retention.status(self.runtime)["policy"]["maxStateBytes"], 4 * 1024 ** 2)

    def test_empty_directories_count_toward_measurement_work_budget(self):
        for number in range(5):
            (self.runtime.store.root / ("empty-%d" % number)).mkdir()
        with patch.object(retention, "_MAX_ENTRIES", 3):
            with self.assertRaisesRegex(BastionError, "entry count"):
                retention.guard(self.runtime)

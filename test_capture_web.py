import sqlite3
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory

from skywatch_app import capture, capture_web


TODAY = date(2026, 12, 2)
GOAL = {"target": "M42", "filter": "Dual-band", "minutes": 20, "sub_seconds": 10}
LOG = {"target": "M42", "filter": "Dual-band", "night": "2026-12-01", "count": 30,
       "sub_seconds": 10, "request_id": "browser-request-1"}


class WebCaptureTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.archive = Path(temporary.name) / "site"

    def test_goal_edit_preserves_scheduling_options_and_actuals(self):
        plan = capture_web.save_goal(self.archive, GOAL | {"overhead_seconds": 2, "setup_seconds": 20,
                                                         "priority": 4, "allow_moon_up": True})
        self.assertEqual((plan["target"], plan["filter"], plan["goal_seconds"]), ("M42", "dual-band", 1200))
        capture_web.log_frames(self.archive, LOG, today=TODAY)
        edited = capture_web.save_goal(self.archive, GOAL | {"minutes": 25})
        self.assertEqual(edited, plan | {"goal_seconds": 1500})
        row, = capture.progress(self.archive)
        self.assertEqual((row["usable_frames"], row["captured_seconds"], row["remaining_seconds"]), (30, 300, 1200))

    def test_retries_match_canonical_values_and_conflicts_do_not_change_totals(self):
        first = capture_web.log_frames(self.archive, LOG, today=TODAY)
        replay = capture_web.log_frames(self.archive, LOG | {"target": "Orion Nebula", "filter": "DUAL-BAND"},
                                        today=TODAY)
        self.assertEqual(replay, first | {"duplicate": True})
        self.assertFalse(first["duplicate"])
        with self.assertRaises(capture_web.RequestConflict):
            capture_web.log_frames(self.archive, LOG | {"count": 31}, today=TODAY)
        self.assertEqual(capture.progress(self.archive)[0]["usable_frames"], 30)

        second_site = self.archive.with_name("other-site")
        self.assertFalse(capture_web.log_frames(second_site, LOG | {"count": 5}, today=TODAY)["duplicate"])
        self.assertEqual(capture.progress(second_site)[0]["usable_frames"], 5)

    def test_concurrent_retries_record_only_one_batch(self):
        with ThreadPoolExecutor(max_workers=2) as pool:
            pending = [pool.submit(capture_web.log_frames, self.archive, LOG, today=TODAY) for _ in range(2)]
            outcomes = [job.result()["duplicate"] for job in pending]
        self.assertCountEqual(outcomes, [False, True])
        self.assertEqual(capture.progress(self.archive)[0]["usable_frames"], 30)

    def test_legacy_rows_survive_and_take_part_in_progress(self):
        self.archive.mkdir()
        path = self.archive / "capture.sqlite3"
        with closing(sqlite3.connect(path)) as database, database:
            database.execute("CREATE TABLE captures (night, target, filter, count, sub_seconds)")
            database.execute("INSERT INTO captures VALUES ('2026-11-30', 'M42', 'dual-band', 3, 10)")

        capture_web.log_frames(self.archive, LOG, today=TODAY)
        with capture.connection(self.archive, write=True) as database:
            capture.insert_frames(database, TODAY, "M42", "dual-band", 2, 10)
        row, = capture.progress(self.archive)
        self.assertEqual((row["usable_frames"], row["captured_seconds"]), (35, 350))
        self.assertTrue(capture_web.log_frames(self.archive, LOG, today=TODAY)["duplicate"])

    def test_invalid_manual_batches_do_not_create_a_ledger(self):
        invalid = [LOG | {"count": True}, LOG | {"count": 30.0}, LOG | {"count": 0},
                   LOG | {"sub_seconds": float("nan")}, LOG | {"sub_seconds": 10**400},
                   LOG | {"night": "2026-12-03"}, LOG | {"night": "2026-02-31"},
                   LOG | {"night": "20261201"}, LOG | {"request_id": "bad id"},
                   LOG | {"request_id": None}, LOG | {"path": "anything.fits"},
                   LOG | {"coordinates": "Other,180,51"}]
        for index, batch in enumerate(invalid):
            with self.subTest(case=index), self.assertRaises(ValueError):
                capture_web.log_frames(self.archive, batch, today=TODAY)
        self.assertFalse(self.archive.exists())

    def test_invalid_custom_goal_rolls_back_target_registration(self):
        invalid = {**GOAL, "coordinates": "New tile,180,51", "allow_moon_up": True}
        invalid.pop("target")
        with self.assertRaisesRegex(ValueError, "emission target"):
            capture_web.save_goal(self.archive, invalid)
        with capture.connection(self.archive) as database:
            self.assertIsNone(database.execute("SELECT key FROM custom_targets").fetchone())

        saved = capture_web.save_goal(self.archive, invalid | {"allow_moon_up": False})
        logged = capture_web.log_frames(self.archive, LOG | {"target": "new tile"}, today=TODAY)
        self.assertEqual(saved["target"], logged["target"])

    def test_symlink_ledger_is_rejected_without_touching_the_other_site(self):
        other_site = self.archive.with_name("other-site")
        capture_web.save_goal(other_site, GOAL)
        ledger = other_site / "capture.sqlite3"
        before = ledger.read_bytes()
        self.archive.mkdir()
        (self.archive / "capture.sqlite3").symlink_to(ledger)
        with self.assertRaisesRegex(ValueError, "regular file"):
            capture_web.log_frames(self.archive, LOG, today=TODAY)
        with self.assertRaisesRegex(ValueError, "regular file"):
            capture_web.save_goal(self.archive, GOAL | {"minutes": 60})
        self.assertEqual(ledger.read_bytes(), before)

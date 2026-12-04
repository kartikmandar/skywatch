import argparse
import csv
import json
import os
import shutil
import sqlite3
import unittest
from contextlib import redirect_stdout
from datetime import UTC, date, datetime, timedelta
from importlib.util import find_spec
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from skywatch_app import capture, history, imaging, planning, sources
from skywatch_app.demo_replay import clear_forecast


NIGHT = date(2026, 11, 27)
START = datetime(2026, 11, 27, 21, tzinfo=UTC)
STOP = START + timedelta(minutes=10)
CONFIG = json.loads(Path(__file__).with_name("config.json").read_text())


class CaptureTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.archive = self.root / "archive"
        self.parser = argparse.ArgumentParser()
        capture.add_parser(self.parser.add_subparsers(dest="mode", required=True), argparse.ArgumentParser(add_help=False))

    def command(self, *arguments, now=START):
        args = self.parser.parse_args(list(map(str, arguments)))
        output = StringIO()
        with redirect_stdout(output):
            capture.run(args, CONFIG, self.archive, now=now)
        return output.getvalue()

    def goal(self, target, *, filter_name="Luminance", minutes=4, priority=1):
        self.command("capture", "goal", "--target", target, "--filter", filter_name, "--minutes", minutes,
                     "--sub-seconds", 60, "--overhead-seconds", 10, "--setup-seconds", 20, "--priority", priority)

    def log(self, target, count, seconds, *, night=NIGHT):
        self.command("capture", "log", "--target", target, "--filter", "luminance", "--count", count,
                     "--sub-seconds", seconds, "--night", night, now=max(
                         START, datetime.combine(night, datetime.min.time(), tzinfo=UTC)))

    def forecast(self, timestamp, mode, *, unsafe=False):
        self.archive.mkdir(exist_ok=True)
        path = self.archive / f"{NIGHT}_{timestamp:%Y%m%dT%H%M%S.%fZ}_{mode}.json"
        history.write_json(path, {
            "generated_utc": timestamp, "mode": mode, "config": CONFIG, "exposure": [START, STOP],
            "assessment": {"weather_windows": [[START, STOP]]},
            "manual_checks": "unsafe" if unsafe else "pending",
        })
        history.atomic_write(path.with_suffix(".md"), "Synthetic forecast")
        return path

    def mocked_windows(self, *, moon_up_for_m31=False):
        def windows(_weather, _moon, targets, _config):
            return [imaging.TargetWindow(
                target, planning.Interval(START, STOP), 45, 50,
                65 if moon_up_for_m31 and target.code == "M31" else None, None,
            ) for target in targets]

        return patch("skywatch_app.capture.imaging.target_windows", side_effect=windows)

    def test_goal_update_preserves_actuals_and_site_separation(self):
        self.assertIn("No capture goals", self.command("capture", "progress"))
        self.assertFalse(self.archive.exists())
        self.goal("Andromeda Galaxy", minutes=10)
        self.log("M31", 4, 30)
        self.goal("M31", minutes=8)
        self.log("M33", 2, 60)
        progress = self.command("capture", "progress")
        self.assertIn("M31 / luminance · 2/8 min, 6 min remaining · 4 usable frames", progress)
        self.assertIn("M33 / luminance · 2 min recorded · 2 usable frames", progress)
        ledger = self.archive / "capture.sqlite3"
        self.assertTrue(ledger.is_file())
        if os.name == "posix":
            self.assertEqual(ledger.stat().st_mode & 0o777, 0o600)
        self.archive = self.root / "other_site"
        self.assertIn("No capture goals", self.command("capture", "progress"))

    def test_structured_progress_is_read_only_and_respects_the_observing_date(self):
        self.assertEqual(capture.progress(self.archive), [])
        self.assertFalse(self.archive.exists())
        self.archive = self.root / "archive with spaces # and Ù"
        self.goal("M31")
        self.log("M31", 1, 60)
        self.log("M31", 4, 60, night=NIGHT + timedelta(days=1))
        self.log("M33", 2, 30)
        ledger = self.archive / "capture.sqlite3"
        before = ledger.read_bytes()

        andromeda, triangulum = capture.progress(self.archive, through=NIGHT)
        self.assertEqual(andromeda, {
            "target": "M31", "filter": "luminance", "goal_seconds": 240, "captured_seconds": 60,
            "remaining_seconds": 180, "usable_frames": 1,
        })
        self.assertEqual(triangulum, {
            "target": "M33", "filter": "luminance", "goal_seconds": None, "captured_seconds": 60,
            "remaining_seconds": None, "usable_frames": 2,
        })
        self.assertEqual(capture.progress(self.archive)[0]["remaining_seconds"], 0)
        self.assertEqual(ledger.read_bytes(), before)

    def test_structured_progress_reads_a_legacy_ledger_without_creating_tables(self):
        self.archive.mkdir()
        ledger = self.archive / "capture.sqlite3"
        database = sqlite3.connect(ledger)
        try:
            with database:
                database.execute("CREATE TABLE captures (night, target, filter, count, sub_seconds)")
                database.execute("INSERT INTO captures VALUES (?, 'M31', 'luminance', 3, 10)", (NIGHT.isoformat(),))
        finally:
            database.close()
        before = ledger.read_bytes()

        row, = capture.progress(self.archive)
        self.assertEqual(row["captured_seconds"], 30)
        self.assertIsNone(row["goal_seconds"])
        self.assertEqual(ledger.read_bytes(), before)

    def test_plan_coordinates_priority_remaining_time_and_overhead(self):
        self.goal("M31", priority=4)
        self.goal("M33", priority=1)
        self.log("M31", 2, 60)
        self.log("M31", 2, 60, night=NIGHT + timedelta(days=1))
        self.forecast(START - timedelta(hours=2), "report")
        csv_path = self.root / "plan.csv"
        with self.mocked_windows():
            output = self.command("plan", "--night", NIGHT, "--csv", csv_path, now=START + timedelta(seconds=30))
        self.assertIn("Attended imaging only", output)
        with csv_path.open(newline="") as file:
            high, low = csv.DictReader(file)
        self.assertEqual(high["target"], "M31")
        self.assertEqual(high["subs"], "2")
        self.assertEqual(high["start_utc"], (START + timedelta(seconds=30)).isoformat())
        self.assertEqual(high["first_exposure_utc"], (START + timedelta(seconds=50)).isoformat())
        self.assertEqual(high["end_utc"], (START + timedelta(seconds=190)).isoformat())
        self.assertEqual(low["target"], "M33")
        self.assertGreaterEqual(low["start_utc"], high["end_utc"])
        self.assertLessEqual(low["end_utc"], STOP.isoformat())
        self.assertEqual(low["subs"], "4")

    def test_latest_unsafe_forecast_excludes_windows_and_replay_is_explicit(self):
        self.goal("M31")
        self.forecast(START - timedelta(hours=2), "report")
        self.forecast(START - timedelta(minutes=30), "bedtime", unsafe=True)
        with self.mocked_windows():
            latest = self.command("plan", "--night", NIGHT)
            daytime = self.command("plan", "--night", NIGHT, "--forecast", "report")
            expired = self.command("plan", "--night", NIGHT, "--forecast", "report", now=STOP)
            replay = self.command("plan", "--night", NIGHT, "--forecast", "report", "--replay", now=STOP)
        self.assertIn("bedtime issued", latest)
        self.assertIn("No remaining goal", latest)
        self.assertIn("4 × 60 s", daytime)
        self.assertIn("No remaining goal", expired)
        self.assertIn("Historical replay", replay)
        self.assertIn("4 × 60 s", replay)

    def test_draft_plan_uses_selected_run_and_returns_matching_csv(self):
        self.goal("M31")
        self.log("M31", 2, 60)
        self.log("M31", 2, 60, night=NIGHT + timedelta(days=1))
        day_path = self.forecast(START - timedelta(hours=2), "report")
        late_path = self.forecast(START - timedelta(minutes=30), "bedtime", unsafe=True)
        day = history.read_json(day_path) | {"night": NIGHT.isoformat()}
        late = history.read_json(late_path) | {"night": NIGHT.isoformat()}
        ledger = self.archive / "capture.sqlite3"
        before = ledger.read_bytes()

        with self.mocked_windows():
            plan, exported = capture.draft_plan(self.archive, day, now=START + timedelta(seconds=30), config=CONFIG)
            self.assertEqual(capture.draft_plan(self.archive, late, now=START)[0]["blocks"], [])
            self.assertEqual(capture.draft_plan(self.archive, day, now=STOP)[0]["blocks"], [])
            self.assertTrue(capture.draft_plan(self.archive, day, now=STOP, replay=True)[0]["blocks"])

        self.assertTrue(plan["attended_only"])
        self.assertEqual(plan["mode"], "report")
        block, = plan["blocks"]
        row, = csv.DictReader(StringIO(exported))
        self.assertEqual(block["target"], "M31")
        self.assertEqual(block["subs"], 2)
        self.assertEqual(block["start_utc"], (START + timedelta(seconds=30)).isoformat())
        self.assertEqual({key: str(value) for key, value in block.items()}, row)
        self.assertEqual(ledger.read_bytes(), before)

    def test_legacy_forecast_replays_archived_inputs(self):
        config = CONFIG | {"imaging_min_minutes": 5}
        darkness = planning.astronomical_night(NIGHT, config)
        data = clear_forecast((START, STOP), START, sources.forecast_models(config))
        windows = capture.report_windows({"data": data}, config, (START, STOP), darkness)
        self.assertEqual(windows, [planning.Interval(START, STOP)])

    def test_lunar_window_requires_explicit_goal_opt_in(self):
        self.goal("M31")
        self.forecast(START - timedelta(hours=2), "report")
        with self.mocked_windows(moon_up_for_m31=True):
            output = self.command("plan", "--night", NIGHT)
        self.assertIn("No remaining goal", output)
        with self.assertRaisesRegex(ValueError, "emission target"):
            self.command("capture", "goal", "--target", "M31", "--filter", "narrowband",
                         "--minutes", 4, "--sub-seconds", 60, "--allow-moon-up")

    def test_custom_coordinates_persist_through_logging_and_plan(self):
        self.command("capture", "goal", "--coordinates", "North tile,180,51", "--filter", "luminance",
                     "--minutes", 5, "--sub-seconds", 60)
        self.log("north tile", 1, 60)
        self.command("capture", "log", "--coordinates", "NORTH TILE,12:00:00,+51:00:00",
                     "--filter", "Luminance", "--count", 1, "--sub-seconds", 60, "--night", NIGHT)
        self.assertIn("North tile / luminance · 2/5 min, 3 min remaining", self.command("capture", "progress"))
        with self.assertRaisesRegex(ValueError, "distinct name"):
            self.command("capture", "goal", "--coordinates", "north tile,180,52", "--filter", "red",
                         "--minutes", 5, "--sub-seconds", 60)
        self.forecast(START - timedelta(hours=2), "report")
        with self.mocked_windows() as windows:
            output = self.command("plan", "--night", NIGHT)
        self.assertIn("North tile / luminance · 3 × 60 s", output)
        target, = windows.call_args.args[2]
        self.assertEqual(target.code, "North tile")
        self.assertAlmostEqual(target.ra, 180)
        self.assertAlmostEqual(target.dec, 51)

    def test_meridian_pause_uses_computed_upper_transit(self):
        target = imaging.select_targets(("M31",))[0]
        observer = planning.observer(CONFIG)
        observer.date = START
        transit = observer.next_transit(target.body()).datetime().replace(tzinfo=UTC)
        duration = timedelta(minutes=20)
        span = planning.Interval(transit - duration, transit + duration)
        guard = timedelta(minutes=5)
        exclusions = capture.meridian_exclusions(target, CONFIG, span, guard)
        before, after = capture.available_intervals([span], exclusions)
        self.assertAlmostEqual((before.end - transit).total_seconds(), -300, places=2)
        self.assertAlmostEqual((after.start - transit).total_seconds(), 300, places=2)

    @unittest.skipUnless(find_spec("astropy"), "optional FITS extra")
    def test_fits_import_uses_light_metadata_and_deduplicates_renamed_copy(self):
        from astropy.io import fits

        light = self.root / "light.fit"
        duplicate = self.root / "copy.fits"
        dark = self.root / "dark.fits"
        untyped = self.root / "untyped.fits"
        previous_night = self.root / "previous-night.fits"
        after_midnight = self.root / "after-midnight.fits"
        base_header = {"OBJECT": "M31", "FILTER": "Luminance", "DATE-OBS": "2026-11-27T21:21:10",
                       "EXPTIME": 60, "INSTRUME": "Test camera"}
        fits.PrimaryHDU(header=fits.Header(base_header | {"IMAGETYP": "Light Frame"})).writeto(light)
        shutil.copyfile(light, duplicate)
        fits.PrimaryHDU(header=fits.Header(base_header | {"IMAGETYP": "Dark Frame"})).writeto(dark)
        fits.PrimaryHDU(header=fits.Header(base_header)).writeto(untyped)
        fits.PrimaryHDU(header=fits.Header(base_header | {
            "IMAGETYP": "Light Frame", "DATE-OBS": "2026-11-27T03:00:00",
        })).writeto(previous_night)
        fits.PrimaryHDU(header=fits.Header(base_header | {
            "IMAGETYP": "Light Frame", "DATE-OBS": "2026-11-28T03:00:00",
        })).writeto(after_midnight)
        before = light.read_bytes()
        report = self.command("capture", "import-fits", light, duplicate, dark, untyped, previous_night,
                              after_midnight, "--night", NIGHT)
        replay = self.command("capture", "import-fits", duplicate, "--night", NIGHT)
        self.assertIn("Imported 2 light frames, skipped 1 duplicates and 3", report)
        self.assertIn("Imported 0 light frames, skipped 1 duplicates", replay)
        self.assertIn("2 min recorded · 2 usable frames", self.command("capture", "progress"))
        self.assertEqual(light.read_bytes(), before)


if __name__ == "__main__":
    unittest.main()

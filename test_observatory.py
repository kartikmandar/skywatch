import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, redirect_stdout
from datetime import UTC, datetime, timedelta
from pathlib import Path
from io import StringIO
from unittest.mock import Mock, call, patch

from skywatch_app import observatory
from skywatch_app.demo_replay import SYDNEY_PROFILE


NOW = datetime(2026, 12, 2, 18, tzinfo=UTC)
SITE = "sydney"
SAMPLE = {
    "schema_version": 1, "site_id": SITE, "observed_utc": NOW.isoformat(),
    "rain": "dry", "controller_safe": True,
}
WATCH_OPTIONS = {"safety_url": "http://127.0.0.1:11111", "conditions_url": "http://127.0.0.1:11111",
                 "safety_device": 0, "conditions_device": 0}


class ObservatoryTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.archive = self.root / "sites" / SITE

    def make_record(self, **fields):
        return observatory.record(self.archive, SITE, SAMPLE | fields, now=NOW)

    def gate(self, now=NOW):
        return observatory.evaluate(self.archive, SITE, now=now)

    def reasons(self, now=NOW):
        result = self.gate(now)
        self.assertFalse(result["weather_permitted"])
        self.assertEqual(result["status"], "hold")
        return {reason["code"] for reason in result["reasons"]}

    def test_missing_and_expiry_and_utc_normalization(self):
        self.assertEqual(self.reasons(), {"telemetry_missing"})
        self.assertFalse(self.archive.exists())
        self.make_record(observed_utc="2026-12-02T19:00:00+01:00", mount_state="slewing", roof_state="closed")
        latest = self.gate(NOW + observatory.MAX_AGE - timedelta(microseconds=1))
        self.assertEqual(latest["status"], "permit")
        self.assertTrue(latest["weather_permitted"])
        self.assertEqual(latest["expires_utc"], (NOW + observatory.MAX_AGE).isoformat())
        self.assertEqual(latest["telemetry"]["observed_utc"], NOW.isoformat())
        self.assertEqual(latest["telemetry"]["mount_state"], "slewing")
        self.assertEqual(latest["telemetry"]["roof_state"], "closed")
        self.assertEqual(self.reasons(NOW + observatory.MAX_AGE), {"telemetry_stale"})
        self.assertEqual(self.reasons(NOW - timedelta(microseconds=1)), {"telemetry_future"})

    def test_rain_and_controller_confirmation_both_required(self):
        self.make_record(rain="unknown", controller_safe=None, mount_state="parked", roof_state="open")
        self.assertEqual(self.reasons(), {"rain_unknown", "controller_unknown"})
        self.make_record(rain="wet")
        self.assertEqual(self.reasons(), {"rain_wet"})
        self.make_record(controller_safe=False)
        self.assertEqual(self.reasons(), {"controller_unsafe"})
        with self.assertRaisesRegex(ValueError, "newer than the current hold"):
            self.make_record()
        observatory.record(self.archive, SITE, SAMPLE | {"observed_utc": (NOW + timedelta(seconds=1)).isoformat()},
                           now=NOW + timedelta(seconds=1))
        self.assertTrue(self.gate(NOW + timedelta(seconds=1))["weather_permitted"])

    def test_explicit_lease_can_only_shorten_default_freshness(self):
        for offset in (0, 61):
            with self.subTest(offset=offset), self.assertRaisesRegex(ValueError, "default telemetry lifetime"):
                self.make_record(valid_until_utc=(NOW + timedelta(seconds=offset)).isoformat())
        self.make_record(valid_until_utc=(NOW + timedelta(seconds=10)).isoformat())
        self.assertTrue(self.gate(NOW + timedelta(seconds=9))["weather_permitted"])
        self.assertEqual(self.reasons(NOW + timedelta(seconds=10)), {"telemetry_stale"})

    def test_rejects_bad_input_without_replacing_latest_and_recovers_clock_rollback(self):
        self.make_record()
        later = NOW + timedelta(seconds=1)
        for fields, message in (
            ({"observed_utc": later.isoformat()}, "future"),
            ({"observed_utc": "2026-12-02T18:00:00"}, "time zone"),
            ({"site_id": "other"}, "does not match"),
            ({"schema_version": True}, "schema_version 1"),
            ({"controller_safe": 1}, "true, false or null"),
            ({"roof_state": "probably open"}, "roof_state"),
            ({"rain": "clear"}, "rain must be"),
        ):
            with self.subTest(fields=fields), self.assertRaisesRegex(ValueError, message):
                self.make_record(**fields)
        self.assertEqual(self.gate()["telemetry"], SAMPLE)
        earlier = NOW - timedelta(seconds=1)
        observatory.record(self.archive, SITE, SAMPLE | {"observed_utc": earlier.isoformat()}, now=earlier)
        self.assertTrue(self.gate(earlier)["weather_permitted"])

    def test_concurrent_old_sample_cannot_replace_newer_hold(self):
        def publish(sample):
            try:
                observatory.record(self.archive, SITE, sample, now=NOW)
            except ValueError as exc:
                self.assertIn("older", str(exc))

        early = SAMPLE | {"observed_utc": (NOW - timedelta(seconds=10)).isoformat()}
        wet = SAMPLE | {"rain": "wet"}
        with ThreadPoolExecutor(max_workers=2) as pool:
            tuple(pool.map(publish, [wet, early]))
        self.assertEqual(self.reasons(), {"rain_wet"})
        self.assertEqual(self.gate()["telemetry"], wet)

    def test_corrupt_and_wrong_site_store_hold(self):
        self.make_record()
        path = self.archive / observatory.DATABASE_NAME
        self.assertEqual(observatory.evaluate(self.archive, "other", now=NOW)["reasons"][0]["code"], "telemetry_invalid")
        with closing(sqlite3.connect(path)) as database, database:
            database.execute("UPDATE telemetry SET payload = ?", ('{"schema_version":1,"schema_version":1}',))
        self.assertEqual(self.reasons(), {"telemetry_invalid"})
        path.write_text("Not a database.", encoding="utf-8")
        self.assertEqual(self.reasons(), {"telemetry_unreadable"})

    def test_symlink_and_nonregular_store_hold(self):
        self.archive.mkdir(parents=True)
        path = self.archive / observatory.DATABASE_NAME
        if hasattr(path, "symlink_to"):
            target = self.root / "external.sqlite3"
            target.touch()
            try:
                path.symlink_to(target)
            except OSError:
                pass  # Some Windows environments do not allow creating symlinks.
            else:
                self.assertEqual(self.reasons(), {"telemetry_unreadable"})
                with self.assertRaisesRegex(ValueError, "regular file"):
                    self.make_record()
                self.assertEqual(target.stat().st_size, 0)
                path.unlink()
        path.mkdir()
        self.assertEqual(self.reasons(), {"telemetry_unreadable"})

    def test_parent_alias_works_but_linked_site_and_sidecar_hold(self):
        real_root = self.root / "data"
        real_root.mkdir()
        alias = self.root / "alias"
        try:
            alias.symlink_to(real_root, target_is_directory=True)
        except OSError as exc:
            self.skipTest(f"symbolic links are unavailable: {exc}")
        via_alias = alias / "sites" / SITE
        observatory.record(via_alias, SITE, SAMPLE, now=NOW)
        self.assertTrue(observatory.evaluate(real_root / "sites" / SITE, SITE, now=NOW)["weather_permitted"])
        self.assertTrue(observatory.evaluate(via_alias, SITE, now=NOW)["weather_permitted"])

        self.archive.parent.mkdir()
        self.archive.symlink_to(via_alias.resolve(), target_is_directory=True)
        self.assertEqual(self.reasons(), {"telemetry_unreadable"})
        with self.assertRaisesRegex(ValueError, "archive directory must not be a link"):
            self.make_record()
        sidecar = via_alias / (observatory.DATABASE_NAME + "-journal")
        sidecar.symlink_to(self.root / "missing")
        self.assertEqual(observatory.evaluate(via_alias, SITE, now=NOW)["reasons"][0]["code"], "telemetry_unreadable")
        with self.assertRaisesRegex(ValueError, "regular file"):
            observatory.record(via_alias, SITE, SAMPLE, now=NOW)

    def test_watch_revokes_startup_and_failed_poll_leases_and_paces_retries(self):
        now = datetime.now(UTC) - timedelta(seconds=1)
        observatory.record(self.archive, SITE, SAMPLE | {"observed_utc": now.isoformat()}, now=now)
        self.assertTrue(observatory.evaluate(self.archive, SITE)["weather_permitted"])

        def good_poll(archive, site_id, **options):
            self.assertFalse(observatory.evaluate(archive, site_id)["weather_permitted"])
            current = datetime.now(UTC)
            observatory.record(archive, site_id, SAMPLE | {"observed_utc": current.isoformat()}, now=current)
            return observatory.evaluate(archive, site_id)

        stop = Mock()
        stop.is_set.side_effect = [False, False, False, True]
        output = StringIO()
        with (redirect_stdout(output), patch("skywatch_app.alpaca.poll") as poll,
              patch("skywatch_app.observatory.monotonic", side_effect=[100, 102, 110, 125, 135, 136])):
            counter = iter((False, True, False))

            def poller(*args, **kwargs):
                if next(counter):
                    raise OSError("temporary publisher problem")
                return good_poll(*args, **kwargs)

            poll.side_effect = poller
            observatory.watch_alpaca(self.archive, SITE, interval_seconds=10, stop=stop, **WATCH_OPTIONS)
        events = [json.loads(line) for line in output.getvalue().splitlines()]
        self.assertEqual([(event["watch_event"], event["weather_permitted"]) for event in events],
                         [("startup", False), ("poll", True), ("poll_error", False), ("poll", True), ("shutdown", False)])
        self.assertEqual(events[2]["error_type"], "OSError")
        self.assertEqual(stop.wait.call_args_list, [call(8), call(10), call(9)])
        self.assertFalse(observatory.evaluate(self.archive, SITE)["weather_permitted"])

    def test_watch_rejects_nonfinite_or_out_of_range_intervals_before_publication(self):
        for value in (0, 31, float("nan"), float("inf")):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "between 1 and 30"):
                observatory.watch_alpaca(self.archive, SITE, interval_seconds=value, stop=Mock(), **WATCH_OPTIONS)
        self.assertFalse(self.archive.exists())

    def test_source_launch_command_exit_codes_and_bounded_json(self):
        source = Path(__file__).resolve().with_name("skywatch.py")
        site_args = ["--site", str(SYDNEY_PROFILE), "--data-dir", str(self.root)]

        def command(verb, text=None):
            return subprocess.run([sys.executable, str(source), "observatory", verb, *site_args],
                                  text=True, input=text, capture_output=True, timeout=30)

        missing = command("gate")
        self.assertEqual(missing.returncode, 1, missing.stderr)
        self.assertEqual(json.loads(missing.stdout)["status"], "hold")
        oversized = command("ingest", " " * (observatory.MAX_TELEMETRY_BYTES + 1))
        self.assertEqual(oversized.returncode, 2)
        self.assertIn("telemetry exceeds", oversized.stderr)
        sample = SAMPLE | {"observed_utc": datetime.now(UTC).isoformat()}
        ingested = command("ingest", json.dumps(sample))
        self.assertEqual(ingested.returncode, 0, ingested.stderr)
        permitted = command("gate")
        self.assertEqual(permitted.returncode, 0, permitted.stderr)
        self.assertTrue(json.loads(permitted.stdout)["weather_permitted"])


if __name__ == "__main__":
    unittest.main()

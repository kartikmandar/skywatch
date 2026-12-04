import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from zoneinfo import ZoneInfo

from skywatch_app import history


class ArchivePortabilityTests(unittest.TestCase):
    def test_atomic_write_replaces_existing_file_with_utf8_and_lf(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            report = root / "latest-report.md"
            history.atomic_write(report, "First report\n")
            updated = "Clear sky · Tromsø\nNext line\n"
            history.atomic_write(report, updated)

            self.assertEqual(report.read_bytes(), updated.encode("utf-8"))
            self.assertEqual(list(root.iterdir()), [report])

    def test_failed_replace_cleans_up_temporary_file(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            target = root / "already-a-directory"
            target.mkdir()

            with self.assertRaises(OSError):
                history.atomic_write(target, "Unwritten report\n")

            self.assertTrue(target.is_dir())
            self.assertEqual(list(root.iterdir()), [target])

    def test_explicit_crlf_is_unchanged(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "calendar.ics"
            calendar = "BEGIN:VCALENDAR\r\nEND:VCALENDAR\r\n"
            history.atomic_write(path, calendar)
            self.assertEqual(path.read_bytes(), calendar.encode("utf-8"))

    def test_json_round_trip_and_legacy_markdown_use_utf8(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / "2026-11-27_20261127T170000Z_report.json"
            run = {
                "mode": "report", "generated_utc": "2026-11-27T17:00:00+00:00",
                "exposure": ["2026-11-27T17:00:00+00:00", "2026-11-28T06:00:00+00:00"],
                "config": {"location": "Tromsø", "setup": "18:00"},
                "assessment": {"ensemble_rain_pct": {}},
            }
            verdict = "OBSERVED — CLEAR"
            history.write_json(path, run)
            path.with_suffix(".md").write_bytes(f"**{verdict}.**\r\n".encode("utf-8"))

            self.assertIn("Tromsø".encode("utf-8"), path.read_bytes())
            self.assertEqual(history.read_json(path), run)
            summary, _ = history.forecast_summary(path, run, ZoneInfo("Europe/Rome"))
            self.assertIn(verdict, summary)

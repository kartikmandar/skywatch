import argparse
import contextlib
from datetime import UTC, date, datetime, timedelta
import io
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from skywatch_app import changes, planning, sources, weekly
from skywatch_app.demo_replay import SYDNEY_NOW, SYDNEY_PROFILE, clear_forecast


DEFAULTS = json.loads((SYDNEY_PROFILE.parents[1] / "defaults.json").read_text())
SYDNEY = DEFAULTS | json.loads(SYDNEY_PROFILE.read_text())


class WeeklyTests(unittest.TestCase):
    def test_one_forecast_and_calendar_for_seven_nights(self):
        night = date(2026, 8, 12)
        end = planning.scheduled_exposure(night + timedelta(days=6), SYDNEY)[1]
        start = planning.scheduled_exposure(night, SYDNEY)[0]
        data = clear_forecast((start, end), SYDNEY_NOW, sources.forecast_models(SYDNEY))
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "output" / "calendar.ics"
            args = SimpleNamespace(days=7, twilight="astronomical", calendar=output)
            with patch.object(weekly.providers, "get_data", return_value=(data, {})) as get_data:
                report = io.StringIO()
                with contextlib.redirect_stdout(report):
                    weekly.run(args, SYDNEY, (), SYDNEY_NOW)
                get_data.assert_called_once_with(SYDNEY, (start, end), False, SYDNEY_NOW, local_checks=False)
            self.assertEqual(report.getvalue().count("| Wed"), 1)
            self.assertIn("Tue 18 Aug", report.getvalue())
            self.assertIn("Attended planning only", report.getvalue())
            self.assertEqual(output.read_bytes().count(b"BEGIN:VEVENT\r\n"), 7)

    def test_missing_coverage_and_nautical_twilight_are_explicit(self):
        config = SYDNEY | {"latitude": 53.55, "longitude": 9.99, "timezone": "Europe/Berlin"}
        night = date(2026, 7, 10)
        exposure = planning.scheduled_exposure(night, config)
        now = exposure[0] - timedelta(hours=1)
        astronomical, = weekly.weekly_rows([night], now, config, {}, (), "astronomical")
        nautical, = weekly.weekly_rows([night], now, config, {}, (), "nautical")
        self.assertIn("no astronomical darkness in setup–retrieval period", astronomical["flags"])
        self.assertIn("forecast data incomplete", nautical["flags"])
        self.assertIsNone(nautical["best"])

    def test_calendar_reminders_preserve_event_identity_and_crlf(self):
        night = date(2026, 8, 12)
        first = planning.scheduled_exposure(night, SYDNEY)
        second = planning.scheduled_exposure(night + timedelta(days=1), SYDNEY)
        rows = [{"night": night, "best": first}, {"night": night + timedelta(days=1), "best": second}]
        calendar = weekly.calendar_bytes(rows, SYDNEY_NOW, SYDNEY["site_id"])
        self.assertIs(weekly.calendar_reminder(calendar, None), calendar)
        empty = weekly.calendar_bytes([], SYDNEY_NOW, SYDNEY["site_id"])
        self.assertEqual(weekly.calendar_reminder(empty, 15), empty)

        for minutes in (5, 15, 30, 60):
            with self.subTest(minutes=minutes):
                result = weekly.calendar_reminder(calendar, minutes)
                self.assertEqual(result.count(b"BEGIN:VALARM\r\n"), 2)
                self.assertEqual(result.count(b"END:VALARM\r\nEND:VEVENT\r\n"), 2)
                self.assertEqual(result.count(f"TRIGGER:-PT{minutes}M\r\n".encode("ascii")), 2)
                self.assertEqual(result.count(b"ACTION:DISPLAY\r\n"), 2)
                self.assertNotIn(b"\n", result.replace(b"\r\n", b""))
                for prop in (b"UID:", b"DTSTART:", b"DTEND:", b"SUMMARY:"):
                    self.assertEqual([line for line in result.splitlines() if line.startswith(prop)],
                                     [line for line in calendar.splitlines() if line.startswith(prop)])
        for unsupported in (0, -5, 10, 90, True, 15.0, "15"):
            with self.subTest(unsupported=unsupported), self.assertRaises(ValueError):
                weekly.calendar_reminder(calendar, unsupported)

    def test_cli_reminder_requires_calendar_and_writes_the_requested_alarm(self):
        parser = argparse.ArgumentParser()
        weekly.add_parser(parser.add_subparsers(), argparse.ArgumentParser(add_help=False))
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            parser.parse_args(["week", "--calendar-reminder", "10"])
        args = parser.parse_args(["week", "--calendar-reminder", "30"])
        with patch.object(weekly, "collect") as collect:
            with self.assertRaisesRegex(ValueError, "requires --calendar"):
                weekly.run(args, SYDNEY, (), SYDNEY_NOW)
            collect.assert_not_called()
        night = date(2026, 8, 12)
        rows = [{"night": night, "best": planning.scheduled_exposure(night, SYDNEY)}]
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "week.ics"
            args = parser.parse_args(["week", "--calendar", str(path), "--calendar-reminder", "60"])
            with patch.object(weekly, "collect", return_value=(rows, "Synthetic forecast\n")):
                with contextlib.redirect_stdout(io.StringIO()):
                    weekly.run(args, SYDNEY, (), SYDNEY_NOW)
            self.assertIn(b"TRIGGER:-PT60M\r\n", path.read_bytes())


class BedtimeChangesTests(unittest.TestCase):
    def test_rain_compares_only_common_remaining_hours(self):
        start = datetime(2026, 8, 12, 8, tzinfo=UTC)
        middle = start + timedelta(hours=1)
        end = start + timedelta(hours=3)
        prior = clear_forecast((start, end), SYDNEY_NOW, sources.forecast_models(SYDNEY))
        latest = clear_forecast((middle, end), SYDNEY_NOW, sources.forecast_models(SYDNEY))
        prior["ecmwf_ifs025_ensemble"]["precipitation"][0] = 1
        latest["ecmwf_ifs025_ensemble"]["precipitation"][0] = 1
        previous = {
            "generated_utc": SYDNEY_NOW.isoformat(), "exposure": [start.isoformat(), end.isoformat()],
            "data": prior, "assessment": {"best_weather_window": [start.isoformat(), end.isoformat()],
                                          "rain_verification": "clear"},
        }
        current = {"best_weather_window": [middle, end], "rain_verification": "wet_detection"}
        report = "\n".join(changes.render(previous, current, latest, (middle, end), SYDNEY))
        self.assertIn("ECMWF ENS 0.0% → 2.0%", report)
        self.assertIn("clear → wet detection", report)
        self.assertIn("19:00 AEST–21:00 AEST → 19:00 AEST–21:00 AEST", report)

    def test_selects_another_afternoon_window_after_best_elapsed(self):
        start = datetime(2026, 8, 12, 8, tzinfo=UTC)
        stop = start + timedelta(hours=5)
        remaining = start + timedelta(hours=3), stop
        old_windows = [[start, start + timedelta(hours=2)], [remaining[0], remaining[0] + timedelta(hours=1)]]
        previous = {
            "generated_utc": SYDNEY_NOW.isoformat(), "exposure": [start.isoformat(), stop.isoformat()],
            "data": {}, "assessment": {"best_weather_window": old_windows[0], "weather_windows": old_windows},
        }
        current = {"best_weather_window": None, "rain_verification": "unavailable"}
        report = "\n".join(changes.render(previous, current, {}, remaining, SYDNEY))
        self.assertIn("21:00 AEST–22:00 AEST → none", report)

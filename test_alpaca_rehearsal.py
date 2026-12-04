import json
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timedelta
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from skywatch_app import alpaca_rehearsal, observatory


class AlpacaRehearsalTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with patch("socket.getfqdn", side_effect=AssertionError("unexpected reverse DNS")):
            cls.rehearsal = alpaca_rehearsal.rehearse()
        cls.scenarios = {row["name"]: row for row in cls.rehearsal["scenarios"]}

    def test_weather_faults_match_the_outgoing_monitor(self):
        self.assertTrue(self.rehearsal["simulated"])
        self.assertTrue(self.rehearsal["passed"], self.rehearsal["scenarios"])
        expected = {
            "startup": ["telemetry_missing"],
            "ready": [],
            "rain": ["rain_wet"],
            "controller-unsafe": ["controller_unsafe"],
            "disconnected-safety": ["controller_unknown"],
            "disconnected-rain": ["rain_unknown"],
            "unavailable-safety": ["controller_unknown"],
            "reconnected": [],
            "before-expiry": [],
            "stale-telemetry": ["telemetry_stale"],
            "recovered": [],
        }
        self.assertEqual(list(self.scenarios), list(expected))
        for name, reasons in expected.items():
            with self.subTest(scenario=name):
                result = self.scenarios[name]
                self.assertEqual(result["reasons"], reasons)
                self.assertIs(result["weather_permitted"], not reasons)
                self.assertIs(result["monitor_is_safe"], not reasons)
                self.assertIs(result["preflight_passed"], name not in ("startup", "unavailable-safety"))

    def test_device_connection_takes_precedence_over_cached_values(self):
        issues = {
            "disconnected-safety": ["safety_disconnected"],
            "disconnected-rain": ["rain_disconnected"],
            "unavailable-safety": ["safety_connection_unavailable"],
        }
        for scenario, expected in issues.items():
            with self.subTest(scenario=scenario):
                self.assertEqual(self.scenarios[scenario]["input_issues"], expected)

    def test_permission_expires_at_the_older_sensors_deadline(self):
        reconnected = self.scenarios["reconnected"]
        before = self.scenarios["before-expiry"]
        stale = self.scenarios["stale-telemetry"]
        restored = self.scenarios["recovered"]

        expiry = datetime.fromisoformat(reconnected["expires_utc"])
        reconnect_time = datetime.fromisoformat(reconnected["checked_utc"])
        self.assertEqual(expiry - reconnect_time, observatory.MAX_AGE - timedelta(seconds=15))
        self.assertEqual(datetime.fromisoformat(before["checked_utc"]), expiry - timedelta(seconds=1))
        self.assertEqual(datetime.fromisoformat(stale["checked_utc"]), expiry)
        self.assertEqual(datetime.fromisoformat(restored["checked_utc"]), expiry + timedelta(seconds=1))
        self.assertGreater(datetime.fromisoformat(restored["expires_utc"]), expiry)

    def test_v3_cli_feeds_the_outgoing_weather_monitor_into_the_shutter_simulation(self):
        from skywatch_app import cli

        with TemporaryDirectory() as directory, redirect_stdout(StringIO()) as output:
            root = Path(directory)
            self.assertEqual(cli.main(["observatory", "rehearse", "--v3"], source_dir=root), 0)
            self.assertEqual(list(root.iterdir()), [])
        result = json.loads(output.getvalue())
        self.assertTrue(result["passed"])
        self.assertEqual(result["suites"]["weather"], self.rehearsal)
        enclosure = result["suites"]["enclosure"]
        self.assertEqual(enclosure["enclosure"], "v3-twin-shutter")
        rain = next(case for case in enclosure["scenarios"] if case["name"] == "rain-mid-slew")
        first, hold, recovered = rain["steps"][0], rain["steps"][1], rain["steps"][-1]
        for scenario, step in (("ready", first), ("rain", hold), ("recovered", recovered)):
            self.assertIs(step["reading"]["weather_permit"], self.scenarios[scenario]["monitor_is_safe"])
        self.assertIs(hold["reading"]["local_rain"], False)
        self.assertIn("hold_imaging", hold["actual"]["commands"])
        self.assertIn("close_shutter_a", hold["actual"]["commands"])
        self.assertTrue(recovered["actual"]["closure_complete"])


if __name__ == "__main__":
    unittest.main()

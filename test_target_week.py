import json
import unittest
from datetime import timedelta
from hashlib import sha256
from unittest.mock import Mock

from skywatch_app import imaging, service, sources, weekly
from skywatch_app.demo_replay import SYDNEY_NOW, SYDNEY_PROFILE, clear_forecast


SYDNEY = service.validate_profile(json.loads(SYDNEY_PROFILE.read_bytes()))


class TargetWeekTests(unittest.TestCase):
    def setUp(self):
        self.provider = Mock(side_effect=self.clear_provider)
        self.lagoon, = imaging.select_targets(("M8",))
        self.andromeda, = imaging.select_targets(("M31",))

    @staticmethod
    def clear_provider(config, exposure, bedtime, now, *, local_checks):
        return clear_forecast(exposure, now, sources.forecast_models(config)), {}

    def collect(self, target=None, *, days=1):
        return weekly.collect(SYDNEY, (), SYDNEY_NOW, days=days, twilight="astronomical",
                              provider=self.provider, selected_target=target)

    def calendar(self, rows, target=None, now=SYDNEY_NOW):
        return weekly.calendar_bytes(rows, now, SYDNEY["site_id"], selected_target=target)

    def test_selected_target_uses_one_forecast_and_calendar_uses_only_target_interval(self):
        rows, markdown = self.collect(self.lagoon, days=7)
        self.assertEqual(len(rows), 7)
        self.provider.assert_called_once()
        self.assertIs(self.provider.call_args.kwargs["local_checks"], False)
        first = rows[0]
        self.assertEqual(first["target"].target, self.lagoon)
        self.assertEqual(first["target_status"], "available")
        self.assertLess(first["target_window"][1], first["best"][1])
        self.assertIn("Selected target window", markdown)
        self.assertIn(self.lagoon.label, markdown)
        self.assertIn("Attended planning only", markdown)
        calendar = self.calendar(rows, self.lagoon)
        start, end = first["target_window"]
        event = calendar.split(b"BEGIN:VEVENT\r\n")[1]
        self.assertIn(f"DTSTART:{start:%Y%m%dT%H%M%SZ}".encode(), event)
        self.assertIn(f"DTEND:{end:%Y%m%dT%H%M%SZ}".encode(), event)
        self.assertEqual(calendar.count(b"BEGIN:VEVENT\r\n"), sum(row["target"] is not None for row in rows))

    def test_selection_distinguishes_a_blocked_target_from_missing_forecast(self):
        rows, markdown = self.collect(self.andromeda)
        self.assertIsNotNone(rows[0]["best"])
        self.assertIsNone(rows[0]["target_window"])
        self.assertEqual(rows[0]["target_status"], "no_target_window")
        self.assertIn("No eligible target window", markdown)
        self.assertNotIn(b"BEGIN:VEVENT", self.calendar(rows, self.andromeda))
        generic, _ = self.collect()
        self.assertIn(b"BEGIN:VEVENT", self.calendar(generic))

        self.provider.side_effect = None
        self.provider.return_value = {}, {"forecast": "unavailable"}
        missing, markdown = self.collect(self.lagoon)
        self.assertIsNone(missing[0]["best"])
        self.assertEqual(missing[0]["target_status"], "no_weather_window")
        self.assertIn("forecast data incomplete", missing[0]["flags"])
        self.assertIn("No weather window", markdown)
        self.assertNotIn(b"BEGIN:VEVENT", self.calendar(missing, self.lagoon))

    def test_calendar_keeps_generic_identity_and_scopes_target_identity(self):
        rows, _ = self.collect(self.lagoon)
        generic = self.calendar(rows)
        stamp = sha256(f"{SYDNEY['site_id']}/{rows[0]['night']}".encode()).hexdigest()[:32]
        self.assertIn(f"UID:skywatch-{stamp}@skywatch\r\n".encode(), generic)
        self.assertIn(b"SUMMARY:Candidate imaging window (check forecast)\r\n", generic)

        event = self.calendar(rows, self.lagoon)
        uid = next(line for line in event.splitlines() if line.startswith(b"UID:"))
        self.assertNotIn(uid, generic)
        self.assertIn(uid, self.calendar(rows, self.lagoon, SYDNEY_NOW + timedelta(minutes=5)))
        self.assertNotIn(b"BEGIN:VEVENT", self.calendar(rows, self.andromeda))

        label = "Custom, " + "β" * 50 + "; field"
        ra, dec = self.lagoon.coordinates_degrees()
        custom = imaging.parse_coordinates(f'"{label}",{ra},{dec},emission')
        custom_rows, _ = self.collect(custom)
        self.assertEqual(rows[0]["target_window"], custom_rows[0]["target_window"])
        custom_calendar = self.calendar(custom_rows, custom)
        self.assertNotIn(uid, custom_calendar)
        self.assertTrue(all(len(line) <= 75 for line in custom_calendar.split(b"\r\n")))
        unfolded = custom_calendar.replace(b"\r\n ", b"").decode("utf-8")
        self.assertIn("SUMMARY:Custom\\, " + "β" * 50 + "\\; field imaging window", unfolded)

"""Geographic, civil-time, and skyline cases for Sky Watch."""

import json
import unittest
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

from skywatch_app import imaging
from skywatch_app import planning

CONFIG = json.loads(Path(__file__).with_name("config.json").read_text())


class SiteTimeTests(unittest.TestCase):
    def test_date_line_site_uses_local_evening_date_and_utc_buckets(self):
        config = {**CONFIG, "timezone": "Pacific/Kiritimati", "latitude": 1.87, "longitude": -157.4}
        now = datetime(2026, 11, 30, 11, 15, tzinfo=UTC)
        night, (start, end) = planning.exposure_window(now, config, bedtime=True)
        self.assertEqual(night, date(2026, 11, 30))
        self.assertEqual(start, now)
        self.assertEqual(end, datetime(2026, 11, 30, 17, tzinfo=UTC))
        self.assertEqual(end.astimezone(ZoneInfo(config["timezone"])).date(), date(2026, 12, 1))

    def test_fractional_offset_preserves_utc_hour_boundaries(self):
        config = {**CONFIG, "timezone": "Asia/Kathmandu"}
        start, end = planning.scheduled_exposure(date(2026, 11, 30), config)
        self.assertEqual(start, datetime(2026, 11, 30, 12, 15, tzinfo=UTC))
        self.assertEqual(end, datetime(2026, 12, 1, 1, 15, tzinfo=UTC))
        buckets = list(planning.hour_ends(start, end))
        self.assertEqual(buckets[0], datetime(2026, 11, 30, 13, tzinfo=UTC))
        self.assertEqual(buckets[-1], datetime(2026, 12, 1, 2, tzinfo=UTC))

    def test_ambiguous_retrieval_uses_final_occurrence(self):
        config = {**CONFIG, "retrieve": "02:30"}
        now = datetime(2026, 10, 25, 0, 45, tzinfo=UTC)
        night, exposure = planning.exposure_window(now, config, bedtime=True)
        self.assertEqual(night, date(2026, 10, 24))
        self.assertEqual(exposure, (now, datetime(2026, 10, 25, 1, 30, tzinfo=UTC)))
        later_night, _ = planning.exposure_window(exposure[1], config, bedtime=True)
        self.assertEqual(later_night, date(2026, 10, 25))

    def test_nonexistent_retrieval_shifts_forward_by_the_dst_gap(self):
        config = {**CONFIG, "retrieve": "02:30"}
        _, end = planning.scheduled_exposure(date(2026, 3, 28), config)
        self.assertEqual(end, datetime(2026, 3, 29, 1, 30, tzinfo=UTC))
        self.assertEqual(end.astimezone(ZoneInfo(config["timezone"])).strftime("%H:%M"), "03:30")


class SiteAstronomyTests(unittest.TestCase):
    def test_summer_in_tromso_has_no_astronomical_darkness(self):
        config = {**CONFIG, "latitude": 69.65, "longitude": 18.95, "timezone": "Europe/Oslo"}
        night = date(2026, 6, 21)
        darkness = planning.astronomical_night(night, config)
        self.assertIsNone(darkness)
        self.assertEqual(planning.weather_windows([], planning.scheduled_exposure(night, config),
                                                  darkness, config), [])

    def test_continuous_darkness_is_bounded_to_one_observing_night(self):
        config = {**CONFIG, "latitude": 89, "longitude": 0, "timezone": "UTC"}
        self.assertEqual(planning.astronomical_night(date(2026, 12, 21), config), planning.Interval(
            datetime(2026, 12, 21, 12, tzinfo=UTC), datetime(2026, 12, 22, 12, tzinfo=UTC),
        ))

    def test_southern_catalog_gives_real_sydney_tracks(self):
        config = {**CONFIG, "latitude": -33.87, "longitude": 151.21,
                  "timezone": "Australia/Sydney", "provider_preset": "global"}
        dark = planning.astronomical_night(date(2026, 12, 21), config)
        moon = imaging.moon_night(dark, config)
        target, = imaging.select_targets(["Tarantula Nebula"])
        self.assertIn(target, imaging.default_targets(config))
        self.assertNotIn(target, imaging.default_targets(CONFIG))
        windows = imaging.target_windows([dark], moon, (target,), config)
        self.assertTrue(windows)
        self.assertTrue(all(row.min_altitude >= config["target_min_altitude_deg"] for row in windows))


class SkylineTests(unittest.TestCase):
    def test_skyline_wraps_north_and_respects_altitude_floor(self):
        skyline = imaging.skyline_samples({"skyline": [[9, 30], [180, 10], [349, 10]]})
        self.assertAlmostEqual(imaging.minimum_altitude(359, 15, skyline), 20)
        self.assertAlmostEqual(imaging.minimum_altitude(0, 15, skyline), 21)
        self.assertAlmostEqual(imaging.minimum_altitude(9, 15, skyline), 30)
        self.assertEqual(imaging.minimum_altitude(180, 15, skyline), 15)
        self.assertEqual(imaging.minimum_altitude(180, 15, []), 15)

    def test_rejects_malformed_and_duplicate_skyline_points(self):
        for skyline in ([[0, 10]], [[0, 10], [0, 20]], [[0, 10], [360, 5]],
                        [[0, 10], [120, True]], [[0, 10], [120, 95]]):
            with self.subTest(skyline=skyline), self.assertRaisesRegex(ValueError, "skyline"):
                imaging.validate_settings({**CONFIG, "skyline": skyline})

    def test_obstruction_splits_target_window(self):
        start = datetime(2026, 11, 27, 20, tzinfo=UTC)
        end = start + timedelta(minutes=130)
        dark = planning.Interval(start, end)
        moon = imaging.MoonNight((), (dark,), (), 80, "waning")
        target = imaging.select_targets(["M42"])
        config = {**CONFIG, "skyline": [[30, 0], [90, 50], [150, 0], [270, 0]]}
        points = [imaging.TrackPoint(start + timedelta(minutes=offset), 40, 120, -10, 80,
                                     azimuth=90 if offset == 65 else 270)
                  for offset in range(0, 131, 5)]
        with patch("skywatch_app.imaging.track", return_value=points):
            windows = imaging.target_windows([dark], moon, target, config)
        self.assertEqual([row.interval for row in windows], [
            planning.Interval(start, start + timedelta(minutes=60)),
            planning.Interval(end - timedelta(minutes=60), end),
        ])

import unittest
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

from skywatch_app import alert_radar


NOW = datetime(2026, 12, 2, 20, tzinfo=UTC)
CONFIG = {
    "provider_preset": "catania", "latitude": 37.50, "longitude": 15.09,
    "radar_radius_km": 40, "radar_max_age_minutes": 20,
}


def milliseconds(moment):
    return int(moment.timestamp() * 1000)


class AlertRadarTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(alert_radar, "import_module"))
        self.metadata = self.enterContext(patch.object(alert_radar.sources, "get_json"))
        self.fetch = self.enterContext(patch.object(alert_radar.sources, "fetch", return_value=b"raster"))
        self.sample = self.enterContext(patch.object(alert_radar.radar, "sample_image"))
        self.frame_time = NOW - timedelta(minutes=5)
        self.metadata.side_effect = [
            {"lastProducts": [
                {"productType": "SRI", "time": milliseconds(self.frame_time)},
                {"productType": "SRI", "time": milliseconds(NOW - timedelta(minutes=10))},
                {"productType": "VMI", "time": milliseconds(NOW)},
            ]},
            {"url": "https://example.test/frame.tif"},
        ]
        self.sample.return_value = {"nearest_rain_km": 3.5, "site_covered": False, "coverage_pct": 10}

    def test_selects_newest_sri_and_returns_positive_evidence_even_with_partial_coverage(self):
        detection = alert_radar.detect_rain(CONFIG, NOW)
        self.assertEqual(detection, alert_radar.RainDetection(self.frame_time, NOW + timedelta(minutes=15), 3.5, 40))
        self.assertTrue(self.metadata.call_args_list[0].args[0].endswith("?type=SRI"))
        self.assertEqual(self.metadata.call_args.kwargs["body"],
                         {"productType": "SRI", "productDate": milliseconds(self.frame_time)})
        self.fetch.assert_called_once_with("https://example.test/frame.tif", limit=25_000_000)
        self.sample.assert_called_once_with(b"raster", 37.50, 15.09, 40)

    def test_skips_raster_for_stale_future_or_exactly_expired_frame(self):
        for offset in (-21, 1, -20):
            with self.subTest(offset=offset):
                self.metadata.side_effect = [{"lastProducts": [
                    {"productType": "SRI", "time": milliseconds(NOW + timedelta(minutes=offset))},
                ]}]
                self.assertIsNone(alert_radar.detect_rain(CONFIG, NOW))
        self.fetch.assert_not_called()
        self.sample.assert_not_called()

    def test_no_detection_with_dry_unknown_or_out_of_radius_data(self):
        for distance in (None, float("nan"), True, -1, 41):
            with self.subTest(distance=distance):
                self.metadata.side_effect = [{"lastProducts": [
                    {"productType": "SRI", "time": milliseconds(self.frame_time)},
                ]}, {"url": "https://example.test/frame.tif"}]
                self.sample.return_value = {"nearest_rain_km": distance}
                self.assertIsNone(alert_radar.detect_rain(CONFIG, NOW))

    def test_feed_failures_return_no_signal_without_retrying(self):
        self.fetch.side_effect = OSError("temporary failure")
        self.assertIsNone(alert_radar.detect_rain(CONFIG, NOW))
        self.fetch.assert_called_once()
        self.sample.assert_not_called()

    def test_disables_network_for_global_preset_or_missing_radar_dependency(self):
        self.assertIsNone(alert_radar.detect_rain(CONFIG | {"provider_preset": "global"}, NOW))
        with patch.object(alert_radar, "import_module", side_effect=ImportError):
            self.assertIsNone(alert_radar.detect_rain(CONFIG, NOW))
        self.metadata.assert_not_called()
        self.fetch.assert_not_called()

    def test_live_clock_rechecks_freshness_after_sampling(self):
        with patch.object(alert_radar, "datetime", wraps=datetime) as clock:
            clock.now.side_effect = [NOW, NOW + timedelta(minutes=15)]
            self.assertIsNone(alert_radar.detect_rain(CONFIG))
        self.sample.assert_called_once()

import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from skywatch_app import advisories, service, web_advisory


NOW = datetime(2026, 12, 1, 21, 15, tzinfo=UTC)
END = NOW + timedelta(hours=4)


def archived_report():
    return {
        "night": "2026-12-01", "generated_utc": (NOW - timedelta(hours=2)).isoformat(),
        "exposure": [(NOW - timedelta(hours=2)).isoformat(), END.isoformat()],
        "config": service.effective_config({"provider_preset": "global"}, service.DEFAULTS, explicit=False),
        "assessment": {"target_windows": [{
            "target": "M42", "start": (NOW - timedelta(minutes=15)).isoformat(),
            "end": (NOW + timedelta(hours=2)).isoformat(),
        }]},
    }


def sample(when, **values):
    return {"valid_utc": when.isoformat(), **values}


class WebAdvisoryTests(unittest.TestCase):
    def test_quality_keeps_native_values_and_source_cache_timestamps(self):
        def fake_json(url, **_):
            if url.startswith(advisories.ASTRO_API):
                return {"product": "astro", "init": "2026120118", "dataseries": [
                    {"timepoint": 3, "seeing": 4, "transparency": 2},
                    {"timepoint": 6, "seeing": 3},
                ]}
            self.assertTrue(url.startswith(advisories.CAMS_API))
            stamp = int(NOW.replace(minute=0).timestamp())
            return {"hourly": {"time": [stamp, stamp + 3600], "aerosol_optical_depth": [0.2, 0.1]}}

        report = archived_report()
        with TemporaryDirectory() as directory, patch("skywatch_app.sources.get_json", side_effect=fake_json) as fetch:
            archive = Path(directory).resolve()
            result = web_advisory.describe(report, archive, now=NOW)
            cached = web_advisory.describe(report, archive, now=NOW + timedelta(minutes=5))
        self.assertEqual(fetch.call_count, 2)
        self.assertEqual(result["origin"], "current")
        self.assertEqual(result["status"], "partial")
        self.assertEqual(result["window_utc"], [NOW.isoformat(), END.isoformat()])
        self.assertEqual(result["forecast_generated_utc"], report["generated_utc"])
        self.assertEqual(result["series"]["7timer"]["available_fields"], ["seeing_arcsec"])
        self.assertEqual(result["series"]["7timer"]["rows"][0]["seeing_arcsec"], "0.75–1")
        self.assertEqual(len(result["series"]["7timer"]["rows"]), 1)
        self.assertEqual(result["series"]["cams"]["rows"][0]["aod_550nm"], 0.1)
        self.assertTrue(cached["series"]["cams"]["cached"])
        self.assertEqual(cached["series"]["cams"]["requested_utc"], NOW.isoformat())
        self.assertEqual(cached["requested_utc"], (NOW + timedelta(minutes=5)).isoformat())

    def test_saved_advisories_remain_readable_after_their_window(self):
        report = archived_report()
        hour = NOW.replace(minute=0) + timedelta(hours=1)
        report["advisory"] = {
            "sky_quality": {"7timer": {"rows": [sample(hour, seeing_arcsec="1–1.25")]}},
            "directional_cloud": {"target": "M42", "model_count": 1, "rows": [
                sample(hour, layers={"low": {"status": "overhead", "models": {"ecmwf_ifs": 10}}}),
                sample(END, layers={"low": {"status": "directional", "models": {"ecmwf_ifs": 10}}}),
            ]},
        }
        with patch("skywatch_app.sources.get_json", side_effect=AssertionError("unexpected forecast fetch")):
            quality = web_advisory.describe(report, Path("unused"), now=END)
            directional = web_advisory.describe(report, Path("unused"), now=END, target_index=0)
        self.assertEqual(quality["origin"], "saved")
        self.assertIsNone(quality["requested_utc"])
        self.assertEqual(quality["series"]["cams"]["status"], "no_data")
        self.assertEqual(directional["origin"], "saved")
        self.assertEqual(directional["status"], "partial")
        self.assertEqual(len(directional["directional"]["rows"]), 1)

    def test_directional_uses_selected_target_remaining_window_and_saved_overhead(self):
        report = archived_report()
        overhead = {"time": [int(NOW.timestamp())]}
        report["data"] = {"models": overhead}
        row = sample(NOW.replace(minute=0) + timedelta(hours=1), layers={
            "low": {"status": "directional", "models": {"ecmwf_ifs": 10}, "requested_utc": NOW.isoformat()},
            "mid": {"status": "overhead", "models": {"ecmwf_ifs": 30}},
            "high": {"status": "unknown", "models": {}},
        })
        with TemporaryDirectory() as directory, patch(
            "skywatch_app.advisories.directional_cloud", return_value={"target": "M42", "model_count": 3, "rows": [row]}
        ) as forecast, patch("skywatch_app.advisories.sky_quality") as quality:
            result = web_advisory.describe(report, Path(directory).resolve(), now=NOW, target_index=0)
        self.assertEqual(result["kind"], "directional_cloud")
        self.assertEqual(result["status"], "partial")
        self.assertEqual(result["directional"]["rows"], [row])
        config, target, window, now, saved_models, _ = forecast.call_args.args
        self.assertEqual(config, report["config"])
        self.assertEqual(target.code, "M42")
        self.assertEqual(window, (NOW, NOW + timedelta(hours=2)))
        self.assertEqual(now, NOW)
        self.assertIs(saved_models, overhead)
        quality.assert_not_called()

    def test_elapsed_synthetic_unaligned_and_far_future_requests_skip_upstream(self):
        report = archived_report()
        too_far = [(NOW + timedelta(hours=25)).isoformat(), (NOW + timedelta(hours=28)).isoformat()]
        too_short = [NOW.isoformat(), (NOW + timedelta(minutes=20)).isoformat()]
        target_end = datetime.fromisoformat(report["assessment"]["target_windows"][0]["end"])
        with patch("skywatch_app.sources.get_json", side_effect=AssertionError("unexpected forecast fetch")):
            for snapshot, current, expected in (
                (report, END, "expired"),
                (report | {"synthetic": True}, NOW, "unsupported"),
                (report | {"exposure": too_far}, NOW, "unsupported"),
                (report | {"exposure": too_short}, NOW, "unavailable"),
                (report | {"config": {}}, NOW, "unsupported"),
            ):
                with self.subTest(expected=expected):
                    self.assertEqual(web_advisory.describe(snapshot, Path("unused"), now=current)["status"], expected)
            result = web_advisory.describe(report, Path("unused"), now=target_end, target_index=0)
            self.assertEqual(result["status"], "expired")
            with self.assertRaises(KeyError):
                web_advisory.describe(report, Path("unused"), now=NOW, target_index=-1)

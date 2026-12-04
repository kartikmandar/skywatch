import json
import os
import unittest
from datetime import UTC, datetime, timedelta
from math import radians
from pathlib import Path
from stat import S_IMODE
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit

from skywatch_app import advisories, planning, sources

CONFIG = json.loads(Path(__file__).with_name("config.json").read_text()) | {"provider_preset": "global"}
NOW = datetime(2026, 12, 1, 21, tzinfo=UTC)
EXPOSURE = NOW, NOW + timedelta(hours=1)
STAMP = int(EXPOSURE[1].timestamp())
MODEL = next(iter(sources.forecast_models(CONFIG)))


class DirectionalCloudTests(unittest.TestCase):
    def test_spherical_crossing_wraps_antimeridian_and_uses_elevation(self):
        lat, lon, ground_km = advisories.layer_crossing(0, 179.99, 0, 90, 30, 10.5)
        self.assertAlmostEqual(lat, 0)
        self.assertLess(lon, -179)
        self.assertAlmostEqual(ground_km, 18.1, places=1)
        self.assertEqual(advisories.layer_crossing(37.5, 15.1, 0, 40, 90, 4), (37.5, 15.1, 0.0))
        self.assertIsNone(advisories.layer_crossing(37.5, 15.1, 1600, 40, 30, 1.5))
        _, _, high_site_distance = advisories.layer_crossing(0, 179.99, 500, 90, 30, 10.5)
        self.assertLess(high_site_distance, ground_km)

    def test_single_grid_query_keeps_directional_overhead_and_unknown_separate(self):
        body = SimpleNamespace(alt=radians(90), az=radians(45), compute=lambda _: None)
        target = SimpleNamespace(code="T", name="Test", body=lambda: body)
        directional = {"time": [STAMP], f"cloud_cover_low_{MODEL}": [40]}
        overhead = {"time": [STAMP], f"cloud_cover_mid_{MODEL}": [60]}
        darkness = planning.Interval(NOW + timedelta(minutes=30), EXPOSURE[1])
        with (
            patch("skywatch_app.planning.astronomical_night", return_value=darkness),
            patch("skywatch_app.sources.get_json", return_value={"hourly": directional}) as get_json,
        ):
            result = advisories.directional_cloud(CONFIG, target, EXPOSURE, NOW, overhead, None)

        get_json.assert_called_once()
        query = parse_qs(urlsplit(get_json.call_args.args[0]).query)
        self.assertEqual(query["cell_selection"], ["nearest"])
        self.assertEqual(query["elevation"], ["nan"])
        self.assertEqual(query["hourly"], ["cloud_cover_low,cloud_cover_mid,cloud_cover_high"])
        row, = result["rows"]
        self.assertEqual([entry["status"] for entry in row["layers"].values()], ["directional", "overhead", "unknown"])
        self.assertEqual(row["layers"]["low"]["models"], {MODEL: 40})
        self.assertEqual(row["layers"]["mid"]["models"], {MODEL: 60})
        self.assertIn("overhead fallback", "\n".join(advisories.directional_lines(result, "Europe/Rome")))

    def test_skyline_margin_ceiling_and_altitude_floor_skip_provider_requests(self):
        body = SimpleNamespace(alt=radians(50), az=radians(45), compute=lambda _: None)
        target = SimpleNamespace(code="T", name="Test", body=lambda: body)
        for altitude, settings in (
            (50, {"skyline": [[0, 60], [180, 60]]}),
            (50, {"skyline": [[0, 48], [180, 48]], "skyline_margin_deg": 3}),
            (50, {"skyline_ceiling": [[0, 49], [180, 49]]}),
            (7, {"target_min_altitude_deg": 0}),
        ):
            body.alt = radians(altitude)
            with (
                self.subTest(settings=settings),
                patch("skywatch_app.planning.astronomical_night", return_value=planning.Interval(*EXPOSURE)),
                patch("skywatch_app.sources.get_json") as get_json,
            ):
                result = advisories.directional_cloud(CONFIG | settings, target, EXPOSURE, NOW, {}, None)
                self.assertFalse(result["rows"])
                get_json.assert_not_called()

    def test_model_values_require_exact_hour_and_percentage_range(self):
        data = {"time": [STAMP], f"cloud_cover_low_{MODEL}": [-1]}
        self.assertEqual(advisories.layer_values(data, "low", STAMP, (MODEL,)), {})
        data[f"cloud_cover_low_{MODEL}"][0] = 50
        self.assertEqual(advisories.layer_values(data, "low", STAMP + 1, (MODEL,)), {})
        self.assertEqual(advisories.layer_values(data, "low", STAMP, (MODEL,)), {MODEL: 50})

    def test_exact_exposure_start_gets_its_cloud_valid_time(self):
        self.assertEqual(list(advisories.directional_hours(*EXPOSURE)), list(EXPOSURE))


class AdvisorySourceTests(unittest.TestCase):
    def test_private_cache_reuses_valid_response_and_refreshes_after_ttl(self):
        with TemporaryDirectory() as directory:
            cache = Path(directory) / "cache"
            with patch("skywatch_app.sources.get_json", side_effect=[{"value": 1}, {"value": 2}]) as get_json:
                first, first_source = advisories.cached_json("https://example.test", NOW, cache, lambda data: data["value"])
                cached, cached_source = advisories.cached_json(
                    "https://example.test", NOW + timedelta(minutes=5), cache, lambda data: data["value"],
                )
                refreshed, refreshed_source = advisories.cached_json(
                    "https://example.test", NOW + timedelta(minutes=31), cache, lambda data: data["value"],
                )
            self.assertEqual((first, cached, refreshed), (1, 1, 2))
            self.assertEqual(get_json.call_count, 2)
            self.assertEqual(first_source["requested_utc"], cached_source["requested_utc"])
            self.assertTrue(cached_source["cached"])
            self.assertFalse(refreshed_source["cached"])
            cache_file, = cache.iterdir()
            self.assertTrue(cache_file.is_file())
            if os.name == "posix":
                self.assertEqual(S_IMODE(cache.stat().st_mode), 0o700)
                self.assertEqual(S_IMODE(cache_file.stat().st_mode), 0o600)

    def test_astro_levels_and_aod_keep_native_units_and_valid_times(self):
        astro = {"product": "astro", "init": "2026120118", "dataseries": [
            {"timepoint": 3, "seeing": 3, "transparency": 7},
            {"timepoint": 6, "seeing": 1, "transparency": 1},
        ]}
        rows = advisories.astro_rows(astro, EXPOSURE)
        row, = rows["rows"]
        self.assertEqual(rows["init_utc"], "2026-12-01T18:00:00+00:00")
        self.assertEqual(row["valid_utc"], NOW.isoformat())
        self.assertEqual(row["seeing_arcsec"], "0.75–1")
        self.assertEqual(row["extinction_mag_per_airmass"], "0.85–1")
        payload = {"hourly": {"time": [STAMP, STAMP + 3600], "aerosol_optical_depth": [0.12, 0.31]}}
        self.assertEqual(advisories.aerosol_rows(payload, EXPOSURE)["rows"], [
            {"valid_utc": EXPOSURE[1].isoformat(), "aod_550nm": 0.12},
        ])

    def test_quality_keeps_other_provider_when_one_fails(self):
        def fake_json(url, **_):
            if "7timer" in url:
                raise HTTPError(url, 429, "rate limited", {}, None)
            return {"hourly": {"time": [STAMP], "aerosol_optical_depth": [0.12]}}

        with patch("skywatch_app.sources.get_json", side_effect=fake_json):
            quality = advisories.sky_quality(CONFIG, EXPOSURE, NOW, None)
        self.assertEqual(quality["7timer"]["error"], "HTTP 429")
        self.assertEqual(quality["cams"]["rows"][0]["aod_550nm"], 0.12)
        rendered = "\n".join(advisories.quality_lines(quality, "Europe/Rome"))
        self.assertIn("7Timer! ASTRO unavailable", rendered)
        self.assertIn("separate from rain checks and official ash notices", rendered)


if __name__ == "__main__":
    unittest.main()

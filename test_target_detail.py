import json
import unittest
from copy import deepcopy
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

from skywatch_app import service, target_detail


class TargetDetailTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.archive = service.run_demo().snapshot

    def test_selects_each_archived_window_and_recomputes_geometry_offline(self):
        snapshot = deepcopy(self.archive)
        first = snapshot["assessment"]["target_windows"][0]
        second = first | {"start": "2026-07-14T16:17:00+00:00", "end": "2026-07-14T16:42:00+00:00"}
        snapshot["assessment"]["target_windows"] = [first, second]

        with patch("urllib.request.urlopen", side_effect=AssertionError("network access")):
            original = target_detail.describe(snapshot, 0)
            later = target_detail.describe(snapshot, 1)

        self.assertEqual(original["target"], later["target"])
        self.assertEqual(original["window"]["start"], first["start"])
        self.assertEqual(later["track"][0]["time"], second["start"])
        self.assertEqual(later["track"][-1]["time"], second["end"])
        self.assertEqual(len(later["track"]), 6)
        self.assertIn(later["peak"], later["track"])
        self.assertTrue(all(p["altitude_deg"] <= later["peak"]["altitude_deg"] for p in later["track"]))
        self.assertTrue(all(p["min_altitude_deg"] >= snapshot["config"]["target_min_altitude_deg"]
                            for p in later["track"]))
        self.assertTrue(all(0 <= p["moon_separation_deg"] <= 180 for p in later["track"]))
        self.assertIsNone(later["framing"])
        json.dumps(later, allow_nan=False)

    def test_archived_target_coordinates_override_catalog_and_frame_configured_rig(self):
        snapshot = deepcopy(self.archive)
        row = snapshot["assessment"]["target_windows"][0]
        row.update(ra_deg=123.25, dec_deg=-23.75, type="emission")
        snapshot["config"]["rig"] = {
            "focal_length_mm": 250,
            "sensor_width_mm": 5.57,
            "sensor_height_mm": 3.13,
            "position_angle_deg": 90,
        }

        detail = target_detail.describe(snapshot, 0)
        self.assertAlmostEqual(detail["target"]["ra_deg"], 123.25)
        self.assertAlmostEqual(detail["target"]["dec_deg"], -23.75)
        self.assertEqual(detail["target"]["type"], "emission")
        self.assertGreater(detail["framing"]["single_frame"]["width_deg"], 0)
        self.assertEqual(detail["framing"]["position_angle_deg"], 90)
        preview = urlparse(detail["framing"]["preview"]["url"])
        self.assertEqual(preview.hostname, "alasky.cds.unistra.fr")
        wcs = json.loads(parse_qs(preview.query)["wcs"][0])
        self.assertAlmostEqual(wcs["CRVAL1"], 123.25)
        self.assertAlmostEqual(wcs["CRVAL2"], -23.75)
        self.assertAlmostEqual(wcs["CD2_2"], 0)
        self.assertGreater(wcs["CD1_2"], 0)

    def test_legacy_custom_target_and_unknown_geometry(self):
        snapshot = deepcopy(self.archive)
        row = snapshot["assessment"]["target_windows"][0]
        row.update(target="Custom nebula", label="Custom nebula")
        snapshot["coordinates"] = ['"Custom nebula",123.25,-23.75,emission']
        self.assertEqual(target_detail.describe(snapshot, 0)["target"]["type"], "emission")
        self.assertTrue(target_detail.describe(snapshot, 0)["track"])

        del snapshot["coordinates"]
        detail = target_detail.describe(snapshot, 0)
        self.assertEqual(detail["target"]["code"], "Custom nebula")
        self.assertIsNone(detail["target"]["ra_deg"])
        self.assertEqual(detail["window"]["start"], row["start"])
        self.assertEqual(detail["track"], [])
        self.assertIsNone(detail["peak"])
        self.assertIsNone(detail["framing"])

    def test_unavailable_selection_does_not_compute_an_unbounded_track(self):
        snapshot = deepcopy(self.archive)
        for index in (-1, True, len(snapshot["assessment"]["target_windows"])):
            with self.subTest(index=index), self.assertRaises(KeyError):
                target_detail.describe(snapshot, index)
        with self.assertRaises(KeyError):
            target_detail.describe({"config": snapshot["config"]}, 0)

        snapshot["assessment"]["target_windows"][0]["end"] = "2126-07-15T16:42:00+00:00"
        with self.assertRaises(KeyError):
            target_detail.describe(snapshot, 0)

    def test_search_reuses_saved_weather_and_matches_catalogue_and_custom_geometry(self):
        snapshot = deepcopy(self.archive)
        snapshot["config"]["rig"] = {
            "focal_length_mm": 250, "sensor_width_mm": 5.57, "sensor_height_mm": 3.13,
        }
        original = target_detail.describe(snapshot, 0)
        target = original["target"]
        del snapshot["data"]
        custom = f"Custom field,{target['ra_deg']},{target['dec_deg']},{target['type']}"

        with patch("skywatch_app.service.get_data", side_effect=AssertionError("network access")):
            catalogue_result = target_detail.search(snapshot, name=target["code"])
            custom_result = target_detail.search(snapshot, coordinates=custom)

        self.assertEqual(catalogue_result["status"], "available")
        self.assertEqual(catalogue_result["target"], target)
        self.assertEqual(catalogue_result["framing"], original["framing"])
        self.assertEqual(catalogue_result["windows"][0]["window"], original["window"])
        self.assertEqual(custom_result["target"]["code"], "Custom field")
        self.assertEqual(custom_result["windows"], catalogue_result["windows"])
        json.dumps(custom_result, allow_nan=False)

    def test_search_honors_saved_skyline_and_unsafe_check(self):
        snapshot = deepcopy(self.archive)
        code = snapshot["assessment"]["target_windows"][0]["target"]
        snapshot["config"]["skyline"] = [[0, 89], [180, 89]]
        result = target_detail.search(snapshot, name=code)
        self.assertEqual(result["status"], "no_eligible_windows")
        self.assertEqual(result["windows"], [])

        snapshot["manual_checks"] = "unsafe"
        result = target_detail.search(snapshot, name=code)
        self.assertEqual(result["status"], "no_weather_windows")
        self.assertEqual(result["windows"], [])

    def test_search_legacy_windows_and_missing_forecasts(self):
        snapshot = deepcopy(self.archive)
        code = snapshot["assessment"]["target_windows"][0]["target"]
        del snapshot["assessment"]["weather_windows"]
        del snapshot["data"]
        self.assertEqual(target_detail.search(snapshot, name=code)["status"], "available")

        del snapshot["assessment"]["best_weather_window"]
        self.assertEqual(target_detail.search(snapshot, name=code)["status"], "archive_unavailable")
        snapshot["assessment"]["weather_windows"] = []
        self.assertEqual(target_detail.search(snapshot, name=code)["status"], "no_weather_windows")

    def test_search_reconstructs_legacy_provider_archive_without_fetching(self):
        snapshot = deepcopy(self.archive)
        code = snapshot["assessment"]["target_windows"][0]["target"]
        del snapshot["assessment"]
        with patch("skywatch_app.service.get_data", side_effect=AssertionError("network access")):
            self.assertEqual(target_detail.search(snapshot, name=code)["status"], "available")

    def test_search_rejects_unbounded_forecasts_and_invalid_queries(self):
        snapshot = deepcopy(self.archive)
        code = snapshot["assessment"]["target_windows"][0]["target"]
        snapshot["exposure"][1] = "2126-07-14T16:42:00+00:00"
        self.assertEqual(target_detail.search(snapshot, name=code)["status"], "archive_unavailable")
        for kwargs in ({}, {"name": code, "coordinates": "Custom,123,14"}, {"coordinates": "Bad,999,14"},
                       {"name": "X" * 257}):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                target_detail.search(snapshot, **kwargs)

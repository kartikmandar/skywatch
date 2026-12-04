import unittest
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit

from skywatch_app import planning, sources, web_models


NOW = datetime(2026, 12, 1, 21, 15, tzinfo=UTC)
HOURS = [NOW.replace(minute=0) + timedelta(hours=offset) for offset in range(4)]
GEM, ARPEGE = web_models.MODELS


def archive_report():
    return {
        "generated_utc": HOURS[0].isoformat(), "exposure": [HOURS[0].isoformat(), HOURS[-1].isoformat()],
        "config": {"latitude": 37.5, "longitude": 15.09, "provider_preset": "global"},
        "assessment": {"weather_models": {"ecmwf_ifs": "ECMWF IFS"}, "hourly": [
            {"end": hour.astimezone(UTC).isoformat(), "clouds": dict.fromkeys(planning.CLOUD_FIELDS, value)}
            for hour, value in zip(HOURS, (5, 10, 20, 30), strict=True)
        ]},
    }


def forecast(hours, percentages):
    return {
        "utc_offset_seconds": 0, "latitude": 37.45, "longitude": 15.15,
        "hourly_units": {"time": "unixtime", **dict.fromkeys(planning.CLOUD_FIELDS.values(), "%")},
        "hourly": {"time": [int(hour.timestamp()) for hour in hours],
                   **dict.fromkeys(planning.CLOUD_FIELDS.values(), percentages)},
    }


class WebModelComparisonTests(unittest.TestCase):
    def test_explicit_models_and_cache_use_matching_utc_hours(self):
        def fake_json(url, **_):
            self.assertTrue(url.startswith(sources.FORECAST_API))
            query = parse_qs(urlsplit(url).query)
            model, = query["models"]
            self.assertIn(model, web_models.MODELS)
            self.assertEqual(query["hourly"], [",".join(planning.CLOUD_FIELDS.values())])
            self.assertEqual(query["timezone"], ["GMT"])
            self.assertEqual(query["timeformat"], ["unixtime"])
            return forecast(HOURS, [35, 40, 50, 60] if model == GEM else [75, 80, 90, 100])

        report = archive_report()
        original = deepcopy(report)
        with TemporaryDirectory() as directory, patch("skywatch_app.sources.get_json", side_effect=fake_json) as fetch:
            archive = Path(directory).resolve()
            result = web_models.describe(report, archive, now=NOW)
            cached = web_models.describe(report, archive, now=NOW + timedelta(minutes=5))
        self.assertEqual(fetch.call_count, 2)
        self.assertEqual(result["status"], "available")
        self.assertEqual(result["forecast_generated_utc"], original["generated_utc"])
        self.assertEqual(result["baseline"]["origin"], "saved")
        self.assertEqual(result["window_utc"], [NOW.isoformat(), HOURS[-1].isoformat()])
        self.assertEqual([row["valid_utc"] for row in result["rows"]], [hour.isoformat() for hour in HOURS[1:]])
        self.assertEqual(result["rows"][0]["baseline"]["total"], 10)
        self.assertEqual(result["rows"][0]["models"][GEM]["total"], 40)
        self.assertEqual(result["rows"][0]["models"][ARPEGE]["total"], 80)
        self.assertEqual(result["models"][0]["matched_hours"], 3)
        self.assertEqual(result["models"][0]["grid_point"], [37.45, 15.15])
        self.assertEqual(cached["requested_utc"], (NOW + timedelta(minutes=5)).isoformat())
        self.assertEqual(cached["models"][0]["requested_utc"], NOW.isoformat())
        self.assertTrue(cached["models"][0]["cached"])
        self.assertEqual(report, original)

    def test_partial_provider_failure_preserves_unknowns(self):
        def fake_json(url, **_):
            if ARPEGE in url:
                raise HTTPError(url, 503, "downstream error", {}, None)
            response = forecast([HOURS[1], HOURS[2] + timedelta(minutes=5), HOURS[-1]], [0, 70, 105])
            response["hourly_units"]["cloud_cover_high"] = "fraction"
            return response

        with patch("skywatch_app.sources.get_json", side_effect=fake_json):
            result = web_models.describe(archive_report(), Path("unused"), now=NOW)
        self.assertEqual(result["status"], "partial")
        first, middle, last = result["rows"]
        self.assertEqual(first["models"][GEM], {"total": 0, "low": 0, "mid": 0, "high": None})
        self.assertEqual(middle["models"][GEM], dict.fromkeys(planning.CLOUD_FIELDS))
        self.assertEqual(last["models"][GEM], dict.fromkeys(planning.CLOUD_FIELDS))
        gem, arpege = result["models"]
        self.assertEqual((gem["covered_hours"], gem["complete_hours"], gem["matched_hours"]), (1, 0, 1))
        self.assertEqual(arpege["status"], "unavailable")
        self.assertEqual(arpege["error"], "HTTP 503")

    def test_legacy_baseline_and_ineligible_requests_do_not_contact_providers(self):
        report = archive_report()
        legacy = report | {"assessment": None, "data": {"models": {
            "time": [int(HOURS[1].timestamp())], "cloud_cover_ecmwf_ifs": [14], "cloud_cover_ncep_gfs_global": [22],
        }}}
        with patch("skywatch_app.sources.get_json", side_effect=AssertionError("unexpected upstream request")) as fetch:
            elapsed = web_models.describe(legacy, Path("unused"), now=HOURS[-1])
            synthetic = web_models.describe(report | {"synthetic": True}, Path("unused"), now=NOW)
            no_coords = web_models.describe(report | {"config": {}}, Path("unused"), now=NOW)
            future = [when.isoformat() for when in (NOW + timedelta(hours=25), NOW + timedelta(hours=26))]
            distant = web_models.describe(report | {"exposure": future}, Path("unused"), now=NOW)
            too_short = [when.isoformat() for when in (NOW, NOW + timedelta(minutes=30))]
            unaligned = web_models.describe(report | {"exposure": too_short}, Path("unused"), now=NOW)
            broken = web_models.describe(report | {"exposure": ["bad", "bad"]}, Path("unused"), now=NOW)
        fetch.assert_not_called()
        self.assertEqual(elapsed["status"], "expired")
        self.assertEqual(elapsed["rows"][1]["baseline"]["total"], 18)
        self.assertEqual(elapsed["baseline"]["covered_hours"], 1)
        self.assertEqual([model["status"] for model in elapsed["models"]], ["not_requested", "not_requested"])
        self.assertEqual(len(synthetic["rows"]), 4)
        self.assertEqual([result["status"] for result in (synthetic, no_coords, distant, unaligned, broken)],
                         ["unsupported", "unsupported", "unsupported", "unavailable", "unsupported"])

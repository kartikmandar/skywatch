import json
import unittest
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory

from skywatch_app import calibration, history, planning, sources

NIGHT = date(2026, 11, 27)
START = datetime(2026, 11, 27, 18, tzinfo=UTC)
HOURS = [START + timedelta(hours=offset) for offset in range(1, 4)]
CONFIG = {
    "latitude": 37.5, "longitude": 15.09, "timezone": "Europe/Rome",
    "cloud_limits_pct": {"total": 35, "low": 25, "mid": 25, "high": 30},
    "cloud_agreement_min_models": 3,
}


def forecast(root, generated, decisions, *, config=CONFIG, synthetic=False):
    hourly = {"time": [int(hour.timestamp()) for hour in HOURS]}
    for model in sources.MODELS:
        for field in planning.CLOUD_FIELDS.values():
            hourly[f"{field}_{model}"] = [
                (0 if row.get(model, row["default"]) else 80) for row in decisions
            ]
    for index, row in enumerate(decisions):
        if "missing" in row:
            hourly[f"cloud_cover_high_{row['missing']}"][index] = None
    path = root / f"{NIGHT}_{generated:%Y%m%dT%H%M%SZ}_report.json"
    history.write_json(path, {
        "generated_utc": generated, "config": config, "exposure": (START, HOURS[-1]),
        "data": {"models": hourly}, "synthetic": synthetic,
    })
    history.atomic_write(path.with_suffix(".md"), "Synthetic fixture\n")


def nearby(root, *, airport=(), scene=(), site=(37.5, 15.09)):
    directory = root / "nearby"
    directory.mkdir()
    history.write_json(directory / f"{NIGHT}_20261128T0700Z.json", {
        "site": site,
        "rain_grid": [],
        "metars": [{"icaoId": "LICC", "obsTime": int(stamp.timestamp()), "rawOb": code}
                   for stamp, code in airport],
        "satellite": {
            "points": {"high_cloud_check": [*site]},
            "samples": [{"time": stamp, "high_cloud_check": {"mask": mask, "top_m": height}}
                        for stamp, mask, height in scene],
        },
    })


class CloudSkillTests(unittest.TestCase):
    def test_compares_each_model_and_consensus_on_common_hours_by_source(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            forecast(root, START + timedelta(minutes=25), [
                {"default": True, "ecmwf_ifs": False},
                {"default": False, "ecmwf_ifs": True},
                {"default": True, "missing": "ncep_gfs_global"},
            ])
            nearby(root, airport=list(zip(HOURS, ("BKN180", "FEW140", "SCT150"))),
                   scene=list(zip(HOURS, ("clear", "cloudy", "cloudy"), (None, 7800, 9000))))
            history.record_observation(root, NIGHT, HOURS[-1], {"cloud": "patchy"}, "firsthand note")
            analysis = calibration.analyze(root, NIGHT, 1, CONFIG)
            report = calibration.render(root, NIGHT, 1, CONFIG)

        self.assertEqual(analysis["status"], "available")
        self.assertEqual(analysis["firsthand_nights"], 1)
        self.assertEqual(analysis["start_night"], NIGHT.isoformat())
        self.assertEqual(analysis["end_night"], NIGHT.isoformat())
        for source, expected_errors in zip(analysis["sources"], (1, 0), strict=True):
            self.assertEqual(source["status"], "available")
            band = source["lead_bands"][0]
            self.assertEqual((band["lead_min_hours"], band["lead_max_hours"]), (0, 3))
            self.assertEqual(band["candidate_hours"], 3)
            self.assertEqual(band["pre_observation_hours"], 3)
            self.assertEqual(band["scored_hours"], 2)
            self.assertEqual(band["scored_nights"], 1)
            self.assertEqual(band["cloudy_hours"], 1)
            self.assertEqual(band["clear_hours"], 1)
            self.assertEqual(band["rules"][0], {
                "id": "consensus", "label": calibration.CONSENSUS, "complete_hours": 2,
                "false_clears": expected_errors, "predicted_clears": 1,
                "false_rejects": expected_errors, "predicted_rejects": 1,
            })
            self.assertIsNone(source["lead_bands"][-1]["lead_max_hours"])
        self.assertNotIn("firsthand note", json.dumps(analysis, allow_nan=False))

        metar, satellite = report.split("## Satellite high-cloud check")
        for section in (metar, satellite):
            self.assertIn("Proxy available for 3/3 candidate hours", section)
            self.assertIn("2 hours on 1 night (1 cloudy proxy, 1 clear proxy)", section)
            self.assertIn("| NOAA GFS | 2/3 (67%) |", section)
        self.assertIn("| Current cloud consensus | 2/3 (67%) | 1/1 (100%) | 1/1 (100%) |", metar)
        self.assertIn("| ECMWF IFS | 3/3 (100%) | 0/1 (0%) | 0/1 (0%) |", metar)
        self.assertIn("| Current cloud consensus | 2/3 (67%) | 0/1 (0%) | 0/1 (0%) |", satellite)
        self.assertIn("| ECMWF IFS | 3/3 (100%) | 1/1 (100%) | 1/1 (100%) |", satellite)
        self.assertIn("Firsthand cloud notes exist for 1 of 1 observing nights", report)
        self.assertNotIn("firsthand note", report)

    def test_selects_latest_forecast_before_observation_for_each_lead(self):
        hour = HOURS[0]
        with TemporaryDirectory() as directory:
            root = Path(directory)
            for lead, clear in ((5 * 60, False), (50, False), (30, True), (10, False), (-10, False)):
                forecast(root, hour - timedelta(minutes=lead), [{"default": clear}] * 3)
            nearby(root, airport=[(hour - timedelta(minutes=15), "OVC100")])
            report = calibration.render(root, NIGHT, 1, CONFIG)

        airport = report.split("## Satellite high-cloud check")[0]
        recent, older = airport.split("#### Report lead 3–<6 h")
        self.assertIn("| Current cloud consensus | 1/1 (100%) | 1/1 (100%) | — |", recent)
        self.assertIn("| Current cloud consensus | 1/1 (100%) | — | 0/1 (0%) |", older)

    def test_unknown_distant_and_conflicting_references_never_count_as_clear(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            forecast(root, START, [{"default": True}] * 3)
            nearby(root, airport=[
                (HOURS[0] + timedelta(minutes=21), "BKN100"),
                (HOURS[1] - timedelta(minutes=5), "BKN100"),
                (HOURS[1] + timedelta(minutes=5), "FEW100"),
                (HOURS[2], "CAVOK"),
            ], scene=[(HOURS[0], "cloudy", None)])
            report = calibration.render(root, NIGHT, 1, CONFIG)

        self.assertEqual(report.count("(0 cloudy proxy, 0 clear proxy)"), 4)
        self.assertIn("Proxy available for 0/2 candidate hours", report)
        self.assertIn("Proxy available for 0/1 candidate hours", report)

    def test_ignores_synthetic_and_other_site_forecasts(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            forecast(root, START, [{"default": True}] * 3, synthetic=True)
            forecast(root, START + timedelta(minutes=1), [{"default": True}] * 3,
                     config=CONFIG | {"latitude": -33.9})
            nearby(root, airport=[(HOURS[0], "BKN100")])
            report = calibration.render(root, NIGHT, 1, CONFIG)

        self.assertEqual(report.count("No archived forecast hours matched this site and range."), 2)

    def test_analysis_distinguishes_unconfigured_sources_from_missing_observations(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            forecast(root, START, [{"default": True}] * 3)
            local = calibration.analyze(root, NIGHT, 2, CONFIG)
            global_site = calibration.analyze(root, NIGHT, 2, CONFIG | {"provider_preset": "global"})
            beyond_airport = calibration.analyze(root, NIGHT, 2, CONFIG | {"latitude": 38.5})

        self.assertEqual(local["status"], "no_data")
        self.assertEqual(local["start_night"], (NIGHT - timedelta(days=1)).isoformat())
        self.assertEqual(local["sources"][0]["lead_bands"][0]["candidate_hours"], 2)
        self.assertEqual(local["sources"][0]["lead_bands"][0]["observed_hours"], 0)
        self.assertEqual(global_site["status"], "unsupported")
        self.assertEqual([source["status"] for source in global_site["sources"]], ["unsupported", "unsupported"])
        self.assertEqual([source["status"] for source in beyond_airport["sources"]], ["unsupported", "no_data"])

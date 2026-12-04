import json
import os
import unittest
from contextlib import ExitStack, redirect_stdout
from datetime import UTC, date, datetime, timedelta
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch
from zoneinfo import ZoneInfo

from skywatch_app import history
from skywatch_app import planning
from skywatch_app import cli as skywatch
from skywatch_app import sources
from skywatch_app.demo_replay import SYDNEY_NOW, SYDNEY_PROFILE, clear_forecast


CATANIA = json.loads(Path(__file__).with_name("config.json").read_text())
CATANIA_NIGHT = date(2026, 11, 27)
CATANIA_START = datetime(2026, 11, 27, 17, tzinfo=UTC)
CATANIA_END = datetime(2026, 11, 28, 6, tzinfo=UTC)
CATANIA_BEDTIME = datetime(2026, 11, 27, 20, tzinfo=UTC)


class CataniaReplayTests(unittest.TestCase):
    def setUp(self):
        self.forecast = clear_forecast((CATANIA_START, CATANIA_END), CATANIA_START, sources.MODELS)
        self.radar_frame = {
            "time": CATANIA_BEDTIME - timedelta(minutes=5), "coverage_pct": 100,
            "site_covered": True, "nearest_rain_km": None,
        }
        self.forecast.update({
            "radar": {"dpc": [self.radar_frame]},
            "Sicily bulletin": {
                "title": "Synthetic bulletin", "url": "https://example.invalid/bulletin",
                "through_date": CATANIA_END.date(),
            },
            "Etna VONA": {
                "code": "GREEN", "url": "https://example.invalid/notice",
                "issued": CATANIA_START - timedelta(hours=1),
            },
        })

    def bedtime(self):
        return skywatch.make_report(
            SimpleNamespace(mode="bedtime", checks="clear", can_retrieve=True), CATANIA, CATANIA_NIGHT,
            (CATANIA_BEDTIME, CATANIA_END), CATANIA_BEDTIME, self.forecast, {},
        )

    def test_clear_afternoon_and_bedtime(self):
        report, assessment = skywatch.make_report(
            SimpleNamespace(mode="report", checks="pending", can_retrieve=False), CATANIA, CATANIA_NIGHT,
            (CATANIA_START, CATANIA_END), CATANIA_START, self.forecast, {},
        )
        self.assertEqual(assessment["ensemble_rain_pct"], {"ECMWF ENS": 0.0, "NOAA GEFS": 0.0})
        self.assertEqual(assessment["outdoor_call"], "RECHECK BEFORE LEAVING IT OUT")
        self.assertIn("**Best weather window for imaging:** 18:14 CET–05:20 CET", report)
        self.assertIn("M31 Andromeda Galaxy", report)

        report, assessment = self.bedtime()
        self.assertEqual(assessment["outdoor_call"], "LOWER RISK — LEAVE OUT WHILE SOMEONE CAN RESPOND")
        self.assertEqual(assessment["best_weather_window"][0], CATANIA_BEDTIME)
        self.assertTrue(assessment["radar_clear"])
        self.assertIn("NGC 7000 North America Nebula", report)
        self.assertIn("covers the retrieval date", report)
        self.assertIn("latest INGV aviation code GREEN", report)

    def test_local_vetoes_preserve_the_attended_window(self):
        initial = self.radar_frame.copy()
        for radar_update, status, description in (
            (None, "unavailable", "feed unavailable"),
            ({"time": CATANIA_BEDTIME - timedelta(hours=1)}, "stale", "frame time outside freshness limit"),
            ({"site_covered": False}, "incomplete_coverage", "site pixel has no data"),
            ({"coverage_pct": 65}, "incomplete_coverage", "surrounding area partly uncovered"),
            ({"nearest_rain_km": 9}, "wet_detection", "nearest detected rain 9 km away"),
        ):
            with self.subTest(description=description):
                self.forecast["radar"]["dpc"] = [] if radar_update is None else [initial | radar_update]
                report, assessment = self.bedtime()
                self.assertIn(description, report)
                self.assertFalse(assessment["radar_clear"])
                self.assertEqual(assessment["rain_verification"], status)
                self.assertEqual(assessment["outdoor_call"], "BRING IT IN BEFORE BED")
                self.assertIsNotNone(assessment["best_weather_window"])

        self.forecast["radar"]["dpc"] = [initial]
        self.forecast.pop("Sicily bulletin")
        report, assessment = self.bedtime()
        self.assertTrue(assessment["radar_clear"])
        self.assertEqual(assessment["outdoor_call"], "BRING IT IN BEFORE BED")
        self.assertIn("official bulletin or Etna notice could not be verified", report)

    def test_thin_rain_in_two_forecast_families_vetoes_exposure(self):
        wet_hour = list(planning.hour_ends(CATANIA_START, CATANIA_END)).index(
            CATANIA_BEDTIME + timedelta(hours=1)
        )
        forecast = self.forecast["models"]
        forecast["precipitation_ecmwf_ifs"][wet_hour] = 0.1
        forecast["precipitation_italia_meteo_arpae_icon_2i"][wet_hour] = 0.1
        _, assessment = self.bedtime()
        self.assertNotIn("deterministic precipitation", assessment["exposure_flags"])
        forecast["precipitation_ncep_gfs_global"][wet_hour] = 0.1
        _, assessment = self.bedtime()
        self.assertIn("deterministic precipitation", assessment["exposure_flags"])
        self.assertEqual(assessment["outdoor_call"], "BRING IT IN BEFORE BED")
        self.assertGreaterEqual(assessment["best_weather_window"][0], CATANIA_BEDTIME + timedelta(hours=1))

    def test_waiting_for_an_advisory_cannot_make_stale_radar_look_fresh(self):
        self.radar_frame["time"] = CATANIA_BEDTIME - timedelta(minutes=19)
        finished = CATANIA_BEDTIME + timedelta(minutes=2)
        moments = iter((CATANIA_BEDTIME, CATANIA_BEDTIME, finished))

        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return next(moments).astimezone(tz)

        with TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "config.json").write_text(json.dumps(CATANIA))
            with (patch.object(skywatch, "datetime", Clock),
                  patch.object(skywatch, "get_data", return_value=(self.forecast, {})),
                  patch.object(skywatch.advisories, "sky_quality", return_value={}),
                  patch.object(skywatch.advisories, "quality_lines", return_value=[]),
                  redirect_stdout(StringIO())):
                skywatch.main(["bedtime", "--sky-quality", "--checks", "clear", "--can-retrieve"], source_dir=root)
            run, = history.forecasts(root / "reports", CATANIA_NIGHT)
            saved = history.read_json(run)
            self.assertEqual(datetime.fromisoformat(saved["exposure"][0]), finished)
            self.assertEqual(saved["assessment"]["rain_verification"], "stale")
            self.assertEqual(saved["assessment"]["outdoor_call"], "BRING IT IN BEFORE BED")


class GlobalReplayTests(unittest.TestCase):
    def test_forecast_only_bedtime_uses_no_regional_sources(self):
        args = SimpleNamespace(
            mode="bedtime", site=SYDNEY_PROFILE, retrieve=None, rain_limit=None,
            checks="clear", can_retrieve=True,
        )
        config = skywatch.load_config(args)
        now = SYDNEY_NOW + timedelta(hours=3)
        night, exposure = planning.exposure_window(now, config, bedtime=True)
        models = sources.forecast_models(config)
        self.assertEqual(set(models), {"ecmwf_ifs", "ncep_gfs_global", "ukmo_global_deterministic_10km"})
        forecast = clear_forecast(exposure, now, models)
        with ExitStack() as mocks:
            regional = [mocks.enter_context(patch(f"skywatch_app.{path}", side_effect=AssertionError("regional source called")))
                        for path in (
                            "radar.radar_status", "sources.sicily_bulletin", "sources.etna_notice",
                            "observations.metars", "satellite.collect",
                        )]
            mocks.enter_context(patch("skywatch_app.sources.forecast", return_value=forecast["models"]))
            mocks.enter_context(patch("skywatch_app.sources.ensemble", side_effect=lambda _config, _exposure, model: forecast[model]))
            metadata = mocks.enter_context(patch("skywatch_app.sources.model_run", return_value=forecast["run:ecmwf_ifs"]))
            data, errors = skywatch.get_data(config, exposure, True, now)
        for source in regional:
            source.assert_not_called()
        self.assertCountEqual([call.args[0] for call in metadata.call_args_list],
                              [domain for _, domain in models.values()] + list(sources.ENSEMBLES))
        self.assertEqual(errors, {})

        report, assessment = skywatch.make_report(args, config, night, exposure, now, data, errors)
        self.assertEqual(assessment["rain_verification"], "unavailable")
        self.assertEqual(assessment["outdoor_call"], "ATTENDED IMAGING ONLY")
        self.assertIsNotNone(assessment["best_weather_window"])
        self.assertIn("Rain verification", report)
        self.assertIn("target altitude", report)
        for regional_name in ("Sicily bulletin", "Etna", "Civil Protection SRI", "ICON-2I", "ICON‑2I"):
            self.assertNotIn(regional_name, report)

    def test_site_without_astronomical_darkness_still_renders_a_chart(self):
        args = SimpleNamespace(mode="report", checks="pending", can_retrieve=False)
        config = CATANIA | {
            "location": "Tromsø", "latitude": 69.65, "longitude": 18.96,
            "timezone": "Europe/Oslo", "provider_preset": "global",
        }
        now = datetime(2026, 6, 21, 15, tzinfo=UTC)
        night, exposure = planning.exposure_window(now, config, bedtime=False)
        data = clear_forecast(exposure, now, sources.forecast_models(config))
        with TemporaryDirectory() as directory:
            chart = Path(directory) / "forecast.png"
            report, assessment = skywatch.make_report(args, config, night, exposure, now, data, {},
                                                      chart_path=chart)
            self.assertEqual(chart.read_bytes()[:8], b"\x89PNG\r\n\x1a\n")
            self.assertIn("(forecast.png)", report)
        self.assertIn("**Astronomical darkness:** none this observing night.", report)
        self.assertIsNone(assessment["best_weather_window"])
        self.assertEqual(assessment["outdoor_call"], "KEEP IT INSIDE")


class SiteArchiveReplayTests(unittest.TestCase):
    @staticmethod
    def run_command(now, *arguments, source_dir=None):
        class FixedClock(datetime):
            @classmethod
            def now(cls, tz=None):
                return now.astimezone(tz) if tz else now.replace(tzinfo=None)

        output = StringIO()
        with patch("sys.argv", ["skywatch.py", *map(str, arguments)]), patch("skywatch_app.cli.datetime", FixedClock):
            with redirect_stdout(output):
                skywatch.main(source_dir=source_dir)
        return output.getvalue()

    def test_report_collect_observe_and_review_in_isolated_site_archives(self):
        def data(config, exposure, _bedtime, now):
            return clear_forecast(exposure, now, sources.forecast_models(config)), {}

        with TemporaryDirectory() as directory, patch("skywatch_app.cli.get_data", side_effect=data):
            root = Path(directory)
            second_profile = root / "other.json"
            second_profile.write_text(json.dumps(history.read_json(SYDNEY_PROFILE) | {"site_id": "other"}))
            for profile in (SYDNEY_PROFILE, second_profile):
                options = ("--site", profile, "--data-dir", root)
                self.assertIn("ATTENDED IMAGING ONLY", self.run_command(SYDNEY_NOW, "report", *options))
                self.assertIn("No nearby observation sources", self.run_command(SYDNEY_NOW, "collect", *options))

            night = SYDNEY_NOW.astimezone(ZoneInfo("Australia/Sydney")).date()
            options = ("--site", SYDNEY_PROFILE, "--data-dir", root, "--night", night.isoformat())
            note = "Fixture-only observation for Sydney"
            self.run_command(SYDNEY_NOW + timedelta(days=1), "observe", *options, "--notes", note)
            snapshot = root / "sites"
            sydney, other = snapshot / "sydney", snapshot / "other"
            for site in (sydney, other):
                self.assertEqual(len(history.forecasts(site, night)), 1)
                self.assertTrue((site / "latest-report.md").is_file())
                self.assertFalse((site / "nearby").exists())
                run_path, = history.forecasts(site, night)
                self.assertTrue(run_path.with_suffix(".png").is_file())
                run = history.read_json(run_path)
                self.assertEqual(run["assessment"]["rain_verification"], "unavailable")
            self.assertEqual(len(history.observation_entries(sydney, night)), 1)
            self.assertEqual(history.observation_entries(other, night), [])
            self.assertIn(note, self.run_command(SYDNEY_NOW + timedelta(days=1), "review", *options))
            self.assertNotIn(note, self.run_command(SYDNEY_NOW + timedelta(days=1), "review",
                                                   "--site", second_profile, "--data-dir", root,
                                                   "--night", night.isoformat()))

    def test_legacy_review_and_separate_private_overrides(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "config.json").write_text(json.dumps(CATANIA))
            (root / "config.local.json").write_text(json.dumps({"location": "Local override sentinel"}))
            archive = root / "reports"
            archive.mkdir()
            old_run = archive / "2026-11-27_20261127T160000.000000Z_report.json"
            history.write_json(old_run, {
                "generated_utc": CATANIA_START - timedelta(hours=1), "mode": "report",
                "exposure": [CATANIA_START, CATANIA_END], "config": CATANIA,
                "assessment": {"outdoor_call": "LEGACY VERDICT", "ensemble_rain_pct": {"ECMWF ENS": 2, "NOAA GEFS": 5}},
            })
            history.atomic_write(old_run.with_suffix(".md"), "**LEGACY VERDICT.** Forecast summary")
            config = skywatch.load_config(SimpleNamespace(site=None, retrieve=None, rain_limit=None), source_dir=root)
            self.assertEqual(config["location"], "Local override sentinel")
            explicit = skywatch.load_config(
                SimpleNamespace(site=SYDNEY_PROFILE, retrieve=None, rain_limit=None), source_dir=root,
            )
            self.assertNotEqual(explicit["location"], config["location"])
            self.assertIn("LEGACY VERDICT", self.run_command(CATANIA_BEDTIME + timedelta(days=1),
                                                            "review", "--night", CATANIA_NIGHT.isoformat(),
                                                            source_dir=root))
            data = clear_forecast((CATANIA_START, CATANIA_END), CATANIA_START, sources.MODELS)
            with patch("skywatch_app.cli.get_data", return_value=(data, {})):
                self.assertIn("RECHECK BEFORE LEAVING IT OUT",
                              self.run_command(CATANIA_START, "report", source_dir=root))
            self.assertEqual(len(history.forecasts(archive, CATANIA_NIGHT)), 2)
            self.assertFalse((archive / "sites").exists())

    def test_installed_cli_uses_xdg_site_profile_and_archive(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            settings = root / "config"
            data = root / "data"
            profile = settings / "skywatch" / "site.json"
            profile.parent.mkdir(parents=True)
            profile.write_bytes(SYDNEY_PROFILE.read_bytes())
            with patch.dict(os.environ, {"XDG_CONFIG_HOME": str(settings), "XDG_DATA_HOME": str(data)}):
                result = self.run_command(SYDNEY_NOW, "observe", "--notes", "Installed path check.")
                archive = data / "skywatch" / "sites" / "sydney" / "observations"
                (saved,) = archive.glob("*.json")
                self.assertIn(str(saved), result)

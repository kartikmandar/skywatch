import json
import unittest
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch
from zoneinfo import ZoneInfo

import numpy as np
from rasterio.io import MemoryFile
from rasterio.transform import from_origin

from skywatch_app import history
from skywatch_app import imaging
from skywatch_app import observations
from skywatch_app import planning
from skywatch_app import radar
from skywatch_app import satellite
from skywatch_app import cli as skywatch
from skywatch_app import sources

CONFIG = json.loads(Path(__file__).with_name("config.json").read_text())
ROME = ZoneInfo("Europe/Rome")


def weather():
    row = dict.fromkeys(sources.FIELDS, 0)
    row.update(temperature_2m=16, dew_point_2m=10, relative_humidity_2m=60, wind_gusts_10m=10)
    return {name: row.copy() for name in sources.MODELS}


class PlanningTests(unittest.TestCase):
    def test_ensemble_counts_each_member_once_over_entire_exposure(self):
        start = datetime(2026, 11, 27, 18, tzinfo=UTC)
        ends = list(planning.hour_ends(start, start + timedelta(hours=3)))
        data = {"time": [int(end.timestamp()) for end in ends], "precipitation": [0, 0.1, 0.2],
                "precipitation_member01": [0, 0, 0], "precipitation_member02": [0.1, 0, 0]}
        total, hours = planning.sample_ensemble(data, ends, 3, 0.1)
        self.assertAlmostEqual(total, 200 / 3)
        for hour in hours:
            self.assertAlmostEqual(hour, 100 / 3)
        data["precipitation_member02"][1] = None
        self.assertIsNone(planning.sample_ensemble(data, ends, 3, 0.1)[0])
        self.assertIsNone(planning.sample_ensemble(data, ends, 4, 0.1)[0])

    def test_rain_rule_accepts_small_probability_and_lone_trace(self):
        models = weather()
        models["italia_meteo_arpae_icon_2i"]["precipitation"] = 0.1
        self.assertEqual(planning.summarize_hour(models, [10, 3], CONFIG)["reasons"], [])
        models["ecmwf_ifs"]["precipitation"] = 0.2
        self.assertEqual(planning.summarize_hour(models, [10, 3], CONFIG)["reasons"], [])
        models["ncep_gfs_global"]["precipitation"] = 0.1
        failures = planning.summarize_hour(models, [11, 3], CONFIG)["reasons"]
        self.assertIn("deterministic precipitation", failures)
        self.assertIn("hourly ensemble rain chance", failures)

    def test_partial_hour_and_twilight_are_clipped(self):
        start = datetime(2026, 11, 27, 17, 30, tzinfo=UTC)
        end = datetime(2026, 11, 27, 19, 20, tzinfo=UTC)
        darkness = planning.Interval(start + timedelta(minutes=10), end)
        samples = weather()
        samples["icon_eu"]["cloud_cover_high"] = 100
        samples["ecmwf_ifs"]["cloud_cover_mid"] = 100
        hours = [(t, planning.summarize_hour(samples, [0, 0], CONFIG)) for t in planning.hour_ends(start, end)]
        self.assertTrue(all(hour["clear_models"] == 3 for _, hour in hours))
        self.assertEqual(planning.weather_windows(hours, (start, end), darkness, CONFIG), [darkness])
        samples["ncep_gfs_global"]["cloud_cover_low"] = 100
        hours = [(t, planning.summarize_hour(samples, [0, 0], CONFIG)) for t in planning.hour_ends(start, end)]
        self.assertEqual(planning.weather_windows(hours, (start, end), darkness, CONFIG), [])

    def test_after_midnight_and_repeated_dst_hour(self):
        now = datetime(2026, 10, 25, 0, 15, tzinfo=UTC)
        night, exposure = planning.exposure_window(now, CONFIG, bedtime=True)
        self.assertEqual(night, date(2026, 10, 24))
        night, afternoon = planning.exposure_window(now, CONFIG, bedtime=False)
        self.assertEqual(night, date(2026, 10, 25))
        self.assertEqual(afternoon[0].astimezone(ROME).hour, 18)
        ends = list(planning.hour_ends(*exposure))
        self.assertEqual(ends[0].astimezone(ROME).strftime("%H:%M %Z"), "02:00 CET")
        self.assertEqual(ends[-1].astimezone(ROME).hour, 7)


class LunarPlanningTests(unittest.TestCase):
    def test_horizon_splits_at_moonrise_and_moonset(self):
        dark = planning.astronomical_night(date(2026, 11, 27), CONFIG)
        moon = imaging.moon_night(dark, CONFIG)
        rise, setting = moon.events
        self.assertTrue(rise.rises)
        self.assertFalse(setting.rises)
        self.assertEqual(rise.time.astimezone(ROME).hour, 19)
        self.assertEqual(setting.time.astimezone(ROME).date(), date(2026, 11, 28))
        self.assertEqual(moon.dark_moon_down, (planning.Interval(dark.start, rise.time),))
        self.assertEqual(moon.dark_moon_up, (planning.Interval(rise.time, dark.end),))
        self.assertGreater(moon.illumination, 80)
        self.assertEqual(moon.phase_trend, "waning")

        dark = planning.astronomical_night(date(2026, 12, 16), CONFIG)
        moon = imaging.moon_night(dark, CONFIG)
        moon_free = moon.dark_moon_down[0]
        self.assertEqual(moon_free.start, moon.events[0].time)
        self.assertEqual(moon_free.end, dark.end)
        self.assertNotEqual(moon_free.start.astimezone(ROME).date(), moon_free.end.astimezone(ROME).date())

    def test_target_tracks_use_altitude_and_moon_separation(self):
        dark = planning.astronomical_night(date(2026, 11, 27), CONFIG)
        moon = imaging.moon_night(dark, CONFIG)
        targets = imaging.select_targets(["M31", "ngc7000", "Orion Nebula"])
        windows = imaging.target_windows([dark], moon, targets, CONFIG)
        andromeda, = [row for row in windows if row.target.code == "M31"]
        self.assertEqual(andromeda.interval, moon.dark_moon_down[0])
        self.assertIsNone(andromeda.min_separation)
        north_america, = [row for row in windows if row.min_separation is not None]
        self.assertEqual(north_america.target.code, "NGC 7000")
        self.assertGreater(north_america.min_separation, 100)
        self.assertGreaterEqual(north_america.min_altitude, CONFIG["target_min_altitude_deg"])
        self.assertNotIn("M42", [row.target.code for row in windows])
        with self.assertRaisesRegex(ValueError, "unknown target"):
            imaging.select_targets(["M999"])

    def test_window_cannot_bridge_a_failed_track_sample(self):
        start = datetime(2026, 11, 27, 20, tzinfo=UTC)
        interval = planning.Interval(start, start + timedelta(minutes=105))
        moon = imaging.MoonNight((), (), (interval,), 80, "waning")
        points = [imaging.TrackPoint(start + timedelta(minutes=offset), 50,
                                     59 if offset == 50 else 95, 20, 80, azimuth=0)
                  for offset in range(0, 106, 5)]
        with patch("skywatch_app.imaging.track", return_value=points):
            self.assertEqual(imaging.target_windows([interval], moon, imaging.select_targets(["M42"]), CONFIG), [])

    def test_bedtime_report_clips_windows_to_the_remaining_exposure(self):
        night = date(2026, 11, 27)
        setup = datetime(2026, 11, 27, 17, tzinfo=UTC)
        bedtime = setup + timedelta(hours=3)
        retrieve = setup + timedelta(hours=13)
        ends = list(planning.hour_ends(setup, retrieve))
        timestamps = [int(end.timestamp()) for end in ends]
        data = {"models": {"time": timestamps}}
        for model, row in weather().items():
            data["models"].update({f"{field}_{model}": [value] * len(ends) for field, value in row.items()})
        for ensemble, (_, count) in sources.ENSEMBLES.items():
            data[ensemble] = {"time": timestamps}
            data[ensemble].update({f"precipitation_member{member}": [0] * len(ends) for member in range(count)})
        args = SimpleNamespace(mode="report", checks="pending", can_retrieve=False)
        afternoon, assessment = skywatch.make_report(args, CONFIG, night, (setup, retrieve), setup, data, {})
        self.assertEqual(assessment["ensemble_rain_pct"], {"ECMWF ENS": 0.0, "NOAA GEFS": 0.0})
        self.assertIn("Moonrise 27 Nov 19:38 CET", afternoon)
        self.assertIn("Moonset 28 Nov 10:50 CET", afternoon)
        self.assertIn("**Moon-free imaging windows:** 18:14–19:38 CET", afternoon)
        self.assertIn("M31 Andromeda Galaxy", afternoon)
        args.mode = "bedtime"
        refreshed, _ = skywatch.make_report(args, CONFIG, night, (bedtime, retrieve), bedtime, data, {})
        self.assertIn("**Moon-free darkness:** 18:14–19:38 CET", refreshed)
        self.assertIn("**Moon-free imaging windows:** none", refreshed)
        self.assertNotIn("M31 Andromeda Galaxy", refreshed)
        self.assertIn("NGC 7000 North America Nebula", refreshed)
        self.assertIn("**BRING IT IN BEFORE BED.**", refreshed)


class BedtimeObservationTests(unittest.TestCase):
    def test_partial_buckets_are_reported_separately_and_still_screened(self):
        start = datetime(2026, 11, 27, 23, 40, tzinfo=UTC)
        end = datetime(2026, 11, 28, 2, 30, tzinfo=UTC)
        ends = list(planning.hour_ends(start, end))
        data = {}
        for name, (_, count) in sources.ENSEMBLES.items():
            data[name] = {"time": [int(stamp.timestamp()) for stamp in ends]}
            data[name].update({f"precipitation_member{index}": [1, 0, 0, 1] for index in range(count)})
        data["recent_airport"] = [
            {"obsTime": int((start - timedelta(minutes=50)).timestamp()), "rawOb": "-DZ BKN110"},
            {"obsTime": int((start - timedelta(minutes=20)).timestamp()), "rawOb": "FEW050 SCT110"},
        ]
        data["recent_satellite"] = {"samples": [
            {"time": "2026-11-27T23:00:00Z", "roof_pixel": {"mask": "clear", "top_m": None}},
            {"time": "2026-11-27T23:20:00Z"},
        ]}
        args = SimpleNamespace(mode="bedtime", checks="pending", can_retrieve=False)
        report, assessment = skywatch.make_report(args, CONFIG, date(2026, 11, 27), (start, end), start, data, {})
        self.assertIn("00:20 CET, no rain/drizzle code, sky scattered clouds", report)
        self.assertIn("Most recent rain/drizzle report at 23:50 CET", report)
        self.assertIn("site pixel clear at 00:00 CET · 1 later requested site sample unavailable", report)
        self.assertIn("Partial exposure hour (00:40 CET–01:00 CET)", report)
        self.assertIn("full 00:00 CET–01:00 CET forecast bucket", report)
        self.assertIn("Partial exposure hour (03:00 CET–03:30 CET)", report)
        self.assertIn("Full hours (01:00 CET–03:00 CET):** chance of any ≥0.1 mm hour: ECMWF ENS 0.0%, NOAA GEFS 0.0%", report)
        self.assertEqual(report.count("(partial exposure) |"), 2)
        self.assertEqual(assessment["ensemble_rain_pct"], {"ECMWF ENS": 100.0, "NOAA GEFS": 100.0})
        self.assertIn("whole-window ensemble rain chance exceeds 10%", assessment["exposure_flags"])


class ForecastHistoryTests(unittest.TestCase):
    def test_observation_links_forecasts_and_preserves_unknown_and_corrections(self):
        night = date(2026, 11, 27)
        setup = datetime(2026, 11, 27, 17, tzinfo=UTC)
        observed_at = setup + timedelta(hours=15)
        with TemporaryDirectory() as directory:
            root = Path(directory)
            run = root / f"{night}_20261127T160000.000000Z_report.json"
            history.write_json(run, {
                "generated_utc": setup - timedelta(hours=1), "mode": "report",
                "exposure": [setup, setup + timedelta(hours=13)], "config": CONFIG,
                "assessment": {"outdoor_call": "RECHECK", "ensemble_rain_pct": {"ECMWF ENS": 2, "NOAA GEFS": 5}},
            })
            history.atomic_write(run.with_suffix(".md"), "**RECHECK.** Forecast summary")
            self.assertIn("1 saved run", history.review(root, night, 1, ROME, pending=True))
            entry = history.record_observation(root, night, observed_at, {"rain": "unknown", "session": "skipped"}, "")
            self.assertEqual(history.read_json(entry)["forecast_runs"], [run.stem])
            self.assertEqual(history.review(root, night, 1, ROME, pending=True), "")
            self.assertIn("comparison available for 0 nights", history.review(root, night, 2, ROME))

            history.record_observation(root, night, observed_at + timedelta(minutes=1),
                                       {"rain": "rain", "comparison": "worse"}, "Saw rain at 23:20.")
            report = history.review(root, night, 2, ROME)
            self.assertIn("session skipped", report)
            self.assertIn("Saw rain at 23:20.", report)
            self.assertIn("rain was observed on 1 of those 1", report)
            self.assertEqual(len(history.observation_entries(root, night)), 2)


class NearbyObservationTests(unittest.TestCase):
    def test_rain_coverage_unions_overlaps_and_excludes_missing_and_partial_blocks(self):
        start = datetime(2026, 11, 26, 17, tzinfo=UTC)
        end = start + timedelta(hours=13)
        ends = list(observations.rain_ends(start, end))
        self.assertEqual([int((stamp - start).total_seconds() / 3600) for stamp in ends], [3, 6, 9, 12, 13])
        rows = [{"start": str(stamp - observations.CUMULATION), "end": str(stamp), "mm": mm}
                for stamp, mm in zip(ends, (0, None, 0, 0, 0.4))]
        coverage, peak = observations.rain_summary(rows, start, end)
        self.assertEqual(coverage, timedelta(hours=10))
        self.assertEqual(peak[0], 0.4)
        coverage, peak = observations.rain_summary(rows, start, end - timedelta(hours=1))
        self.assertEqual(coverage, timedelta(hours=9))
        self.assertIsNone(peak)

    def test_metar_cloud_and_rain_use_reported_conditions(self):
        self.assertTrue(observations.airport_rain({"rawOb": "METAR LICC 270020Z 9999 -SHRA SCT025 BKN050"}))
        self.assertFalse(observations.airport_rain({"rawOb": "METAR LICC 270020Z 9999 VCSH RERA RMK +RA"}))
        self.assertEqual(observations.airport_sky({"rawOb": "METAR LICC 270020Z CAVOK"}), "CAVOK")
        self.assertEqual(observations.airport_sky({"rawOb": "METAR LICC 270020Z 1000 FG VV///"}), "VV")
        self.assertEqual(observations.airport_sky({"rawOb": "METAR LICC 270020Z SCT025 BKN050"}), "BKN")
        self.assertEqual(observations.airport_sky({"rawOb": "METAR LICC 270020Z 9999"}), "unknown")

    def test_cloud_comparison_pairs_once_per_hour_and_skips_cavok(self):
        start = datetime(2026, 11, 26, 21, tzinfo=UTC)
        end = start + timedelta(hours=3)
        forecast = {"time": [int((start + timedelta(hours=i)).timestamp()) for i in range(3)]}
        forecast.update({f"cloud_cover_{model}": [15, 20, 80] for model in sources.MODELS})
        run = {"data": {"models": forecast}, "config": CONFIG}
        rows = [{"obsTime": int((start + timedelta(minutes=offset)).timestamp()), "rawOb": code}
                for offset, code in ((5, "SCT020"), (20, "BKN020"), (65, "CAVOK"), (125, "OVC020"))]
        note = observations.cloud_comparison({"metars": rows}, run, start, end)
        self.assertIn("1/1 matched hours", note)


class SatelliteObservationTests(unittest.TestCase):
    def test_wms_samples_preserve_unknown_and_check_requested_timestamps(self):
        stamps = ["2026-11-26T17:00:00Z", "2026-11-26T17:20:00Z", "2026-11-26T17:40:00Z"]
        payload = [
            {"layername": satellite.MASK, "data": dict(zip(stamps, ("clear (0)", "nodata", "cloudy (1)")))},
            {"layername": satellite.HEIGHT, "data": dict(zip(stamps, ("8200", "9000", "nodata")))},
        ]
        samples = satellite.read_product(payload, stamps)
        self.assertEqual(samples, {stamps[0]: {"mask": "clear", "top_m": None},
                                   stamps[2]: {"mask": "cloudy", "top_m": None}})
        self.assertNotIn(stamps[2], satellite.read_product(payload, stamps[:1]))
        self.assertFalse(satellite.high_cloud_usable({"high_cloud_check": samples[stamps[2]]}))

    def test_apparent_high_cloud_position_accounts_for_the_slanted_view(self):
        lat, lon = CONFIG["latitude"], CONFIG["longitude"]
        surface = satellite.apparent_point(lat, lon, 0)
        self.assertAlmostEqual(surface[0], lat, places=6)
        self.assertAlmostEqual(surface[1], lon, places=6)
        apparent = satellite.apparent_point(lat, lon, 9000)
        self.assertTrue(0.07 < apparent[0] - lat < 0.09)
        self.assertTrue(0.03 < apparent[1] - lon < 0.05)

    def test_high_cloud_is_matched_to_its_forecast_hour(self):
        start = datetime(2026, 11, 26, 17, tzinfo=UTC)
        end = start + timedelta(hours=2)
        samples = [
            {"time": str(start), "high_cloud_check": {"mask": "cloudy", "top_m": 9000}},
            {"time": str(start + timedelta(minutes=20)), "high_cloud_check": {"mask": "clear", "top_m": None}},
            {"time": str(start + timedelta(hours=1)), "high_cloud_check": {"mask": "cloudy", "top_m": None}},
            {"time": str(end), "high_cloud_check": {"mask": "clear", "top_m": None}},
        ]
        forecast = {"time": [int((start + timedelta(hours=i)).timestamp()) for i in range(3)]}
        forecast.update({f"cloud_cover_high_{model}": [10, 10, 20] for model in sources.MODELS})
        run = {"data": {"models": forecast}, "config": CONFIG}
        snapshot = {"satellite": {"samples": samples}}
        self.assertIn("1/2 matched hours", observations.satellite_comparison(snapshot, run, start, end))


class RoofDecisionTests(unittest.TestCase):
    def test_cutoff_alone_never_authorizes_leaving_it_out(self):
        args = SimpleNamespace(mode="bedtime", checks="clear", can_retrieve=False)
        self.assertEqual(skywatch.outdoor_call(args, True, [], True, True, True)[0], "BRING IT IN BEFORE BED")
        args.can_retrieve = True
        self.assertEqual(skywatch.outdoor_call(args, True, [], False, True, True)[0], "BRING IT IN BEFORE BED")
        self.assertEqual(skywatch.outdoor_call(args, True, ["stale forecast"], True, True, True)[0], "BRING IT IN BEFORE BED")
        self.assertIn("LOWER RISK", skywatch.outdoor_call(args, True, [], True, True, True)[0])
        args.checks = "unsafe"
        self.assertEqual(skywatch.outdoor_call(args, True, [], True, True, True)[0], "KEEP IT INSIDE")

    def test_radar_undocumented_negative_sentinel_is_unknown(self):
        with MemoryFile() as memory:
            with memory.open(driver="GTiff", width=100, height=100, count=1, dtype="float32",
                             crs="EPSG:32633", transform=from_origin(455_000, 4_195_000, 1000, 1000)) as dataset:
                dataset.write(np.full((100, 100), -9999, dtype="float32"), 1)
            frame = radar.sample_image(memory.read(), 37.50, 15.09, 40)
        self.assertFalse(frame["site_covered"])
        self.assertEqual(frame["coverage_pct"], 0)
        now = datetime.now(UTC)
        message, clear = skywatch.radar_summary([{"time": now, **frame}], now, CONFIG)
        self.assertFalse(clear)
        self.assertNotIn("no rain", message)

    def test_opera_distinguishes_no_echo_from_missing_coverage(self):
        from rasterio.warp import transform

        x, y = transform("EPSG:4326", "EPSG:32633", [15.09], [37.50])
        moment = datetime(2026, 11, 27, 4, tzinfo=UTC)
        values = np.full((101, 101), np.nan, dtype="float32")
        values[50, 53] = -2
        values[:, :50] = -9999000
        with MemoryFile() as memory:
            with memory.open(driver="GTiff", width=101, height=101, count=1, dtype="float32",
                             crs="EPSG:32633", nodata=-9999000,
                             transform=from_origin(x[0] - 50_500, y[0] + 50_500, 1000, 1000)) as dataset:
                dataset.update_tags(enddate="20261127", endtime="040000",
                                    prodname="OPERA CIRRUS maximum reflectivity composite")
                dataset.update_tags(1, undetect="nan")
                dataset.write(values, 1)
            image = memory.read()
        frame = radar.sample_image(image, 37.50, 15.09, 40, opera_time=moment)
        self.assertTrue(frame["site_covered"])
        self.assertTrue(50 < frame["coverage_pct"] < 52)
        self.assertEqual(frame["nearest_rain_km"], 3)
        with self.assertRaises(ValueError):
            radar.sample_image(image, 37.50, 15.09, 40, opera_time=moment + timedelta(minutes=5))

    def test_bedtime_tries_opera_only_when_dpc_cannot_cover_site(self):
        moment = datetime.now(UTC)
        primary = {"time": moment, "site_covered": True, "coverage_pct": 100, "nearest_rain_km": 5}
        with patch("skywatch_app.radar.dpc_frames", return_value=[primary]), patch("skywatch_app.radar.opera_frames") as fallback:
            self.assertEqual(radar.radar_status(CONFIG, True)["dpc"], [primary])
            fallback.assert_not_called()
            primary["coverage_pct"] = 10
            radar.radar_status(CONFIG, False)
            fallback.assert_not_called()
            radar.radar_status(CONFIG, True)
            fallback.assert_called_once()

    def test_fallback_cannot_override_detection_or_insufficient_coverage(self):
        moment = datetime.now(UTC)
        primary = {"time": moment, "site_covered": False, "coverage_pct": 5, "nearest_rain_km": None}
        fallback = {"time": moment, "site_covered": True, "coverage_pct": 66, "nearest_rain_km": None}
        frames = {"dpc": [primary], "opera": [fallback]}
        self.assertFalse(skywatch.radar_review(frames, moment, CONFIG)[1])
        fallback["coverage_pct"] = 100
        self.assertTrue(skywatch.radar_review(frames, moment, CONFIG)[1])
        primary["nearest_rain_km"] = 8
        self.assertFalse(skywatch.radar_review(frames, moment, CONFIG)[1])
        primary["time"] -= timedelta(minutes=30)
        fallback["time"] -= timedelta(minutes=30)
        self.assertFalse(skywatch.radar_review(frames, moment, CONFIG)[1])


if __name__ == "__main__":
    unittest.main()

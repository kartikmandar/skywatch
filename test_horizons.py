"""Skyline planning and .hrz interoperability tests."""

import argparse
import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from skywatch_app import horizons, imaging, planning

CONFIG = json.loads(Path(__file__).with_name("config.json").read_text(encoding="utf-8"))


class HorizonFileTests(unittest.TestCase):
    def test_import_sorts_and_collapses_matching_duplicates(self):
        self.assertEqual(horizons.parse_hrz("""
            # Az Alt
            360 12
            95\t30; edge
            0 12
            95 30 # duplicate sample
            94.999 14
        """), [[0, 12], [94.999, 14], [95, 30]])

    def test_import_rejects_bad_rows_and_ambiguous_duplicates(self):
        for row in ("90 NaN", "inf 20", "90 91", "-0.1 15", "361 10", "90", "90 20 30", "360 13"):
            with self.subTest(row=row), self.assertRaisesRegex(ValueError, "line 3"):
                horizons.parse_hrz(f"# Az Alt\n0 12\n{row}\n180 0")
        for text in ("", "0 12\n360 12"):
            with self.subTest(text=text), self.assertRaisesRegex(ValueError, "two distinct"):
                horizons.parse_hrz(text)
        with self.assertRaisesRegex(ValueError, "conflicting altitudes"):
            horizons.parse_hrz("0 10\n90 20\n90 21")

    def test_export_preserves_narrow_knots_and_north_interpolation(self):
        original = imaging.skyline_samples({"skyline": [[5, 15], [6.234567890123, 80], [6.235, 0], [355, 10]]})
        exported = horizons.format_hrz(original)
        self.assertEqual(exported.splitlines()[1], "0 12.5")
        self.assertEqual(exported.splitlines()[-1], "360 12.5")
        restored = imaging.skyline_samples({"skyline": horizons.parse_hrz(exported)})
        self.assertEqual(restored[1:], original)
        for azimuth in (0, 2, 5, 6.234567890123, 6.2349, 6.235, 100, 359, 360):
            with self.subTest(azimuth=azimuth):
                self.assertAlmostEqual(imaging.skyline_altitude(azimuth, restored),
                                       imaging.skyline_altitude(azimuth, original))

    def test_horizon_commands_are_local_and_preserve_site_file(self):
        parser = argparse.ArgumentParser()
        horizons.add_parser(parser.add_subparsers(dest="mode", required=True))
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            source = root / "input.hrz"
            source.write_text("# Az Alt\n0 15\n45 80\n360 15\n", encoding="utf-8-sig")
            profile = root / "site.json"
            config = {**CONFIG, "skyline": [[0, 15], [45, 80]], "skyline_margin_deg": 2,
                      "skyline_ceiling": [[90, 85], [240, 60]]}
            profile.write_text(json.dumps(config), encoding="utf-8")
            load_config = lambda args: json.loads(args.site.read_text(encoding="utf-8"))
            with redirect_stdout(io.StringIO()) as stdout:
                horizons.run(parser.parse_args(["horizon", "import", str(source)]), load_config=load_config)
            self.assertEqual(json.loads(stdout.getvalue()), {"skyline": [[0, 15], [45, 80]]})
            for mode, name in (("export", "saved.hrz"), ("preview", "saved.png"), ("preview", "saved.svg")):
                output = root / name
                args = parser.parse_args(["horizon", mode, "--site", str(profile), str(output)])
                self.assertIsNone(args.retrieve)
                self.assertIsNone(args.rain_limit)
                with redirect_stdout(io.StringIO()):
                    horizons.run(args, load_config=load_config)
                self.assertEqual(load_config(args), config)
                if mode == "export":
                    self.assertEqual(horizons.parse_hrz(output.read_text()), config["skyline"])
                elif name.endswith(".png"):
                    self.assertTrue(output.read_bytes().startswith(b"\x89PNG\r\n\x1a\n"))
                else:
                    self.assertIn("<svg ", output.read_text())
            args = parser.parse_args(["horizon", "export", "--site", str(profile), str(profile)])
            with self.assertRaisesRegex(ValueError, "different from the site profile"):
                horizons.run(args, load_config=load_config)


class HorizonPlanningTests(unittest.TestCase):
    def test_margin_and_optional_ceiling_apply_to_target_samples(self):
        start = datetime(2026, 12, 1, 21, tzinfo=UTC)
        night = planning.Interval(start, start + timedelta(hours=2))
        moon = imaging.MoonNight((), (night,), (), 60, "waning")
        targets = imaging.select_targets(["M42"])
        config = {**CONFIG, "skyline": [[0, 40], [180, 40]], "skyline_margin_deg": 5,
                  "skyline_ceiling": [[0, 60], [180, 60]]}
        for altitude, visible in ((44, False), (45, True), (60, True), (61, False)):
            with self.subTest(altitude=altitude):
                points = [imaging.TrackPoint(when, altitude, 100, -10, 60, azimuth=180)
                          for when in (night.start, night.end)]
                with patch("skywatch_app.imaging.track", return_value=points):
                    windows = imaging.target_windows([night], moon, targets, config)
                self.assertEqual(bool(windows), visible)
        self.assertEqual(imaging.minimum_altitude(10, 30, [], 5), 30)

    def test_rejects_invalid_ceiling_and_margin(self):
        for overrides in ({"skyline_margin_deg": -1}, {"skyline_margin_deg": True},
                          {"skyline_margin_deg": float("inf")}, {"skyline_ceiling": [[0, 100], [90, 50]]}):
            with self.subTest(overrides=overrides), self.assertRaisesRegex(ValueError, "skyline_"):
                imaging.validate_settings(CONFIG | overrides)

    def test_preview_keeps_mask_vertices_and_floor_intersections(self):
        config = {**CONFIG, "skyline": [[0, 0], [45.01, 70], [45.02, 0], [180, 0]], "skyline_margin_deg": 2,
                  "skyline_ceiling": [[90, 55], [270, 75]]}
        azimuth, lower, upper = horizons.preview_curves(config)
        self.assertEqual(lower[azimuth.index(45.01)], 72)
        self.assertEqual(lower[azimuth.index(45.02)], 30)
        self.assertAlmostEqual(azimuth[1], 45.01 * (30 - 2) / 70)
        self.assertEqual(upper[azimuth.index(90)], 55)
        self.assertEqual(upper[0], upper[-1])

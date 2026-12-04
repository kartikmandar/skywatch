import argparse
import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from skywatch_app import framing, imaging
from skywatch_app.demo_replay import SYDNEY_PROFILE
from skywatch_app.web_store import SiteStore


RIG = {
    "focal_length_mm": 250,
    "sensor_width_mm": 22.3,
    "sensor_height_mm": 14.9,
    "pixel_size_um": 3.72,
}


class TestCustomTargets(unittest.TestCase):
    def test_selects_catalog_and_custom_targets_together(self):
        catalog, custom = imaging.select_targets(["M31"], ['"Wide, Orion",05:35:00,-00:30:00,EMISSION'])

        self.assertEqual(catalog.label, "M31 Andromeda Galaxy")
        self.assertEqual(custom.label, "Wide, Orion")
        self.assertTrue(custom.emission)
        ra, dec = custom.coordinates_degrees()
        self.assertAlmostEqual(ra, 83.75)
        self.assertAlmostEqual(dec, -0.5)

    def test_naked_ra_is_degrees(self):
        target = imaging.parse_coordinates("Offset,5.5,+12.25")
        ra, dec = target.coordinates_degrees()

        self.assertAlmostEqual(ra, 5.5)
        self.assertAlmostEqual(dec, 12.25)
        self.assertFalse(target.emission)

    def test_rejects_bad_coordinates_and_classification(self):
        for value in ("X,24:00:00,0", "X,360,0", "X,-1,0", "X,1:60:00,0",
                      "X,0,+90:00:01", "X,0,-91", "X,nan,0", "X,0,0,planet", ",0,0"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                imaging.parse_coordinates(value)

    def test_rejects_duplicate_target_keys(self):
        with self.assertRaisesRegex(ValueError, "more than once"):
            imaging.select_targets(["M31"], ["m 31,0,0"])


class TestFraming(unittest.TestCase):
    def setUp(self):
        self.rig = framing.Rig.from_config({"rig": RIG})
        self.target, = imaging.select_targets(["M31"])

    def test_fov_pixel_scale_and_mosaic_overlap(self):
        result = framing.frame(self.target, self.rig, mosaic=(2, 1), overlap=20, position_angle=-15)
        width = result["single_frame"]["width_deg"]

        self.assertAlmostEqual(width, 5.10740, places=5)
        self.assertAlmostEqual(result["single_frame"]["height_deg"], 3.41382, places=5)
        self.assertAlmostEqual(result["single_frame"]["pixel_scale_arcsec"], 3.06922, places=5)
        self.assertAlmostEqual(result["mosaic"]["width_deg"], 9.17972, places=5)
        self.assertEqual(result["mosaic"]["height_deg"], result["single_frame"]["height_deg"])
        self.assertEqual(result["position_angle_deg"], 345)
        self.assertNotIn("preview", result)

    def test_geometry_without_pixel_size(self):
        rig = framing.Rig.from_config({key: value for key, value in RIG.items() if key != "pixel_size_um"})
        result = framing.frame(self.target, rig)
        self.assertIsNone(result["single_frame"]["pixel_scale_arcsec"])
        self.assertEqual(result["position_angle_deg"], 0)

    def test_rig_angle_is_a_default_and_can_be_explicitly_overridden(self):
        rig = framing.Rig.from_config({"rig": RIG | {"position_angle_deg": -45}})
        self.assertEqual(framing.frame(self.target, rig)["position_angle_deg"], 315)
        self.assertEqual(framing.frame(self.target, rig, position_angle=0)["position_angle_deg"], 0)
        for invalid in (False, None, "45", float("inf"), float("nan")):
            with self.subTest(invalid=invalid), self.assertRaisesRegex(ValueError, "position angle"):
                framing.Rig.from_config(RIG | {"position_angle_deg": invalid})

    def test_rejects_bad_geometry_and_mosaic(self):
        for invalid in (False, 0, "260", float("inf")):
            with self.subTest(invalid=invalid), self.assertRaisesRegex(ValueError, "focal_length_mm"):
                framing.Rig.from_config(RIG | {"focal_length_mm": invalid})
        with self.assertRaisesRegex(ValueError, "positive integers"):
            framing.frame(self.target, self.rig, mosaic=(0, 3))
        with self.assertRaisesRegex(ValueError, "overlap"):
            framing.frame(self.target, self.rig, overlap=100)
        with self.assertRaisesRegex(ValueError, "position angle"):
            framing.frame(self.target, self.rig, position_angle=float("nan"))

    def test_preview_rotation_coordinates_and_attribution(self):
        result = framing.frame(self.target, self.rig, preview=True, position_angle=90, mosaic=(2, 1))
        preview = result["preview"]
        url = urlsplit(preview["url"])
        query = parse_qs(url.query)
        wcs = json.loads(query["wcs"][0])

        self.assertEqual(url.hostname, "alasky.cds.unistra.fr")
        self.assertEqual(query["hips"], ["CDS/P/DSS2/color"])
        self.assertEqual(int(query["width"][0]), wcs["NAXIS1"])
        self.assertGreater(wcs["NAXIS1"], wcs["NAXIS2"])
        self.assertAlmostEqual(wcs["CRVAL1"], result["target"]["ra_deg"])
        self.assertAlmostEqual(wcs["CRVAL2"], result["target"]["dec_deg"])
        self.assertAlmostEqual(wcs["CD2_2"], 0)
        self.assertGreater(wcs["CD1_2"], 0)  # Image up rotates toward east at PA 90°.
        self.assertIn("STScI/NASA", preview["credit"])
        self.assertIn(preview["survey_doi"], framing.markdown(result))

    def test_frame_parser_reads_a_standalone_rig_without_site(self):
        parser = argparse.ArgumentParser()
        framing.add_parser(parser.add_subparsers(), argparse.ArgumentParser(add_help=False))
        with tempfile.TemporaryDirectory() as directory:
            rig_path = Path(directory) / "rig.json"
            rig_path.write_text(json.dumps(RIG | {"position_angle_deg": 25}), encoding="utf-8")
            arguments = ["frame", "--coordinates", "Test,1,-1", "--rig", str(rig_path), "--format", "json"]
            with redirect_stdout(io.StringIO()) as output:
                framing.run(parser.parse_args(arguments), {})
            with redirect_stdout(io.StringIO()) as overridden:
                framing.run(parser.parse_args([*arguments, "--position-angle", "0"]), {})
        result = json.loads(output.getvalue())
        self.assertEqual(result["target"]["label"], "Test")
        self.assertEqual(result["rig"]["focal_length_mm"], 250)
        self.assertEqual(result["position_angle_deg"], 25)
        self.assertEqual(json.loads(overridden.getvalue())["position_angle_deg"], 0)


class TestRigPresets(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.store = SiteStore(self.root / "profiles", self.root / "history")
        self.profile = json.loads(SYDNEY_PROFILE.read_bytes())
        self.site_id = self.profile["site_id"]

    def test_presets_round_trip_with_trimmed_names_and_profile_extensions(self):
        rig = RIG | {"position_angle_deg": -10, "camera_note": "rotator setting"}
        preset = {"name": "  Wide field  ", "rig": rig, "case": "red"}
        saved = self.store.save(self.profile | {"rig": rig, "rig_presets": [preset], "ext": {"enabled": True}})
        self.assertEqual(saved["rig_presets"], [preset | {"name": "Wide field"}])
        self.assertEqual(saved["rig"], rig)
        self.assertEqual(saved["ext"], {"enabled": True})
        self.assertEqual(SiteStore(self.store.profiles_dir, self.store.data_dir).profile(self.site_id), saved)

    def test_changed_presets_are_bounded_and_invalid_saves_preserve_the_site(self):
        saved = self.store.save(self.profile)
        first = {"name": "Wide field", "rig": RIG}
        invalid_values = (
            {"wide": RIG},
            [first] * 13,
            [first, first | {"name": " wide FIELD "}],
            [first | {"name": "control\n"}],
            [first | {"name": "X" * 65}],
            [first | {"rig": RIG | {"position_angle_deg": None}}],
            [{"name": "No geometry"}],
        )
        for invalid in invalid_values:
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                self.store.save(saved | {"rig_presets": invalid}, site_id=self.site_id)
        with self.assertRaisesRegex(ValueError, "position angle"):
            self.store.save(saved | {"rig": RIG | {"position_angle_deg": "30"}}, site_id=self.site_id)
        self.assertEqual(self.store.profile(self.site_id), saved)

    def test_legacy_invalid_values_survive_an_unrelated_profile_edit(self):
        legacy = self.profile | {"rig": RIG | {"position_angle_deg": "legacy"}, "rig_presets": "older format"}
        store = SiteStore(self.store.profiles_dir, self.store.data_dir, initial_profile=legacy)
        updated = store.save(legacy | {"location": "Updated site"}, site_id=self.site_id)
        self.assertEqual(updated["rig"], legacy["rig"])
        self.assertEqual(updated["rig_presets"], legacy["rig_presets"])
        self.assertEqual(store.profile(self.site_id), updated)


if __name__ == "__main__":
    unittest.main()

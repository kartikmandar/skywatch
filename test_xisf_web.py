import base64
import unittest
from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory
from zoneinfo import ZoneInfo

from skywatch_app import capture, capture_web


ZONE = ZoneInfo("Europe/Rome")
TODAY = date(2026, 12, 2)
NIGHT = "2026-12-01"
LIGHT = {
    "image_type": "LIGHT", "DATE-OBS": "2026-12-01T22:30:00", "OBJECT": "M42",
    "FILTER": "Dual-band", "EXPTIME": "10", "INSTRUME": "Seestar",
}


class WebXisfImportTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.archive = self.root / "archive"

    def import_entries(self, *entries, archive=None, **extra):
        return capture_web.import_xisf_metadata(archive or self.archive,
                                                {"night": NIGHT, "entries": list(entries)} | extra,
                                                zone=ZONE, today=TODAY)

    def test_import_counts_usable_frames_preserves_site_scope_and_deduplicates(self):
        first = LIGHT | {"FRAMENO": "0012"}
        restated = LIGHT | {"DATE-OBS": "2026-12-01T23:30:00+01:00", "EXPTIME": "1D1", "FRAMENO": 12}
        separate_frame = LIGHT | {"FRAMENO": 13}
        self.assertEqual(self.import_entries(first, restated, separate_frame),
                         {"night": NIGHT, "imported": 2, "duplicates": 1, "skipped": 0})
        self.assertEqual(self.import_entries(first)["duplicates"], 1)
        row, = capture.progress(self.archive)
        self.assertEqual((row["usable_frames"], row["captured_seconds"]), (2, 20))
        self.assertEqual(self.import_entries(first, archive=self.root / "other-site")["imported"], 1)
        self.assertEqual([path.name for path in self.archive.iterdir()], ["capture.sqlite3"])

    def test_non_light_conflicting_and_unusable_metadata_are_skipped(self):
        # The local night closes exactly at noon, or 11:00 UTC in December.
        next_night = LIGHT | {"DATE-OBS": "2026-12-02T11:00:00Z"}
        master = LIGHT | {"image_type": "MasterLight", "IMAGETYP": "LIGHT"}
        contradictory = LIGHT | {"image_type": "Dark", "IMAGETYP": "LIGHT"}
        disagreement = LIGHT | {"IMAGETYP": "LIGHT", "FRAME": "Flat"}
        unclassified = LIGHT | {"image_type": "unknown"}
        missing_time = LIGHT | {"DATE-OBS": "2026-12-01"}
        unbounded_exposure = LIGHT | {"EXPTIME": "1e1000"}
        labelled = LIGHT | {"image_type": "Unknown", "IMAGETYP": "'LIGHT   '"}
        self.assertEqual(self.import_entries(next_night, master, contradictory, disagreement, unclassified,
                                             missing_time, unbounded_exposure, labelled),
                         {"night": NIGHT, "imported": 1, "duplicates": 0, "skipped": 7})

    def test_missing_target_and_filter_can_be_filled_with_one_batch_override(self):
        partial = {key: value for key, value in LIGHT.items() if key not in ("OBJECT", "FILTER")}
        self.assertEqual(self.import_entries(partial)["skipped"], 1)
        self.assertFalse(self.archive.exists())
        self.assertEqual(self.import_entries(partial, coordinates="Rooftop tile,180,51", filter="L")["imported"], 1)
        self.assertEqual(self.import_entries(partial, target="rooftop tile", filter="Red")["duplicates"], 1)
        with_quotes = LIGHT | {"OBJECT": "'Rooftop tile  '", "FILTER": "'O''Brien'",
                               "DATE-OBS": "2026-12-01T22:31:00"}
        self.assertEqual(self.import_entries(with_quotes)["imported"], 1)
        row, = [item for item in capture.progress(self.archive) if item["filter"] == "o'brien"]
        self.assertEqual(row["target"], "Rooftop tile")

    def test_invalid_transport_rejects_batch_without_creating_ledger(self):
        bad_entries = ["<xisf/>", LIGHT | {"data": "cGl4ZWxz"}, LIGHT | {"FILE": "m42.xisf"},
                       LIGHT | {"DATE-OBS": {"time": 1}}, LIGHT | {"EXPTIME": True},
                       LIGHT | {"FILTER": "x" * 81}, LIGHT | {"OBJECT": "M42\nM31"},
                       LIGHT | {"FRAMENO": 10**80}, LIGHT | {"EXPTIME": float("inf")}]
        for index, bad in enumerate(bad_entries):
            with self.subTest(case=index), self.assertRaisesRegex(ValueError, "metadata entry 2"):
                self.import_entries(LIGHT, bad)
        with self.assertRaisesRegex(ValueError, "between 1 and 32"):
            self.import_entries(*([LIGHT] * 33))
        with self.assertRaisesRegex(ValueError, "today or earlier"):
            self.import_entries(LIGHT, night="2026-12-03")
        with self.assertRaisesRegex(ValueError, "either target or coordinates"):
            self.import_entries(LIGHT, target="M42", coordinates="Tile,180,51")
        self.assertFalse(self.archive.exists())

    @unittest.skipUnless(capture_web.fits_available(), "optional FITS extra")
    def test_fits_and_xisf_deduplicate_when_original_metadata_agrees(self):
        from astropy.io.fits import Header, PrimaryHDU

        fits_fields = {"IMAGETYP": "Light Frame", "DATE-OBS": "2026-12-01T22:30:00Z", "OBJECT": "M42",
                       "FILTER": "Dual-band", "EXPTIME": 10.0, "INSTRUME": "Seestar",
                       "FRAMENO": 42, "DATASUM": "312"}
        raw = PrimaryHDU(header=Header(fits_fields)).header.tostring().encode("ascii")
        packet = {"night": NIGHT, "headers": [base64.b64encode(raw).decode("ascii")]}
        self.assertEqual(capture_web.import_fits_headers(self.archive, packet, zone=ZONE, today=TODAY)["imported"], 1)
        original = LIGHT | {"FRAMENO": "0042", "DATASUM": "'312    '"}
        self.assertEqual(self.import_entries(original), {"night": NIGHT, "imported": 0, "duplicates": 1, "skipped": 0})
        self.assertEqual(capture.progress(self.archive)[0]["usable_frames"], 1)

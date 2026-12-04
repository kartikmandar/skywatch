import argparse
import base64
import sqlite3
import unittest
from contextlib import closing, redirect_stdout
from datetime import date
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from zoneinfo import ZoneInfo

from skywatch_app import capture, capture_web


ZONE = ZoneInfo("Europe/Rome")
TODAY = date(2026, 12, 2)
NIGHT = "2026-12-01"
BLOCK = capture_web.FITS_BLOCK_BYTES
CARD = capture_web.FITS_CARD_BYTES


def encoded(raw):
    return base64.b64encode(raw).decode("ascii")


class FitsHeaderProtocolTests(unittest.TestCase):
    def test_primary_header_requires_exact_end_and_block_boundary(self):
        start = b"SIMPLE  =                    T".ljust(CARD)
        end = capture_web.FITS_END_CARD
        header = (start + end).ljust(BLOCK)
        self.assertEqual(capture_web.decode_fits_header(encoded(header)), header)
        invalid = [header[:-1], header + b" " * BLOCK, header[:-1] + b"X", header[:-1] + b"\x00",
                   (start + b"END     =                    T".ljust(CARD)).ljust(BLOCK), start.ljust(BLOCK),
                   (b"XTENSION= 'IMAGE   '".ljust(CARD) + end).ljust(BLOCK)]
        for index, raw in enumerate(invalid):
            with self.subTest(case=index), self.assertRaises(ValueError):
                capture_web.decode_fits_header(encoded(raw))
        with self.assertRaisesRegex(ValueError, "base64"):
            capture_web.decode_fits_header("bad*base64")
        with self.assertRaisesRegex(ValueError, "up to 12 blocks"):
            capture_web.decode_fits_header(encoded(header.ljust(13 * BLOCK)))


@unittest.skipUnless(capture_web.fits_available(), "optional FITS extra")
class WebFitsImportTests(unittest.TestCase):
    def setUp(self):
        from astropy.io import fits

        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.archive = self.root / "archive"
        self.fits = fits

    def image(self, **fields):
        import numpy as np

        metadata = {"OBJECT": "M42", "FILTER": "Dual-band", "DATE-OBS": "2026-12-01T22:30:00Z",
                    "EXPTIME": 10.0, "IMAGETYP": "Light Frame", "INSTRUME": "Seestar"} | fields
        return self.fits.PrimaryHDU(np.arange(20, dtype=np.int16).reshape(4, 5), header=self.fits.Header(metadata))

    def raw_header(self, image):
        return image.header.tostring().encode("ascii")

    def import_headers(self, *headers, archive=None, **extra):
        return capture_web.import_fits_headers(archive or self.archive,
                                               {"night": NIGHT, "headers": [encoded(h) for h in headers]} | extra,
                                               zone=ZONE, today=TODAY)

    def cli_import(self, path):
        args = argparse.Namespace(target=None, filter=None, night=date.fromisoformat(NIGHT), files=[path])
        output = StringIO()
        with capture.connection(self.archive, write=True) as database, redirect_stdout(output):
            capture.import_frames(database, args, ZONE)
        return output.getvalue()

    def test_valid_primary_headers_import_without_pixels_and_deduplicate_with_cli(self):
        cli_file = self.root / "cli.fits"
        self.image().writeto(cli_file)
        self.assertIn("Imported 1 light frames", self.cli_import(cli_file))
        self.assertEqual(self.import_headers(self.fits.getheader(cli_file).tostring().encode("ascii")),
                         {"night": NIGHT, "imported": 0, "duplicates": 1, "skipped": 0})

        browser_file = self.root / "browser.fit"
        newer = self.image(**{"DATE-OBS": "2026-12-02T03:30:00+01:00", "EXPTIME": 30})
        self.assertEqual(self.import_headers(self.raw_header(newer))["imported"], 1)
        newer.writeto(browser_file)
        self.assertIn("skipped 1 duplicates", self.cli_import(browser_file))
        self.assertGreater(browser_file.stat().st_size, len(self.raw_header(newer)))
        row, = capture.progress(self.archive)
        self.assertEqual((row["usable_frames"], row["captured_seconds"]), (2, 40))
        self.assertEqual([path.name for path in self.archive.iterdir()], ["capture.sqlite3"])

    def test_non_light_unusable_and_outside_local_window_headers_are_skipped(self):
        first = self.raw_header(self.image(**{"DATE-OBS": "2026-12-01T11:00:00Z"}))
        before = self.raw_header(self.image(**{"DATE-OBS": "2026-12-01T10:59:59Z"}))
        outside = self.raw_header(self.image(**{"DATE-OBS": "2026-12-02T11:00:00Z"}))
        dark = self.raw_header(self.image(IMAGETYP="Dark Frame"))
        unknown = self.raw_header(self.image(OBJECT="Unknown target"))
        no_time = self.raw_header(self.image(**{"DATE-OBS": "2026-12-01"}))
        self.assertEqual(self.import_headers(first, before, outside, dark, unknown, no_time, first),
                         {"night": NIGHT, "imported": 1, "duplicates": 1, "skipped": 5})
        second_site = self.root / "other-site"
        self.assertEqual(self.import_headers(first, archive=second_site)["imported"], 1)
        self.assertEqual(capture.progress(second_site)[0]["usable_frames"], 1)

    def test_overrides_fill_missing_metadata_and_keep_original_exposure_identity(self):
        image = self.image()
        del image.header["OBJECT"]
        del image.header["FILTER"]
        header = self.raw_header(image)
        self.assertEqual(self.import_headers(header)["skipped"], 1)
        self.assertFalse(self.archive.exists())
        self.assertEqual(self.import_headers(header, coordinates="Rooftop tile,180,51", filter="L")["imported"], 1)
        self.assertEqual(self.import_headers(header, target="rooftop tile", filter="Red")["duplicates"], 1)
        row, = capture.progress(self.archive)
        self.assertEqual((row["target"], row["filter"], row["usable_frames"]), ("Rooftop tile", "l", 1))

    def test_structural_errors_and_batch_bounds_fail_before_any_write(self):
        image = self.image()
        header = self.raw_header(image)
        image.header["NAXIS1"] = -1
        with self.assertRaisesRegex(ValueError, "header 2.*axis declarations"):
            self.import_headers(header, self.raw_header(image))
        with self.assertRaisesRegex(ValueError, "header 2.*complete"):
            self.import_headers(header, b"binary or incomplete header")
        with self.assertRaisesRegex(ValueError, "between 1 and 32"):
            self.import_headers(*([header] * 33))
        with self.assertRaisesRegex(ValueError, "supported capture fields"):
            self.import_headers(header, path="light.fits")
        with self.assertRaisesRegex(ValueError, "today or earlier"):
            self.import_headers(header, night="2026-12-03")

        extended = self.image()
        for index in range(390):
            extended.header[f"CMP{index:05}"] = index
        long_header = self.raw_header(extended)
        self.assertGreater(len(long_header), 10 * BLOCK)
        with self.assertRaisesRegex(ValueError, "180 KiB batch limit"):
            self.import_headers(*([long_header] * 6))
        self.assertFalse(self.archive.exists())

    def test_legacy_capture_rows_are_preserved(self):
        self.archive.mkdir()
        ledger = self.archive / "capture.sqlite3"
        with closing(sqlite3.connect(ledger)) as database, database:
            database.execute("CREATE TABLE captures (night, target, filter, count, sub_seconds)")
            database.execute("INSERT INTO captures VALUES ('2026-11-30', 'M42', 'dual-band', 3, 10)")
        header = self.raw_header(self.image())
        self.assertEqual(self.import_headers(header, header),
                         {"night": NIGHT, "imported": 1, "duplicates": 1, "skipped": 0})
        row, = capture.progress(self.archive)
        self.assertEqual((row["usable_frames"], row["captured_seconds"]), (4, 40))

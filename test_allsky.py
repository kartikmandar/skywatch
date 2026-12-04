import io
import sqlite3
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from PIL import Image

from skywatch_app import allsky


class AllSkyTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name)
        self.archive = self.base / "sites" / "roof"
        self.other_archive = self.base / "sites" / "yard"
        self.now = datetime(2026, 12, 2, 20, 0, tzinfo=UTC)
        self.source = self.base / "camera.jpg"
        self.updated = self.base / "new-camera.jpg"
        Image.new("RGB", (40, 30), "navy").save(self.source)
        Image.new("RGB", (30, 40), "black").save(self.updated)

    def ingest(self, source, stamp):
        return allsky.ingest(self.archive, "roof", source, stamp, now=self.now)

    def test_round_trip_and_capture_based_freshness(self):
        self.assertIsNone(allsky.latest(self.archive, "roof", now=self.now))
        self.assertFalse(self.archive.exists())
        recorded = self.ingest(self.source, "2026-12-02T20:45:00+01:00")
        self.assertEqual(recorded["captured_utc"], "2026-12-02T19:45:00.000000+00:00")
        self.assertEqual(recorded["fresh_until_utc"], "2026-12-02T20:00:00.000000+00:00")
        self.assertTrue(recorded["fresh"])
        self.assertEqual((recorded["width"], recorded["height"]), (40, 30))
        self.assertEqual(allsky.latest(self.archive, "roof", now=self.now), recorded)
        self.assertFalse(allsky.latest(self.archive, "roof", now=self.now + timedelta(seconds=1))["fresh"])
        published = allsky.image(self.archive, "roof", recorded["frame_id"])
        with Image.open(io.BytesIO(published)) as image:
            self.assertEqual((image.format, image.size), ("JPEG", (40, 30)))
        self.assertIsNone(allsky.latest(self.other_archive, "yard", now=self.now))
        self.assertIsNone(allsky.image(self.archive, "yard", recorded["frame_id"]))
        self.assertIsNone(allsky.image(self.archive, "roof", "../../camera.jpg"))

    def test_replace_replay_and_timestamp_conflict(self):
        start = self.now - timedelta(minutes=5)
        original = self.ingest(self.source, start)
        self.assertEqual(self.ingest(self.source, start), original)
        with self.assertRaisesRegex(ValueError, "newer"):
            self.ingest(self.updated, start)
        newer = self.ingest(self.updated, self.now)
        with self.assertRaisesRegex(ValueError, "newer"):
            self.ingest(self.source, start)
        self.assertEqual(allsky.latest(self.archive, "roof", now=self.now), newer)
        self.assertIsNone(allsky.image(self.archive, "roof", original["frame_id"]))
        with Image.open(io.BytesIO(allsky.image(self.archive, "roof", newer["frame_id"]))) as image:
            self.assertEqual(image.size, (30, 40))
        with self.assertRaisesRegex(ValueError, "different site"):
            allsky.ingest(self.archive, "yard", self.source, self.now, now=self.now)

    def test_concurrent_updates_keep_the_newer_capture(self):
        older = self.now - timedelta(minutes=1)

        def delayed_capture():
            try:
                self.ingest(self.source, older)
            except ValueError as exc:
                self.assertIn("newer", str(exc))

        with ThreadPoolExecutor(max_workers=2) as pool:
            delayed = pool.submit(delayed_capture)
            newest = pool.submit(self.ingest, self.updated, self.now)
            delayed.result()
            chosen = newest.result()
        self.assertEqual(allsky.latest(self.archive, "roof", now=self.now), chosen)
        with closing(sqlite3.connect(self.archive / "allsky.sqlite3")) as database:
            self.assertEqual(database.execute("SELECT count(*) FROM frame").fetchone()[0], 1)

    def test_strips_source_metadata_and_preserves_its_orientation(self):
        image = Image.new("RGB", (40, 30), "navy")
        image.paste("yellow", (0, 0, 20, 15))
        exif = Image.Exif()
        exif[274] = 6  # Rotate 90° clockwise for display.
        exif[270] = "camera location"
        exif[34853] = {1: "N", 2: (1, 0, 0), 3: "E", 4: (2, 0, 0)}
        image.save(self.source, exif=exif, comment=b"private camera details")

        recorded = self.ingest(self.source, self.now)
        self.assertEqual(self.ingest(self.source, self.now), recorded)
        self.assertEqual((recorded["width"], recorded["height"]), (30, 40))
        published = allsky.image(self.archive, "roof", recorded["frame_id"])
        with Image.open(io.BytesIO(published)) as sanitized:
            self.assertEqual(sanitized.size, (30, 40))
            self.assertFalse(sanitized.getexif())
            self.assertNotIn("comment", sanitized.info)
            red, green, blue = sanitized.getpixel((25, 5))
            self.assertGreater(min(red, green), 200)
            self.assertLess(blue, 40)

    def test_processed_jpeg_has_the_same_byte_limit(self):
        image = Image.effect_noise((100, 100), 80)
        image.save(self.source, quality=5)
        with patch.object(allsky, "MAX_BYTES", self.source.stat().st_size), \
                self.assertRaisesRegex(ValueError, "processed camera JPEG"):
            self.ingest(self.source, self.now)
        self.assertFalse(self.archive.exists())

    def test_replacing_a_large_frame_reclaims_storage(self):
        Image.effect_noise((400, 300), 35).save(self.source, quality=80)
        self.ingest(self.source, self.now - timedelta(seconds=1))
        database = self.archive / "allsky.sqlite3"
        large_size = database.stat().st_size
        self.ingest(self.updated, self.now)
        self.assertLess(database.stat().st_size, large_size)

    def test_rejects_invalid_files_and_timestamps_without_flushing_current(self):
        initial = self.ingest(self.source, self.now - timedelta(minutes=1))
        disguised = self.base / "not-a-jpeg.jpg"
        Image.new("RGB", (10, 10)).save(disguised, format="PNG")
        truncated = self.base / "truncated.jpg"
        truncated.write_bytes(self.source.read_bytes()[:500])
        for invalid in (disguised, truncated):
            with self.subTest(file=invalid.name), self.assertRaisesRegex(ValueError, "complete JPEG"):
                self.ingest(invalid, self.now)
        with self.assertRaisesRegex(ValueError, "UTC offset"):
            self.ingest(self.updated, "2026-12-02T20:00:00")
        with self.assertRaisesRegex(ValueError, "future"):
            self.ingest(self.updated, self.now + timedelta(seconds=1))
        with patch.object(allsky, "MAX_BYTES", 500), self.assertRaisesRegex(ValueError, "8 MiB"):
            self.ingest(self.updated, self.now)
        with patch.object(allsky, "MAX_PIXELS", 1_199), self.assertRaisesRegex(ValueError, "12 megapixels"):
            self.ingest(self.updated, self.now)
        self.assertEqual(allsky.latest(self.archive, "roof", now=self.now), initial)

    def test_archive_rejects_non_file_and_invalid_site(self):
        self.archive.mkdir(parents=True)
        (self.archive / "allsky.sqlite3").mkdir()
        with self.assertRaisesRegex(ValueError, "regular"):
            self.ingest(self.source, self.now)
        with self.assertRaisesRegex(ValueError, "invalid camera site_id"):
            allsky.latest(self.archive, "../roof", now=self.now)


if __name__ == "__main__":
    unittest.main()

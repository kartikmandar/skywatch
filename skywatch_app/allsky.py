"""Store the latest user-supplied all-sky JPEG alongside a site's history."""

import io
import os
import re
import sqlite3
import stat
from contextlib import closing
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path

from PIL import Image, ImageOps

MAX_BYTES = 8 * 1024 * 1024
MAX_PIXELS = 12_000_000
FRESH_FOR = timedelta(minutes=15)

SCHEMA = """
CREATE TABLE IF NOT EXISTS frame (
    slot INTEGER PRIMARY KEY CHECK (slot = 1),
    frame_id TEXT NOT NULL,
    site_id TEXT NOT NULL,
    captured_utc TEXT NOT NULL,
    width INTEGER NOT NULL,
    height INTEGER NOT NULL,
    jpeg BLOB NOT NULL
)
"""


def archive_path(archive, site_id):
    if not isinstance(site_id, str) or not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", site_id):
        raise ValueError("invalid camera site_id")
    archive = Path(archive)
    if archive.is_symlink() or archive.is_junction():
        raise ValueError("camera archive must be a regular site directory")
    path = archive.resolve() / "allsky.sqlite3"
    for suffix in ("", "-journal", "-wal", "-shm"):
        part = path.with_name(path.name + suffix)
        try:
            mode = part.lstat().st_mode
        except FileNotFoundError:
            continue
        if not stat.S_ISREG(mode):
            raise ValueError("camera archive must use regular SQLite files")
    return path


def utc_time(value):
    try:
        stamp = datetime.fromisoformat(value) if isinstance(value, str) else value
        if isinstance(stamp, datetime) and stamp.utcoffset() is not None:
            return stamp.astimezone(UTC)
    except (ValueError, OverflowError):
        pass
    raise ValueError("camera time must include a UTC offset or Z")


def read_jpeg(source):
    flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
    with os.fdopen(os.open(source, flags), "rb") as file:
        info = os.fstat(file.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("camera image must be a regular local file")
        if info.st_size > MAX_BYTES:
            raise ValueError("camera JPEG exceeds 8 MiB")
        data = file.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        raise ValueError("camera JPEG exceeds 8 MiB")
    try:
        with Image.open(io.BytesIO(data), formats=("JPEG",)) as jpeg:
            width, height = jpeg.size
            if width * height > MAX_PIXELS:
                raise ValueError("camera JPEG exceeds 12 megapixels")
            image = ImageOps.exif_transpose(jpeg)
            if image.mode not in ("RGB", "L"):
                image = image.convert("RGB")
            image.info.clear()
            output = io.BytesIO()
            image.save(output, format="JPEG", quality=90)
    except Image.DecompressionBombError as exc:
        raise ValueError("camera JPEG exceeds 12 megapixels") from exc
    except (OSError, SyntaxError) as exc:
        raise ValueError("camera image must be a complete JPEG") from exc
    if output.tell() > MAX_BYTES:
        raise ValueError("processed camera JPEG exceeds 8 MiB")
    return output.getvalue(), image.width, image.height


def metadata(frame, now):
    frame_id, site_id, captured_utc, width, height = frame
    stamp = utc_time(captured_utc)
    cutoff = stamp + FRESH_FOR
    return {
        "frame_id": frame_id,
        "site_id": site_id,
        "captured_utc": captured_utc,
        "fresh_until_utc": cutoff.isoformat(timespec="microseconds"),
        "fresh": stamp <= now <= cutoff,
        "width": width,
        "height": height,
    }


def ingest(archive, site_id, source, captured_at, *, now=None):
    """Validate and transactionally replace the latest frame for this site."""
    path = archive_path(archive, site_id)
    now = datetime.now(UTC) if now is None else utc_time(now)
    stamp = utc_time(captured_at)
    if stamp > now:
        raise ValueError("camera capture time is in the future")
    captured_utc = stamp.isoformat(timespec="microseconds")
    jpeg, width, height = read_jpeg(source)
    digest = sha256(f"{site_id}\n{captured_utc}\n".encode("ascii"))
    digest.update(jpeg)
    frame = (digest.hexdigest(), site_id, captured_utc, width, height)

    path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    try:
        os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
    except FileExistsError:
        pass
    with closing(sqlite3.connect(path)) as database, database:
        database.execute("PRAGMA auto_vacuum = FULL")
        database.execute("PRAGMA secure_delete = ON")
        database.execute("BEGIN IMMEDIATE")
        database.execute(SCHEMA)
        previous = database.execute("SELECT frame_id, site_id, captured_utc FROM frame WHERE slot=1").fetchone()
        if previous is not None:
            previous_id, previous_site, previous_time = previous
            if previous_site != site_id:
                raise ValueError("camera frame belongs to a different site")
            if captured_utc < previous_time or (captured_utc == previous_time and frame[0] != previous_id):
                raise ValueError("camera capture time must be newer than the stored frame")
            if frame[0] == previous_id:
                return metadata(frame, now)
        database.execute("REPLACE INTO frame VALUES (1, ?, ?, ?, ?, ?, ?)", (*frame, jpeg))
    return metadata(frame, now)


def archived_frame(path, query, parameters):
    if not path.is_file():
        return None
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as database:
        database.execute("BEGIN")
        if database.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='frame'").fetchone() is None:
            return None
        return database.execute(query, parameters).fetchone()


def latest(archive, site_id, *, now=None):
    """Read the latest frame metadata without opening the image payload."""
    frame = archived_frame(
        archive_path(archive, site_id),
        "SELECT frame_id, site_id, captured_utc, width, height FROM frame WHERE slot=1 AND site_id=?",
        (site_id,),
    )
    if frame is None:
        return None
    return metadata(frame, datetime.now(UTC) if now is None else utc_time(now))


def image(archive, site_id, frame_id):
    """Read the displayed capture only if it is still the latest frame."""
    if not isinstance(frame_id, str) or not re.fullmatch(r"[0-9a-f]{64}", frame_id):
        return None
    row = archived_frame(
        archive_path(archive, site_id),
        "SELECT jpeg FROM frame WHERE slot=1 AND site_id=? AND frame_id=? AND length(jpeg)<=?",
        (site_id, frame_id, MAX_BYTES),
    )
    return row[0] if row is not None else None

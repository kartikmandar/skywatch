"""Validate capture writes for an authenticated dashboard's site archive."""

import base64
import binascii
import re
import sqlite3
from contextlib import contextmanager
from datetime import date
from importlib.util import find_spec
from itertools import islice

from . import capture, imaging, xisf_metadata


COMMON_FIELDS = {"target", "coordinates", "filter", "sub_seconds"}
GOAL_FIELDS = COMMON_FIELDS | {"minutes", "overhead_seconds", "setup_seconds", "priority", "allow_moon_up"}
LOG_FIELDS = COMMON_FIELDS | {"night", "count", "request_id"}
IMPORT_FIELDS = {"target", "coordinates", "filter", "night"}
FITS_FIELDS = IMPORT_FIELDS | {"headers"}
XISF_FIELDS = IMPORT_FIELDS | {"entries"}
REQUEST_ID = re.compile(r"[A-Za-z0-9._:-]{1,128}")
NIGHT = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
FITS_BLOCK_BYTES = 2880
FITS_CARD_BYTES = 80
FITS_END_CARD = b"END".ljust(FITS_CARD_BYTES)
FITS_ASCII = re.compile(rb"[ -~]+")
MAX_FITS_HEADERS = 32
MAX_FITS_HEADER_BYTES = 12 * FITS_BLOCK_BYTES
MAX_FITS_BATCH_BYTES = 180 * 1024
MAX_XISF_ENTRIES = 32


class RequestConflict(ValueError):
    """The request ID already belongs to a different manual capture."""


def text_field(payload, field, limit):
    value = payload.get(field)
    if not isinstance(value, str) or not value.strip() or not value.isprintable() or len(value) > limit:
        raise ValueError(f"{field} must be a nonempty single-line value of at most {limit} characters.")
    return value.strip()


def number_field(payload, field, *, integer=False):
    value = payload.get(field)
    allowed = (int,) if integer else (int, float)
    if type(value) not in allowed:
        kind = "an integer" if integer else "a number"
        raise ValueError(f"{field} must be {kind}.")
    return value


def validate_fields(payload, allowed_fields):
    if not isinstance(payload, dict) or payload.keys() - allowed_fields:
        raise ValueError("Send only supported capture fields in a JSON object.")


def target_fields(payload, *, required=True):
    fields = payload.keys() & {"target", "coordinates"}
    if len(fields) > 1 or (required and not fields):
        raise ValueError("Supply either target or coordinates.")
    return (text_field(payload, "target", 256) if "target" in fields else None,
            text_field(payload, "coordinates", 512) if "coordinates" in fields else None)


def common_fields(payload, allowed_fields):
    validate_fields(payload, allowed_fields)
    name, coordinates = target_fields(payload)
    filter_name = capture.normalize_filter(text_field(payload, "filter", 80))
    sub = capture.sub_seconds(number_field(payload, "sub_seconds"))
    return name, coordinates, filter_name, sub


def observing_date(payload, today):
    night_value = payload.get("night")
    if not isinstance(night_value, str) or NIGHT.fullmatch(night_value) is None:
        raise ValueError("night must be a local observing date in YYYY-MM-DD format.")
    try:
        night = date.fromisoformat(night_value)
    except ValueError as exc:
        raise ValueError("night must be a valid calendar date.") from exc
    if night > today:
        raise ValueError("Actual capture date must be today or earlier.")
    return night


@contextmanager
def write_ledger(archive):
    path = archive / "capture.sqlite3"
    for suffix in ("", "-journal", "-wal", "-shm"):
        part = path.with_name(path.name + suffix)
        if part.is_symlink() or (part.exists() and not part.is_file()):
            raise ValueError("The capture ledger and its sidecars must each be a regular file.")
    try:
        with capture.connection(archive, write=True, immediate=True) as database:
            yield database
    except (OSError, sqlite3.Error) as exc:
        raise ValueError("Capture ledger is unavailable.") from exc


def save_goal(archive, payload):
    """Set one target/filter goal, preserving omitted scheduling settings on edits."""
    name, coordinates, filter_name, sub = common_fields(payload, GOAL_FIELDS)
    minutes = number_field(payload, "minutes")
    options = {field: number_field(payload, field, integer=field == "priority")
               for field in ("overhead_seconds", "setup_seconds", "priority") if field in payload}
    if "allow_moon_up" in payload:
        allow_moon_up = payload["allow_moon_up"]
        if type(allow_moon_up) is not bool:
            raise ValueError("allow_moon_up must be true or false.")
        options["allow_moon_up"] = allow_moon_up

    with write_ledger(archive) as database:
        target = capture.resolve_target(database, name, coordinates)
        return capture.upsert_goal(database, target, filter_name, minutes=minutes, exposure_seconds=sub, **options)


def log_frames(archive, payload, *, today):
    """Record one batch of usable frames at most once per site and request ID."""
    name, coordinates, filter_name, sub = common_fields(payload, LOG_FIELDS)
    count = capture.require_number(number_field(payload, "count", integer=True), "frame count", 1, 2**31 - 1)
    request_id = payload.get("request_id")
    if not isinstance(request_id, str) or REQUEST_ID.fullmatch(request_id) is None:
        raise ValueError("request_id must be 1 to 128 characters using letters, digits, or ._:-")
    night = observing_date(payload, today)
    night_value = night.isoformat()

    source_id = f"manual-web:{request_id}"
    with write_ledger(archive) as database:
        target = capture.resolve_target(database, name, coordinates)
        inserted = capture.insert_frames(database, night, target.code, filter_name, count, sub, source_id=source_id)
        if not inserted:
            existing = database.execute("SELECT night, target, filter, count, sub_seconds FROM captures WHERE source_id = ?",
                                        (source_id,)).fetchone()
            if tuple(existing) != (night_value, target.code, filter_name, count, sub):
                raise RequestConflict("This request ID already belongs to a different capture.")
        return {"night": night_value, "target": target.code, "filter": filter_name, "count": count,
                "sub_seconds": sub, "captured_seconds": count * sub, "duplicate": not inserted}


def fits_available():
    """Whether the optional FITS dependency is installed."""
    return find_spec("astropy") is not None


def decode_fits_header(encoded):
    limit = 4 * (MAX_FITS_HEADER_BYTES // 3)
    if not isinstance(encoded, str) or not encoded or len(encoded) > limit:
        raise ValueError("Send only primary FITS headers of up to 12 blocks each.")
    try:
        raw = base64.b64decode(encoded, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ValueError("Use standard base64 for each FITS header.") from exc
    if len(raw) % FITS_BLOCK_BYTES or not raw.startswith(b"SIMPLE  = ") or not FITS_ASCII.fullmatch(raw):
        raise ValueError("Expected complete 2880-byte ASCII blocks from a primary FITS header.")
    for offset in range(0, len(raw), FITS_CARD_BYTES):
        if raw[offset:offset + 8] == b"END     ":
            card_end = offset + FITS_CARD_BYTES
            if (raw[offset:card_end] != FITS_END_CARD or offset < len(raw) - FITS_BLOCK_BYTES
                    or raw[card_end:].strip(b" ")):
                raise ValueError("The final FITS block must end with an END card and space padding.")
            return raw
    raise ValueError("The primary FITS header is missing its END card.")


def parse_primary_header(raw, fits):
    header = fits.Header.fromstring(raw)
    if (list(islice(header.keys(), 3)) != ["SIMPLE", "BITPIX", "NAXIS"] or header["SIMPLE"] is not True
            or type(header["BITPIX"]) is not int or header["BITPIX"] not in (8, 16, 32, 64, -32, -64)):
        raise ValueError("The primary FITS header needs valid SIMPLE, BITPIX and NAXIS cards.")
    axes = header["NAXIS"]
    if type(axes) is not int or not 0 <= axes <= 999:
        raise ValueError("The primary FITS header has invalid axis declarations.")
    axis_names = [f"NAXIS{axis}" for axis in range(1, axes + 1)]
    if (list(islice(header.keys(), 3, 3 + axes)) != axis_names
            or any(type(header[key]) is not int or header[key] < 0 for key in axis_names)):
        raise ValueError("The primary FITS header has invalid axis declarations.")
    return header


def import_options(payload, allowed_fields, today):
    validate_fields(payload, allowed_fields)
    name, coordinates = target_fields(payload, required=False)
    if coordinates is not None:
        imaging.parse_coordinates(coordinates)
    filter_name = capture.normalize_filter(text_field(payload, "filter", 80)) if "filter" in payload else None
    return observing_date(payload, today), name, coordinates, filter_name


def import_lights(archive, night, name, coordinates, lights, batch_count):
    has_target_override = name is not None or coordinates is not None
    if not has_target_override:
        lights = [light for light in lights if light.target_name is not None]
    imported = duplicates = 0
    skipped = batch_count - len(lights)
    if lights:
        with write_ledger(archive) as database:
            override = capture.resolve_target(database, name, coordinates) if has_target_override else None
            records = []
            for light in lights:
                try:
                    target = capture.fits_target(database, light, override)
                except (KeyError, ValueError):
                    skipped += 1
                    continue
                records.append((target, light))
            for target, light in records:
                recorded = capture.insert_frames(database, night, target.code, light.filter_name, 1,
                                                 light.exposure_seconds, source_id=light.source_id)
                imported += recorded
                duplicates += not recorded
    return {"night": night.isoformat(), "imported": imported, "duplicates": duplicates, "skipped": skipped}


def import_fits_headers(archive, payload, *, zone, today):
    """Import validated primary FITS headers without opening files or accessing pixels."""
    night, name, coordinates, filter_name = import_options(payload, FITS_FIELDS, today)
    encoded_headers = payload.get("headers")
    if not isinstance(encoded_headers, list) or not 1 <= len(encoded_headers) <= MAX_FITS_HEADERS:
        raise ValueError(f"Send between 1 and {MAX_FITS_HEADERS} FITS headers per batch.")

    fits = capture.fits_module()
    before, after = capture.fits_observing_window(night, zone)
    lights = []
    total_bytes = 0
    for index, encoded in enumerate(encoded_headers, start=1):
        try:
            raw = decode_fits_header(encoded)
            total_bytes += len(raw)
            if total_bytes > MAX_FITS_BATCH_BYTES:
                raise ValueError("FITS headers exceed the 180 KiB batch limit.")
            header = parse_primary_header(raw, fits)
        except (ValueError, fits.VerifyError) as exc:
            raise ValueError(f"FITS header {index} is invalid. {exc}") from exc
        try:
            light = capture.fits_light(header, before, after, filter_name=filter_name)
        except (KeyError, TypeError, ValueError, OverflowError, fits.VerifyError):
            continue
        if light is not None:
            lights.append(light)
    return import_lights(archive, night, name, coordinates, lights, len(encoded_headers))


def import_xisf_metadata(archive, payload, *, zone, today):
    """Import lights from the bounded scalar metadata extracted by the dashboard."""
    night, name, coordinates, filter_name = import_options(payload, XISF_FIELDS, today)
    entries = payload.get("entries")
    if not isinstance(entries, list) or not 1 <= len(entries) <= MAX_XISF_ENTRIES:
        raise ValueError(f"Send between 1 and {MAX_XISF_ENTRIES} XISF metadata entries per batch.")

    before, after = capture.fits_observing_window(night, zone)
    lights = []
    for index, entry in enumerate(entries, start=1):
        try:
            header = xisf_metadata.extract_capture_fields(entry)
        except ValueError as exc:
            raise ValueError(f"XISF metadata entry {index} is invalid. {exc}") from exc
        if header is None:
            continue
        try:
            light = capture.fits_light(header, before, after, filter_name=filter_name)
        except (KeyError, TypeError, ValueError, OverflowError):
            continue
        if light is not None:
            lights.append(light)
    return import_lights(archive, night, name, coordinates, lights, len(entries))

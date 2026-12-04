"""Validate the exposure fields extracted from an XISF header in the browser."""

import re
from math import isfinite

from . import capture


METADATA_LIMITS = {
    "image_type": 32, "IMAGETYP": 32, "FRAME": 32, "DATE-OBS": 64,
    "OBJECT": 256, "FILTER": 80, "EXPTIME": 32, "EXPOSURE": 32,
    "INSTRUME": 128, "DETECTOR": 128, "OBS-ID": 128, "FRAMEID": 128,
    "FRAMENO": 32, "DATASUM": 32,
}
EXPOSURE_FIELDS = {"EXPTIME", "EXPOSURE"}
NUMERIC_FIELDS = EXPOSURE_FIELDS | {"FRAMENO", "DATASUM"}
QUOTED_FITS_TEXT = re.compile(r"'(?:[^']|'')*'")
FITS_INTEGER = re.compile(r"[+-]?[0-9]+")


def scalar_value(key, value):
    limit = METADATA_LIMITS[key]
    if isinstance(value, str):
        if len(value) > limit or (value and not value.isprintable()):
            raise ValueError(f"{key} must contain at most {limit} printable characters.")
        text = value.strip()
        if QUOTED_FITS_TEXT.fullmatch(text):
            return text[1:-1].replace("''", "'").rstrip()
        if key in NUMERIC_FIELDS and FITS_INTEGER.fullmatch(text):
            return int(text)
        return text
    if key in NUMERIC_FIELDS:
        if type(value) is int and -(2**63) <= value < 2**64:
            return value
        if type(value) is float and isfinite(value):
            return value
    raise ValueError(f"{key} must be a supported metadata scalar.")


def extract_capture_fields(entry):
    """Return a FITS-shaped mapping when the supplied classifications identify a light."""
    if not isinstance(entry, dict) or entry.keys() - METADATA_LIMITS.keys():
        raise ValueError("Send only supported XISF metadata fields. Do not send files, paths or XML.")
    fields = {key: scalar_value(key, value) for key, value in entry.items()}
    reported_types = {fields.get(key, "").casefold().strip() for key in ("image_type", "IMAGETYP", "FRAME")}
    types = reported_types - {"", "unknown", "undefined"}
    if not types or not types <= capture.LIGHT_FRAME_TYPES:
        return None

    fields.pop("image_type", None)
    fields["IMAGETYP"] = "light"
    for key in EXPOSURE_FIELDS:
        if isinstance(fields.get(key), str):
            fields[key] = fields[key].replace("D", "E").replace("d", "e")
    return fields

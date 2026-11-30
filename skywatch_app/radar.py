"""Inspect Civil Protection and EUMETNET radar observations."""

import re
import ssl
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from importlib import import_module
from math import ceil
from urllib.parse import urlencode, urlsplit

import certifi

from .sources import fetch, get_json, latest_radar, radar_image

OPERA_MAP = "https://www.eumetnet.eu/observations/opera-radar-animation/"
OPERA_API = (
    "https://api.meteogate.eu/eu-eumetnet-weather-radar"
    "/collections/observations/locations/0-20010-0-OPERA"
)
OPERA_STORES = {"object-store.os-api.cci1.ecmwf.int", "s3.waw3-1.cloudferro.com"}
FEED_ERRORS = (OSError, ValueError, TypeError, KeyError, IndexError, RuntimeError)


def sample_image(image, latitude, longitude, radius_km, *, opera_time=None):
    import numpy as np
    from rasterio.io import MemoryFile
    from rasterio.warp import transform
    from rasterio.windows import Window

    with MemoryFile(image) as memory, memory.open() as dataset:
        if not dataset.crs or not dataset.crs.is_projected or dataset.crs.linear_units.lower() not in ("metre", "meter"):
            raise ValueError("unrecognized radar projection")
        if dataset.transform.b != 0 or dataset.transform.d != 0:
            raise ValueError("rotated radar grid")
        if opera_time is not None:
            tags = dataset.tags()
            scan_time = datetime.strptime(tags["enddate"] + tags["endtime"], "%Y%m%d%H%M%S").replace(tzinfo=UTC)
            if (tags.get("prodname") != "OPERA CIRRUS maximum reflectivity composite"
                    or scan_time != opera_time or dataset.tags(1).get("undetect", "").lower() != "nan"
                    or dataset.nodata is None or not np.isfinite(dataset.nodata)
                    or dataset.nodata >= -100):
                raise ValueError("unexpected OPERA radar product, time or coverage encoding")
        x, y = transform("EPSG:4326", dataset.crs, [longitude], [latitude])
        row, col = dataset.index(x[0], y[0])
        radius_m = radius_km * 1000
        x_radius = ceil(radius_m / dataset.res[0])
        y_radius = ceil(radius_m / dataset.res[1])
        window = Window(col - x_radius, row - y_radius, 2 * x_radius + 1, 2 * y_radius + 1)
        nodata = dataset.nodata if dataset.nodata is not None else -9999
        pixels = dataset.read(1, window=window, boundless=True, fill_value=nodata, masked=True)
        raw = pixels.data
        observed = ~np.ma.getmaskarray(pixels) & (raw != nodata)
        values = raw * dataset.scales[0] + dataset.offsets[0]
        longitude_offset = (np.arange(values.shape[1]) - x_radius) * dataset.res[0]
        latitude_offset = (np.arange(values.shape[0]) - y_radius) * dataset.res[1]
        distance = np.hypot(longitude_offset[None, :], latitude_offset[:, None])
        circle = distance <= radius_m
        if opera_time is not None:
            # CIRRUS uses unmasked NaN for an observed pixel below the echo
            # detection threshold. The separate finite nodata value is a gap.
            echo = np.isfinite(values) & (values >= -100)
            valid = circle & observed & (echo | np.isnan(values))
            detected = valid & echo
        else:
            valid = circle & observed & np.isfinite(values) & (values >= 0)
            detected = valid & (values > 0)
        return {
            "site_covered": bool(valid[y_radius, x_radius]),
            "coverage_pct": float(100 * np.count_nonzero(valid) / np.count_nonzero(circle)),
            "nearest_rain_km": float(distance[detected].min() / 1000) if detected.any() else None,
        }


def dpc_frames(config, bedtime):
    latest = latest_radar("SRI")

    def sample(stamp):
        return {
            "time": datetime.fromtimestamp(stamp / 1000, UTC),
            **sample_image(radar_image(stamp), config["latitude"], config["longitude"], config["radar_radius_km"]),
        }

    if not bedtime:
        return [sample(latest)]
    with ThreadPoolExecutor(max_workers=2) as pool:
        current = pool.submit(sample, latest)
        earlier = pool.submit(sample, latest - 600_000)
        frames = [current.result()]
        try:
            frames.append(earlier.result())
        except FEED_ERRORS:
            pass
        return frames


def opera_frames(config, now):
    window = (now - timedelta(minutes=45), now)
    dates = "/".join(bound.strftime("%Y-%m-%dT%H:%MZ") for bound in window)
    query = urlencode({"datetime": dates, "f": "CoverageJSON", "standard_name": "DBZH", "format": "GeoTIFF"})
    response = get_json(f"{OPERA_API}?{query}")
    scans = {}
    for link in response["links"]:
        if link.get("rel") != "items" or "application=geotiff" not in link.get("type", ""):
            continue
        href = urlsplit(link["href"])
        name = re.fullmatch(r"OPERA@(\d{8}T\d{4})@0@DBZH\.tiff?", href.path.rsplit("/", 1)[-1])
        if href.scheme == "https" and href.hostname in OPERA_STORES and name:
            stamp = datetime.strptime(name[1], "%Y%m%dT%H%M").replace(tzinfo=UTC)
            scans[stamp] = link["href"]
    if not scans:
        raise ValueError("no OPERA reflectivity frames")

    context = ssl.create_default_context(cafile=certifi.where())
    frames = []
    for stamp in sorted(scans, reverse=True)[:2]:
        try:
            image = fetch(scans[stamp], limit=25_000_000, context=context)
            frame = sample_image(image, config["latitude"], config["longitude"],
                                 config["radar_radius_km"], opera_time=stamp)
        except FEED_ERRORS:
            if not frames:
                raise
            break
        frames.append({"time": stamp, **frame})
    return frames


def frame_age(frame, now):
    return (now - frame["time"]).total_seconds() / 60


def fresh(frame, now, config):
    return 0 <= frame_age(frame, now) <= config["radar_max_age_minutes"]


def sufficient_coverage(frame, now, config):
    return fresh(frame, now, config) and frame["site_covered"] and frame["coverage_pct"] >= 95


def radar_status(config, bedtime):
    result = {"dpc": [], "opera": [], "errors": {}}
    try:
        import_module("rasterio")
    except ImportError:
        result["errors"]["dpc"] = "install catania-skywatch[radar] to enable radar"
        return result
    try:
        result["dpc"] = dpc_frames(config, bedtime)
    except FEED_ERRORS as exc:
        result["errors"]["dpc"] = type(exc).__name__
    now = datetime.now(UTC)
    if bedtime and (not result["dpc"] or not sufficient_coverage(result["dpc"][0], now, config)):
        try:
            result["opera"] = opera_frames(config, now)
        except FEED_ERRORS as exc:
            result["errors"]["opera"] = type(exc).__name__
    return result

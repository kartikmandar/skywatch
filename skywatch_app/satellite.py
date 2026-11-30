"""Point time series from the KNMI Meteosat Third Generation cloud products."""

from datetime import UTC, datetime, timedelta
from math import isfinite, sqrt
from time import monotonic, sleep
from urllib.error import HTTPError
from urllib.parse import urlencode

from .sources import get_json

WMS = "https://anonymous.api.dataplatform.knmi.nl/wms/adaguc-server"
PRODUCT = "https://msgcpp.knmi.nl/product-description.html"
SOURCE = "KNMI MTG-CPP / EUMETSAT Meteosat (CC BY 4.0)"
MASK = "cloud_area_fraction"
HEIGHT = "height_at_cloud_top"
CADENCE = timedelta(minutes=20)
RECENT_CLOUDS = timedelta(minutes=90)
BATCH_SIZE = 12
HIGH_CLOUD_M = 6000
HIGH_SAMPLE_M = 9000
HIGH_MAX_M = 12000
WGS84_AXES = (6378137.0, 6378137.0, 6356752.314245)
# Meteosat Prime, at 0° longitude. Radius from Earth's centre in metres.
SATELLITE_XYZ = (42164160.0, 0.0, 0.0)


def scan_times(start, end):
    step = CADENCE.total_seconds()
    stamp = datetime.fromtimestamp(start.timestamp() // step * step, UTC)
    if stamp < start:
        stamp += CADENCE
    while stamp <= end:
        yield stamp
        stamp += CADENCE


def apparent_point(latitude, longitude, height):
    from rasterio.warp import transform

    # Trace the satellite-to-cloud ray down to the ellipsoid, where the
    # uncorrected product geolocates it. Return the map point to sample.
    xyz = transform("EPSG:4979", "EPSG:4978", [longitude], [latitude], [height])
    cloud = [component[0] for component in xyz]
    direction = [value - origin for value, origin in zip(cloud, SATELLITE_XYZ)]
    ray = [component / axis for component, axis in zip(direction, WGS84_AXES)]
    origin = [component / axis for component, axis in zip(SATELLITE_XYZ, WGS84_AXES)]
    a = sum(component * component for component in ray)
    b = 2 * sum(component * offset for component, offset in zip(ray, origin))
    c = sum(component * component for component in origin) - 1
    intercept = (-b - sqrt(b * b - 4 * a * c)) / (2 * a)
    x, y, z = [offset + intercept * component for offset, component in zip(SATELLITE_XYZ, direction)]
    lon, lat, _ = transform("EPSG:4978", "EPSG:4979", [x], [y], [z])
    return lat[0], lon[0]


def read_product(payload, requested):
    if not isinstance(payload, list):
        raise ValueError("unexpected KNMI WMS response")
    layers = {layer["layername"]: layer["data"] for layer in payload}
    if not {MASK, HEIGHT} <= layers.keys():
        raise ValueError("KNMI WMS cloud layers missing")
    samples = {}
    for stamp in requested:
        flag = layers[MASK].get(stamp)
        state = {"clear (0)": "clear", "cloudy (1)": "cloudy"}.get(flag)
        if state is None:
            continue
        raw_height = layers[HEIGHT].get(stamp)
        try:
            metres = float(raw_height)
        except (TypeError, ValueError):
            metres = None
        samples[stamp] = {
            "mask": state,
            "top_m": metres if state == "cloudy" and metres is not None and isfinite(metres) and metres >= 0 else None,
        }
    return samples


def point_series(latitude, longitude, stamps):
    bbox = f"{longitude - .005:.6f},{latitude - .005:.6f},{longitude + .005:.6f},{latitude + .005:.6f}"
    layers = f"{MASK},{HEIGHT}"
    query = urlencode({
        "dataset": "mtg_cpp_products", "SERVICE": "WMS", "VERSION": "1.1.1",
        "REQUEST": "GetFeatureInfo", "LAYERS": layers, "QUERY_LAYERS": layers,
        "SRS": "EPSG:4326", "BBOX": bbox, "WIDTH": 101, "HEIGHT": 101, "X": 50, "Y": 50,
        "STYLES": "", "TIME": ",".join(stamps), "FORMAT": "image/png",
        "INFO_FORMAT": "application/json", "FEATURE_COUNT": 1,
    })
    return read_product(get_json(f"{WMS}?{query}"), stamps)


def collect(start, end, config):
    stamps = [when.strftime("%Y-%m-%dT%H:%M:%SZ") for when in scan_times(start, end)]
    latitude, longitude = config["latitude"], config["longitude"]
    points = {"roof_pixel": (latitude, longitude)}
    errors = []
    if stamps:
        try:
            points["high_cloud_check"] = apparent_point(latitude, longitude, HIGH_SAMPLE_M)
        except (ImportError, ValueError, RuntimeError) as exc:
            errors.append({"point": "high_cloud_check", "error": type(exc).__name__})
    samples = {stamp: {"time": stamp} for stamp in stamps}
    last_request = None
    blocked = False
    for name, (lat, lon) in points.items():
        if blocked:
            break
        for first in range(0, len(stamps), BATCH_SIZE):
            batch = stamps[first:first + BATCH_SIZE]
            if last_request is not None:
                sleep(max(0, 1.1 - (monotonic() - last_request)))
            last_request = monotonic()
            try:
                for stamp, value in point_series(lat, lon, batch).items():
                    samples[stamp][name] = value
            except (OSError, KeyError, TypeError, ValueError) as exc:
                error = f"HTTP {exc.code}" if isinstance(exc, HTTPError) else type(exc).__name__
                errors.append({"point": name, "start": batch[0], "end": batch[-1], "error": error})
                if isinstance(exc, HTTPError) and exc.code in (401, 403, 429):
                    blocked = True
                    break
    return {
        "source": SOURCE, "cadence_minutes": CADENCE // timedelta(minutes=1),
        "points": points, "high_sample_m": HIGH_SAMPLE_M, "errors": errors,
        "samples": list(samples.values()),
    }


def samples_in(snapshot, start, end):
    for row in snapshot.get("satellite", {}).get("samples", []):
        stamp = datetime.fromisoformat(row["time"])
        if start <= stamp <= end:
            yield stamp, row


def high_cloud(row):
    value = row.get("high_cloud_check", {})
    top = value.get("top_m")
    return value.get("mask") == "cloudy" and top is not None and HIGH_CLOUD_M <= top <= HIGH_MAX_M


def high_cloud_usable(row):
    value = row.get("high_cloud_check", {})
    return value.get("mask") == "clear" or value.get("top_m") is not None


def recent_clouds(product, zone):
    source = f"[KNMI Meteosat cloud observations]({PRODUCT})"
    if product is None:
        return f"{source} · feed unavailable."
    rows = product["samples"]
    site = next((row for row in reversed(rows) if "roof_pixel" in row), None)
    shifted = next((row for row in reversed(rows) if high_cloud_usable(row)), None)
    notes = []
    if site:
        stamp = datetime.fromisoformat(site["time"]).astimezone(zone)
        notes.append(f"site pixel {site['roof_pixel']['mask']} at {stamp:%H:%M %Z}")
        gaps = sum(row["time"] > site["time"] for row in rows)
        if gaps:
            notes.append(f"{gaps} later requested site {'sample' if gaps == 1 else 'samples'} unavailable")
    else:
        notes.append(f"no usable site pixel in the last {RECENT_CLOUDS / timedelta(minutes=1):g} min")
    if shifted:
        stamp = datetime.fromisoformat(shifted["time"]).astimezone(zone)
        state = "6–12 km cloud top detected" if high_cloud(shifted) else "no 6–12 km cloud top detected"
        notes.append(f"{state} at {stamp:%H:%M %Z} in the height-adjusted check")
    return f"{source} · {' · '.join(notes)}."


def describe(snapshot, start, end, zone):
    if not snapshot.get("satellite"):
        return ""
    rows = list(samples_in(snapshot, start, end))
    expected = sum(1 for _ in scan_times(start, end))
    site = [row["roof_pixel"] for _, row in rows if "roof_pixel" in row]
    cloudy = sum(value["mask"] == "cloudy" for value in site)
    shifted = sum(high_cloud_usable(row) for _, row in rows)
    high = [when for when, row in rows if high_cloud(row)]
    source = f"[KNMI Meteosat cloud observations]({PRODUCT})"
    result = (f"{source} · {cloudy} cloudy at the site's map pixel in {len(site)}/{expected} usable "
              f"20 min samples. The height-adjusted check flagged 6–12 km cloud tops in {len(high)} samples, "
              f"with data for {shifted}/{expected}.")
    if high:
        result += f" First flag {high[0].astimezone(zone):%d %b %H:%M %Z}."
    if not site and not shifted:
        result = f"{source} · no usable satellite samples in this window."
    return result

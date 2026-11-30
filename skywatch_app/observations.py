"""Overnight comparisons with gauge-derived rainfall and airport METARs."""

import re
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from math import asin, cos, radians, sin, sqrt
from statistics import median
from urllib.parse import urlencode

from . import satellite
from .planning import HOUR, valid
from .sources import forecast_models, get_json, radar_image

METAR_API = "https://aviationweather.gov/api/data/metar"
METAR_DOCS = "https://aviationweather.gov/data/api/"
RECENT_AIRPORT = timedelta(hours=6)
DPC_DOCS = "https://dpc-radar.readthedocs.io/it/radar_v2/"
AIRPORT = "LICC"
AIRPORT_COORDINATES = (37.467, 15.064)
CUMULATION = 3 * HOUR
FEED_ERRORS = (ImportError, OSError, ValueError, TypeError, KeyError, IndexError, RuntimeError)
RAIN_CODE = re.compile(r"[+-]?(?:SH|TS|FZ)?(?:(?:RA|DZ|SN|SG|IC|PL|GR|GS|UP)){1,3}")
SKY_ORDER = ("FEW", "SCT", "BKN", "OVC", "VV")


def distance_km(latitude, longitude):
    airport_lat, airport_lon = map(radians, AIRPORT_COORDINATES)
    lat, lon = radians(latitude), radians(longitude)
    a = sin((lat - airport_lat) / 2) ** 2 + cos(lat) * cos(airport_lat) * sin((lon - airport_lon) / 2) ** 2
    return 6371 * 2 * asin(sqrt(min(a, 1)))


def metars(start, end):
    # Request a small buffer around the UTC observation window. Filter using
    # obsTime because the service's nominal reportTime can differ by ten minutes.
    until = end + HOUR
    query = urlencode({
        "ids": AIRPORT, "format": "json",
        "date": until.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "hours": min(48, (until - start) // HOUR + 2),
    })
    payload = get_json(f"{METAR_API}?{query}")
    if not isinstance(payload, list):
        raise ValueError("unexpected METAR response")
    reports = {}
    for row in payload:
        if row["icaoId"] == AIRPORT and start.timestamp() <= row["obsTime"] <= end.timestamp():
            reports.setdefault(row["obsTime"], row)
    return [reports[stamp] for stamp in sorted(reports)]


def report_tokens(row):
    return row["rawOb"].partition(" RMK ")[0].split()


def airport_rain(row):
    return any(RAIN_CODE.fullmatch(token) and ("RA" in token or "DZ" in token)
               for token in report_tokens(row))


def airport_sky(row):
    tokens = report_tokens(row)
    if "CAVOK" in tokens:
        return "CAVOK"
    if any(token.startswith("VV") and len(token) == 5 for token in tokens):
        return "VV"
    layers = {layer["cover"] for layer in row.get("clouds", [])}
    layers.update(token[:3] for token in tokens if re.fullmatch(r"(?:FEW|SCT|BKN|OVC)(?:\d{3}|///)(?:CB|TCU)?", token))
    for code in reversed(SKY_ORDER):
        if code in layers:
            return code
    if layers.intersection(("NSC", "NCD", "SKC", "CLR")) or any(code in tokens for code in ("NSC", "NCD", "SKC", "CLR")):
        return "no significant cloud reported"
    return "unknown"


def recent_airport(reports, latitude, longitude, zone):
    airport = f"[Fontanarossa {AIRPORT} METAR]({METAR_DOCS}) ({distance_km(latitude, longitude):.1f} km away)"
    if reports is None:
        return f"{airport} · feed unavailable."
    if not reports:
        return f"{airport} · no reports in the last {RECENT_AIRPORT / HOUR:g} h."
    latest = reports[-1]
    stamp = datetime.fromtimestamp(latest["obsTime"], zone)
    rain = "rain/drizzle reported" if airport_rain(latest) else "no rain/drizzle code"
    sky_code = airport_sky(latest)
    sky = {
        "FEW": "few clouds", "SCT": "scattered clouds", "BKN": "broken cloud",
        "OVC": "overcast", "VV": "sky obscured",
    }.get(sky_code, sky_code)
    result = f"{airport} · {stamp:%H:%M %Z}, {rain}, sky {sky}."
    last_wet = next((row for row in reversed(reports) if airport_rain(row)), None)
    if last_wet is None:
        return f"{result} No rain/drizzle codes in {len(reports)} reports over the last {RECENT_AIRPORT / HOUR:g} h."
    if last_wet is not latest:
        wet_stamp = datetime.fromtimestamp(last_wet["obsTime"], zone)
        result += f" Most recent rain/drizzle report at {wet_stamp:%H:%M %Z}."
    return result


def rain_ends(start, end):
    first_hour = start.replace(minute=0, second=0, microsecond=0)
    if first_hour < start:
        first_hour += HOUR
    last_hour = end.replace(minute=0, second=0, microsecond=0)
    stamp = first_hour + CUMULATION
    while stamp <= last_hour:
        yield stamp
        if stamp < last_hour < stamp + CUMULATION:
            yield last_hour
        stamp += CUMULATION


def grid_rain(image, latitude, longitude):
    import numpy as np
    from rasterio.io import MemoryFile
    from rasterio.warp import transform

    with MemoryFile(image) as memory, memory.open() as dataset:
        x, y = transform("EPSG:4326", dataset.crs, [longitude], [latitude])
        left, bottom, right, top = dataset.bounds
        if not (left <= x[0] < right and bottom < y[0] <= top):
            return None
        value, = next(dataset.sample([(x[0], y[0])], masked=True))
        if np.ma.is_masked(value) or not valid(float(value)) or value < 0:
            return None
        millimetres = float(value) * dataset.scales[0] + dataset.offsets[0]
        return millimetres if valid(millimetres) and millimetres >= 0 else None


def rain_block(end, config):
    block = {"start": end - CUMULATION, "end": end, "mm": None}
    try:
        data = radar_image(int(end.timestamp() * 1000), "CUM3",
                           expected_name=f"Merging_{end:%Y%m%d%H%M}_3h.tif")
        block["mm"] = grid_rain(data, config["latitude"], config["longitude"])
    except FEED_ERRORS as exc:
        block["error"] = type(exc).__name__
    return block


def collect(now, windows, config):
    start = min(start for start, _ in windows)
    end = max(end for _, end in windows)
    observed_until = min(end, now)
    sample_ends = sorted({stamp for left, right in windows for stamp in rain_ends(left, min(right, observed_until))})
    reports = []
    airport_error = None
    with ThreadPoolExecutor(max_workers=4) as pool:
        clouds = pool.submit(satellite.collect, start, observed_until, config)
        jobs = [pool.submit(rain_block, stamp, config) for stamp in sample_ends]
        if start < observed_until:
            try:
                reports = metars(start, observed_until)
            except FEED_ERRORS as exc:
                airport_error = type(exc).__name__
        rain = [job.result() for job in jobs]
    return {
        "collected_utc": now, "start": start, "end": end,
        "rain_source": "Radar-DPC CUM3 (CC BY-SA)", "rain_grid": rain,
        "airport": AIRPORT, "airport_distance_km": distance_km(config["latitude"], config["longitude"]),
        "metars": reports, "airport_error": airport_error, "satellite": clouds.result(),
    }


def rain_summary(rows, start, end):
    coverage = timedelta()
    covered_until = start
    wet = []
    for row in rows:
        left, right = (datetime.fromisoformat(row[key]) for key in ("start", "end"))
        if row["mm"] is None or left < start or right > end:
            continue
        coverage += right - max(left, covered_until)
        covered_until = right
        if row["mm"] > 0:
            wet.append((row["mm"], left, right))
    return coverage, max(wet, default=None)


def airport_conditions(snapshot, start, end, zone):
    reports = [row for row in snapshot["metars"] if start.timestamp() <= row["obsTime"] <= end.timestamp()]
    airport = f"[Fontanarossa {AIRPORT} METAR]({METAR_DOCS}) ({snapshot['airport_distance_km']:.1f} km away)"
    if not reports:
        return f"{airport} · no reports in the window"
    sky = Counter(map(airport_sky, reports))
    clouds = ", ".join(f"{count} {code}" for code, count in sky.items())
    rainy = [datetime.fromtimestamp(row["obsTime"], zone).strftime("%H:%M %Z") for row in reports if airport_rain(row)]
    rain = f"rain/drizzle reported at {', '.join(rainy)}" if rainy else "no rain/drizzle codes at the report times"
    return f"{airport} · {len(reports)} reports · {clouds} · {rain}"


def describe(snapshot, start, end, zone):
    coverage, peak = rain_summary(snapshot["rain_grid"], start, end)
    amount = f"{coverage.total_seconds() / 3600:g}/{(end - start).total_seconds() / 3600:.1f} h covered"
    if peak:
        mm, left, right = peak
        outcome = f"peak 3 h estimate {mm:.3g} mm ({left.astimezone(zone):%H:%M}–{right.astimezone(zone):%H:%M %Z})"
    elif coverage:
        outcome = "zero estimated in the sampled windows"
    else:
        outcome = "no usable grid data"

    metar = airport_conditions(snapshot, start, end, zone)
    return f"[Radar-DPC gauge grid]({DPC_DOCS}) · {outcome} · {amount}. {metar}."


def cloud_comparison(snapshot, run, start, end):
    flags = {}
    for row in snapshot["metars"]:
        stamp = row["obsTime"]
        sky = airport_sky(row)
        if not start.timestamp() <= stamp <= end.timestamp() or sky not in SKY_ORDER:
            continue
        hour = ((stamp + 1800) // 3600) * 3600
        if start.timestamp() <= hour <= end.timestamp():
            flags[hour] = flags.get(hour, False) or sky in ("BKN", "OVC", "VV")
    expected_clear, observed_cloudy, limit = compare_cloud_flags(run, flags, "total")
    if expected_clear:
        return (f"Airport reported broken/overcast/obscured sky in {observed_cloudy}/{expected_clear} matched hours "
                f"when the forecast median total cloud was ≤{limit:g}%.")
    return ""


def compare_cloud_flags(run, flags, layer):
    forecast = run.get("data", {}).get("models", {})
    minimum_models = run["config"]["cloud_agreement_min_models"]
    limit = run["config"]["cloud_limits_pct"][layer]
    field = "cloud_cover" if layer == "total" else f"cloud_cover_{layer}"
    times = {stamp: index for index, stamp in enumerate(forecast.get("time", []))}
    model_clouds = [forecast.get(f"{field}_{model}", []) for model in forecast_models(run["config"])]
    expected_clear = observed_cloudy = 0
    for hour, detected in flags.items():
        if hour not in times:
            continue
        index = times[hour]
        values = [data[index] for data in model_clouds if index < len(data) and valid(data[index])]
        if len(values) >= minimum_models and median(values) <= limit:
            expected_clear += 1
            observed_cloudy += detected
    return expected_clear, observed_cloudy, limit


def satellite_comparison(snapshot, run, start, end):
    flags = {}
    for stamp, row in satellite.samples_in(snapshot, start, end):
        if not satellite.high_cloud_usable(row):
            continue
        hour = ((int(stamp.timestamp()) + 1800) // 3600) * 3600
        if start.timestamp() <= hour <= end.timestamp():
            flags[hour] = flags.get(hour, False) or satellite.high_cloud(row)
    expected_clear, observed_cloudy, limit = compare_cloud_flags(run, flags, "high")
    if expected_clear:
        return (f"The satellite flagged high cloud in {observed_cloudy}/{expected_clear} matched hours "
                f"when the forecast median high cloud was ≤{limit:g}%.")
    return ""

"""Optional directional cloud and sky-quality forecasts for the observing report."""

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from http.client import HTTPException
from itertools import batched
from math import atan2, cos, degrees, hypot, radians, sin, sqrt
from pathlib import Path
from statistics import median
from urllib.error import HTTPError
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

from . import history, imaging, planning, sources

EARTH_RADIUS_KM = 6371.0
LAYERS = {"low": 1.5, "mid": 4.0, "high": 10.5}
MIN_SIGHTLINE_ALTITUDE = 10
MAX_DIRECTIONAL_HOURS = 24
POINTS_PER_REQUEST = 16
CACHE_TTL = timedelta(minutes=30)
ADVISORY_TIMEOUT = 5
ASTRO_API = "https://www.7timer.info/bin/api.pl"
CAMS_API = "https://air-quality-api.open-meteo.com/v1/air-quality"
SEEING_BANDS = ("<0.5", "0.5–0.75", "0.75–1", "1–1.25", "1.25–1.5", "1.5–2", "2–2.5", ">2.5")
EXTINCTION_BANDS = ("<0.3", "0.3–0.4", "0.4–0.5", "0.5–0.6", "0.6–0.7", "0.7–0.85", "0.85–1", ">1")
FEED_ERRORS = (OSError, ValueError, TypeError, KeyError, IndexError, OverflowError, HTTPException)


def observer_elevation(config):
    elevation = config.get("observer_elevation_m", 0)
    if not planning.valid(elevation) or not -500 <= elevation <= 10000:
        raise ValueError("observer_elevation_m must be between −500 and 10,000 metres above sea level")
    return elevation


def layer_crossing(latitude, longitude, observer_elevation_m, azimuth, altitude, layer_km):
    """Return latitude, longitude and ground distance to a nominal cloud layer."""
    origin = EARTH_RADIUS_KM + observer_elevation_m / 1000
    shell = EARTH_RADIUS_KM + layer_km
    if shell <= origin:
        return None
    if altitude == 90:
        return latitude, longitude, 0.0
    elevation = radians(altitude)
    radial = origin * sin(elevation)
    difference = (shell - origin) * (shell + origin)
    ray_length = difference / (sqrt(difference + radial * radial) + radial)
    angle = atan2(ray_length * cos(elevation), origin + ray_length * sin(elevation))
    bearing = radians(azimuth)
    start_latitude = radians(latitude)
    along_meridian = cos(start_latitude) * cos(angle) - sin(start_latitude) * sin(angle) * cos(bearing)
    east = sin(angle) * sin(bearing)
    north = sin(start_latitude) * cos(angle) + cos(start_latitude) * sin(angle) * cos(bearing)
    end_latitude = atan2(north, hypot(along_meridian, east))
    end_longitude = (longitude + degrees(atan2(east, along_meridian)) + 180) % 360 - 180
    return degrees(end_latitude), end_longitude, EARTH_RADIUS_KM * angle


def cached_json(url, now, cache_dir, parse):
    """Reuse a private, recent response; do not cache payloads the parser rejects."""
    path = None if cache_dir is None else Path(cache_dir) / (sha256(url.encode()).hexdigest() + ".json")
    if path is not None:
        try:
            cached = history.read_json(path)
            fetched = datetime.fromisoformat(cached["requested_utc"])
            if timedelta() <= now - fetched <= CACHE_TTL:
                return parse(cached["payload"]), {"requested_utc": fetched.isoformat(), "cached": True}
        except FEED_ERRORS:
            pass
    payload = sources.get_json(url, timeout=ADVISORY_TIMEOUT)
    result = parse(payload)
    if path is not None:
        try:
            path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            history.write_json(path, {"requested_utc": now.isoformat(), "payload": payload})
        except OSError:
            pass
    return result, {"requested_utc": now.isoformat(), "cached": False}


def error_name(exc):
    return f"HTTP {exc.code}" if isinstance(exc, HTTPError) else type(exc).__name__


def hourly_rows(payload):
    if not isinstance(payload, dict) or not isinstance(payload.get("hourly"), dict):
        raise ValueError("missing hourly forecast")
    hours = payload["hourly"]
    stamps = hours.get("time")
    if not isinstance(stamps, list) or not stamps or not all(type(stamp) is int for stamp in stamps):
        raise ValueError("invalid hourly timestamps")
    return hours


def directional_batch(points, config, exposure, now, cache_dir):
    query = sources.forecast_query(
        config, exposure, latitude=",".join(str(lat) for lat, _ in points),
        longitude=",".join(str(lon) for _, lon in points), cell_selection="nearest",
        elevation=",".join("nan" for _ in points), models=",".join(sources.forecast_models(config)),
        hourly=",".join(planning.CLOUD_FIELDS[layer] for layer in LAYERS),
    )

    def parse(payload):
        rows = [payload] if isinstance(payload, dict) else payload
        if not isinstance(rows, list) or len(rows) != len(points):
            raise ValueError("unexpected number of coordinate forecasts")
        # A missing hourly series at one coordinate should not discard its neighbours.
        forecasts = {point: row for point, row in zip(points, rows)
                     if isinstance(row, dict) and isinstance(row.get("hourly"), dict)}
        if not forecasts:
            raise ValueError("no hourly coordinate forecasts")
        return forecasts

    return cached_json(f"{sources.FORECAST_API}?{query}", now, cache_dir, parse)


def layer_values(hourly, layer, stamp, models):
    times = hourly.get("time") if isinstance(hourly, dict) else None
    if not isinstance(times, list) or stamp not in times:
        return {}
    index = times.index(stamp)
    field = planning.CLOUD_FIELDS[layer]
    samples = {model: planning.at(hourly.get(f"{field}_{model}"), index) for model in models}
    if len(models) == 1:
        model, = models
        if samples[model] is None:
            samples[model] = planning.at(hourly.get(field), index)
    return {model: value for model, value in samples.items() if planning.valid(value) and 0 <= value <= 100}


def directional_hours(start, stop):
    first = start.replace(minute=0, second=0, microsecond=0)
    if first < start:
        first += planning.HOUR
    for offset in range(MAX_DIRECTIONAL_HOURS):
        when = first + offset * planning.HOUR
        if when > stop:
            break
        yield when


def directional_cloud(config, target, exposure, now, overhead, cache_dir, *, night=None):
    elevation = observer_elevation(config)
    if night is None:
        night, _ = planning.exposure_window(now, config, bedtime=True)
    darkness = planning.astronomical_night(night, config)
    models = sources.forecast_models(config)
    result = {
        "target": target.code, "target_name": target.name, "requested_utc": now.isoformat(),
        "source": "Open-Meteo model cloud-layer fractions", "observer_elevation_m": elevation,
        "layer_altitudes_km_asl": LAYERS, "model_count": len(models), "rows": [], "errors": [],
    }
    if darkness is None:
        return result | {"reason": "No astronomical darkness during this observing night."}

    skyline = imaging.skyline_samples(config)
    ceiling = imaging.skyline_samples(config, key="skyline_ceiling")
    margin = config.get("skyline_margin_deg", 0)
    floor = max(MIN_SIGHTLINE_ALTITUDE, config["target_min_altitude_deg"])
    site = planning.observer(config)
    site.elevation = elevation
    body = target.body()
    start, stop = max(exposure[0], darkness.start), min(exposure[1], darkness.end)
    points = {}
    for when in directional_hours(start, stop):
        site.date = when
        body.compute(site)
        altitude, azimuth = degrees(body.alt), degrees(body.az)
        if not imaging.altitude_visible(azimuth, altitude, floor=floor,
                                        skyline=skyline, ceiling=ceiling, margin=margin):
            continue
        row = {"valid_utc": when.isoformat(), "altitude_deg": altitude, "azimuth_deg": azimuth, "layers": {}}
        for layer, height in LAYERS.items():
            crossing = layer_crossing(config["latitude"], config["longitude"], elevation, azimuth, altitude, height)
            if crossing is None:
                row["layers"][layer] = {"status": "layer_below_observer", "models": {}}
                continue
            latitude, longitude, distance = crossing
            point = (round(latitude, 3), round(longitude, 3))
            entry = {"requested_point": point, "ground_distance_km": distance}
            row["layers"][layer] = entry
            points.setdefault(point, []).append((when, layer, entry))
        result["rows"].append(row)

    if points:
        with ThreadPoolExecutor(max_workers=4) as pool:
            jobs = [(batch, pool.submit(directional_batch, batch, config, exposure, now, cache_dir))
                    for batch in batched(points, POINTS_PER_REQUEST)]
            for batch, job in jobs:
                try:
                    forecasts, retrieval = job.result()
                except FEED_ERRORS as exc:
                    forecasts, retrieval = {}, {}
                    result["errors"].append(error_name(exc))
                for point in batch:
                    forecast = forecasts.get(point, {})
                    for when, layer, entry in points[point]:
                        ts = int(when.timestamp())
                        samples = layer_values(forecast.get("hourly", {}), layer, ts, models)
                        if samples:
                            entry.update(status="directional", models=samples, **retrieval)
                            if planning.valid(forecast.get("latitude")) and planning.valid(forecast.get("longitude")):
                                entry["returned_grid_point"] = [forecast["latitude"], forecast["longitude"]]
                        else:
                            samples = layer_values(overhead, layer, ts, models)
                            entry.update(status="overhead" if samples else "unknown", models=samples)

    if not result["rows"]:
        result["reason"] = "No hourly forecast timestamps with the target within the skyline and altitude limits."
    return result


def astro_rows(payload, exposure):
    if not isinstance(payload, dict) or payload.get("product") != "astro" or not isinstance(payload.get("dataseries"), list):
        raise ValueError("invalid 7Timer ASTRO forecast")
    init = datetime.strptime(payload["init"], "%Y%m%d%H").replace(tzinfo=UTC)
    rows = []
    for sample in payload["dataseries"]:
        if not isinstance(sample, dict):
            continue
        lead = sample.get("timepoint")
        if type(lead) is not int or not 0 <= lead <= 72:
            continue
        when = init + timedelta(hours=lead)
        if not exposure[0] <= when <= exposure[1]:
            continue
        row = {"valid_utc": when.isoformat()}
        for key, name, bands in (("seeing", "seeing_arcsec", SEEING_BANDS),
                                 ("transparency", "extinction_mag_per_airmass", EXTINCTION_BANDS)):
            level = sample.get(key)
            if type(level) is int and 1 <= level <= len(bands):
                row[name] = bands[level - 1]
                row[f"{key}_level"] = level
        if len(row) > 1:
            rows.append(row)
    return {"init_utc": init.isoformat(), "rows": rows}


def aerosol_rows(payload, exposure):
    hours = hourly_rows(payload)
    values = hours.get("aerosol_optical_depth", [])
    rows = []
    for index, stamp in enumerate(hours["time"]):
        when = datetime.fromtimestamp(stamp, UTC)
        value = planning.at(values, index)
        if exposure[0] <= when <= exposure[1] and planning.valid(value) and value >= 0:
            rows.append({"valid_utc": when.isoformat(), "aod_550nm": value})
    return {"rows": rows}


def sky_quality(config, exposure, now, cache_dir):
    coordinates = {"lat": config["latitude"], "lon": config["longitude"]}
    astro_query = urlencode({**coordinates, "product": "astro", "output": "json"})
    cams_query = sources.forecast_query(config, exposure, hourly="aerosol_optical_depth", domains="auto")
    result = {}

    def load(url, parse, source):
        try:
            series, retrieval = cached_json(url, now, cache_dir, parse)
        except FEED_ERRORS as exc:
            return {"source": source, "rows": [], "error": error_name(exc)}
        return {"source": source, **series, **retrieval}

    with ThreadPoolExecutor(max_workers=2) as pool:
        jobs = {
            "7timer": pool.submit(load, f"{ASTRO_API}?{astro_query}",
                                  lambda payload: astro_rows(payload, exposure), "7Timer! ASTRO"),
            "cams": pool.submit(load, f"{CAMS_API}?{cams_query}",
                                lambda payload: aerosol_rows(payload, exposure), "CAMS via Open-Meteo"),
        }
        for key, job in jobs.items():
            result[key] = job.result()
    return result


def local_time(stamp, zone):
    if isinstance(zone, str):
        zone = ZoneInfo(zone)
    return datetime.fromisoformat(stamp).astimezone(zone).strftime("%d %b %H:%M %Z")


def directional_lines(result, zone):
    lines = ["", f"### Directional cloud advisory · {result['target']} {result['target_name']}", "",
             "The estimated sightline crosses nominal low, mid and high layers at 1.5, 4 and 10.5 km above sea level. "
             "Values are model cloud fractions around those points. [Open-Meteo](https://open-meteo.com/en/docs)"]
    if not result["rows"]:
        return lines + ["", result["reason"], ""]

    def cell(entry):
        values = list(entry["models"].values())
        if not values:
            return "layer below observer" if entry["status"] == "layer_below_observer" else "unknown"
        detail = f"{median(values):.0f}% ({min(values):.0f}–{max(values):.0f}%, {len(values)}/{result['model_count']} models)"
        if entry["status"] == "overhead":
            return f"{detail}, overhead fallback"
        return f"{detail}, {entry['ground_distance_km']:.1f} km"

    lines += ["", "| Valid time | Target altitude | Low | Mid | High |",
              "| --- | ---: | --- | --- | --- |"]
    for row in result["rows"]:
        entries = " | ".join(cell(row["layers"][layer]) for layer in LAYERS)
        lines.append(f"| {local_time(row['valid_utc'], zone)} | {row['altitude_deg']:.0f}° | {entries} |")
    if result["errors"]:
        lines += ["", "Directional requests unavailable in part. " + ", ".join(sorted(set(result["errors"]))) + "."]
    return lines + [""]


def quality_lines(result, zone):
    lines = ["", "### Seeing, transparency and aerosol advisories", "",
             "Seeing and atmospheric extinction are [7Timer! ASTRO](https://www.7timer.info/doc.php) forecast bins. "
             "Aerosol optical depth is the dimensionless 550 nm column value from "
             "[CAMS via Open-Meteo](https://open-meteo.com/en/docs/air-quality-api). "
             "These indicators are separate from rain checks and official ash notices.", ""]
    for series in result.values():
        if not series["rows"]:
            suffix = series.get("error", "no forecast values within the exposure window")
            lines.append(f"- {series['source']} unavailable · {suffix}.")
    rows = {}
    for series in result.values():
        for row in series["rows"]:
            rows.setdefault(row["valid_utc"], {}).update(row)
    if rows:
        lines += ["", "| Valid time | Seeing (arcsec) | Extinction (mag per airmass) | Aerosol optical depth (550 nm) |",
                  "| --- | --- | --- | ---: |"]
        for stamp, row in sorted(rows.items()):
            aod = f"{row['aod_550nm']:.2f}" if "aod_550nm" in row else "unknown"
            lines.append(f"| {local_time(stamp, zone)} | {row.get('seeing_arcsec', 'unknown')} | "
                         f"{row.get('extinction_mag_per_airmass', 'unknown')} | {aod} |")
    return lines + [""]

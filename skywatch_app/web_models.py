"""Compare a saved cloud forecast with additional operational models on request."""

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from statistics import median

from . import advisories, planning, sources, target_detail
from .web_store import known_path


LOOKAHEAD = timedelta(hours=24)
MODELS = {
    "gem_global": {
        "label": "GEM Global", "centre": "Canadian Meteorological Centre",
        "docs_url": "https://open-meteo.com/en/docs/gem-api", "grid_km": 15,
        "method": "Native total cloud at three-hour steps is interpolated hourly. Open-Meteo estimates the cloud layers from pressure-level humidity.",
    },
    "meteofrance_arpege_world025": {
        "label": "ARPEGE World", "centre": "Météo-France",
        "docs_url": "https://open-meteo.com/en/docs/meteofrance-api", "grid_km": 25,
        "method": "ARPEGE cloud fractions are available hourly at shorter leads. Open-Meteo may interpolate later forecast steps.",
    },
}
EMPTY_CLOUDS = dict.fromkeys(planning.CLOUD_FIELDS)


def _percentage(value):
    return value if planning.valid(value) and 0 <= value <= 100 else None


def _timestamp(value):
    try:
        when = datetime.fromisoformat(value)
        if when.utcoffset() is not None:
            return int(when.timestamp()) if when.microsecond == 0 else None
    except (TypeError, ValueError, OverflowError, OSError):
        pass
    return None


def _baseline(snapshot, config, times):
    assessment = snapshot.get("assessment")
    assessment = assessment if isinstance(assessment, dict) else {}
    labels = assessment.get("weather_models")
    if not isinstance(labels, dict) or not labels:
        try:
            labels = {key: label for key, (label, _) in sources.forecast_models(config).items()}
        except ValueError:
            labels = {}
    saved = {}
    hours = assessment.get("hourly")
    for row in hours if isinstance(hours, list) else ():
        if isinstance(row, dict) and isinstance(row.get("clouds"), dict):
            stamp = _timestamp(row.get("end"))
            saved[stamp] = {layer: _percentage(row["clouds"].get(layer)) for layer in planning.CLOUD_FIELDS}

    data = snapshot.get("data")
    raw = data.get("models") if isinstance(data, dict) else None
    raw = raw if isinstance(raw, dict) else {}
    stamps = raw.get("time")
    positions = {stamp: index for index, stamp in enumerate(stamps) if type(stamp) is int} if isinstance(stamps, list) else {}
    for stamp in times:
        if stamp not in saved and stamp in positions:
            layers = {}
            for layer, field in planning.CLOUD_FIELDS.items():
                values = (_percentage(planning.at(raw.get(f"{field}_{model}"), positions[stamp])) for model in labels)
                samples = [value for value in values if value is not None]
                layers[layer] = median(samples) if samples else None
            saved[stamp] = layers
    return labels, {stamp: saved.get(stamp, EMPTY_CLOUDS.copy()) for stamp in times}


def _parse_forecast(payload):
    hourly = advisories.hourly_rows(payload)
    units = payload.get("hourly_units")
    if not isinstance(units, dict) or units.get("time") != "unixtime" or payload.get("utc_offset_seconds") != 0:
        raise ValueError("unexpected forecast clock or units")
    if len(set(hourly["time"])) != len(hourly["time"]):
        raise ValueError("duplicate forecast timestamps")
    rows = {
        stamp: {layer: _percentage(planning.at(hourly.get(field), index)) if units.get(field) == "%" else None
                for layer, field in planning.CLOUD_FIELDS.items()}
        for index, stamp in enumerate(hourly["time"])
    }
    lat, lon = payload.get("latitude"), payload.get("longitude")
    grid_point = [lat, lon] if planning.valid(lat) and planning.valid(lon) and -90 <= lat <= 90 and -180 <= lon <= 180 else None
    return rows, grid_point


def _fetch(model, config, window, now, cache):
    query = sources.forecast_query(config, (window.start, window.end), models=model,
                                   hourly=",".join(planning.CLOUD_FIELDS.values()))
    try:
        (rows, grid_point), retrieval = advisories.cached_json(f"{sources.FORECAST_API}?{query}", now, cache, _parse_forecast)
    except advisories.FEED_ERRORS as exc:
        return {"error": advisories.error_name(exc)}, {}
    return {"grid_point": grid_point, **retrieval}, rows


def _coverage(rows):
    covered = sum(any(value is not None for value in row.values()) for row in rows)
    complete = sum(all(value is not None for value in row.values()) for row in rows)
    status = "available" if rows and complete == len(rows) else "partial" if covered else "no_data"
    return {"status": status, "expected_hours": len(rows), "covered_hours": covered, "complete_hours": complete}


def _comparison(snapshot, config, window, feeds):
    times = {int(hour.timestamp()): hour.isoformat() for hour in advisories.directional_hours(window.start, window.end)}
    labels, baseline = _baseline(snapshot, config, times)
    comparisons = {}
    summaries = []
    for key, details in MODELS.items():
        metadata, raw = feeds.get(key, ({}, {}))
        selected = {stamp: raw.get(stamp, EMPTY_CLOUDS.copy()) for stamp in times}
        coverage = _coverage(list(selected.values()))
        if "error" in metadata or key not in feeds:
            coverage["status"] = "unavailable" if "error" in metadata else "not_requested"
        matched = sum(any(row[layer] is not None and baseline[stamp][layer] is not None for layer in row)
                      for stamp, row in selected.items())
        summaries.append({"id": key, **details, "delivery": "Open-Meteo", "requested_utc": None,
                          "cached": None, "grid_point": None, **metadata, **coverage, "matched_hours": matched})
        comparisons[key] = selected
    return {
        "window_utc": [window.start.isoformat(), window.end.isoformat()],
        "baseline": {"origin": "saved", "models": labels, **_coverage(list(baseline.values()))},
        "models": summaries,
        "rows": [{"valid_utc": label, "baseline": baseline[stamp],
                  "models": {key: values[stamp] for key, values in comparisons.items()}} for stamp, label in times.items()],
    }


def describe(snapshot, archive, *, now=None):
    """Keep the issued forecast fixed and compare available future cloud samples."""
    current_time = datetime.now(UTC) if now is None else now.astimezone(UTC)
    result = {
        "status": "unsupported", "detail": None, "window_utc": None, "requested_utc": None,
        "forecast_generated_utc": snapshot.get("generated_utc"), "baseline": None, "models": [], "rows": [],
    }
    try:
        window = target_detail.archived_pair(snapshot.get("exposure"))
    except (TypeError, ValueError, OverflowError):
        return result | {"detail": "This report does not contain a usable saved exposure window."}
    config = snapshot.get("config")
    config = config if isinstance(config, dict) else {}
    lat, lon = config.get("latitude"), config.get("longitude")
    if snapshot.get("synthetic"):
        detail = "This sample uses synthetic weather. Live comparisons require a completed site forecast."
    elif window.end <= current_time:
        result["status"] = "expired"
        detail = "This exposure has ended. The table shows only the saved forecast."
    elif window.start >= current_time + LOOKAHEAD:
        detail = "The saved exposure begins outside the 24-hour comparison horizon."
    elif not planning.valid(lat) or not planning.valid(lon) or not -90 <= lat <= 90 or not -180 <= lon <= 180:
        detail = "This report has no usable observing site coordinates."
    else:
        detail = None
    if detail is not None:
        return result | {"detail": detail} | _comparison(snapshot, config, window, {})

    window = planning.Interval(max(window.start, current_time), min(window.end, current_time + LOOKAHEAD))
    if next(advisories.directional_hours(window.start, window.end), None) is None:
        return result | {"status": "unavailable", "detail": "No hourly cloud samples remain in this window."} | _comparison(snapshot, config, window, {})
    try:
        cache = known_path(Path(archive) / "advisory-cache", "advisory-cache")
    except KeyError:
        cache = None
    with ThreadPoolExecutor(max_workers=len(MODELS)) as pool:
        jobs = {model: pool.submit(_fetch, model, config, window, current_time, cache) for model in MODELS}
        feeds = {model: job.result() for model, job in jobs.items()}
    comparison = _comparison(snapshot, config, window, feeds)
    if not any(model["covered_hours"] for model in comparison["models"]):
        status, detail = "unavailable", "Neither comparison model returned usable cloud values."
    elif comparison["baseline"]["status"] != "available" or any(model["status"] != "available" for model in comparison["models"]):
        status, detail = "partial", "Some model values are unavailable at the matching times."
    else:
        status, detail = "available", None
    return result | comparison | {"status": status, "detail": detail, "requested_utc": current_time.isoformat()}

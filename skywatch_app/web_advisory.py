"""Read or request optional weather evidence for one completed report."""

from datetime import UTC, date, datetime, timedelta
from pathlib import Path

from . import advisories, planning, target_detail
from .web_store import known_path


LOOKAHEAD = timedelta(hours=advisories.MAX_DIRECTIONAL_HOURS)
QUALITY_FIELDS = {
    "7timer": ("7Timer! ASTRO", ("seeing_arcsec", "extinction_mag_per_airmass")),
    "cams": ("CAMS via Open-Meteo", ("aod_550nm",)),
}


def _saved_target(snapshot, index):
    assessment = snapshot.get("assessment")
    rows = assessment.get("target_windows") if isinstance(assessment, dict) else None
    if type(index) is not int or not isinstance(rows, list) or not 0 <= index < len(rows):
        raise KeyError(index)
    row = rows[index]
    if not isinstance(row, dict) or not isinstance(row.get("target"), str):
        raise KeyError(index)
    return row


def _window(snapshot, target_row):
    exposure = target_detail.archived_pair(snapshot.get("exposure"))
    if target_row is None:
        return exposure
    target = target_detail.saved_interval(target_row)
    start, end = max(exposure.start, target.start), min(exposure.end, target.end)
    if start >= end:
        raise ValueError("The target window does not overlap this exposure.")
    return planning.Interval(start, end)


def _window_rows(result, window):
    rows = result.get("rows")
    if not isinstance(rows, (list, tuple)):
        return
    for row in rows:
        try:
            valid = datetime.fromisoformat(row["valid_utc"])
            if valid.utcoffset() is not None and window.start <= valid <= window.end:
                yield row
        except (KeyError, TypeError, ValueError, OverflowError):
            continue


def _quality_payload(result, window):
    series = {}
    complete = True
    for key, (label, fields) in QUALITY_FIELDS.items():
        data = result.get(key)
        data = data if isinstance(data, dict) else {}
        rows = list(_window_rows(data, window))
        available = [field for field in fields if any(row.get(field) is not None for row in rows)]
        complete = complete and len(available) == len(fields)
        status = "available" if available else "unavailable" if data.get("error") else "no_data"
        series[key] = {"source": label, **data, "rows": rows, "status": status, "available_fields": available}
    if complete:
        return {"series": series, "status": "available", "detail": None}
    if any(data["available_fields"] for data in series.values()):
        return {"series": series, "status": "partial", "detail": "Some observing conditions are unavailable."}
    return {"series": series, "status": "unavailable", "detail": "No sky-quality forecasts cover this window."}


def _directional_payload(result, window):
    rows = list(_window_rows(result, window))
    layers = [entry for row in rows if isinstance(row.get("layers"), dict) for entry in row["layers"].values()
              if isinstance(entry, dict) and entry.get("status") != "layer_below_observer"]
    payload = {"directional": {**result, "rows": rows}}
    if not any(entry.get("models") for entry in layers):
        detail = result.get("reason") or "No directional or saved overhead cloud values cover this window."
        return payload | {"status": "unavailable", "detail": detail}
    model_count = result.get("model_count")
    if (result.get("errors") or type(model_count) is not int or any(entry.get("status") != "directional" or
            not isinstance(entry.get("models"), dict) or len(entry["models"]) < model_count for entry in layers)):
        detail = "Some directional values are missing. Overhead fallback uses the saved forecast for this report."
        return payload | {"status": "partial", "detail": detail}
    return payload | {"status": "available", "detail": None}


def describe(snapshot, archive, *, now=None, target_index=None):
    """Return saved evidence, or fetch only the remaining time on explicit request."""
    current_time = datetime.now(UTC) if now is None else now.astimezone(UTC)
    kind = "sky_quality" if target_index is None else "directional_cloud"
    target_row = None if target_index is None else _saved_target(snapshot, target_index)
    result = {
        "kind": kind, "status": "unsupported", "origin": None, "window_utc": None,
        "forecast_generated_utc": snapshot.get("generated_utc"), "requested_utc": None, "detail": None,
    }
    try:
        window = _window(snapshot, target_row)
        night = date.fromisoformat(snapshot["night"])
    except (KeyError, ValueError, TypeError, OverflowError):
        return result | {"detail": "This report does not contain a usable archived window."}
    result["window_utc"] = [window.start.isoformat(), window.end.isoformat()]

    saved_data = snapshot.get("advisory")
    stored = saved_data.get(kind) if isinstance(saved_data, dict) else None
    render = _quality_payload if target_row is None else _directional_payload
    if isinstance(stored, dict) and (target_row is None or stored.get("target") == target_row["target"]):
        return result | {"origin": "saved"} | render(stored, window)
    if snapshot.get("synthetic"):
        return result | {"detail": "Live advisories are unavailable for a synthetic report."}
    if window.end <= current_time:
        return result | {"status": "expired", "detail": "This window has ended and has no saved advisory."}
    if window.start >= current_time + LOOKAHEAD:
        return result | {"detail": "The saved window starts outside the 24-hour advisory horizon."}

    config = snapshot.get("config")
    lat, lon = (config.get("latitude"), config.get("longitude")) if isinstance(config, dict) else (None, None)
    if not planning.valid(lat) or not planning.valid(lon) or not -90 <= lat <= 90 or not -180 <= lon <= 180:
        return result | {"detail": "This report has no usable observing site coordinates."}
    target = None
    if target_row is not None:
        target = target_detail.saved_target(target_row, snapshot.get("coordinates"))
        if target is None or not planning.valid(config.get("target_min_altitude_deg")):
            return result | {"detail": "This report has no usable target geometry for a directional forecast."}

    start, end = max(current_time, window.start), min(current_time + LOOKAHEAD, window.end)
    if next(advisories.directional_hours(start, end), None) is None:
        return result | {"status": "unavailable", "detail": "No hourly forecast timestamps remain in this window."}
    window = planning.Interval(start, end)
    try:
        cache = known_path(Path(archive) / "advisory-cache", "advisory-cache")
    except KeyError:
        cache = None
    result |= {"origin": "current", "window_utc": [start.isoformat(), end.isoformat()],
               "requested_utc": current_time.isoformat()}
    try:
        if target is None:
            requested = advisories.sky_quality(config, (start, end), current_time, cache)
        else:
            data = snapshot.get("data")
            overhead = data.get("models") if isinstance(data, dict) else None
            requested = advisories.directional_cloud(config, target, (start, end), current_time,
                                                     overhead if isinstance(overhead, dict) else {}, cache, night=night)
    except advisories.FEED_ERRORS:
        return result | {"status": "unavailable", "detail": "The advisory could not be calculated from this report."}
    return result | render(requested, window)

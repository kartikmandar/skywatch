"""Site-local morning weather collection and firsthand review."""

import os
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

from . import history, planning, service, sources
from .web_store import known_path

MAX_NOTE_LENGTH = 2000


def utc_time(value):
    if isinstance(value, str):
        value = datetime.fromisoformat(value)
    if not isinstance(value, datetime) or value.utcoffset() is None:
        raise ValueError("expected a timestamp with a time zone")
    return value.astimezone(UTC)


def observing_date(value, now, zone):
    today = now.astimezone(zone).date()
    if value is None:
        return today - timedelta(days=1)
    if isinstance(value, str):
        try:
            night = date.fromisoformat(value)
        except ValueError as exc:
            raise ValueError("night must use YYYY-MM-DD") from exc
        if night.isoformat() != value:
            raise ValueError("night must use YYYY-MM-DD")
    elif type(value) is date:
        night = value
    else:
        raise ValueError("night must use YYYY-MM-DD")
    if night > today:
        raise ValueError("night must be today or earlier in the site's time zone")
    return night


def site_context(store, site_id, night, now):
    config = service.validate_profile(store.profile(site_id))
    archive = store.archive(site_id)
    zone = ZoneInfo(config["timezone"])
    now = service.utc_now() if now is None else utc_time(now)
    return config, archive, zone, observing_date(night, now, zone), now


def nearby_paths(archive, night):
    directory = known_path(archive / "nearby", str(night))
    return sorted(directory.glob(f"{night}_*.json"))


def checked_archive(archive, night, *, include_nearby=False, include_observations=False):
    """Keep the CLI readers confined to this site's regular archive files."""
    for path in archive.glob(f"{night}_*.json"):
        known_path(path, path.name)
        known_path(path.with_suffix(".md"), path.name)
        if not path.is_file():
            raise KeyError(path.name)
    for name, enabled in (("nearby", include_nearby), ("observations", include_observations)):
        if not enabled:
            continue
        directory = known_path(archive / name, str(night))
        for path in directory.glob(f"{night}_*.json"):
            if not known_path(path, path.name).is_file():
                raise KeyError(path.name)


def usable_nearby(snapshot):
    for row in snapshot.get("rain_grid", ()):
        amount = row.get("mm")
        if planning.valid(amount) and amount >= 0:
            return True
    for row in snapshot.get("metars", ()):
        if planning.valid(row.get("obsTime")) and isinstance(row.get("rawOb"), str) and row["rawOb"].strip():
            return True
    for row in snapshot.get("satellite", {}).get("samples", ()):
        roof = row.get("roof_pixel", {})
        high = row.get("high_cloud_check", {})
        if roof.get("mask") in ("clear", "cloudy") or high.get("mask") == "clear" or planning.valid(high.get("top_m")):
            return True
    return False


def has_collected(store, site_id, night, *, due, now):
    config, archive, _, night, now = site_context(store, site_id, night, now)
    if not sources.uses_local_weather(config):
        return False
    start = utc_time(due)
    expected_site = [config["latitude"], config["longitude"]]
    for path in reversed(nearby_paths(archive, night)):
        try:
            if not known_path(path, path.name).is_file():
                continue
            snapshot = history.read_json(path)
            collected = utc_time(snapshot["collected_utc"])
            if (start <= collected <= now and snapshot.get("site") == expected_site
                    and usable_nearby(snapshot)):
                return True
        except (OSError, ValueError, TypeError, KeyError, AttributeError, OverflowError):
            continue
    return False


def review_site(store, site_id, *, night=None, now=None):
    config, archive, zone, night, _ = site_context(store, site_id, night, now)
    checked_archive(archive, night, include_nearby=True, include_observations=True)
    entries = history.observation_entries(archive, night)
    observation = None
    if entries:
        observed = {}
        for entry in entries:
            observed.update(entry["observed"])
        latest = entries[-1]
        observation = {
            "recorded_utc": utc_time(latest["recorded_utc"]).isoformat(),
            "observed": {field: observed.get(field, "unknown") for field in history.OBSERVATION_FIELDS},
            "notes": latest["notes"],
        }

    snapshot, _ = history.nearby_snapshot(archive, night)
    collected = utc_time(snapshot["collected_utc"]).isoformat() if snapshot else None
    if snapshot:
        status = "collected" if usable_nearby(snapshot) else "no_data"
    else:
        status = "not_collected" if sources.uses_local_weather(config) else "unsupported"
    has_forecast = bool(history.forecasts(archive, night))
    markdown = history.review(archive, night, 1, zone)
    return {
        "night": night.isoformat(), "timezone": config["timezone"],
        "pending": has_forecast and not entries, "has_forecast": has_forecast,
        "observation": observation, "nearby_collected_utc": collected, "nearby_status": status,
        "markdown": markdown.replace(f"]({archive}{os.sep}", "]("),
    }


def observe_site(store, site_id, payload, *, now=None):
    if not isinstance(payload, dict):
        raise ValueError("observation must contain a JSON object")
    _, archive, _, night, now = site_context(store, site_id, payload.get("night"), now)
    fields = payload.get("observed", {})
    if not isinstance(fields, dict):
        raise ValueError("observed must contain a JSON object")
    for field, value in fields.items():
        if field not in history.OBSERVATION_FIELDS:
            raise ValueError(f"unknown observation field: {field}")
        if value not in history.OBSERVATION_FIELDS[field]:
            raise ValueError(f"invalid value for {field}")
    notes = payload.get("notes", "")
    if not isinstance(notes, str) or len(notes) > MAX_NOTE_LENGTH:
        raise ValueError(f"notes must be text with at most {MAX_NOTE_LENGTH} characters")
    notes = notes.strip()
    if not fields and not notes:
        raise ValueError("provide at least one observation field or a note")

    checked_archive(archive, night, include_nearby=True, include_observations=True)
    history.record_observation(archive, night, now, fields, notes)
    return review_site(store, site_id, night=night, now=now)


def collect_site(store, site_id, night, *, now=None):
    config, archive, _, night, now = site_context(store, site_id, night, now)
    result = {"night": night.isoformat(), "status": "unsupported", "nearby_collected_utc": None}
    if not sources.uses_local_weather(config):
        return result
    checked_archive(archive, night, include_nearby=True)
    path = history.record_nearby(archive, night, now, config)
    snapshot = history.read_json(path)
    return result | {
        "status": "collected" if usable_nearby(snapshot) else "no_data",
        "nearby_collected_utc": utc_time(snapshot["collected_utc"]).isoformat(),
    }

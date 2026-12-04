"""Inspect a target window from a completed forecast without fetching weather."""

from datetime import UTC, date, datetime, time, timedelta
from itertools import pairwise
from zoneinfo import ZoneInfo

from . import capture, framing, imaging, planning, service


MAX_ARCHIVE_SPAN = timedelta(days=2)
MAX_WEATHER_WINDOWS = 48


def saved_target(row, coordinates):
    code = row["target"]
    catalog = next((target for target in imaging.ALL_TARGETS if target.code == code), None)
    if isinstance(coordinates, (list, tuple)):
        for value in coordinates:
            if not isinstance(value, str):
                continue
            try:
                custom = imaging.parse_coordinates(value)
            except ValueError:
                continue
            if custom.code == code:
                catalog = custom
                break

    ra, dec = row.get("ra_deg"), row.get("dec_deg")
    if (type(ra) in (int, float) and 0 <= ra < 360
            and type(dec) in (int, float) and -90 <= dec <= 90):
        kind = row.get("type")
        if kind in ("broadband", "emission"):
            emission = kind == "emission"
        else:
            emission = row.get("emission") is True or (catalog is not None and catalog.emission)
        name = catalog.name if catalog else ""
        return imaging.Target(code, name, ra, dec, emission)
    return catalog


def saved_interval(row):
    start = datetime.fromisoformat(row["start"])
    end = datetime.fromisoformat(row["end"])
    if start.tzinfo is None or end.tzinfo is None:
        raise ValueError("Archived target window needs a time zone.")
    start, end = start.astimezone(UTC), end.astimezone(UTC)
    if not timedelta(0) < end - start <= MAX_ARCHIVE_SPAN:
        raise ValueError("Archived target window has an invalid duration.")
    return planning.Interval(start, end)


def geometry(target, interval, config):
    latitude = config.get("latitude")
    longitude = config.get("longitude")
    if (type(latitude) not in (int, float) or not -90 <= latitude <= 90
            or type(longitude) not in (int, float) or not -180 <= longitude <= 180):
        return []
    floor = config.get("target_min_altitude_deg")
    skyline = imaging.skyline_samples(config)
    ceiling = imaging.skyline_samples(config, key="skyline_ceiling")
    margin = config.get("skyline_margin_deg", 0)
    return [
        {
            "time": point.time.isoformat(),
            "altitude_deg": point.altitude,
            "azimuth_deg": point.azimuth,
            "min_altitude_deg": imaging.minimum_altitude(point.azimuth, floor, skyline, margin)
            if floor is not None else None,
            "max_altitude_deg": imaging.skyline_altitude(point.azimuth, ceiling) if ceiling else None,
            "moon_altitude_deg": point.moon_altitude,
            "moon_separation_deg": point.separation,
            "moon_illumination_pct": point.illumination,
        }
        for point in imaging.track(target.body(), interval, planning.observer(config))
    ]


def describe(snapshot, target_index):
    """Return one saved target window, selected by its index in the archived assessment."""
    assessment = snapshot.get("assessment")
    rows = assessment.get("target_windows") if isinstance(assessment, dict) else None
    if type(target_index) is not int or not isinstance(rows, list) or not 0 <= target_index < len(rows):
        raise KeyError(target_index)
    row = rows[target_index]
    if not isinstance(row, dict) or not isinstance(row.get("target"), str):
        raise KeyError(target_index)
    try:
        interval = saved_interval(row)
    except (KeyError, ValueError, TypeError, OverflowError) as exc:
        raise KeyError(target_index) from exc

    config = snapshot.get("config") or {}
    target = saved_target(row, snapshot.get("coordinates"))
    return {
        "target": target_metadata(target, row["target"], row.get("label") or row["target"]),
        "timezone": config.get("timezone"),
        **window_metadata(row, interval, target, config),
        "framing": target_frame(target, config),
    }


def target_metadata(target, code, label):
    ra, dec = target.coordinates_degrees() if target else (None, None)
    kind = None
    if target is not None:
        kind = "emission" if target.emission else "broadband"
    return {
        "code": code, "label": label, "ra_deg": ra, "dec_deg": dec,
        "epoch": "J2000" if target else None, "type": kind,
    }


def target_frame(target, config):
    if target is None:
        return None
    try:
        return framing.frame(target, framing.Rig.from_config(config), preview=True)
    except ValueError:
        # A saved run can be inspected with or without usable camera geometry.
        return None


def window_metadata(row, interval, target, config):
    points = geometry(target, interval, config) if target else []
    return {
        "window": {
            "start": interval.start.isoformat(),
            "end": interval.end.isoformat(),
            "minutes": interval.minutes,
            **{key: row.get(key) for key in ("moon_up", "min_altitude", "max_altitude", "min_moon_separation")},
        },
        "track": points,
        "peak": max(points, key=lambda point: point["altitude_deg"], default=None),
    }


def archived_pair(pair):
    if not isinstance(pair, (list, tuple)) or len(pair) != 2:
        raise ValueError("Archived interval needs a start and end.")
    return saved_interval({"start": pair[0], "end": pair[1]})


def archived_weather(snapshot, config):
    assessment = snapshot.get("assessment")
    assessment = assessment if isinstance(assessment, dict) else {}
    if assessment.get("outdoor_call") == "KEEP IT INSIDE" or snapshot.get("manual_checks") == "unsafe":
        return None, []
    if assessment.get("weather_windows") == [] or ("darkness" in assessment and assessment["darkness"] is None):
        return None, []

    night = date.fromisoformat(snapshot["night"])
    exposure = archived_pair(snapshot["exposure"])
    darkness = (archived_pair(assessment["darkness"]) if "darkness" in assessment
                else planning.astronomical_night(night, config))
    if darkness is None:
        return None, []
    zone = ZoneInfo(config["timezone"])
    noon = planning.scheduled_utc(night, time(12), zone)
    next_noon = planning.scheduled_utc(night + timedelta(days=1), time(12), zone)
    if not noon <= darkness.start < darkness.end <= next_noon:
        raise ValueError("Archived darkness is outside the observing night.")

    if "weather_windows" not in assessment and "best_weather_window" in assessment:
        best = assessment["best_weather_window"]
        assessment = assessment | {"weather_windows": [] if best is None else [best]}
    if "weather_windows" in assessment:
        rows = assessment["weather_windows"]
        if not isinstance(rows, list) or len(rows) > MAX_WEATHER_WINDOWS:
            raise ValueError("Archived weather windows are invalid.")
        weather = [archived_pair(row) for row in rows]
    else:
        weather = capture.report_windows(snapshot | {"assessment": assessment}, config,
                                         (exposure.start, exposure.end), darkness)
    if any(left.end > right.start for left, right in pairwise(sorted(weather, key=lambda row: row.start))):
        raise ValueError("Archived weather windows overlap.")

    clipped = []
    for row in weather:
        start = max(exposure.start, darkness.start, row.start)
        end = min(exposure.end, darkness.end, row.end)
        if start < end:
            clipped.append(planning.Interval(start, end))
    return darkness, clipped


def search(snapshot, *, name=None, coordinates=None):
    """Find one catalogue or J2000 target in the recorded forecast, without fetching data."""
    target = imaging.single_target(name=name, coordinates=coordinates)
    stored = snapshot.get("config")
    stored = stored if isinstance(stored, dict) else {}
    result = {
        "target": target_metadata(target, target.code, target.label),
        "timezone": stored.get("timezone"),
        "framing": target_frame(target, stored),
        "status": "archive_unavailable",
        "windows": [],
    }
    if not {"latitude", "longitude", "timezone"} <= stored.keys():
        return result
    try:
        config = service.effective_config(stored, service.DEFAULTS, explicit=False)
        darkness, weather = archived_weather(snapshot, config)
    except (AttributeError, KeyError, OSError, TypeError, ValueError, OverflowError):
        return result
    if not weather:
        result["status"] = "no_weather_windows"
        return result

    moon = imaging.moon_night(darkness, config)
    candidates = imaging.target_windows(weather, moon, (target,), config)
    result["status"] = "available" if candidates else "no_eligible_windows"
    result["windows"] = [
        window_metadata({
            "moon_up": row.min_separation is not None,
            "min_altitude": row.min_altitude,
            "max_altitude": row.max_altitude,
            "min_moon_separation": row.min_separation,
        }, row.interval, target, config)
        for row in candidates
    ]
    return result

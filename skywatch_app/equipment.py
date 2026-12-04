"""Describe when the radar evidence for a saved bedtime decision expires."""

from datetime import UTC, datetime, timedelta

from . import planning, radar


LOWER_RISK_CALL = "LOWER RISK — LEAVE OUT WHILE SOMEONE CAN RESPOND"


def _utc(value):
    try:
        if isinstance(value, str):
            value = datetime.fromisoformat(value)
        if isinstance(value, datetime) and value.utcoffset() is not None:
            return value.astimezone(UTC)
    except (ValueError, OverflowError):
        pass
    return None


def _latest_clear_frame(data, assessed_at, config):
    candidates = []
    for source in ("dpc", "opera"):
        frames = data.get(source)
        if not frames:
            continue
        if not isinstance(frames, (list, tuple)) or not isinstance(frames[0], dict):
            return None
        frame = frames[0]
        observed_at = _utc(frame.get("time"))
        coverage = frame.get("coverage_pct")
        if (observed_at is None or not planning.valid(coverage) or not 0 <= coverage <= 100
                or type(frame.get("site_covered")) is not bool or "nearest_rain_km" not in frame):
            return None
        current = frame | {"time": observed_at}
        if radar.fresh(current, assessed_at, config) and current["nearest_rain_km"] is not None:
            return None
        if radar.sufficient_coverage(current, assessed_at, config):
            candidates.append((source, observed_at))
    return max(candidates, key=lambda candidate: candidate[1], default=None)


def describe(mode, decision, exposure, assessed_at, radar_data, config):
    """Return the radar evidence limit as assessed at report generation."""
    start, end = map(_utc, exposure) if isinstance(exposure, (list, tuple)) and len(exposure) == 2 else (None, None)
    result = {
        "status": "not_applicable",
        "exposure_start_utc": start.isoformat() if start is not None else None,
        "exposure_end_utc": end.isoformat() if end is not None else None,
        "valid_until_utc": None,
        "radar_source": None,
        "radar_frame_utc": None,
    }
    if mode != "bedtime" or (decision is not None and decision != LOWER_RISK_CALL):
        return result

    result["status"] = "unknown"
    assessed_at = _utc(assessed_at)
    if (decision is None or start is None or end is None or start >= end or assessed_at is None
            or assessed_at >= end or not isinstance(radar_data, dict) or not isinstance(config, dict)):
        return result
    max_age = config.get("radar_max_age_minutes")
    if not planning.valid(max_age) or max_age < 0:
        return result
    candidate = _latest_clear_frame(radar_data, assessed_at, config)
    if candidate is None:
        return result
    source, observed_at = candidate
    try:
        valid_until = min(end, observed_at + timedelta(minutes=max_age))
    except OverflowError:
        return result
    return result | {
        "status": "known", "valid_until_utc": valid_until.isoformat(),
        "radar_source": source, "radar_frame_utc": observed_at.isoformat(),
    }


def from_snapshot(snapshot):
    """Read stored evidence or reconstruct it from an older report when possible."""
    assessment = snapshot.get("assessment")
    if not isinstance(assessment, dict):
        assessment = {}
    stored = assessment.get("equipment_evidence")
    if isinstance(stored, dict):
        return stored
    data = snapshot.get("data")
    return describe(snapshot.get("mode"), assessment.get("outdoor_call"), snapshot.get("exposure"),
                    snapshot.get("generated_utc"), data.get("radar") if isinstance(data, dict) else None,
                    snapshot.get("config"))

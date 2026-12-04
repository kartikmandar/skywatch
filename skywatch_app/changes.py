"""Compare two forecasts for the same site and remaining exposure."""

from datetime import datetime
from zoneinfo import ZoneInfo

from . import history, planning


def same_site(previous, current):
    keys = ("site_id", "latitude", "longitude", "timezone", "provider_preset")
    defaults = {"site_id": "catania", "provider_preset": "catania"}
    return all(previous.get(key, defaults.get(key)) == current.get(key, defaults.get(key)) for key in keys)


def afternoon(archive, night, config, now):
    for path in reversed(history.forecasts(archive, night)):
        if not path.stem.endswith("_report"):
            continue
        try:
            run = history.read_json(path)
            if not isinstance(run, dict) or not isinstance(run.get("config"), dict):
                continue
            start, end = history.run_exposure(run)
            if start.tzinfo is None or end.tzinfo is None or start >= end:
                continue
            if same_site(run["config"], config) and datetime.fromisoformat(run["generated_utc"]) <= now:
                return run
        except (OSError, ValueError, TypeError, KeyError):
            continue
    return None


def clipped_window(pair, exposure):
    if not pair:
        return None
    start, end = (datetime.fromisoformat(value) if isinstance(value, str) else value for value in pair)
    start, end = max(start, exposure[0]), min(end, exposure[1])
    return (start, end) if start < end else None


def window(pair, zone):
    return "–".join(value.astimezone(zone).strftime("%H:%M %Z") for value in pair) if pair else "none"


def compare_windows(previous, current, exposure, config):
    issued = datetime.fromisoformat(previous["generated_utc"])
    old_assessment = previous.get("assessment", {})
    old_windows = old_assessment.get("weather_windows", [old_assessment.get("best_weather_window")])
    candidates = [pair for raw in old_windows if (pair := clipped_window(raw, exposure))
                  and (pair[1] - pair[0]).total_seconds() >= config["imaging_min_minutes"] * 60]
    return {
        "issued_utc": issued,
        "earlier_window": max(candidates, key=lambda pair: pair[1] - pair[0], default=None),
        "latest_window": clipped_window(current["best_weather_window"], exposure),
    }


def render(previous, current, data, exposure, config, *, comparison=None):
    if previous is None:
        return []
    zone = ZoneInfo(config["timezone"])
    comparison = comparison or compare_windows(previous, current, exposure, config)
    issued = comparison["issued_utc"].astimezone(zone)
    earlier = window(comparison["earlier_window"], zone)
    latest = window(comparison["latest_window"], zone)
    old_assessment = previous.get("assessment", {})
    lines = ["", "### Changes since the afternoon forecast", "",
             f"- Afternoon report issued {issued:%H:%M %Z}.",
             f"- Best remaining imaging window · {earlier} → {latest}."]
    start, end = history.run_exposure(previous)
    overlap = max(exposure[0], start), min(exposure[1], end)
    ends = list(planning.hour_ends(*overlap))
    if ends:
        old = planning.likelihoods(previous.get("data", {}), ends, config)
        new = planning.likelihoods(data, ends, config)
        amounts = []
        for name, (before, _) in old.items():
            after = new[name][0]
            old_text = f"{before:.1f}%" if before is not None else "unknown"
            new_text = f"{after:.1f}%" if after is not None else "unknown"
            amounts.append(f"{name} {old_text} → {new_text}")
        lines.append(f"- Ensemble rain chance over the common remaining exposure ({window(overlap, zone)}) · "
                     f"{', '.join(amounts)}.")
    after = current["rain_verification"]
    before = old_assessment.get("rain_verification")
    if before is not None and before != after:
        lines.append(f"- Radar verification · {before.replace('_', ' ')} → {after.replace('_', ' ')}.")
    lines.append("")
    return lines

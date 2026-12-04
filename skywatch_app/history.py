"""Local forecasts, roof observations, and their nightly comparison."""

import json
import tempfile
from datetime import datetime, time, timedelta
from pathlib import Path

from . import observations
from . import planning
from . import satellite

OBSERVATION_FIELDS = {
    "rain": ("rain", "dry", "unknown"),
    "cloud": ("clear", "patchy", "overcast", "unknown"),
    "dew": ("none", "light", "heavy", "unknown"),
    "session": ("imaged", "skipped", "unknown"),
    "comparison": ("better", "as-expected", "worse", "unknown"),
}


def atomic_write(path, content):
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", newline="\n", dir=path.parent, delete=False,
        ) as file:
            temporary = Path(file.name)
            file.write(content)
        temporary.replace(path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def write_json(path, payload):
    atomic_write(path, json.dumps(payload, indent=2, ensure_ascii=False, default=str) + "\n")


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def forecasts(root, night):
    return sorted(path for path in root.glob(f"{night}_*.json") if path.with_suffix(".md").is_file())


def latest_runs(paths):
    return {path.stem.rsplit("_", 1)[-1]: path for path in paths}


def run_exposure(run):
    start, end = run["exposure"]
    return datetime.fromisoformat(start), datetime.fromisoformat(end)


def observation_entries(root, night):
    return [read_json(path) for path in sorted((root / "observations").glob(f"{night}_*.json"))]


def record_observation(root, night, now, fields, notes):
    payload = {
        "night": night,
        "recorded_utc": now,
        "observed": fields,
        "notes": notes,
        "forecast_runs": [path.stem for path in forecasts(root, night)],
    }
    directory = root / "observations"
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{night}_{now:%Y%m%dT%H%M%S.%fZ}.json"
    write_json(path, payload)
    return path


def record_nearby(root, night, now, config):
    runs = latest_runs(forecasts(root, night))
    windows = [planning.scheduled_exposure(night, config)]
    for path in runs.values():
        start, end = run_exposure(read_json(path))
        if start < end:
            windows.append((start, end))
    snapshot = observations.collect(now, windows, config)
    snapshot["night"] = night
    snapshot["forecast_runs"] = [path.stem for path in runs.values()]
    snapshot["site"] = [config["latitude"], config["longitude"]]
    directory = root / "nearby"
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{night}_{now:%Y%m%dT%H%M%S.%fZ}.json"
    write_json(path, snapshot)
    return path


def nearby_snapshot(root, night):
    paths = sorted((root / "nearby").glob(f"{night}_*.json"))
    if not paths:
        return None, None
    current = read_json(paths[-1])
    rain, airport = {}, {}
    satellite_record, scans = None, {}
    for path in reversed(paths):
        snapshot = read_json(path) if path != paths[-1] else current
        if snapshot["site"] != current["site"]:
            continue
        for row in snapshot["rain_grid"]:
            if row["mm"] is not None:
                rain.setdefault(row["end"], row)
        for row in snapshot["metars"]:
            airport.setdefault(row["obsTime"], row)
        product = snapshot.get("satellite")
        if product:
            if satellite_record is None:
                satellite_record = product
            if product["points"] == satellite_record["points"]:
                for sample in product["samples"]:
                    row = scans.setdefault(sample["time"], {})
                    for field, value in sample.items():
                        row.setdefault(field, value)
    return {
        **current,
        "rain_grid": [rain[stamp] for stamp in sorted(rain)],
        "metars": [airport[stamp] for stamp in sorted(airport)],
        "satellite": {**satellite_record, "samples": [scans[stamp] for stamp in sorted(scans)]}
        if satellite_record is not None else {},
    }, paths[-1]


def forecast_summary(path, run, zone):
    markdown = path.with_suffix(".md")
    assessment = run.get("assessment", {})
    verdict = assessment.get("outdoor_call")
    if not verdict:
        verdict = next((line.split("**")[1].rstrip(".")
                        for line in markdown.read_text(encoding="utf-8").splitlines()
                        if line.startswith("**") and line.count("**") >= 2), "call unavailable")
    generated = datetime.fromisoformat(run["generated_utc"]).astimezone(zone)
    start, end = run_exposure(run)
    if "ensemble_rain_pct" in assessment:
        chances = assessment["ensemble_rain_pct"]
    else:
        ends = list(planning.hour_ends(start, end))
        chances = {model: total for model, (total, _) in planning.likelihoods(run["data"], ends, run["config"]).items()}
    limit = run["config"].get("rain_probability_max_pct")
    complete = len(chances) == 2 and all(value is not None for value in chances.values())
    exposure = start.astimezone(zone), end.astimezone(zone)
    full_exposure = exposure[0].time() == time.fromisoformat(run["config"]["setup"])
    rain_screen_passed = None
    if complete and full_exposure and limit is not None:
        rain_screen_passed = all(value <= limit for value in chances.values())
    summary = f"[{run['mode']}]({markdown}) at {generated:%d %b %H:%M %Z} · {verdict}"
    summary += f" · exposure {exposure[0]:%H:%M}–{exposure[1]:%H:%M %Z}"
    if chances:
        estimates = ", ".join(f"{model} {value:.1f}%" if value is not None else f"{model} unknown"
                              for model, value in chances.items())
        summary += f" · {estimates}"
    return summary, rain_screen_passed


def review(root, last_night, days, zone, pending=False):
    lines = []
    counts = dict.fromkeys(("better", "as-expected", "worse", "rain", "dry", "unknown"), 0)
    recorded = 0
    rain_comparisons = 0
    nights_below_limit = 0
    rain_below_limit = 0
    grid_below_limit = 0
    grid_rain_below_limit = 0

    for offset in range(days):
        night = last_night - timedelta(days=offset)
        entries = observation_entries(root, night)
        runs = forecasts(root, night)
        if pending and (entries or not runs):
            continue
        if entries:
            refs = set(entries[-1]["forecast_runs"])
            runs = [path for path in runs if path.stem in refs]

        latest = latest_runs(runs)
        nearby, nearby_path = nearby_snapshot(root, night)
        if not latest and not entries and not nearby and days > 1:
            continue

        lines.append(f"### Night of {night:%d %b %Y}")
        if nearby:
            nearby_start, nearby_end = (datetime.fromisoformat(nearby[key]) for key in ("start", "end"))
            description = observations.describe(nearby, nearby_start, nearby_end, zone)
            lines.append(f"- [Nearby observations]({nearby_path}) · "
                         f"{nearby_start.astimezone(zone):%H:%M}–{nearby_end.astimezone(zone):%H:%M %Z} · {description}")
            satellite_note = satellite.describe(nearby, nearby_start, nearby_end, zone)
            if satellite_note:
                lines.append(f"- {satellite_note}")
        afternoon_screen = None
        for mode in ("report", "bedtime"):
            if mode in latest:
                run = read_json(latest[mode])
                summary, rain_screen = forecast_summary(latest[mode], run, zone)
                count = sum(path.stem.endswith(f"_{mode}") for path in runs)
                lines.append(f"- {summary} · {count} saved run{'s' if count != 1 else ''}")
                if nearby:
                    start, end = run_exposure(run)
                    if start < end:
                        coverage, peak = observations.rain_summary(nearby["rain_grid"], start, end)
                        availability = f"{coverage / timedelta(hours=1):g} of {(end - start) / timedelta(hours=1):.1f} h covered"
                        rain_status = f"positive gauge estimate, peak {peak[0]:.3g} mm in 3 h" if peak else "no positive gauge estimate in sampled windows"
                        if not coverage:
                            rain_status = "no usable gauge grid blocks"
                        cloud = observations.cloud_comparison(nearby, run, start, end)
                        lines.append(f"  - Nearby comparison for this exposure · {rain_status} ({availability}). {cloud}".rstrip())
                        if (start, end) != (nearby_start, nearby_end):
                            lines.append(f"  - {observations.airport_conditions(nearby, start, end, zone)}.")
                            satellite_note = satellite.describe(nearby, start, end, zone)
                            if satellite_note:
                                lines.append(f"  - {satellite_note}")
                        high_cloud = observations.satellite_comparison(nearby, run, start, end)
                        if high_cloud:
                            lines.append(f"  - {high_cloud}")
                        if mode == "report" and rain_screen and coverage == end - start:
                            grid_below_limit += 1
                            grid_rain_below_limit += peak is not None
                if mode == "report":
                    afternoon_screen = rain_screen
        if not runs:
            lines.append("- No linked forecasts.")
        if not entries:
            lines.append("- No manual roof observations recorded.")
        else:
            recorded += 1
            observed = {}
            for entry in entries:
                observed.update(entry["observed"])
            comparison = observed.get("comparison", "unknown")
            if comparison != "unknown":
                counts[comparison] += 1
            rain = observed.get("rain", "unknown")
            counts[rain] += 1
            if rain != "unknown" and afternoon_screen is not None:
                rain_comparisons += 1
                nights_below_limit += afternoon_screen
                rain_below_limit += rain == "rain" and afternoon_screen
            outcomes = " · ".join(f"{field} {observed.get(field, 'unknown')}" for field in OBSERVATION_FIELDS)
            lines.append(f"- Observed · {outcomes}")
            lines.extend(f"- Note · {entry['notes']}" for entry in entries if entry["notes"])
        lines.append("")

    if not lines:
        return "" if pending else "No saved forecasts or observations in this period.\n"
    if days > 1:
        first = last_night - timedelta(days=days - 1)
        heading = [
            f"## Sky Watch review · {first:%d %b %Y} to {last_night:%d %b %Y}", "",
            f"{recorded} nights with feedback. Better {counts['better']}, as expected {counts['as-expected']}, "
            f"worse {counts['worse']}. Rain observed on {counts['rain']}, dry on {counts['dry']}, "
            f"rain unknown on {counts['unknown']}.", "",
            f"Afternoon ensemble rain comparison available for {rain_comparisons} nights. "
            f"Both ensembles were at or below the set limit on {nights_below_limit} of those nights, "
            f"and rain was observed on {rain_below_limit} of those {nights_below_limit}.", "",
            f"Nearby data covered the full exposure on {grid_below_limit} nights with both afternoon ensembles within the limit. "
            f"The gauge-derived grid showed a positive estimate on {grid_rain_below_limit} of those nights.", "",
        ]
        lines = heading + lines
    return "\n".join(lines)

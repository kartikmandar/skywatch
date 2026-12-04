"""Replay archived cloud forecasts against independent local observations."""

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

from . import history, observations, planning, satellite, sources

MATCH_MARGIN = timedelta(minutes=20)
METAR_MAX_DISTANCE_KM = 25
LEADS = ((0, 3, "0–<3 h"), (3, 6, "3–<6 h"), (6, 12, "6–<12 h"), (12, float("inf"), "12 h or more"))
CONSENSUS = "Current cloud consensus"


@dataclass(frozen=True)
class ForecastHour:
    generated: datetime
    clear: dict[str, bool | None]


@dataclass
class LeadSample:
    candidate_hours: int = 0
    observed_hours: int = 0
    comparable: list[tuple[date, bool, ForecastHour]] = field(default_factory=list)


def _archive_time(value):
    stamp = datetime.fromisoformat(value)
    if stamp.tzinfo is None:
        raise ValueError("archive timestamps must include an offset")
    return stamp.astimezone(UTC)


def _same_site(config, archived):
    return all(archived.get(key) == config[key] for key in ("latitude", "longitude"))


def _cloud_decisions(forecast, index, config, models):
    decisions = {}
    for model in models:
        values = {layer: planning.at(forecast.get(f"{field}_{model}"), index)
                  for layer, field in planning.CLOUD_FIELDS.items()}
        available = all(planning.valid(value) and 0 <= value <= 100 for value in values.values())
        decisions[model] = (all(value <= config["cloud_limits_pct"][layer]
                                for layer, value in values.items()) if available else None)
    return decisions


def _issued_hours(root, night, config, models):
    by_hour = defaultdict(list)
    darkness = planning.astronomical_night(night, config)
    if darkness is None:
        return by_hour
    for path in history.forecasts(root, night):
        run = history.read_json(path)
        if not _same_site(config, run["config"]) or run.get("synthetic", False):
            continue
        generated = _archive_time(run["generated_utc"])
        start, end = history.run_exposure(run)
        hourly = run.get("data", {}).get("models") or {}
        positions = {stamp: index for index, stamp in enumerate(hourly.get("time", []))}
        for hour in planning.hour_ends(start, end):
            if not (generated < hour and darkness.start <= hour < darkness.end and hour <= end):
                continue
            clear = _cloud_decisions(hourly, positions.get(int(hour.timestamp())), config, models)
            by_hour[hour].append(ForecastHour(generated, clear))
    return by_hour


def _metar_clouds(snapshot, config):
    if observations.distance_km(config["latitude"], config["longitude"]) > METAR_MAX_DISTANCE_KM:
        return
    for row in snapshot.get("metars", []):
        if row.get("icaoId", observations.AIRPORT) != observations.AIRPORT:
            continue
        code = observations.airport_sky(row)
        if code in observations.SKY_ORDER:
            yield datetime.fromtimestamp(row["obsTime"], UTC), code in ("BKN", "OVC", "VV")


def _satellite_clouds(snapshot):
    for row in snapshot.get("satellite", {}).get("samples", []):
        high = row.get("high_cloud_check", {})
        top = high.get("top_m")
        if high.get("mask") == "clear" or (high.get("mask") == "cloudy" and planning.valid(top)):
            yield _archive_time(row["time"]), satellite.high_cloud(row)


def _nearest_evidence(hour, observations):
    candidates = [(abs(hour - stamp), stamp, cloudy) for stamp, cloudy in observations
                  if abs(hour - stamp) <= MATCH_MARGIN]
    if not candidates:
        return None
    distance = min(row[0] for row in candidates)
    closest = [(stamp, cloudy) for offset, stamp, cloudy in candidates if offset == distance]
    if len({cloudy for _, cloudy in closest}) != 1:
        return None
    return min(closest)


def _pair_hours(bands, night, issued_hours, observed):
    for hour, forecasts in issued_hours.items():
        evidence = _nearest_evidence(hour, observed)
        for low, high, label in LEADS:
            matching_leads = [forecast for forecast in forecasts
                              if low <= (hour - forecast.generated) / timedelta(hours=1) < high]
            if not matching_leads:
                continue
            sample = bands[label]
            sample.candidate_hours += 1
            if evidence is None:
                continue
            sample.observed_hours += 1
            stamp, cloudy = evidence
            eligible = [forecast for forecast in matching_leads if forecast.generated < stamp]
            if eligible:
                sample.comparable.append((night, cloudy, max(eligible, key=lambda forecast: forecast.generated)))


def _share(count, total):
    return f"{count}/{total} ({count / total:.0%})" if total else "—"


def _score(rows, decision):
    clears = [cloudy for _, cloudy, forecast in rows if decision(forecast)]
    rejects = [cloudy for _, cloudy, forecast in rows if not decision(forecast)]
    return {
        "false_clears": sum(clears), "predicted_clears": len(clears),
        "false_rejects": sum(not cloudy for cloudy in rejects), "predicted_rejects": len(rejects),
    }


def _analyze_band(low, high, label, band, minimum_models, models):
    common = [row for row in band.comparable if all(row[2].clear[model] is not None for model in models)]
    cloudy = sum(cloudy for _, cloudy, _ in common)
    consensus_clear = lambda forecast: sum(forecast.clear[model] for model in models) >= minimum_models
    rules = [{"id": "consensus", "label": CONSENSUS, "complete_hours": len(common),
              **_score(common, consensus_clear)}]
    for model, (name, _) in models.items():
        complete = sum(row[2].clear[model] is not None for row in band.comparable)
        rules.append({"id": model, "label": name, "complete_hours": complete,
                      **_score(common, lambda forecast: forecast.clear[model])})
    return {
        "label": label, "lead_min_hours": low, "lead_max_hours": None if high == float("inf") else high,
        "candidate_hours": band.candidate_hours, "observed_hours": band.observed_hours,
        "pre_observation_hours": len(band.comparable), "scored_hours": len(common),
        "scored_nights": len({night for night, _, _ in common}),
        "cloudy_hours": cloudy, "clear_hours": len(common) - cloudy, "rules": rules,
    }


def archive_nights(night, days):
    if type(days) is not int or not 1 <= days <= 366:
        raise ValueError("days must be between 1 and 366")
    if night.toordinal() < days:
        raise ValueError("the requested date range is too early")
    return tuple(night - timedelta(days=offset) for offset in range(days))


def analyze(archive, night, days, config):
    """Compare saved forecasts with nearby cloud proxies without fetching data."""
    nights = archive_nights(night, days)
    models = sources.forecast_models(config)
    metar_bands = {label: LeadSample() for _, _, label in LEADS}
    satellite_bands = {label: LeadSample() for _, _, label in LEADS}
    firsthand_nights = 0
    for observing_night in nights:
        issued = _issued_hours(archive, observing_night, config, models)
        snapshot, _ = history.nearby_snapshot(archive, observing_night)
        if not snapshot or snapshot.get("site") != [config["latitude"], config["longitude"]]:
            snapshot = {}
        _pair_hours(metar_bands, observing_night, issued, tuple(_metar_clouds(snapshot, config)))
        _pair_hours(satellite_bands, observing_night, issued, tuple(_satellite_clouds(snapshot)))
        entries = history.observation_entries(archive, observing_night)
        firsthand_nights += any(entry.get("observed", {}).get("cloud") in ("clear", "patchy", "overcast")
                                 for entry in entries)

    minimum_models = config["cloud_agreement_min_models"]
    local_weather = sources.uses_local_weather(config)
    metar_applicable = local_weather and observations.distance_km(config["latitude"], config["longitude"]) <= METAR_MAX_DISTANCE_KM
    results = []
    for key, title, description, bands, applicable in (
        ("metar", "Airport cloud reports", f"Fontanarossa METAR within {METAR_MAX_DISTANCE_KM} km of the site. "
         "Broken, overcast, or obscured sky is "
         "the cloudy proxy. Few or scattered clouds are the clear proxy. CAVOK, NSC, and unknown reports leave the "
         "sample unclassified. Airport cloud layers provide nearby evidence and can miss roof conditions and "
         "high cirrus.", metar_bands, metar_applicable),
        ("satellite", "Satellite high-cloud check", "The height-adjusted Meteosat pixel provides a cloudy proxy when it "
         "detects a 6–12 km cloud top. A usable classification without a top in that range is the clear "
         "proxy for this check. Gaps remain unclassified. This sample can miss thin cirrus and gives no "
         "measure of optical thickness or coverage over the telescope field. Cloud at another height "
         "can still justify a rejection under the four-layer rule.", satellite_bands, local_weather),
    ):
        lead_bands = [_analyze_band(low, high, label, bands[label], minimum_models, models)
                      for low, high, label in LEADS]
        status = "available" if any(band["scored_hours"] for band in lead_bands) else (
            "no_data" if applicable else "unsupported"
        )
        results.append({"id": key, "label": title, "description": description, "status": status,
                        "lead_bands": lead_bands})
    status = "available" if any(result["status"] == "available" for result in results) else (
        "no_data" if local_weather else "unsupported"
    )
    return {
        "status": status, "start_night": nights[-1].isoformat(), "end_night": night.isoformat(),
        "days": days, "timezone": ZoneInfo(config["timezone"]).key, "firsthand_nights": firsthand_nights,
        "cloud_limits_pct": {layer: config["cloud_limits_pct"][layer] for layer in planning.CLOUD_FIELDS},
        "minimum_models": minimum_models, "model_count": len(models),
        "match_minutes": int(MATCH_MARGIN / timedelta(minutes=1)), "sources": results,
    }


def _render_band(band):
    nights = band["scored_nights"]
    night_count = "1 night" if nights == 1 else f"{nights} nights"
    lines = [
        f"#### Report lead {band['label']}", "",
        f"Proxy available for {band['observed_hours']}/{band['candidate_hours']} candidate hours. "
        f"{band['pre_observation_hours']} have a forecast saved before the matching observation. "
        f"The common scored sample has {band['scored_hours']} hours on {night_count} "
        f"({band['cloudy_hours']} cloudy proxy, {band['clear_hours']} clear proxy).", "",
        "| Cloud rule | Complete forecasts / pre-observation hours | False clears / predicted clears | False rejects / predicted rejects |",
        "| --- | ---: | ---: | ---: |",
    ]
    for rule in band["rules"]:
        complete = _share(rule["complete_hours"], band["pre_observation_hours"])
        false_clears = _share(rule["false_clears"], rule["predicted_clears"])
        false_rejects = _share(rule["false_rejects"], rule["predicted_rejects"])
        lines.append(f"| {rule['label']} | {complete} | {false_clears} | {false_rejects} |")
    lines.append("")
    return lines


def render(archive, night, days, config):
    """Return the Markdown view of the archive comparison."""
    analysis = analyze(archive, night, days, config)
    start = date.fromisoformat(analysis["start_night"])
    limits = ", ".join(f"{layer} ≤{limit:g}%" for layer, limit in analysis["cloud_limits_pct"].items())
    lines = [
        f"# Cloud forecast skill · {start:%d %b %Y} to {night:%d %b %Y}", "",
        f"Observing nights use {analysis['timezone']}. This offline check compares archived deterministic forecasts "
        "during astronomical darkness and within each report’s exposure window.", "",
        f"A model passes when all four cloud limits pass ({limits}). The current consensus requires "
        f"{analysis['minimum_models']} of {analysis['model_count']} models to pass. Rain and other observing "
        "rules are outside these scores.", "",
        "Lead measures time from the saved report to the forecast hour. For each lead band and hour the "
        "latest eligible report must precede both the forecast hour and the nearest usable observation "
        f"within {analysis['match_minutes']} minutes. The same hour may appear in multiple bands. Within a band all rules are scored "
        "on the same hours with all four forecast fields from every model.", "",
        "A false clear is a cloudy proxy when the rule predicted clear. A false reject is a clear proxy "
        "when the rule predicted cloudy. Each denominator is the number of predictions of that type. "
        "A dash means the denominator was zero.", "",
        f"Firsthand cloud notes exist for {analysis['firsthand_nights']} of {days} observing nights. Read them in the nightly review. "
        "These proxy scores are exploratory, especially with few nights or only one observed class.", "",
    ]
    for source in analysis["sources"]:
        lines.extend((f"## {source['label']}", "", source["description"], ""))
        bands = [band for band in source["lead_bands"] if band["candidate_hours"]]
        for band in bands:
            lines.extend(_render_band(band))
        if not bands:
            lines.extend(("No archived forecast hours matched this site and range.", ""))
    return "\n".join(lines)

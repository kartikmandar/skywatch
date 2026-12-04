"""Shared site configuration, forecast execution, and report outputs."""

import json
import os
import re
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from threading import Lock
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from . import advisories, changes, equipment, history, imaging, observations, radar, satellite, sources, weekly
from . import planning as plan
from .providers import forecast_age_issues, get_data


DEFAULTS = Path(__file__).with_name("defaults.json")
METEOBLUE = "https://www.meteoblue.com/en/weather/forecast/multimodel/catania_italy_2525068"
SEEING = "https://www.meteoblue.com/en/weather/outdoorsports/seeing/catania_italy_2525068"
chart_lock = Lock()


def user_directory(variable, fallback):
    value = os.environ.get(variable)
    if value and Path(value).is_absolute():
        return Path(value) / "skywatch"
    return Path.home() / fallback / "skywatch"


def effective_config(overrides, defaults, *, explicit, retrieve=None, rain_limit=None):
    if not isinstance(overrides, dict):
        raise ValueError("Site profile must contain a JSON object")
    if explicit:
        if type(overrides.get("schema_version")) is not int or overrides["schema_version"] != 1:
            raise ValueError("site profile requires schema_version 1")
        required = {"site_id", "provider_preset", "location", "latitude", "longitude", "timezone"}
        missing = required - overrides.keys()
        if missing:
            raise ValueError(f"site profile missing: {', '.join(sorted(missing))}")
    config = json.loads(defaults.read_text(encoding="utf-8")) | {
        "site_id": "catania",
        "provider_preset": "catania",
    }
    override_clouds = overrides.get("cloud_limits_pct", {})
    if not isinstance(override_clouds, dict):
        raise ValueError("cloud_limits_pct must contain a JSON object")
    cloud_limits = config["cloud_limits_pct"] | override_clouds
    config |= overrides
    config["cloud_limits_pct"] = cloud_limits
    if not isinstance(config["site_id"], str) or not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", config["site_id"]):
        raise ValueError("site_id must use lowercase letters, digits and single hyphens")
    if Path(config["site_id"]).is_reserved():
        raise ValueError("site_id is a reserved filename on this operating system")
    if config["provider_preset"] not in ("catania", "global"):
        raise ValueError("provider_preset must be catania or global")
    if not isinstance(config["location"], str) or not config["location"].strip():
        raise ValueError("location must be a nonempty display name")
    if retrieve is not None:
        config["retrieve"] = retrieve
    if rain_limit is not None:
        config["rain_probability_max_pct"] = rain_limit
    if not plan.valid(config["rain_probability_max_pct"]) or not 0 <= config["rain_probability_max_pct"] < 100:
        raise ValueError("rain limit must be between 0 and 99 percent")
    if (type(config["cloud_agreement_min_models"]) is not int
            or not 1 <= config["cloud_agreement_min_models"] <= len(sources.forecast_models(config))):
        raise ValueError("cloud agreement must be between 1 and the model count")
    if (not all(plan.valid(config[key]) for key in ("latitude", "longitude"))
            or not (-90 <= config["latitude"] <= 90 and -180 <= config["longitude"] <= 180)):
        raise ValueError("invalid site coordinates")
    try:
        ZoneInfo(config["timezone"])
    except (ZoneInfoNotFoundError, ValueError, TypeError) as exc:
        raise ValueError("timezone must be a valid IANA time zone, such as Europe/Rome") from exc
    for field in ("daily_report_at", "morning_review_at"):
        scheduled = config.get(field)
        if scheduled is not None and (not isinstance(scheduled, str)
                                      or not re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", scheduled)):
            raise ValueError(f"{field} must be a local time in HH:MM format or null")
    try:
        setup = time.fromisoformat(config["setup"])
        retrieve = time.fromisoformat(config["retrieve"])
    except (TypeError, ValueError) as exc:
        raise ValueError("setup and retrieve must be local times, such as 19:00 and 06:30") from exc
    if setup.tzinfo or retrieve.tzinfo or not retrieve < setup:
        raise ValueError("retrieve must be a morning time earlier than the prior evening setup")
    if not plan.valid(config["imaging_min_minutes"]) or config["imaging_min_minutes"] <= 0:
        raise ValueError("minimum imaging duration must be positive")
    imaging.validate_settings(config)
    return config


def validate_profile(profile, *, source_dir=None):
    """Validate a versioned profile and return its effective configuration."""
    defaults = source_dir / "config.json" if source_dir is not None else DEFAULTS
    return effective_config(profile, defaults, explicit=True)


def load_config(args, *, source_dir=None):
    defaults = source_dir / "config.json" if source_dir is not None else DEFAULTS
    site = getattr(args, "site", None)
    if site is None and source_dir is None:
        site = user_directory("XDG_CONFIG_HOME", ".config") / "site.json"
        if not site.is_file():
            raise ValueError(f"No site profile at {site}. Run skywatch example-profile "
                             "to generate an example, then pass --site PATH.")
    path = Path(site) if site is not None else source_dir / "config.local.json"
    overrides = json.loads(path.read_text(encoding="utf-8")) if site is not None or path.exists() else {}
    if not isinstance(overrides, dict):
        raise ValueError(f"{path} must contain a JSON object")
    return effective_config(overrides, defaults, explicit=site is not None,
                            retrieve=getattr(args, "retrieve", None), rain_limit=getattr(args, "rain_limit", None))


def archive_root(args, config, *, source_dir=None):
    if source_dir is not None:
        legacy = source_dir / "reports"
        if args.site is None and args.data_dir is None:
            return legacy
        data_dir = args.data_dir or legacy
    else:
        data_dir = args.data_dir or user_directory("XDG_DATA_HOME", ".local/share")
    return data_dir / "sites" / config["site_id"]


def radar_summary(frames, now, config, *, reflectivity=False):
    if not frames:
        return "feed unavailable", False
    current = frames[0]
    detection = "echo" if reflectivity else "rain"
    notes = [f"{radar.frame_age(current, now):.0f} min old",
             f"{current['coverage_pct']:.1f}% valid pixels within {config['radar_radius_km']} km"]
    if not radar.fresh(current, now, config):
        notes.append("frame time outside freshness limit")
    if not current["site_covered"]:
        notes.append("site pixel has no data")
    elif current["coverage_pct"] < 95:
        notes.append("site covered, surrounding area partly uncovered")
    if current["nearest_rain_km"] is not None:
        notes.append(f"nearest detected {detection} {current['nearest_rain_km']:.0f} km away")
    elif current["coverage_pct"] > 0:
        notes.append(f"no {detection} detected in available pixels")
    if len(frames) > 1 and frames[1]["nearest_rain_km"] is not None:
        earlier = (current["time"] - frames[1]["time"]).total_seconds() / 60
        notes.append(f"nearest detection {earlier:.0f} min earlier {frames[1]['nearest_rain_km']:.0f} km away")
    clear = radar.sufficient_coverage(current, now, config) and current["nearest_rain_km"] is None
    return ", ".join(notes), clear


def radar_review(data, now, config):
    dpc = data.get("dpc", [])
    opera = data.get("opera", [])
    dpc_text, dpc_clear = radar_summary(dpc, now, config)
    lines = [f"- **Radar now, Civil Protection SRI:** {dpc_text}. "
             f"[Rain loop, lightning, infrared cloud and radar status]({sources.RADAR_MAP})."]
    opera_clear = False
    if opera or "opera" in data.get("errors", {}):
        opera_text, opera_clear = radar_summary(opera, now, config, reflectivity=True)
        lines.append(f"- **Radar fallback, EUMETNET OPERA CIRRUS:** {opera_text}. "
                     f"[OPERA reflectivity loop]({radar.OPERA_MAP}).")
    fresh_detection = any(radar.fresh(frames[0], now, config) and frames[0]["nearest_rain_km"] is not None
                          for frames in (dpc, opera) if frames)
    return lines, (dpc_clear or opera_clear) and not fresh_detection


def rain_verification(data, now, config, radar_clear):
    latest = [data[key][0] for key in ("dpc", "opera") if data.get(key)]
    fresh = [frame for frame in latest if radar.fresh(frame, now, config)]
    if any(frame["nearest_rain_km"] is not None for frame in fresh):
        return "wet_detection"
    if radar_clear:
        return "clear"
    if fresh:
        return "incomplete_coverage"
    return "stale" if latest else "unavailable"


def exposure_reasons(hours, estimates, data, now, config):
    reasons = list(dict.fromkeys(reason for _, metrics in hours for reason in metrics["reasons"]))
    limit = config["rain_probability_max_pct"]
    if any(total is None for total, _ in estimates.values()):
        reasons.append("whole-window ensemble estimate unavailable")
    if any(total is not None and total > limit for total, _ in estimates.values()):
        reasons.append(f"whole-window ensemble rain chance exceeds {limit:g}%")
    return reasons + forecast_age_issues(data, now, config)


def outdoor_call(args, best, forecast_reasons, radar_clear, bulletin_valid, etna, *, local_weather=True):
    if args.checks == "unsafe":
        return "KEEP IT INSIDE", "You flagged a problem in the live checks."
    if best is None:
        return "KEEP IT INSIDE", "No useful remaining imaging window met the configured limits."
    if forecast_reasons:
        return "BRING IT IN BEFORE BED", "The full exposure window failed the weather checks. Consider only the attended window below."
    if not local_weather:
        return "ATTENDED IMAGING ONLY", "Use the forecast window while someone is present."
    if args.mode == "report":
        return "RECHECK BEFORE LEAVING IT OUT", "The forecast passed. Review the live conditions before setup and again before sleep."
    if not radar_clear:
        return "BRING IT IN BEFORE BED", "The automatic radar check could not establish fresh local coverage without echoes."
    if not bulletin_valid or not etna:
        return "BRING IT IN BEFORE BED", "An official bulletin or Etna notice could not be verified for review."
    if args.checks != "clear":
        return "BRING IT IN BEFORE BED", "The live radar loop, lightning, cloud and official notice checks are pending."
    if not args.can_retrieve:
        return "BRING IT IN BEFORE BED", "The forecast passed, but nobody is confirmed able to retrieve the scope overnight."
    return equipment.LOWER_RISK_CALL, "The configured forecast and live checks passed. Local drizzle or a new shower can still occur."


def display_time(when, zone):
    return when.astimezone(zone).strftime("%H:%M %Z")


def as_number(value, unit="", decimals=0):
    return "unknown" if value is None else f"{value:.{decimals}f}{unit}"


def bedtime_rain_summary(hours, estimates, full_hours, partial_ends, data, config, exposure, fmt):
    lines = []
    models = sources.forecast_models(config)
    amount = config["ensemble_wet_hour_mm"]
    for index, (end, row) in enumerate(hours):
        if end not in partial_ends:
            continue
        start = end - plan.HOUR
        in_exposure = f"{fmt(max(start, exposure[0]))}–{fmt(min(end, exposure[1]))}"
        bucket = f"{fmt(start)}–{fmt(end)}"
        chances = ", ".join(f"{name} {as_number(hourly[index], '%', 1)}"
                            for name, (_, hourly) in estimates.items())
        wet = ", ".join(f"{models[key][0]} {rain:g} mm"
                        for key, rain in row["rain"].items() if rain > 0)
        lines.append(f"- **Partial exposure hour ({in_exposure}):** for the full {bucket} forecast bucket, "
                     f"chance of ≥{amount:g} mm is {chances}."
                     + (f" Models forecasting precipitation in that bucket: {wet}." if wet else ""))
    if partial_ends:
        lines.append("- The data resolve whole hours. The chance and amounts above cover the full bucket, "
                     "including time outside exposure.")
    if full_hours:
        full_ends = [end for end, _ in full_hours]
        full_estimates = plan.likelihoods(data, full_ends, config)
        chances = ", ".join(f"{name} {as_number(total, '%', 1)}" for name, (total, _) in full_estimates.items())
        limit = "" if partial_ends else f" (limit {config['rain_probability_max_pct']:g}% per ensemble)"
        lines.append(f"- **Full hours ({fmt(full_ends[0] - plan.HOUR)}–{fmt(full_ends[-1])}):** "
                     f"chance of any ≥{amount:g} mm hour: {chances}{limit}.")
    else:
        lines.append("- **Full hours:** none remain before retrieval.")
    return lines


def imaging_summary(windows, moon, ranked, exposure, config, targets, zone):
    if moon is None:
        return ["- **Target recommendations:** no astronomical darkness for this observing night."]

    def local_window(interval):
        start, end = interval.start.astimezone(zone), interval.end.astimezone(zone)
        start_text = start.strftime("%H:%M %Z") if start.tzname() != end.tzname() else start.strftime("%H:%M")
        end_text = end.strftime("%d %b %H:%M %Z") if start.date() != end.date() else end.strftime("%H:%M %Z")
        return f"{start_text}–{end_text} ({interval.minutes:.0f} min)"

    events = []
    for event in moon.events:
        name = "Moonrise" if event.rises else "Moonset"
        local = event.time.astimezone(zone)
        compass = ("N", "NE", "E", "SE", "S", "SW", "W", "NW")
        direction = compass[int((event.azimuth + 22.5) // 45) % len(compass)]
        events.append(f"{name} {local:%d %b %H:%M %Z} ({direction}, {round(event.azimuth) % 360}°)")
    timeline = " · ".join(events) if events else "no rise or set calculated"
    minimum = config["imaging_min_minutes"]
    usable = list(imaging.overlaps(windows, moon.dark_moon_down, minimum))
    moon_free = ", ".join(map(local_window, usable))
    if not moon_free:
        moon_down_during_exposure = any(imaging.overlaps([plan.Interval(*exposure)], moon.dark_moon_down, minimum))
        if not moon.dark_moon_down:
            moon_free = "none (Moon above the horizon throughout astronomical darkness)"
        elif not moon_down_during_exposure:
            moon_free = f"none (less than {minimum:g} min of Moon-free darkness in the remaining exposure)"
        else:
            moon_free = f"none with {minimum:g} min of usable weather remaining"
    lines = [
        f"- **Moon:** {moon.illumination:.1f}% lit and {moon.phase_trend} at astronomical dusk · {timeline}.",
        f"- **Moon-free darkness:** {', '.join(map(local_window, moon.dark_moon_down)) or 'none'}.",
        f"- **Moon-free imaging windows:** {moon_free}.",
    ]

    if not ranked and not targets:
        lines.append("- **Target recommendations:** none met the weather and target limits.")
        return lines

    selected = {}
    for row in ranked:
        key = (row.target.code if targets else row.target.emission, row.min_separation is not None)
        selected.setdefault(key, row)

    lines.append("- **Target recommendations:**")
    for (_, moon_up), row in sorted(selected.items()):
        target = row.target
        filter_name = "dual-band" if target.emission else "UV/IR-cut"
        lunar = (f"Moon up to {row.max_moon_altitude:.0f}° high, closest separation {row.min_separation:.0f}°"
                 if moon_up else "Moon below the horizon")
        lines.append(f"  - **{target.label}** · {local_window(row.interval)} · "
                     f"{filter_name} · target altitude {row.min_altitude:.0f}°–{row.max_altitude:.0f}° · {lunar}.")
    for target in targets:
        if (target.code, False) not in selected and (target.code, True) not in selected:
            lines.append(f"  - **{target.label}** · no window met the weather and target limits.")
    return lines


def make_report(args, config, night, exposure, now, data, errors, targets=(), *,
                chart_path=None, synthetic=False, previous=None, advisory=None):
    zone = ZoneInfo(config["timezone"])
    fmt = lambda when: display_time(when, zone)
    local_weather = sources.uses_local_weather(config)
    models = sources.forecast_models(config)
    model_count = len(models)
    darkness = plan.astronomical_night(night, config)
    hours, estimates = plan.hourly_weather(data, exposure, config)
    ends = [end for end, _ in hours]
    bedtime = args.mode == "bedtime"
    partial_ends = {end for end in ends if bedtime and (end - plan.HOUR < exposure[0] or end > exposure[1])}
    full_hours = [(end, row) for end, row in hours if end not in partial_ends]
    windows = plan.weather_windows(hours, exposure, darkness, config)
    moon = imaging.moon_night(darkness, config) if darkness else None
    ranked = imaging.target_windows(windows, moon, targets or imaging.default_targets(config), config) if windows else []
    best = windows[0] if windows else None
    reasons = exposure_reasons(hours, estimates, data, now, config)
    radar_data = data.get("radar", {})
    radar_lines, radar_clear = radar_review(radar_data, now, config) if local_weather else ([], False)
    verification = rain_verification(radar_data, now, config, radar_clear) if local_weather else "unavailable"
    bulletin = data.get("Sicily bulletin")
    through_date = bulletin["through_date"] if bulletin else None
    bulletin_valid = bool(through_date and through_date >= (exposure[1] - timedelta(microseconds=1)).astimezone(zone).date())
    etna = data.get("Etna VONA")
    verdict, explanation = outdoor_call(args, best, reasons, radar_clear, bulletin_valid, etna,
                                        local_weather=local_weather)
    assessment = {
        "outdoor_call": verdict,
        "explanation": explanation,
        "ensemble_rain_pct": {name: total for name, (total, _) in estimates.items()},
        "best_weather_window": [best.start, best.end] if best else None,
        "weather_windows": [[window.start, window.end] for window in windows],
        "target_windows": [
            {"target": row.target.code, "start": row.interval.start, "end": row.interval.end,
             "label": row.target.label, "moon_up": row.min_separation is not None,
             "min_altitude": row.min_altitude, "max_altitude": row.max_altitude,
             "min_moon_separation": row.min_separation}
            for row in ranked
        ],
        "darkness": [darkness.start, darkness.end] if darkness else None,
        "weather_models": {key: name for key, (name, _) in models.items()},
        "hourly": [
            {"start": end - plan.HOUR, "end": end, "partial": end in partial_ends,
             "exposed_start": max(end - plan.HOUR, exposure[0]), "exposed_end": min(end, exposure[1]),
             "ensemble_rain_pct": {name: by_hour[index] for name, (_, by_hour) in estimates.items()}, **row}
            for index, (end, row) in enumerate(hours)
        ],
        "exposure_flags": reasons,
        "radar_clear": radar_clear,
        "rain_verification": verification,
        "equipment_evidence": equipment.describe(args.mode, verdict, exposure, now, radar_data, config),
    }

    heading = "Bedtime refresh" if bedtime else "Afternoon report"
    lines = [
        f"# {'Catania Sky Watch' if local_weather else 'Sky Watch'} · {heading} · {night:%d %b %Y}", "",
        f"**{verdict}.** {explanation}", "",
        f"- **Site and exposure:** {config['location']} · {fmt(exposure[0])}–{fmt(exposure[1])} · updated {fmt(now)}.",
    ]
    dark_text = f"{fmt(darkness.start)}–{fmt(darkness.end)}" if darkness else "none this observing night"
    lines.append(f"- **Astronomical darkness:** {dark_text}.")
    if not local_weather:
        lines.append("- **Rain verification unavailable.** This site uses forecasts for attended imaging.")
    if best:
        lines.append(f"- **Best weather window for imaging:** {fmt(best.start)}–{fmt(best.end)} ({best.minutes:.0f} min).")
    else:
        lines.append("- **Best weather window for imaging:** none met the limits.")
    lines.extend(imaging_summary(windows, moon, ranked, exposure, config, targets, zone))
    if bedtime and previous is not None:
        comparison = changes.compare_windows(previous, assessment, exposure, config)
        assessment["bedtime_comparison"] = comparison
        lines.extend(changes.render(previous, assessment, data, exposure, config, comparison=comparison))
    if advisory and "directional_cloud" in advisory:
        lines.extend(advisories.directional_lines(advisory["directional_cloud"], zone))
    if advisory and "sky_quality" in advisory:
        lines.extend(advisories.quality_lines(advisory["sky_quality"], zone))
    dark_hours = [row for end, row in hours if darkness
                  and max(end - plan.HOUR, exposure[0], darkness.start) < min(end, exposure[1], darkness.end)]
    peak_clear = max((row["clear_models"] for row in dark_hours), default=None)
    if peak_clear is not None:
        lines.append(f"- **Cloud agreement in darkness:** at best {peak_clear}/{model_count} models met all four cloud limits "
                     f"(need {config['cloud_agreement_min_models']}).")
    if bedtime:
        if local_weather:
            airport = observations.recent_airport(data.get("recent_airport"), config["latitude"], config["longitude"], zone)
            cloud = satellite.recent_clouds(data.get("recent_satellite"), zone)
            lines += ["", "### Recent observations", "", f"- {airport}", f"- {cloud}", *radar_lines]
        lines += ["", "### Forecast through retrieval", ""]
        lines.extend(bedtime_rain_summary(hours, estimates, full_hours, partial_ends, data, config, exposure, fmt))
    totals = ", ".join(f"{name} {as_number(total, '%', 1)}" for name, (total, _) in estimates.items())
    limit = config["rain_probability_max_pct"]
    if partial_ends:
        lines.append(f"- **Conservative exposure check (all overlapping buckets):** {totals} "
                     f"(limit {limit:g}% per ensemble).")
    elif not bedtime:
        lines.append(f"- **Chance of any ≥{config['ensemble_wet_hour_mm']:g} mm hour during exposure:** "
                     f"{totals} (limit {limit:g}% per ensemble).")
    first = next(((end, row) for end, row in full_hours if any(amount > 0 for amount in row["rain"].values())), None)
    scope = " in full hours" if partial_ends else ""
    if first:
        end, row = first
        wet = ", ".join(f"{models[key][0]} {amount:g} mm" for key, amount in row["rain"].items() if amount > 0)
        lines.append(f"- **First modelled precipitation{scope}:** hour {fmt(end - plan.HOUR)}–{fmt(end)} · {wet}.")
    elif full_hours:
        if all(len(row["rain"]) == model_count for _, row in full_hours):
            lines.append(f"- **Deterministic precipitation{scope}:** no measurable precipitation forecast.")
        else:
            lines.append(f"- **Deterministic precipitation{scope}:** incomplete model coverage.")
    gusts = [row["gust"] for _, row in hours if row["gust"] is not None]
    humidity = [row["humidity"] for _, row in hours if row["humidity"] is not None]
    dew = [row["dew_spread"] for _, row in hours if row["dew_spread"] is not None]
    lines.append(f"- **Worst forecast conditions:** gust {as_number(max(gusts, default=None), ' km/h')}, "
                 f"median-model humidity {as_number(min(humidity, default=None), '%')} to {as_number(max(humidity, default=None), '%')}, "
                 f"median air–dew spread down to {as_number(min(dew, default=None), '°C', 1)}.")
    if reasons:
        lines.append(f"- **Exposure flags:** {', '.join(reasons)}.")
    if bedtime and local_weather:
        lines.append("- **Phone backup:** [Rain Alarm](https://www.rain-alarm.com/). "
                     "Confirm local coverage and that notifications can reach someone able to retrieve the scope.")
    else:
        lines.extend(radar_lines)
    if local_weather and bulletin:
        suffix = "covers the retrieval date" if bulletin_valid else "coverage through retrieval unconfirmed"
        lines.append(f"- **Sicily bulletin:** [{bulletin['title']}]({bulletin['url']}) ({suffix}). Review the Catania-area warning.")
    elif local_weather:
        lines.append(f"- **Sicily bulletin:** [manual check required]({sources.ALERTS_PAGE}).")
    if local_weather and etna:
        lines.append(f"- **Etna:** [latest INGV aviation code {etna['code']}]({etna['url']}) "
                     f"({etna['issued'].astimezone(zone):%d %b %Y %H:%M %Z}). Read ash and plume details if active.")
        if etna["code"] != "GREEN":
            details = etna.get("ash_details", {})
            if details:
                lines.append("  - " + " · ".join(f"{name.replace('_', ' ')} {value}" for name, value in details.items()))
            else:
                lines.append("  - Ash details require opening the notice.")
    elif local_weather:
        lines.append(f"- **Etna:** [latest notice unavailable]({sources.ETNA_PAGE}).")
    runs = []
    for key, (name, _) in (models | sources.ENSEMBLES).items():
        run = data.get(f"run:{key}")
        stamp = run.get("initialized") if isinstance(run, dict) else None
        try:
            issued = datetime.fromtimestamp(stamp, UTC).astimezone(zone).strftime("%d %b %H:%M %Z") if plan.valid(stamp) else "unknown"
        except (ValueError, OSError, OverflowError):
            issued = "unknown"
        runs.append(f"{name} {issued}")
    lines += ["", f"Latest published model initializations · {', '.join(runs)}.", ""]
    if local_weather:
        lines += [f"[Compare models]({METEOBLUE}) · [Cloud layers and seeing]({SEEING})", ""]
    if not synthetic:
        lines += ["Forecast data from [Open-Meteo](https://open-meteo.com/) under "
                  "[CC BY 4.0](https://creativecommons.org/licenses/by/4.0/).", ""]
    if errors:
        lines += ["Unavailable feeds · " + ", ".join(f"{name} ({error})" for name, error in errors.items()), ""]
    if chart_path is not None and hours and exposure[0] < exposure[1]:
        from .forecast_plot import render_forecast

        subtitle = f"{night:%d %b %Y} · {heading} · updated {fmt(now)}"
        with chart_lock:
            render_forecast(chart_path, subtitle, exposure, darkness, hours, estimates, config, partial_ends=partial_ends)
        lines += [f"![Hourly forecast for rain, cloud cover, humidity and dew-point spread]({chart_path.name})", ""]
    model_columns = ("ECMWF", "GFS", "ICON‑2I", "ICON‑EU", "UKMO") if local_weather else tuple(
        name for name, _ in models.values()
    )
    columns = ("Hour ending", *(f"{name} mm" for name in model_columns), "ENS / GEFS",
               "Total / low / mid / high cloud", "Gust km/h", "Clear models")
    lines += [
        "<details><summary>Hourly forecast and model rain amounts</summary>", "",
        "Rain and gusts are for the preceding hour. Clouds are medians across the models at the listed time.", "",
        "| " + " | ".join(columns) + " |",
        "| --- |" + " ---: |" * model_count + " --- | --- | ---: | ---: |",
    ]
    for index, (end, row) in enumerate(hours):
        rain = " | ".join(as_number(row["rain"].get(key), decimals=1) for key in models)
        probabilities = " / ".join(as_number(by_hour[index], "%", 1) for _, by_hour in estimates.values())
        clouds = " / ".join(as_number(row["clouds"][key], "%") for key in plan.CLOUD_FIELDS)
        hour_label = f"{fmt(end)} (partial exposure)" if end in partial_ends else fmt(end)
        lines.append(f"| {hour_label} | {rain} | {probabilities} | {clouds} | {as_number(row['gust'])} | {row['clear_models']}/{model_count} |")
    lines += ["", "</details>", ""]
    return "\n".join(lines), assessment


@dataclass(frozen=True)
class ReportRequest:
    mode: str
    checks: str = "pending"
    can_retrieve: bool = False


@dataclass(frozen=True)
class ReportResult:
    name: str
    markdown: str
    snapshot: dict
    chart_path: Path | None

    @property
    def assessment(self):
        return self.snapshot["assessment"]


@dataclass(frozen=True)
class WeeklyResult:
    markdown: str
    rows: list
    calendar: bytes


def json_snapshot(value):
    return json.loads(json.dumps(value, default=lambda item: (
        item.isoformat() if isinstance(item, date) else str(item)
    )), parse_constant=lambda _nonfinite: None)


def report_snapshot(request, config, night, exposure, now, data, errors, assessment, *, target_names=(),
                    coordinates=(), advisory=None, synthetic=False):
    payload = {
        "generated_utc": now, "mode": request.mode, "night": night, "exposure": exposure,
        "config": config, "data": data, "errors": errors, "manual_checks": request.checks,
        "can_retrieve": request.can_retrieve, "targets": list(target_names), "coordinates": list(coordinates),
        "assessment": assessment,
    }
    if advisory:
        payload["advisory"] = advisory
    if synthetic:
        payload["synthetic"] = True
    return json_snapshot(payload)


def utc_now():
    return datetime.now(UTC)


def run_report(config, archive, *, mode="report", target_names=(), coordinates=(), checks="pending",
               can_retrieve=False, directional_cloud=False, sky_quality=False, clock=None, provider=None, targets=None):
    """Fetch, render and archive one report using a validated site configuration."""
    if mode not in ("report", "bedtime"):
        raise ValueError("report mode must be report or bedtime")
    if checks not in ("pending", "clear", "unsafe") or type(can_retrieve) is not bool:
        raise ValueError("invalid manual checks or retrieval setting")
    if mode == "report" and (checks != "pending" or can_retrieve):
        raise ValueError("live check flags apply to the bedtime refresh")
    request = ReportRequest(mode, checks, can_retrieve)
    targets = imaging.select_targets(target_names, coordinates) if targets is None else targets
    if directional_cloud:
        if len(targets) != 1:
            raise ValueError("directional cloud requires exactly one target")
        advisories.observer_elevation(config)

    clock = clock or utc_now
    provider = provider or get_data
    initial = clock().astimezone(UTC)
    bedtime = mode == "bedtime"
    night, exposure = plan.exposure_window(initial, config, bedtime)
    data, errors = provider(config, exposure, bedtime, initial)
    now = clock().astimezone(UTC)
    if bedtime:
        exposure = max(exposure[0], now), exposure[1]
    archive.mkdir(parents=True, exist_ok=True)
    advisory = {}
    cache = archive / "advisory-cache"
    if directional_cloud:
        advisory["directional_cloud"] = advisories.directional_cloud(
            config, targets[0], exposure, now, data.get("models", {}), cache, night=night,
        )
    if sky_quality:
        advisory["sky_quality"] = advisories.sky_quality(config, exposure, now, cache)
    if advisory:
        now = clock().astimezone(UTC)
        if bedtime:
            exposure = max(exposure[0], now), exposure[1]
    previous = changes.afternoon(archive, night, config, now) if bedtime else None
    name = f"{night.isoformat()}_{initial:%Y%m%dT%H%M%S.%fZ}_{mode}"
    chart_path = archive / f"{name}.png"
    report, assessment = make_report(request, config, night, exposure, now, data, errors, targets,
                                     chart_path=chart_path, previous=previous, advisory=advisory)
    snapshot = report_snapshot(request, config, night, exposure, now, data, errors, assessment,
                               target_names=target_names, coordinates=coordinates, advisory=advisory)
    history.write_json(archive / f"{name}.json", snapshot)
    history.atomic_write(archive / f"{name}.md", report)
    history.atomic_write(archive / f"latest-{mode}.md", report)
    return ReportResult(name, report, snapshot, chart_path if chart_path.is_file() else None)


def run_week(config, *, days=7, twilight="astronomical", target_names=(), coordinates=(), now=None,
             provider=None, targets=None, selected_target=None):
    """Return a structured weekly forecast, Markdown report and CRLF calendar."""
    now = utc_now() if now is None else now
    targets = imaging.select_targets(target_names, coordinates) if targets is None else targets
    rows, markdown = weekly.collect(config, targets, now, days=days, twilight=twilight, provider=provider,
                                    selected_target=selected_target)
    calendar = weekly.calendar_bytes(rows, now, config["site_id"], selected_target=selected_target)
    weekly_rows = []
    for row in rows:
        candidate = row["target"]
        target = {
            "target": candidate.target.code, "label": candidate.target.label,
            "start": candidate.interval.start, "end": candidate.interval.end,
            "moon_up": candidate.min_separation is not None,
        } if candidate else None
        weekly_rows.append(row | {"target": target})
    return WeeklyResult(markdown, json_snapshot(weekly_rows), calendar)


def run_demo(*, output_dir=None):
    """Render the Sydney demo using synthetic data and no network calls."""
    from .demo_replay import SYDNEY_NOW, SYDNEY_PROFILE, clear_forecast

    config = validate_profile(json.loads(SYDNEY_PROFILE.read_text(encoding="utf-8")))
    request = ReportRequest("report")
    night, exposure = plan.exposure_window(SYDNEY_NOW, config, bedtime=False)
    data = clear_forecast(exposure, SYDNEY_NOW, sources.forecast_models(config))
    chart_path = None
    if output_dir is not None:
        output_dir.mkdir(parents=True, exist_ok=True)
        chart_path = output_dir / "forecast.png"
    report, assessment = make_report(request, config, night, exposure, SYDNEY_NOW, data, {},
                                     chart_path=chart_path, synthetic=True)
    report = "**Offline demo using synthetic weather.**\n\n" + report
    if output_dir is not None:
        history.atomic_write(output_dir / "report.md", report)
    snapshot = report_snapshot(request, config, night, exposure, SYDNEY_NOW, data, {}, assessment, synthetic=True)
    return ReportResult("demo", report, snapshot, chart_path)



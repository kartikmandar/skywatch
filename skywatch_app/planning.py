"""Observing windows and conservative exposure rules."""

from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta
from math import degrees, isfinite
from statistics import mean, median
from zoneinfo import ZoneInfo

import ephem

from .sources import ENSEMBLES, FIELDS, MODEL_FAMILIES, forecast_models, uses_local_weather

HOUR = timedelta(hours=1)
CLOUD_FIELDS = {
    "total": "cloud_cover", "low": "cloud_cover_low",
    "mid": "cloud_cover_mid", "high": "cloud_cover_high",
}


@dataclass(frozen=True)
class Interval:
    start: datetime
    end: datetime

    @property
    def minutes(self):
        return (self.end - self.start).total_seconds() / 60


def exposure_window(now, config, bedtime):
    local = now.astimezone(ZoneInfo(config["timezone"]))
    night = local.date()
    previous_night = night - timedelta(days=1)
    if bedtime:
        previous_start, previous_end = scheduled_exposure(previous_night, config)
        if previous_start <= now < previous_end:
            return previous_night, (now, previous_end)
    start, end = scheduled_exposure(night, config)
    return night, (max(start, now), end)


def scheduled_utc(day, clock, zone, *, latest=False):
    local = datetime.combine(day, clock)
    first = local.replace(tzinfo=zone, fold=0).astimezone(UTC)
    last = local.replace(tzinfo=zone, fold=1).astimezone(UTC)
    if first > last:
        # The spring-forward gap is resolved by moving the scheduled time forward.
        return first
    return last if latest else first


def scheduled_exposure(night, config):
    zone = ZoneInfo(config["timezone"])
    setup = time.fromisoformat(config["setup"])
    retrieve = time.fromisoformat(config["retrieve"])
    start = scheduled_utc(night, setup, zone)
    end = scheduled_utc(night + timedelta(days=1), retrieve, zone, latest=True)
    return start, end


def hour_ends(start, end):
    if start >= end:
        return
    hour = start.replace(minute=0, second=0, microsecond=0) + HOUR
    while hour - HOUR < end:
        yield hour
        hour += HOUR


def observer(config):
    site = ephem.Observer()
    site.lat = str(config["latitude"])
    site.lon = str(config["longitude"])
    site.pressure = 0
    site.horizon = "-18"
    return site


def solar_crossing(site, sun, after, *, rises):
    site.date = after
    crossing = site.next_rising if rises else site.next_setting
    try:
        return crossing(sun, use_center=True).datetime().replace(tzinfo=UTC)
    except ephem.CircumpolarError:
        return None


def astronomical_night(night, config, *, sun_altitude=-18):
    site = observer(config)
    site.horizon = str(sun_altitude)
    zone = ZoneInfo(config["timezone"])
    noon = datetime.combine(night, time(12), zone).astimezone(UTC)
    next_noon = datetime.combine(night + timedelta(days=1), time(12), zone).astimezone(UTC)
    site.date = noon
    sun = ephem.Sun(site)
    dusk = noon if sun.alt < site.horizon else solar_crossing(site, sun, noon, rises=False)
    intervals = []
    while dusk is not None and dusk < next_noon:
        dawn = min(solar_crossing(site, sun, dusk, rises=True) or next_noon, next_noon)
        if dusk < dawn:
            intervals.append(Interval(dusk, dawn))
        dusk = solar_crossing(site, sun, dawn, rises=False) if dawn < next_noon else None
    # At unusual latitude or civil-time boundaries a second fragment can occur near noon.
    return max(intervals, key=lambda interval: interval.minutes, default=None)


def moon_at(when, config):
    site = observer(config)
    site.date = when
    moon = ephem.Moon(site)
    return moon.phase, degrees(moon.alt)


def valid(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and isfinite(value)


def at(series, index):
    return series[index] if isinstance(series, (list, tuple)) and index is not None and index < len(series) else None


def sample_models(data, ends, config=None):
    models = forecast_models({} if config is None else config)
    positions = {stamp: index for index, stamp in enumerate(data.get("time", []))}
    return [{
        name: {field: at(data.get(f"{field}_{name}", []), positions.get(int(end.timestamp()))) for field in FIELDS}
        for name in models
    } for end in ends]


def sample_ensemble(data, ends, expected, cutoff):
    positions = {stamp: index for index, stamp in enumerate(data.get("time", []))}
    member_series = [data[key] for key in data if key == "precipitation" or key.startswith("precipitation_member")]
    hours = []
    if len(member_series) != expected:
        return None, [None] * len(ends)
    wet_members = set()
    for end in ends:
        index = positions.get(int(end.timestamp()))
        samples = [at(member, index) for member in member_series]
        if any(not valid(value) for value in samples):
            hours.append(None)
            continue
        wet = {member for member, value in enumerate(samples) if value >= cutoff}
        wet_members.update(wet)
        hours.append(100 * len(wet) / expected)
    return (100 * len(wet_members) / expected if ends and all(value is not None for value in hours) else None), hours


def likelihoods(data, ends, config):
    estimates = {}
    for key, (name, count) in ENSEMBLES.items():
        estimates[name] = sample_ensemble(data.get(key, {}), ends, count, config["ensemble_wet_hour_mm"])
    return estimates


def hourly_weather(data, exposure, config):
    ends = list(hour_ends(*exposure))
    estimates = likelihoods(data, ends, config)
    samples = sample_models(data.get("models", {}), ends, config)
    hours = [(end, summarize_hour(rows, [by_hour[index] for _, by_hour in estimates.values()], config))
             for index, (end, rows) in enumerate(zip(ends, samples))]
    return hours, estimates


def summarize_hour(samples, probabilities, config):
    complete = all(valid(value) for fields in samples.values() for value in fields.values())
    rain = {model: row["precipitation"] for model, row in samples.items() if valid(row["precipitation"])}
    gusts = [row["wind_gusts_10m"] for row in samples.values() if valid(row["wind_gusts_10m"])]
    humidity = [row["relative_humidity_2m"] for row in samples.values() if valid(row["relative_humidity_2m"])]
    spreads = [row["temperature_2m"] - row["dew_point_2m"] for row in samples.values()
               if valid(row["temperature_2m"]) and valid(row["dew_point_2m"])]
    clouds = {}
    for key, field in CLOUD_FIELDS.items():
        values = [row[field] for row in samples.values() if valid(row[field])]
        clouds[key] = median(values) if values else None

    eligible_clouds = sum(
        all(valid(row[field]) and row[field] <= config["cloud_limits_pct"][key] for key, field in CLOUD_FIELDS.items())
        for row in samples.values()
    )
    thunder = any(valid(row["weather_code"]) and row["weather_code"] >= 95 for row in samples.values())
    wet_groups = {MODEL_FAMILIES.get(model, model)
                  for model, amount in rain.items() if amount >= config["ensemble_wet_hour_mm"]}
    reasons = []
    if not complete or any(chance is None for chance in probabilities):
        reasons.append("forecast data incomplete")
    if max(rain.values(), default=0) >= config["single_model_veto_mm"] or len(wet_groups) >= 2:
        reasons.append("deterministic precipitation")
    if any(chance is not None and chance > config["rain_probability_max_pct"] for chance in probabilities):
        reasons.append("hourly ensemble rain chance")
    if thunder:
        reasons.append("thunderstorm forecast")
    if gusts and max(gusts) > config["gust_max_kmh"]:
        reasons.append("gust limit")
    if humidity and (median(humidity) > config["humidity_max_pct"] or median(humidity) < config["humidity_min_pct"]):
        reasons.append("humidity outside ZWO operating range" if uses_local_weather(config)
                       else "humidity outside configured range")
    if spreads and median(spreads) <= config["dew_spread_min_c"]:
        reasons.append("dew point close to air temperature")

    return {
        "rain": rain, "clouds": clouds, "clear_models": eligible_clouds,
        "gust": max(gusts, default=None), "humidity": median(humidity) if humidity else None,
        "dew_spread": median(spreads) if spreads else None, "reasons": reasons,
    }


def weather_windows(hours, exposure, darkness, config):
    if darkness is None:
        return []
    runs = []
    segment = []
    for end, metrics in hours:
        start = max(end - HOUR, exposure[0], darkness.start)
        stop = min(end, exposure[1], darkness.end)
        if (start < stop and not metrics["reasons"]
                and metrics["clear_models"] >= config["cloud_agreement_min_models"]):
            if segment and start != segment[-1][0].end:
                runs.append(segment)
                segment = []
            segment.append((Interval(start, stop), metrics))
        elif segment:
            runs.append(segment)
            segment = []
    if segment:
        runs.append(segment)

    candidates = []
    for run in runs:
        interval = Interval(run[0][0].start, run[-1][0].end)
        if interval.minutes < config["imaging_min_minutes"]:
            continue
        _, altitude = moon_at(interval.start + (interval.end - interval.start) / 2, config)
        cloud_cost = mean(row["clouds"]["total"] + row["clouds"]["high"] for _, row in run)
        candidates.append((interval, cloud_cost, altitude))

    candidates.sort(key=lambda item: (item[0].minutes, -item[1], -max(item[2], 0)), reverse=True)
    return [interval for interval, _, _ in candidates]

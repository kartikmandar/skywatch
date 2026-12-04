"""Collect the forecast and observations enabled for a site."""

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date

from . import observations
from . import radar
from . import satellite
from . import sources
from .planning import valid

FEED_ERRORS = (OSError, ValueError, TypeError, KeyError, IndexError, RuntimeError)


def get_data(config, exposure, bedtime, now, *, local_checks=True):
    models = {key: domain for key, (_, domain) in sources.forecast_models(config).items()}
    if "icon_eu" in models and now.astimezone(UTC).date() >= date(2026, 11, 30):
        models["icon_eu"] = "dwd_icon_eu_native"
    models.update({key: key for key in sources.ENSEMBLES})

    with ThreadPoolExecutor(max_workers=12) as pool:
        jobs = {"models": pool.submit(sources.forecast, config, exposure)}
        if local_checks and sources.uses_local_weather(config):
            jobs.update({
                "radar": pool.submit(radar.radar_status, config, bedtime),
                "Sicily bulletin": pool.submit(sources.sicily_bulletin),
                "Etna VONA": pool.submit(sources.etna_notice),
            })
            if bedtime:
                jobs["recent_airport"] = pool.submit(observations.metars, now - observations.RECENT_AIRPORT, now)
                jobs["recent_satellite"] = pool.submit(satellite.collect, now - satellite.RECENT_CLOUDS, now, config)
        for key in sources.ENSEMBLES:
            jobs[key] = pool.submit(sources.ensemble, config, exposure, key)
        for key, domain in models.items():
            jobs[f"run:{key}"] = pool.submit(sources.model_run, domain)

        data, errors = {}, {}
        for key, job in jobs.items():
            try:
                data[key] = job.result()
            except FEED_ERRORS as exc:
                errors[key] = type(exc).__name__
    return data, errors


def forecast_age_issues(data, now, config):
    issues = []
    for key, (name, _) in (sources.forecast_models(config) | sources.ENSEMBLES).items():
        run = data.get(f"run:{key}")
        if not isinstance(run, dict) or not valid(run.get("initialized")) or not valid(run.get("cycle")):
            issues.append(f"{name} run time unavailable")
            continue
        # Allow one normal model cycle plus distribution lag.
        age = now.timestamp() - run["initialized"]
        if run["cycle"] <= 0 or not 0 <= age <= run["cycle"] + 8 * 3600:
            issues.append(f"{name} forecast run stale or invalid")
    return issues

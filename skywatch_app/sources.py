"""Forecast and observations from the public provider endpoints."""

import json
import re
from datetime import UTC, datetime
from html import unescape
from math import isfinite
from pathlib import Path
from shutil import which
from subprocess import SubprocessError, run
from urllib.parse import urlencode, urljoin
from urllib.request import Request, urlopen

MODELS = {
    "ecmwf_ifs": ("ECMWF IFS", "ecmwf_ifs"),
    "ncep_gfs_global": ("NOAA GFS", "ncep_gfs013"),
    "italia_meteo_arpae_icon_2i": ("Italy ICON-2I", "italia_meteo_arpae_icon_2i"),
    "icon_eu": ("DWD ICON-EU", "dwd_icon_eu"),
    "ukmo_global_deterministic_10km": ("UK Met Office", "ukmo_global_deterministic_10km"),
}
GLOBAL_MODELS = {key: MODELS[key] for key in ("ecmwf_ifs", "ncep_gfs_global", "ukmo_global_deterministic_10km")}
# ICON-2I uses ECMWF boundary data, so these count as one family for the rain veto.
MODEL_FAMILIES = {"italia_meteo_arpae_icon_2i": "ecmwf_ifs"}
ENSEMBLES = {
    "ecmwf_ifs025_ensemble": ("ECMWF ENS", 51),
    "ncep_gefs025": ("NOAA GEFS", 31),
}
FIELDS = (
    "precipitation", "cloud_cover", "cloud_cover_low", "cloud_cover_mid",
    "cloud_cover_high", "temperature_2m", "dew_point_2m",
    "relative_humidity_2m", "wind_gusts_10m", "weather_code",
)

FORECAST_API = "https://api.open-meteo.com/v1/forecast"
ENSEMBLE_API = "https://ensemble-api.open-meteo.com/v1/ensemble"
RADAR_MAP = "https://radar.protezionecivile.it/"
RADAR_API = "https://radar-api.protezionecivile.it/"
RADAR_HEADERS = {"Origin": RADAR_MAP.rstrip("/"), "Referer": RADAR_MAP}
ALERTS_PAGE = "https://www.protezionecivilesicilia.it/it/news/?pageid=75"
ETNA_PAGE = "https://soweb.ct.ingv.it/sezioniesterne/Comunicati/ComunicatiVonaN.php?I=0"


def uses_local_weather(config):
    preset = config.get("provider_preset", "catania")
    if preset not in ("catania", "global"):
        raise ValueError("provider_preset must be 'catania' or 'global'")
    return preset == "catania"


def forecast_models(config):
    return MODELS if uses_local_weather(config) else GLOBAL_MODELS


def fetch(url, *, headers=None, body=None, limit=5_000_000, context=None, timeout=12):
    headers = {"User-Agent": "CataniaSkyWatch/1.0", **(headers or {})}
    if body is not None:
        headers["Content-Type"] = "application/json"
        body = json.dumps(body).encode()
    with urlopen(Request(url, data=body, headers=headers), timeout=timeout, context=context) as response:
        data = response.read(limit + 1)
    if len(data) > limit:
        raise ValueError("response exceeds the permitted size")
    return data


def get_json(url, **kwargs):
    return json.loads(fetch(url, **kwargs))


def forecast_query(config, window, **params):
    return urlencode({
        "latitude": config["latitude"], "longitude": config["longitude"],
        "cell_selection": "land", "wind_speed_unit": "kmh", "timezone": "GMT",
        "timeformat": "unixtime",
        "start_date": window[0].astimezone(UTC).date().isoformat(),
        "end_date": window[1].astimezone(UTC).date().isoformat(),
        **params,
    })


def hourly_payload(url):
    hourly = get_json(url)["hourly"]
    if not isinstance(hourly, dict) or not isinstance(hourly.get("time"), list):
        raise ValueError("invalid hourly forecast data")
    return hourly


def forecast(config, window):
    query = forecast_query(config, window, models=",".join(forecast_models(config)), hourly=",".join(FIELDS))
    return hourly_payload(f"{FORECAST_API}?{query}")


def ensemble(config, window, model):
    query = forecast_query(config, window, models=model, hourly="precipitation")
    return hourly_payload(f"{ENSEMBLE_API}?{query}")


def model_run(domain):
    url = f"https://api.open-meteo.com/data/{domain}/static/meta.json"
    meta = get_json(url)
    run = {
        "initialized": meta["last_run_initialisation_time"],
        "available": meta["last_run_availability_time"],
        "cycle": meta["update_interval_seconds"],
    }
    try:
        if any(type(value) not in (int, float) or not isfinite(value) for value in run.values()) or run["cycle"] <= 0:
            raise ValueError("invalid model run metadata")
        datetime.fromtimestamp(run["initialized"], UTC)
        datetime.fromtimestamp(run["available"], UTC)
    except OverflowError as exc:
        raise ValueError("model run metadata is out of range") from exc
    return run


def notice_text(fragment):
    return " ".join(unescape(re.sub(r"<[^>]+>", " ", fragment)).split())


def sicily_bulletin():
    page = fetch(ALERTS_PAGE).decode(errors="replace")
    for href, label in re.findall(r'<a\s[^>]*href=["\']([^"\']+)["\'][^>]*>(.*?)</a>', page, re.S | re.I):
        title = notice_text(label)
        if re.search(r"avviso rischio idrogeologico", title, re.I):
            dates = re.search(r"(\d{1,2})\s*[-–]\s*(\d{1,2})/(\d{1,2})/(\d{4})", title)
            if dates:
                end = datetime(int(dates[4]), int(dates[3]), int(dates[2])).date()
            else:
                end = None
            return {"title": title, "through_date": end, "url": urljoin(ALERTS_PAGE, href)}
    raise ValueError("could not identify the latest regional bulletin")


def etna_notice():
    page = fetch(ETNA_PAGE).decode(errors="replace")
    events = []
    for row in re.findall(r"<tr\b[^>]*>(.*?)</tr>", page, re.S | re.I):
        line = notice_text(row)
        match = re.match(r"ETNA\s+(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d)\s+Aviation Color Code:\s+(GREEN|YELLOW|ORANGE|RED)\b", line, re.I)
        link = re.search(r'href=["\']([^"\']*VONA_Etna_[^"\']+)["\']', row, re.I)
        if match and link:
            when = datetime.fromisoformat(match[1]).replace(tzinfo=UTC)
            events.append({"issued": when, "code": match[2].upper(), "url": urljoin(ETNA_PAGE, link[1])})
    if not events:
        raise ValueError("could not identify an Etna-specific INGV notice")
    latest = max(events, key=lambda event: event["issued"])
    if latest["code"] != "GREEN":
        latest["ash_details"] = etna_ash_details(latest["url"])
    return latest


def etna_ash_details(url):
    command = which("pdftotext")
    if command is None and Path("/opt/homebrew/bin/pdftotext").is_file():
        command = "/opt/homebrew/bin/pdftotext"
    if command is None:
        return {}
    try:
        result = run([command, "-layout", "-", "-"], input=fetch(url), capture_output=True, check=True, timeout=5)
    except (OSError, SubprocessError, ValueError):
        return {}
    body = result.stdout.decode(errors="replace")
    fields = {"activity": 11, "cloud_height": 12, "plume": 13}
    details = {}
    # Fixed-layout PDFs can put the next field's value before its label.
    # Keep the first line keyed to each label and link the complete notice.
    for name, field in fields.items():
        line = re.search(rf"^\s*\({field}\)[^:\n]+:[ \t]*([^\n]+)$", body, re.M)
        if line and line[1].strip():
            details[name] = line[1].strip()
    return details


def latest_radar(product):
    frames = get_json(
        f"{RADAR_API}findLastProductByType?type={product}", headers=RADAR_HEADERS,
    )["lastProducts"]
    return max(frame["time"] for frame in frames if frame["productType"] == product)


def radar_image(timestamp, product="SRI", *, expected_name=None):
    link = get_json(
        f"{RADAR_API}downloadProduct", headers=RADAR_HEADERS,
        body={"productType": product, "productDate": timestamp},
    )
    if expected_name and link["key"].rsplit("/", 1)[-1] != expected_name:
        raise ValueError("unexpected file name for DPC frame")
    return fetch(link["url"], limit=25_000_000)

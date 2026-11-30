"""Moon visibility and deep-sky target tracks for the imaging windows."""

import csv
from bisect import bisect_right
from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta
from itertools import pairwise
from math import degrees
from pathlib import Path
from zoneinfo import ZoneInfo

import ephem

from .planning import Interval, observer, valid

TRACK_STEP = timedelta(minutes=5)


@dataclass(frozen=True)
class Target:
    code: str
    name: str
    ra: str
    dec: str
    emission: bool = False

    def body(self):
        body = ephem.FixedBody()
        body._ra = ephem.hours(self.ra)
        body._dec = ephem.degrees(self.dec)
        body._epoch = ephem.J2000
        return body


def load_catalog():
    groups = {"original": [], "southern": []}
    with Path(__file__).with_name("targets.csv").open(encoding="utf-8", newline="") as catalog:
        for row in csv.DictReader(catalog):
            groups[row["group"]].append(
                Target(row["code"], row["name"], row["ra"], row["dec"], row["emission"] == "1")
            )
    return tuple(groups["original"]), tuple(groups["southern"])


TARGETS, SOUTHERN_TARGETS = load_catalog()
ALL_TARGETS = TARGETS + SOUTHERN_TARGETS


def default_targets(config):
    if config.get("provider_preset") == "global":
        return ALL_TARGETS
    return TARGETS


def select_targets(names):
    names = {"".join(name.casefold().split()): name for name in names}
    targets = []
    for target in ALL_TARGETS:
        aliases = {"".join(value.casefold().split()) for value in (target.code, target.name)}
        if names.keys() & aliases:
            targets.append(target)
            for alias in aliases:
                names.pop(alias, None)
    if names:
        codes = ", ".join(target.code for target in ALL_TARGETS)
        raise ValueError(f"unknown target {', '.join(names.values())}. Available targets: {codes}")
    return tuple(targets)


def validate_settings(config):
    altitude = config["target_min_altitude_deg"]
    illumination = config["moon_bright_pct"]
    separation = [config[key] for key in ("moon_avoid_deg", "moon_bright_avoid_deg", "moon_preferred_deg")]
    if not valid(altitude) or not 0 <= altitude < 90:
        raise ValueError("target minimum altitude must be at least 0° and below 90°")
    if not valid(illumination) or not 0 <= illumination <= 100:
        raise ValueError("bright Moon illumination must be between 0 and 100 percent")
    if not all(map(valid, separation)) or not 0 <= separation[0] <= separation[1] <= separation[2] <= 180:
        raise ValueError("Moon separation limits must be ordered from 0° to 180°")
    skyline_samples(config)


def skyline_samples(config):
    points = config.get("skyline", [])
    if not isinstance(points, list) or len(points) == 1:
        raise ValueError("skyline must be empty or contain at least two azimuth/altitude pairs")
    skyline = []
    for point in points:
        if not isinstance(point, list) or len(point) != 2 or not all(map(valid, point)):
            raise ValueError("each skyline point must be [azimuth, altitude] in degrees")
        azimuth, altitude = point
        if not 0 <= azimuth < 360 or not -90 <= altitude <= 90:
            raise ValueError("skyline azimuth must be in [0°, 360°) and altitude in [-90°, 90°]")
        skyline.append((azimuth, altitude))
    if len({azimuth for azimuth, _ in skyline}) != len(skyline):
        raise ValueError("skyline azimuths must be unique")
    return sorted(skyline)


def minimum_altitude(azimuth, floor, skyline):
    if not skyline:
        return floor
    index = bisect_right(skyline, azimuth, key=lambda point: point[0])
    left_azimuth, left_altitude = skyline[index - 1]
    right_azimuth, right_altitude = skyline[index % len(skyline)]
    if index == 0:
        left_azimuth -= 360
    elif index == len(skyline):
        right_azimuth += 360
    fraction = (azimuth - left_azimuth) / (right_azimuth - left_azimuth)
    return max(floor, left_altitude + fraction * (right_altitude - left_altitude))


@dataclass(frozen=True)
class MoonEvent:
    time: datetime
    azimuth: float
    rises: bool


@dataclass(frozen=True)
class MoonNight:
    events: tuple[MoonEvent, ...]
    dark_moon_down: tuple[Interval, ...]
    dark_moon_up: tuple[Interval, ...]
    illumination: float
    phase_trend: str


def next_moon_event(site, after, rises):
    site.date = after
    body = ephem.Moon()
    crossing = site.next_rising if rises else site.next_setting
    try:
        when = crossing(body).datetime().replace(tzinfo=UTC)
    except ephem.CircumpolarError:
        return None
    site.date = when
    body.compute(site)
    return MoonEvent(when, degrees(body.az), rises)


def moon_night(darkness, config):
    site = observer(config)
    # USNO convention: mean horizontal refraction of 34 arcminutes and the upper limb.
    site.horizon = "-0:34"
    local_dusk = darkness.start.astimezone(ZoneInfo(config["timezone"]))
    noon = datetime.combine(local_dusk.date(), time(12), local_dusk.tzinfo).astimezone(UTC)
    events = []
    boundaries = [darkness.start, darkness.end]
    for rises in (True, False):
        event = next_moon_event(site, noon, rises)
        if event:
            events.append(event)
        while event and event.time < darkness.end:
            if event.time > darkness.start:
                boundaries.append(event.time)
            event = next_moon_event(site, event.time + timedelta(seconds=1), rises)

    down, up = [], []
    for start, end in pairwise(sorted(boundaries)):
        site.date = start + (end - start) / 2
        body = ephem.Moon(site)
        windows = up if body.alt + body.radius > site.horizon else down
        windows.append(Interval(start, end))

    dusk = ephem.Date(darkness.start)
    phase_trend = "waxing" if ephem.next_full_moon(dusk) < ephem.next_new_moon(dusk) else "waning"
    return MoonNight(tuple(sorted(events, key=lambda event: event.time)), tuple(down), tuple(up),
                     ephem.Moon(dusk).phase, phase_trend)


def overlaps(windows, bands, minimum_minutes):
    for window in windows:
        for band in bands:
            interval = Interval(max(window.start, band.start), min(window.end, band.end))
            if interval.minutes >= minimum_minutes:
                yield interval


@dataclass(frozen=True)
class TrackPoint:
    time: datetime
    altitude: float
    separation: float
    moon_altitude: float
    illumination: float
    azimuth: float


@dataclass(frozen=True)
class TargetWindow:
    target: Target
    interval: Interval
    min_altitude: float
    max_altitude: float
    min_separation: float | None
    max_moon_altitude: float | None


def track(body, interval, site):
    when = interval.start
    while True:
        site.date = when
        moon = ephem.Moon(site)
        body.compute(site)
        separation = ephem.separation((body.az, body.alt), (moon.az, moon.alt))
        yield TrackPoint(when, degrees(body.alt), degrees(separation), degrees(moon.alt), moon.phase,
                         degrees(body.az))
        if when == interval.end:
            break
        when = min(when + TRACK_STEP, interval.end)


def usable_tracks(points, minimum_minutes, qualifies):
    section = []
    for point in points:
        if qualifies(point):
            section.append(point)
        else:
            if section and section[-1].time - section[0].time >= timedelta(minutes=minimum_minutes):
                yield section
            section = []
    if section and section[-1].time - section[0].time >= timedelta(minutes=minimum_minutes):
        yield section


def target_windows(windows, moon, targets, config):
    minimum = config["imaging_min_minutes"]
    below = list(overlaps(windows, moon.dark_moon_down, minimum))
    above = list(overlaps(windows, moon.dark_moon_up, minimum))
    altitude = config["target_min_altitude_deg"]
    skyline = skyline_samples(config)
    preferred = config["moon_preferred_deg"]
    site = observer(config)
    candidates = []

    def above_skyline(point):
        return point.altitude >= minimum_altitude(point.azimuth, altitude, skyline)

    def meets_moon_limit(point):
        limit = config["moon_avoid_deg"]
        if point.illumination >= config["moon_bright_pct"]:
            limit = config["moon_bright_avoid_deg"]
        return point.separation >= limit

    for target in targets:
        body = target.body()
        for moon_up, intervals in ((False, below), (True, above)):
            if moon_up and not target.emission:
                continue
            for interval in intervals:
                points = list(track(body, interval, site))
                if moon_up:
                    sections = list(usable_tracks(
                        points, minimum, lambda point: above_skyline(point) and point.separation >= preferred,
                    ))
                    if not sections:
                        sections = usable_tracks(
                            points, minimum, lambda point: above_skyline(point) and meets_moon_limit(point),
                        )
                else:
                    sections = usable_tracks(points, minimum, above_skyline)
                for section in sections:
                    candidates.append(TargetWindow(
                        target, Interval(section[0].time, section[-1].time),
                        min(point.altitude for point in section), max(point.altitude for point in section),
                        min(point.separation for point in section) if moon_up else None,
                        max(point.moon_altitude for point in section) if moon_up else None,
                    ))

    # Compare windows within the three report groups (broadband, Moon-down emission, Moon-up emission).
    candidates.sort(key=lambda row: (
        row.min_separation is None or row.min_separation >= preferred,
        row.interval.minutes, row.min_altitude,
        row.min_separation if row.min_separation is not None else 0,
        -(row.max_moon_altitude or 0),
    ), reverse=True)
    return candidates

"""Several nights of attended planning from one shared forecast retrieval."""

import json
from datetime import UTC, timedelta
from hashlib import sha256
from pathlib import Path
from zoneinfo import ZoneInfo

from . import history, imaging, planning, providers, sources


CALENDAR_REMINDER_MINUTES = (5, 15, 30, 60)


def add_parser(modes, site):
    parser = modes.add_parser("week", parents=[site], help="compare upcoming attended imaging windows")
    parser.set_defaults(retrieve=None, rain_limit=None)
    parser.add_argument("--days", type=int, choices=range(1, 8), default=7, metavar="1..7")
    parser.add_argument("--twilight", choices=("astronomical", "nautical"), default="astronomical")
    parser.add_argument("--target", action="append", default=[], metavar="NAME")
    parser.add_argument("--target-only", action="store_true", help="export windows for one selected target")
    parser.add_argument("--calendar", type=Path, metavar="PATH", help="save candidate windows as an iCalendar file")
    parser.add_argument("--calendar-reminder", type=int, choices=CALENDAR_REMINDER_MINUTES, metavar="MINUTES",
                        help="include a calendar reminder 5, 15, 30 or 60 minutes before each window")
    imaging.add_coordinate_argument(parser)


def time_range(pair, zone):
    return "–".join(value.astimezone(zone).strftime("%d %b %H:%M %Z") for value in pair)


def weekly_rows(nights, now, config, data, targets, twilight, *, selected_target=None):
    minimum = config["cloud_agreement_min_models"]
    models = len(sources.forecast_models(config))
    planned_targets = (selected_target,) if selected_target is not None else targets or imaging.default_targets(config)
    for night in nights:
        start, end = planning.scheduled_exposure(night, config)
        exposure = max(start, now), end
        darkness = planning.astronomical_night(night, config, sun_altitude=-12 if twilight == "nautical" else -18)
        hours, estimates = planning.hourly_weather(data, exposure, config)
        dark_rows = [row for stamp, row in hours if darkness
                     and max(stamp - planning.HOUR, darkness.start, exposure[0]) < min(stamp, darkness.end, end)]
        windows = planning.weather_windows(hours, exposure, darkness, config)
        candidates = imaging.target_windows(windows, imaging.moon_night(darkness, config),
                                            planned_targets, config) if windows else []
        flags = list(dict.fromkeys(reason for row in dark_rows for reason in row["reasons"]))
        complete = [row for row in dark_rows if "forecast data incomplete" not in row["reasons"]]
        disagreement = sum(0 < row["clear_models"] < models for row in complete)
        if any(row["clear_models"] < minimum for row in complete):
            flags.append("cloud agreement below threshold")
        if not dark_rows:
            flags.append(f"no {twilight} darkness in setup–retrieval period")
        elif not windows and not flags:
            flags.append("no window long enough")
        if windows and not candidates:
            subject = "selected target did not meet" if selected_target is not None else "no target met"
            flags.append(f"{subject} altitude, skyline and Moon limits")
        candidate = candidates[0] if candidates else None
        row = {
            "night": night,
            "best": (windows[0].start, windows[0].end) if windows else None,
            "target": candidate,
            "flags": flags,
            "disagreement": disagreement,
            "covered": len(complete),
            "dark_hours": len(dark_rows),
            "rain": {name: total for name, (total, _) in estimates.items()},
        }
        if selected_target is not None:
            if candidate:
                row["target_window"] = candidate.interval.start, candidate.interval.end
                row["target_status"] = "available"
            else:
                row["target_window"] = None
                row["target_status"] = "no_target_window" if windows else "no_weather_window"
        yield row


def render(rows, config, errors, twilight, updated, age_issues=(), *, selected_target=None):
    zone = ZoneInfo(config["timezone"])
    heading = f"# Sky Watch week · {config['location']}"
    target_column = "Best target window"
    if selected_target is not None:
        heading += f" · {selected_target.label}"
        target_column = "Selected target window"
    lines = [
        heading, "",
        f"Forecast retrieved {updated.astimezone(zone):%d %b %H:%M %Z}. {twilight.capitalize()} twilight. "
        "Attended planning only. Use the bedtime check before leaving equipment outside.", "",
        "Weather models · " + ", ".join(name for name, _ in sources.forecast_models(config).values()) + ". "
        "Rain chance covers the setup–retrieval period.", "",
        f"| Night | Best weather window | {target_column} | Model disagreement | Rain chance | Constraints |",
        "| --- | --- | --- | --- | --- | --- |",
    ]
    for row in rows:
        candidate = row["target"]
        target = (f"{candidate.target.label.replace('|', '/')}, "
                  f"{time_range((candidate.interval.start, candidate.interval.end), zone)}") if candidate else "—"
        if selected_target is not None and candidate is None:
            target = "No eligible target window" if row["best"] else "No weather window"
        best = time_range(row["best"], zone) if row["best"] else "—"
        rain = ", ".join(f"{name} {value:.0f}%" if value is not None else f"{name} unknown"
                         for name, value in row["rain"].items())
        disagreement = (f"{row['disagreement']}/{row['covered']} with mixed cloud verdicts, "
                        f"{row['covered']}/{row['dark_hours']} covered") if row["dark_hours"] else "—"
        flags = ", ".join(row["flags"]) or "—"
        lines.append(f"| {row['night']:%a %d %b} | {best} | {target} | {disagreement} | {rain} | {flags} |")
    if errors:
        lines += ["", "Unavailable feeds · " + ", ".join(f"{name} ({error})" for name, error in errors.items())]
    if age_issues:
        lines += ["", "Model freshness · " + ", ".join(age_issues) + "."]
    lines += ["", "Forecast data from [Open-Meteo](https://open-meteo.com/) under "
              "[CC BY 4.0](https://creativecommons.org/licenses/by/4.0/)."]
    return "\n".join(lines) + "\n"


def calendar_text(text):
    return (text.replace("\\", "\\\\").replace(",", "\\,").replace(";", "\\;")
            .replace("\r\n", "\\n").replace("\n", "\\n").replace("\r", "\\n"))


def fold_calendar_line(line):
    """Keep UTF-8 characters intact across iCalendar's 75-octet content lines."""
    pieces = []
    current = ""
    size = 0
    for character in line:
        octets = len(character.encode("utf-8"))
        if size + octets > 75:
            pieces.append(current)
            current, size = " ", 1
        current += character
        size += octets
    pieces.append(current)
    return "\r\n".join(pieces)


def target_scope(target):
    ra, dec = target.coordinates_degrees()
    return json.dumps(["".join(target.code.casefold().split()), f"{ra or 0:.10f}",
                       f"{dec or 0:.10f}", target.emission], separators=(",", ":"))


def calendar_bytes(rows, now, site_id, *, selected_target=None):
    lines = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//Sky Watch//Candidate imaging windows//EN"]
    summary = "Candidate imaging window (check forecast)"
    scope = ""
    if selected_target is not None:
        summary = calendar_text(f"{selected_target.label} imaging window (check forecast)")
        scope = f"/target/{target_scope(selected_target)}"
    for row in rows:
        if selected_target is None:
            interval = row["best"]
        else:
            candidate = row.get("target")
            interval = row.get("target_window") if candidate and candidate.target == selected_target else None
        if interval is None:
            continue
        start, end = interval
        event_id = sha256(f"{site_id}/{row['night']}{scope}".encode()).hexdigest()[:32]
        lines += [
            "BEGIN:VEVENT",
            f"UID:skywatch-{event_id}@skywatch",
            f"DTSTAMP:{now.astimezone(UTC):%Y%m%dT%H%M%SZ}",
            f"DTSTART:{start.astimezone(UTC):%Y%m%dT%H%M%SZ}",
            f"DTEND:{end.astimezone(UTC):%Y%m%dT%H%M%SZ}",
            fold_calendar_line(f"SUMMARY:{summary}"),
            "END:VEVENT",
        ]
    lines.append("END:VCALENDAR")
    return ("\r\n".join(lines) + "\r\n").encode("utf-8")


def calendar_reminder(calendar: bytes, minutes: int | None) -> bytes:
    """Add an opt-in start-relative display alarm to each generated calendar event."""
    if minutes is None:
        return calendar
    if type(minutes) is not int or minutes not in CALENDAR_REMINDER_MINUTES:
        raise ValueError("Calendar reminders must be 5, 15, 30 or 60 minutes.")
    alarm = (
        b"BEGIN:VALARM\r\n"
        b"ACTION:DISPLAY\r\n"
        + f"TRIGGER:-PT{minutes}M\r\n".encode("ascii")
        + b"DESCRIPTION:Recheck the Sky Watch forecast before setup.\r\n"
        b"END:VALARM\r\n"
    )
    event_end = b"\r\nEND:VEVENT\r\n"
    return calendar.replace(event_end, b"\r\n" + alarm + b"END:VEVENT\r\n")


def save_calendar(path, rows, now, site_id, *, selected_target=None, reminder_minutes=None):
    calendar = calendar_bytes(rows, now, site_id, selected_target=selected_target)
    calendar = calendar_reminder(calendar, reminder_minutes)
    path.parent.mkdir(parents=True, exist_ok=True)
    history.atomic_write(path, calendar.decode("utf-8"))


def collect(config, targets, now, *, days, twilight, provider=None, selected_target=None):
    if type(days) is not int or not 1 <= days <= 7:
        raise ValueError("weekly forecast days must be between 1 and 7")
    if twilight not in ("astronomical", "nautical"):
        raise ValueError("twilight must be astronomical or nautical")
    nights = [now.astimezone(ZoneInfo(config["timezone"])).date() + timedelta(days=index)
              for index in range(days)]
    # Regional models can lack several forecast days, so compare a fixed global set.
    # Preserve the site's cloud quorum and report if the requested quorum is unavailable.
    week_config = config | {"provider_preset": "global"}
    exposure = (planning.scheduled_exposure(nights[0], config)[0],
                planning.scheduled_exposure(nights[-1], config)[1])
    provider = provider or providers.get_data
    data, errors = provider(week_config, exposure, False, now, local_checks=False)
    rows = list(weekly_rows(nights, now, week_config, data, targets, twilight, selected_target=selected_target))
    age_issues = providers.forecast_age_issues(data, now, week_config)
    return rows, render(rows, week_config, errors, twilight, now, age_issues, selected_target=selected_target)


def run(args, config, targets, now, *, selected_target=None):
    reminder = getattr(args, "calendar_reminder", None)
    if reminder is not None and not args.calendar:
        raise ValueError("--calendar-reminder requires --calendar.")
    rows, markdown = collect(config, targets, now, days=args.days, twilight=args.twilight,
                             selected_target=selected_target)
    if args.calendar:
        save_calendar(args.calendar, rows, now, config["site_id"], selected_target=selected_target,
                      reminder_minutes=reminder)
    print(markdown, end="")

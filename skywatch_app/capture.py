"""Local capture goals, integration records and forecast-backed session plans."""

import csv
import hashlib
import io
import json
import os
import sqlite3
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from math import isclose
from pathlib import Path
from zoneinfo import ZoneInfo

from . import changes, history, imaging, planning


SCHEMA = """
CREATE TABLE IF NOT EXISTS goals (
    target TEXT NOT NULL, filter TEXT NOT NULL,
    seconds REAL NOT NULL, sub_seconds REAL NOT NULL,
    overhead_seconds REAL NOT NULL, setup_seconds REAL NOT NULL,
    priority INTEGER NOT NULL, allow_moon_up INTEGER NOT NULL,
    PRIMARY KEY (target, filter)
);
CREATE TABLE IF NOT EXISTS captures (
    night TEXT NOT NULL, target TEXT NOT NULL, filter TEXT NOT NULL,
    count INTEGER NOT NULL, sub_seconds REAL NOT NULL,
    source_id TEXT UNIQUE
);
CREATE TABLE IF NOT EXISTS custom_targets (
    key TEXT PRIMARY KEY, code TEXT NOT NULL,
    ra REAL NOT NULL, dec REAL NOT NULL, emission INTEGER NOT NULL
);
"""
LIGHT_FRAME_TYPES = frozenset({"light", "light frame", "lightframe", "object"})


def add_parser(modes, site_parent):
    capture = modes.add_parser("capture", help="track capture goals and usable integration locally")
    commands = capture.add_subparsers(dest="capture_command", required=True)
    goal = commands.add_parser("goal", parents=[site_parent], help="set a target and filter goal")
    log = commands.add_parser("log", parents=[site_parent], help="record usable light frames")
    for command in (goal, log):
        choice = command.add_mutually_exclusive_group(required=True)
        choice.add_argument("--target", help="catalogue name or ID, or a stored custom target name")
        choice.add_argument("--coordinates", metavar="NAME,RA,DEC[,TYPE]", help="register a J2000 custom target")
        command.add_argument("--filter", required=True, help="filter name")
        command.add_argument("--sub-seconds", required=True, type=float, help="seconds per exposure")
    goal.add_argument("--minutes", type=float, required=True, help="total integration goal in minutes")
    goal.add_argument("--overhead-seconds", type=float, default=0, help="download, dither and settling budget per sub")
    goal.add_argument("--setup-seconds", type=float, default=0, help="slew, filter and focus budget per block")
    goal.add_argument("--priority", type=int, default=1, help="higher numbers get first allocation")
    goal.add_argument("--allow-moon-up", action="store_true", help="use Moon-up windows for an emission target with a suitable filter")
    log.add_argument("--night", type=date.fromisoformat, required=True, help="local date the session started")
    log.add_argument("--count", type=int, required=True, help="number of usable frames")
    progress = commands.add_parser("progress", parents=[site_parent], help="list recorded integration and remaining goals")

    import_fits = commands.add_parser("import-fits", parents=[site_parent], help="import usable lights from local FITS headers")
    import_fits.add_argument("files", metavar="FITS", type=Path, nargs="+")
    import_fits.add_argument("--night", type=date.fromisoformat, required=True, help="local date the files were captured")
    import_fits.add_argument("--target", help="use this catalogue or stored custom target for all files")
    import_fits.add_argument("--filter", help="use this filter for all files")

    plan = modes.add_parser("plan", parents=[site_parent], help="draft an attended session from a saved forecast")
    plan.add_argument("--night", type=date.fromisoformat, required=True, help="local observing date of the archived forecast")
    plan.add_argument("--forecast", choices=("latest", "report", "bedtime"), default="latest", help="which archived forecast to use")
    plan.add_argument("--replay", action="store_true", help="include elapsed time for a historical plan")
    plan.add_argument("--meridian-guard-minutes", type=float, default=0, help="exclude this interval on either side of upper transit")
    plan.add_argument("--csv", type=Path, metavar="PATH", help="save a planning table with UTC timestamps")
    for command in (goal, log, import_fits, plan, progress):
        command.set_defaults(retrieve=None, rain_limit=None)


def has_capture_source_id(database):
    return any(row["name"] == "source_id" for row in database.execute("PRAGMA table_info(captures)"))


@contextmanager
def connection(archive, *, write=False, immediate=False):
    path = archive / "capture.sqlite3"
    if write:
        archive.mkdir(parents=True, mode=0o700, exist_ok=True)
        try:
            os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
        except FileExistsError:
            pass
    with closing(sqlite3.connect(path if path.is_file() else ":memory:")) as database:
        database.row_factory = sqlite3.Row
        with database:
            database.executescript(SCHEMA)
            if immediate:
                database.execute("BEGIN IMMEDIATE")
            if write and not has_capture_source_id(database):
                if not database.in_transaction:
                    database.execute("BEGIN IMMEDIATE")
                if not has_capture_source_id(database):
                    database.execute("ALTER TABLE captures ADD COLUMN source_id TEXT")
                    database.execute("CREATE UNIQUE INDEX capture_source_id ON captures(source_id)")
            yield database


def require_number(value, name, minimum, maximum):
    if not minimum <= value <= maximum:
        raise ValueError(f"{name} must be between {minimum:g} and {maximum:g}")
    return value


def sub_seconds(value):
    return round(require_number(value, "sub seconds", 0.000001, 86400), 6)


def normalize_filter(value):
    label = value.strip().casefold()
    if not label or not label.isprintable():
        raise ValueError("filter must be a nonempty single-line label")
    return label


def catalog_target(value):
    return imaging.select_targets((value,))[0]


def target_key(value):
    return "".join(value.casefold().split())


def custom_target(row):
    return imaging.Target(row["code"], "", row["ra"], row["dec"], bool(row["emission"]))


def resolve_target(database, name, coordinates=None):
    if coordinates is None:
        row = database.execute("SELECT * FROM custom_targets WHERE key = ?", (target_key(name),)).fetchone()
        return catalog_target(name) if row is None else custom_target(row)
    target = imaging.parse_coordinates(coordinates)
    key = target_key(target.code)
    try:
        existing = catalog_target(target.code)
    except ValueError:
        pass
    else:
        raise ValueError(f"{target.code!r} matches catalogue target {existing.code}. Use --target {existing.code!r}.")
    database.execute("INSERT INTO custom_targets VALUES (?, ?, ?, ?, ?) ON CONFLICT(key) DO NOTHING",
                     (key, target.code, target.ra, target.dec, target.emission))
    stored = custom_target(database.execute("SELECT * FROM custom_targets WHERE key = ?", (key,)).fetchone())
    if (not isclose(target.ra, stored.ra, rel_tol=0, abs_tol=1e-8)
            or not isclose(target.dec, stored.dec, rel_tol=0, abs_tol=1e-8)
            or target.emission != stored.emission):
        raise ValueError(f"{target.code!r} already has stored coordinates or a different type. Use a distinct name.")
    return stored


def upsert_goal(database, target, filter_name, *, minutes, exposure_seconds, overhead_seconds=None,
                setup_seconds=None, priority=None, allow_moon_up=None):
    defaults = {"overhead_seconds": 0, "setup_seconds": 0, "priority": 1, "allow_moon_up": False}
    options = {"overhead_seconds": overhead_seconds, "setup_seconds": setup_seconds,
               "priority": priority, "allow_moon_up": allow_moon_up}
    if None in options.values():
        existing = database.execute("SELECT * FROM goals WHERE target = ? AND filter = ?",
                                    (target.code, filter_name)).fetchone()
        if existing is not None:
            defaults = existing
        options = {key: defaults[key] if value is None else value for key, value in options.items()}
    seconds = 60 * require_number(minutes, "goal minutes", 1 / 60, 1_000_000)
    sub = sub_seconds(exposure_seconds)
    overhead = require_number(options["overhead_seconds"], "overhead seconds", 0, 86400)
    setup = require_number(options["setup_seconds"], "setup seconds", 0, 86400)
    priority = require_number(options["priority"], "priority", 1, 1000)
    allow_moon_up = bool(options["allow_moon_up"])
    if allow_moon_up and not target.emission:
        raise ValueError("Moon-up scheduling requires an emission target and a suitable filter")
    database.execute("""
        INSERT INTO goals VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(target, filter) DO UPDATE SET seconds = excluded.seconds,
            sub_seconds = excluded.sub_seconds, overhead_seconds = excluded.overhead_seconds,
            setup_seconds = excluded.setup_seconds, priority = excluded.priority,
            allow_moon_up = excluded.allow_moon_up
    """, (target.code, filter_name, seconds, sub, overhead, setup, priority, allow_moon_up))
    return {"target": target.code, "filter": filter_name, "goal_seconds": seconds, "sub_seconds": sub,
            "overhead_seconds": overhead, "setup_seconds": setup, "priority": priority,
            "allow_moon_up": allow_moon_up}


def set_goal(database, args):
    target = resolve_target(database, args.target, args.coordinates)
    filter_name = normalize_filter(args.filter)
    upsert_goal(database, target, filter_name, minutes=args.minutes, exposure_seconds=args.sub_seconds,
                overhead_seconds=args.overhead_seconds, setup_seconds=args.setup_seconds,
                priority=args.priority, allow_moon_up=args.allow_moon_up)
    print(f"Set {target.code} / {filter_name} goal to {args.minutes:g} min.")


def log_frames(database, args):
    target = resolve_target(database, args.target, args.coordinates)
    filter_name = normalize_filter(args.filter)
    count = require_number(args.count, "frame count", 1, 2**31 - 1)
    sub = sub_seconds(args.sub_seconds)
    insert_frames(database, args.night, target.code, filter_name, count, sub)
    print(f"Recorded {count} usable frames for {target.code} / {filter_name} ({count * sub:g} s).")


def insert_frames(database, night, target, filter_name, count, sub, *, source_id=None):
    recorded = database.execute("""
        INSERT INTO captures (night, target, filter, count, sub_seconds, source_id)
        VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(source_id) DO NOTHING
    """, (night.isoformat(), target, filter_name, count, sub, source_id))
    return recorded.rowcount == 1


def fits_module():
    try:
        from astropy.io import fits
    except ImportError as exc:
        raise ValueError("FITS import requires the catania-skywatch[fits] extra") from exc
    return fits


@dataclass(frozen=True)
class FitsLight:
    target_name: str | None
    filter_name: str
    exposure_seconds: float
    source_id: str


def fits_observing_window(night, zone):
    return datetime.combine(night, time(12), zone), datetime.combine(night + timedelta(days=1), time(12), zone)


def fits_light(header, before, after, *, filter_name=None):
    """Normalize exposure metadata into the shared CLI and dashboard capture identity."""
    frame = str(header.get("IMAGETYP", header.get("FRAME", ""))).strip().casefold()
    if frame not in LIGHT_FRAME_TYPES:
        return None
    integration = sub_seconds(float(header.get("EXPTIME", header.get("EXPOSURE"))))
    observed_at = str(header["DATE-OBS"])
    if "T" not in observed_at and " " not in observed_at:
        raise ValueError("DATE-OBS needs an exposure time")
    timestamp = datetime.fromisoformat(observed_at.replace("Z", "+00:00"))
    timestamp = timestamp.replace(tzinfo=timestamp.tzinfo or UTC).astimezone(UTC)
    if not before <= timestamp.astimezone(before.tzinfo) < after:
        return None
    identity = [timestamp.isoformat(), integration, *(str(header.get(key, "")) for key in
                ("INSTRUME", "DETECTOR", "OBS-ID", "FRAMEID", "FRAMENO", "OBJECT", "FILTER", "DATASUM"))]
    source_id = hashlib.sha256(json.dumps(identity).encode()).hexdigest()
    target_name = str(header["OBJECT"]) if "OBJECT" in header else None
    return FitsLight(target_name, filter_name or normalize_filter(str(header["FILTER"])), integration, source_id)


def fits_target(database, light, override_target):
    if override_target is not None:
        return override_target
    if light.target_name is None:
        raise KeyError("OBJECT")
    return resolve_target(database, light.target_name)


def import_frames(database, args, zone):
    fits = fits_module()

    override_target = resolve_target(database, args.target) if args.target is not None else None
    override_filter = normalize_filter(args.filter) if args.filter is not None else None
    before, after = fits_observing_window(args.night, zone)
    kept = duplicates = skipped = 0
    for path in args.files:
        try:
            light = fits_light(fits.getheader(path), before, after, filter_name=override_filter)
            if light is None:
                skipped += 1
                continue
            target = fits_target(database, light, override_target)
        except (OSError, KeyError, TypeError, ValueError, OverflowError, fits.VerifyError):
            skipped += 1
            continue
        recorded = insert_frames(database, args.night, target.code, light.filter_name, 1, light.exposure_seconds,
                                 source_id=light.source_id)
        kept += recorded
        duplicates += not recorded
    print(f"Imported {kept} light frames, skipped {duplicates} duplicates and {skipped} non-light or unusable FITS files.")


def actual_totals(database, through=None):
    cutoff = through.isoformat() if through is not None else None
    return {(row["target"], row["filter"]): (row["frames"], row["seconds"]) for row in database.execute("""
        SELECT target, filter, SUM(count) AS frames, SUM(count * sub_seconds) AS seconds
        FROM captures WHERE (? IS NULL OR night <= ?) GROUP BY target, filter
    """, (cutoff, cutoff))}


def goals(database):
    return database.execute("SELECT * FROM goals ORDER BY target, filter").fetchall()


def progress_rows(goal_rows, totals):
    targets = {(row["target"], row["filter"]): row["seconds"] for row in goal_rows}
    rows = []
    for target, filter_name in sorted(totals.keys() | targets.keys()):
        key = (target, filter_name)
        count, captured = totals.get(key, (0, 0))
        total = targets.get(key)
        rows.append({
            "target": target,
            "filter": filter_name,
            "goal_seconds": total,
            "captured_seconds": captured,
            "remaining_seconds": max(0, total - captured) if total is not None else None,
            "usable_frames": count,
        })
    return rows


def read_ledger(archive, *, through=None, include_custom=False):
    """Read the available tables in one snapshot without creating or changing a ledger."""
    path = archive / "capture.sqlite3"
    if path.is_symlink():
        raise ValueError("Capture ledger must be a regular file.")
    if not path.exists():
        return [], {}, []
    if not path.is_file():
        raise ValueError("Capture ledger must be a regular file.")
    try:
        with closing(sqlite3.connect(path.absolute().as_uri() + "?mode=ro", uri=True)) as database:
            database.row_factory = sqlite3.Row
            database.execute("BEGIN")
            tables = {row["name"] for row in database.execute("SELECT name FROM sqlite_schema WHERE type = 'table'")}
            goal_rows = goals(database) if "goals" in tables else []
            totals = actual_totals(database, through) if "captures" in tables else {}
            custom = []
            if include_custom and "custom_targets" in tables:
                custom = [custom_target(row) for row in database.execute("SELECT * FROM custom_targets")]
            return goal_rows, totals, custom
    except sqlite3.Error as exc:
        raise ValueError("Capture ledger is unavailable.") from exc


def progress(archive, *, through=None):
    """Return capture and integration totals, optionally through an observing date."""
    goal_rows, totals, _ = read_ledger(archive, through=through)
    return progress_rows(goal_rows, totals)


def show_progress(database):
    rows = progress_rows(goals(database), actual_totals(database))
    if not rows:
        print("No capture goals or usable frames recorded.")
    for row in rows:
        captured, total = row["captured_seconds"], row["goal_seconds"]
        if total is not None:
            detail = f"{captured / 60:g}/{total / 60:g} min, {row['remaining_seconds'] / 60:g} min remaining"
        else:
            detail = f"{captured / 60:g} min recorded"
        print(f"{row['target']} / {row['filter']} · {detail} · {row['usable_frames']} usable frames")


@dataclass(frozen=True)
class Block:
    target: str
    filter: str
    start: datetime
    first_exposure: datetime
    end: datetime
    subs: int
    sub_seconds: float

    @property
    def integration(self):
        return self.subs * self.sub_seconds


def subtract(interval, unavailable):
    if unavailable.end <= interval.start or unavailable.start >= interval.end:
        return [interval]
    return [planning.Interval(start, end) for start, end in (
        (interval.start, unavailable.start), (unavailable.end, interval.end),
    ) if start < end]


def available_intervals(intervals, exclusions):
    for exclusion in exclusions:
        intervals = [part for interval in intervals for part in subtract(interval, exclusion)]
    return intervals


def meridian_exclusions(target, config, interval, guard):
    if guard <= timedelta():
        return []
    site = planning.observer(config)
    site.date = interval.start - guard
    transit = site.next_transit(target.body()).datetime().replace(tzinfo=UTC)
    excluded = []
    while transit - guard < interval.end:
        excluded.append(planning.Interval(transit - guard, transit + guard))
        site.date = transit + timedelta(seconds=1)
        transit = site.next_transit(target.body()).datetime().replace(tzinfo=UTC)
    return excluded


def archived_forecast(archive, night, mode):
    paths = [path for path in history.forecasts(archive, night)
             if path.stem.rsplit("_", 1)[-1] in ("report", "bedtime")]
    matches = paths if mode == "latest" else [path for path in paths if path.stem.endswith(f"_{mode}")]
    if not matches:
        raise ValueError(f"No {mode} forecast was archived for {night}.")
    selected = matches[-1]
    return selected, history.read_json(selected)


def utc_stamp(stamp):
    value = datetime.fromisoformat(stamp)
    if value.tzinfo is None:
        raise ValueError("Archived forecast timestamps need a timezone.")
    return value.astimezone(UTC)


def report_windows(source, config, exposure, darkness):
    assessment = source.get("assessment", {})
    if darkness is None or source.get("manual_checks") == "unsafe" or assessment.get("outdoor_call") == "KEEP IT INSIDE":
        return []
    if "weather_windows" in assessment:
        return [planning.Interval(utc_stamp(start), utc_stamp(end))
                for start, end in assessment["weather_windows"]]
    # Keep the original archive readable. Reconstruct the old forecast using
    # its saved provider inputs and the same weather checks as report mode.
    data = source.get("data")
    if not isinstance(data, dict):
        raise ValueError("The archived forecast has no usable weather windows or provider inputs.")
    hours, _ = planning.hourly_weather(data, exposure, config)
    return planning.weather_windows(hours, exposure, darkness, config)


def scheduled_blocks(goals, totals, forecast, night, now, guard, *, replay=False, custom=()):
    config = forecast["config"]
    exposure = tuple(map(utc_stamp, forecast["exposure"]))
    darkness = planning.astronomical_night(night, config)
    weather = report_windows(forecast, config, exposure, darkness)
    if not weather or (not replay and now >= exposure[1]):
        return []
    active = []
    for goal in goals:
        key = (goal["target"], goal["filter"])
        needed = goal["seconds"] - totals.get(key, (0, 0))[1]
        if needed > 0:
            active.append((goal, needed))
    if not active:
        return []
    targets = {target.code: target for target in custom}
    names = {goal["target"] for goal, _ in active}
    targets.update({target.code: target for target in imaging.select_targets(names - targets.keys())})
    targets = {name: targets[name] for name in sorted(names)}
    moon = imaging.moon_night(darkness, config)
    ranked = imaging.target_windows(weather, moon, tuple(targets.values()), config)
    lower_bound = exposure[0] if replay else max(now, exposure[0])
    blocks = []
    for goal, needed in sorted(active, key=lambda row: (-row[0]["priority"], -row[1], row[0]["target"], row[0]["filter"])):
        target = targets[goal["target"]]
        intervals = []
        for row in ranked:
            if row.target.code != target.code or (row.min_separation is not None and not goal["allow_moon_up"]):
                continue
            start = max(row.interval.start, lower_bound)
            end = min(row.interval.end, exposure[1])
            if start < end:
                intervals.append(planning.Interval(start, end))
        exclusions = [planning.Interval(block.start, block.end) for block in blocks]
        exclusions.extend(meridian_exclusions(target, config, planning.Interval(lower_bound, exposure[1]), guard))
        eligible = available_intervals(sorted(intervals, key=lambda interval: interval.start), exclusions)
        setup = timedelta(seconds=goal["setup_seconds"])
        sub = goal["sub_seconds"]
        sub_duration = timedelta(seconds=sub)
        cycle = sub_duration + timedelta(seconds=goal["overhead_seconds"])
        remaining = -(-timedelta(seconds=needed) // sub_duration)
        for interval in eligible:
            first = interval.start + setup
            count = min(remaining, (interval.end - first) // cycle)
            if count > 0:
                end = first + count * cycle
                blocks.append(Block(target.code, goal["filter"], interval.start, first, end, count, sub))
                remaining -= count
            if remaining == 0:
                break
    return sorted(blocks, key=lambda block: block.start)


def plan_csv(blocks):
    stream = io.StringIO(newline="")
    writer = csv.writer(stream, lineterminator="\n")
    writer.writerow(("target", "filter", "start_utc", "first_exposure_utc", "end_utc",
                     "subs", "sub_seconds", "integration_seconds"))

    def as_text(label):
        return f"'{label}" if label.startswith(("=", "+", "-", "@")) else label

    for block in blocks:
        writer.writerow((as_text(block.target), as_text(block.filter), block.start.isoformat(), block.first_exposure.isoformat(),
                         block.end.isoformat(), block.subs, block.sub_seconds, block.integration))
    return stream.getvalue()


def save_plan(path, blocks):
    history.atomic_write(path, plan_csv(blocks))


def draft_plan(archive, forecast, *, now=None, meridian_guard_minutes=0, replay=False, config=None):
    """Plan attended imaging from the caller's selected completed forecast and saved goals."""
    now = datetime.now(UTC) if now is None else now
    if now.utcoffset() is None:
        raise ValueError("Capture plans require a time zone for the planning time.")
    if type(replay) is not bool:
        raise ValueError("Historical replay must be a boolean.")
    if type(meridian_guard_minutes) not in (int, float) or not 0 <= meridian_guard_minutes <= 720:
        raise ValueError("Meridian guard minutes must be between 0 and 720.")
    guard = timedelta(minutes=meridian_guard_minutes)
    try:
        night = date.fromisoformat(forecast["night"])
        mode = forecast["mode"]
        settings = forecast["config"]
        zone = settings["timezone"]
        generated = utc_stamp(forecast["generated_utc"])
        exposure = tuple(map(utc_stamp, forecast["exposure"]))
    except (KeyError, TypeError, ValueError, OverflowError) as exc:
        raise ValueError("The archived forecast is unavailable for capture planning.") from exc
    if mode not in ("report", "bedtime") or len(exposure) != 2:
        raise ValueError("The archived forecast is unavailable for capture planning.")
    if config is not None and not changes.same_site(settings, config):
        raise ValueError("The saved forecast belongs to different site settings. Archive a report for this location.")
    goal_rows, totals, custom = read_ledger(archive, through=night, include_custom=True)
    blocks = []
    if goal_rows:
        blocks = scheduled_blocks(goal_rows, totals, forecast, night, now, guard, replay=replay, custom=custom)
    plan = {
        "night": night.isoformat(),
        "mode": mode,
        "generated_utc": generated.isoformat(),
        "timezone": zone,
        "attended_only": True,
        "replay": replay,
        "meridian_guard_minutes": meridian_guard_minutes,
        "blocks": [
            {
                "target": block.target,
                "filter": block.filter,
                "start_utc": block.start.isoformat(),
                "first_exposure_utc": block.first_exposure.isoformat(),
                "end_utc": block.end.isoformat(),
                "subs": block.subs,
                "sub_seconds": block.sub_seconds,
                "integration_seconds": block.integration,
            }
            for block in blocks
        ],
    }
    return plan, plan_csv(blocks)


def show_plan(database, args, config, archive, now):
    path, forecast = archived_forecast(archive, args.night, args.forecast)
    if not changes.same_site(forecast["config"], config):
        raise ValueError("The saved forecast belongs to different site settings. Archive a report for this location.")
    guard = timedelta(minutes=require_number(args.meridian_guard_minutes, "meridian guard minutes", 0, 720))
    custom = [custom_target(row) for row in database.execute("SELECT * FROM custom_targets")]
    blocks = scheduled_blocks(goals(database), actual_totals(database, args.night), forecast, args.night, now, guard,
                              replay=args.replay, custom=custom)
    zone = ZoneInfo(forecast["config"]["timezone"])
    generated = utc_stamp(forecast["generated_utc"]).astimezone(zone)
    print(f"Capture plan for {args.night} · {path.stem.rsplit('_', 1)[-1]} issued {generated:%d %b %H:%M %Z}")
    print("Attended imaging only. Check current conditions before setup.")
    if args.replay:
        print("Historical replay includes elapsed time.")
    if guard:
        print(f"Meridian guard · {args.meridian_guard_minutes:g} min either side of calculated upper transit.")
    if not blocks:
        print("No remaining goal fits the available forecast windows.")
    for block in blocks:
        start, first, end = (stamp.astimezone(zone) for stamp in (block.start, block.first_exposure, block.end))
        print(f"{start:%d %b %H:%M:%S %Z}–{end:%d %b %H:%M:%S %Z} · {block.target} / {block.filter} · "
              f"{block.subs} × {block.sub_seconds:g} s ({block.integration / 60:g} min integration) · "
              f"first exposure {first:%H:%M:%S %Z}")
    if args.csv is not None:
        save_plan(args.csv, blocks)
        print(f"Saved capture plan to {args.csv}.")


def run(args, config, archive, *, now=None):
    now = datetime.now(UTC) if now is None else now
    command = "plan" if args.mode == "plan" else args.capture_command
    if command in ("log", "import-fits") and args.night > now.astimezone(ZoneInfo(config["timezone"])).date():
        raise ValueError("Actual capture date must be today or earlier.")
    try:
        with connection(archive, write=command in ("goal", "log", "import-fits")) as database:
            if command == "goal":
                set_goal(database, args)
            elif command == "log":
                log_frames(database, args)
            elif command == "progress":
                show_progress(database)
            elif command == "import-fits":
                import_frames(database, args, ZoneInfo(config["timezone"]))
            else:
                show_plan(database, args, config, archive, now)
    except sqlite3.Error as exc:
        raise ValueError(f"Capture ledger is unavailable: {exc}") from exc

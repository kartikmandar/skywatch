"""An on-site telemetry gate for an independent observatory controller."""

import argparse
import json
import os
import signal
import sqlite3
import stat
import sys
from contextlib import closing
from datetime import UTC, datetime, timedelta
from math import isfinite
from pathlib import Path
from threading import Event
from time import monotonic


MAX_AGE = timedelta(seconds=60)
MAX_TELEMETRY_BYTES = 4096
DATABASE_NAME = "observatory.sqlite3"
REQUIRED_FIELDS = {"schema_version", "site_id", "observed_utc", "rain", "controller_safe"}
LEASE_FIELD = "valid_until_utc"
STATES = {
    "mount_state": ("parked", "unparked", "parking", "slewing", "tracking", "error", "unknown"),
    "roof_state": ("open", "closed", "opening", "closing", "error", "unknown"),
}
MESSAGES = {
    "telemetry_missing": "No local observatory telemetry has been recorded.",
    "telemetry_unreadable": "Could not read the site's observatory telemetry store.",
    "telemetry_invalid": "The stored telemetry does not match the observatory schema or site.",
    "telemetry_future": "The telemetry timestamp is ahead of this clock.",
    "telemetry_stale": "Local weather telemetry has expired.",
    "rain_wet": "The on-site sensor reports rain.",
    "rain_unknown": "The on-site rain state is unknown.",
    "controller_unsafe": "The independent on-site controller reports unsafe conditions.",
    "controller_unknown": "The independent on-site controller has not confirmed safe conditions.",
}


def timestamp(value):
    try:
        value = datetime.fromisoformat(value) if isinstance(value, str) else value
        if isinstance(value, datetime) and value.utcoffset() is not None:
            return value.astimezone(UTC)
    except (ValueError, OverflowError):
        pass
    raise ValueError("observatory timestamps must be ISO 8601 with a time zone")


def validate(payload, site_id):
    if not isinstance(payload, dict) or not REQUIRED_FIELDS <= payload.keys() <= REQUIRED_FIELDS | STATES.keys() | {LEASE_FIELD}:
        raise ValueError("telemetry requires schema_version, site_id, observed_utc, rain and controller_safe")
    if type(payload["schema_version"]) is not int or payload["schema_version"] != 1:
        raise ValueError("observatory telemetry requires schema_version 1")
    if payload["site_id"] != site_id:
        raise ValueError("telemetry site_id does not match the site profile")
    if not isinstance(payload["observed_utc"], str):
        raise ValueError("observed_utc must be an ISO 8601 timestamp string")
    observed = timestamp(payload["observed_utc"])
    if observed > datetime.max.replace(tzinfo=UTC) - MAX_AGE:
        raise ValueError("observed_utc is out of range")
    if payload["rain"] not in ("dry", "wet", "unknown"):
        raise ValueError("rain must be dry, wet or unknown")
    if payload["controller_safe"] is not None and type(payload["controller_safe"]) is not bool:
        raise ValueError("controller_safe must be true, false or null")
    for field, choices in STATES.items():
        if field in payload and payload[field] not in choices:
            raise ValueError(f"{field} must be one of {', '.join(choices)}")
    sample = payload | {"observed_utc": observed.isoformat()}
    if LEASE_FIELD in payload:
        if not isinstance(payload[LEASE_FIELD], str):
            raise ValueError(f"{LEASE_FIELD} must be an ISO 8601 timestamp string")
        expires = timestamp(payload[LEASE_FIELD])
        if not observed < expires <= observed + MAX_AGE:
            raise ValueError(f"{LEASE_FIELD} must shorten or preserve the default telemetry lifetime")
        sample[LEASE_FIELD] = expires.isoformat()
    return sample


def decode(content):
    def unique_fields(pairs):
        fields = dict(pairs)
        if len(fields) != len(pairs):
            raise ValueError("telemetry must not contain duplicate fields")
        return fields

    try:
        if isinstance(content, str):
            content = content.encode("utf-8")
        if len(content) > MAX_TELEMETRY_BYTES:
            raise ValueError(f"telemetry exceeds {MAX_TELEMETRY_BYTES} bytes")
        return json.loads(content.decode("utf-8"), object_pairs_hook=unique_fields)
    except (UnicodeError, RecursionError, json.JSONDecodeError) as exc:
        raise ValueError("telemetry must be a UTF-8 JSON object") from exc


def storage_path(archive):
    archive = Path(archive)
    if archive.is_symlink() or archive.is_junction():
        raise ValueError("the observatory archive directory must not be a link")
    try:
        # Preserve normal data-root aliases, such as /var on macOS, while
        # checking the actual site archive and its fixed files separately.
        path = archive.resolve() / DATABASE_NAME
    except RuntimeError as exc:
        raise ValueError("could not resolve the site's observatory telemetry path") from exc
    for suffix in ("", "-journal", "-wal", "-shm"):
        item = path.with_name(path.name + suffix)
        try:
            mode = item.lstat().st_mode
        except FileNotFoundError:
            continue
        if not stat.S_ISREG(mode):
            raise ValueError("observatory telemetry requires a regular file in the site's archive")
    return path


def weather_reasons(sample):
    reasons = []
    if sample["rain"] != "dry":
        reasons.append("rain_" + sample["rain"])
    if sample["controller_safe"] is not True:
        reasons.append("controller_unsafe" if sample["controller_safe"] is False else "controller_unknown")
    return reasons


def record(archive, site_id, payload, *, now=None):
    """Publish the most recently observed state, serializing concurrent writers."""
    now = datetime.now(UTC) if now is None else timestamp(now)
    sample = validate(payload, site_id)
    observed = timestamp(sample["observed_utc"])
    if observed > now:
        raise ValueError("observed_utc must not be in the future")
    path = storage_path(archive)
    path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    try:
        os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
    except FileExistsError:
        pass
    path = storage_path(archive)
    with closing(sqlite3.connect(path, timeout=1)) as database, database:
        database.execute("BEGIN IMMEDIATE")
        database.execute("CREATE TABLE IF NOT EXISTS telemetry (id INTEGER PRIMARY KEY CHECK(id = 1), payload TEXT NOT NULL)")
        row = database.execute("SELECT payload FROM telemetry WHERE id = 1").fetchone()
        if row:
            previous = validate(decode(row[0]), site_id)
            previous_time = timestamp(previous["observed_utc"])
            if observed < previous_time <= now:
                raise ValueError("telemetry is older than the current observation")
            if observed == previous_time and weather_reasons(previous) and not weather_reasons(sample):
                raise ValueError("a permitting observation must be newer than the current hold")
        database.execute("INSERT OR REPLACE INTO telemetry VALUES (1, ?)", (json.dumps(sample),))
    return sample


def evaluate(archive, site_id, *, now=None):
    """Read the site-local weather permission with no forecast or hardware calls."""
    reasons = []
    sample = None
    expires = None
    try:
        path = storage_path(archive)
        path.stat()
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=1)) as database:
            row = database.execute("SELECT payload FROM telemetry WHERE id = 1").fetchone()
        if row is None:
            reasons.append("telemetry_missing")
        else:
            try:
                sample = validate(decode(row[0]), site_id)
            except (TypeError, ValueError):
                reasons.append("telemetry_invalid")
    except FileNotFoundError:
        reasons.append("telemetry_missing")
    except (OSError, sqlite3.Error, ValueError):
        reasons.append("telemetry_unreadable")

    now = datetime.now(UTC) if now is None else timestamp(now)
    if sample is not None:
        observed = timestamp(sample["observed_utc"])
        expires = timestamp(sample[LEASE_FIELD]) if LEASE_FIELD in sample else observed + MAX_AGE
        if observed > now:
            reasons.append("telemetry_future")
        elif expires <= now:
            reasons.append("telemetry_stale")
        reasons.extend(weather_reasons(sample))

    return {
        "schema_version": 1,
        "site_id": site_id,
        "weather_permitted": not reasons,
        "status": "hold" if reasons else "permit",
        "reasons": [{"code": code, "message": MESSAGES[code]} for code in reasons],
        "checked_utc": now.isoformat(),
        "expires_utc": expires.isoformat() if expires is not None else None,
        "max_age_seconds": int(MAX_AGE.total_seconds()),
        "telemetry": sample,
    }


def watch_alpaca(archive, site_id, *, interval_seconds, stop, **options):
    """Publish read-only Alpaca observations until stopped."""
    from . import alpaca

    if not isfinite(interval_seconds) or not 1 <= interval_seconds <= 30:
        raise ValueError("Alpaca poll interval must be between 1 and 30 seconds")
    alpaca.origin(options["safety_url"])
    alpaca.origin(options["conditions_url"])
    alpaca.device_number(options["safety_device"])
    alpaca.device_number(options["conditions_device"])

    def publish(event, result, **details):
        print(json.dumps(result | {"watch_event": event} | details), flush=True)

    def hold(event, **details):
        now = datetime.now(UTC)
        record(archive, site_id, {
            "schema_version": 1, "site_id": site_id, "observed_utc": now.isoformat(),
            "rain": "unknown", "controller_safe": None,
        }, now=now)
        gate = evaluate(archive, site_id)
        if gate["weather_permitted"]:
            raise ValueError("could not publish an observatory hold. Run one telemetry writer per site")
        publish(event, gate, **details)

    try:
        hold("startup")
        while not stop.is_set():
            started = monotonic()
            try:
                result = alpaca.poll(archive, site_id, **options)
            except (OSError, sqlite3.Error, ValueError) as exc:
                hold("poll_error", error_type=type(exc).__name__)
            else:
                publish("poll", result)
            remaining = interval_seconds - (monotonic() - started)
            stop.wait(remaining if remaining > 0 else interval_seconds)
    finally:
        hold("shutdown")


def interrupted(signum, frame):
    # Unwind an active poll instead of waiting for it to finish and publish.
    raise KeyboardInterrupt


def add_parser(modes, site):
    observatory = modes.add_parser("observatory", help="publish local telemetry or read the weather permission")
    commands = observatory.add_subparsers(dest="observatory_command", required=True)
    rehearsal = commands.add_parser("rehearse", help="run loopback weather and virtual enclosure checks without hardware")
    rehearsal.add_argument("--v3", action="store_true", help="exercise the V3 twin-shutter enclosure")
    commands.add_parser("ingest", parents=[site], help="read observe-only JSON telemetry from standard input")
    commands.add_parser("gate", parents=[site], help="print JSON weather permission and exit 0 for permit or 1 for hold")
    devices = argparse.ArgumentParser(add_help=False, parents=[site])
    devices.add_argument("--safety-url", required=True, metavar="ORIGIN", help="SafetyMonitor HTTP(S) origin")
    devices.add_argument("--conditions-url", required=True, metavar="ORIGIN", help="ObservingConditions HTTP(S) origin")
    devices.add_argument("--safety-device", type=int, default=0, metavar="NUMBER", help="SafetyMonitor device number")
    devices.add_argument("--conditions-device", type=int, default=0, metavar="NUMBER", help="ObservingConditions device number")
    commands.add_parser("poll-alpaca", parents=[devices], help="record one read-only ASCOM Alpaca weather poll")
    watch = commands.add_parser("watch-alpaca", parents=[devices], help="poll read-only ASCOM Alpaca weather until stopped")
    watch.add_argument("--interval-seconds", type=float, default=10, metavar="SECONDS", help="poll interval from 1 to 30 seconds (default 10)")
    from .alpaca_preflight import EXPECTATIONS

    preflight = commands.add_parser("preflight-alpaca", parents=[devices], help="verify an expected Alpaca condition without publishing telemetry")
    preflight.add_argument("--expect", choices=EXPECTATIONS, default="ready", help="commissioning condition to verify")
    preflight.add_argument("--monitor-url", metavar="ORIGIN", help="also check an outgoing Alpaca SafetyMonitor")
    preflight.add_argument("--monitor-device", type=int, default=0, metavar="NUMBER", help="outgoing SafetyMonitor device number")
    serve = commands.add_parser("serve-alpaca", parents=[site], help="serve the local gate as a read-only Alpaca SafetyMonitor")
    serve.add_argument("--bind", default="127.0.0.1", metavar="IP", help="bind to an explicit IP address (default 127.0.0.1)")
    serve.add_argument("--port", type=int, default=11111, metavar="PORT", help="listen port (default 11111)")
    serve.add_argument("--device-id", metavar="UUID", help="stable device ID (otherwise unique to this server run)")


def rehearse(*, v3=False):
    from . import alpaca_rehearsal

    if v3:
        from . import v3_shutter_rehearsal as enclosure_model
    else:
        from . import enclosure_rehearsal as enclosure_model

    weather = alpaca_rehearsal.rehearse()
    monitor = {case["name"]: case["monitor_is_safe"] for case in weather["scenarios"]}
    enclosure = enclosure_model.rehearse(weather_cycle=(monitor["ready"], monitor["rain"], monitor["recovered"]))
    suites = {"weather": weather, "enclosure": enclosure}
    passed = all(result["passed"] for result in suites.values())
    print(json.dumps({"schema_version": 1, "simulated": True, "passed": passed, "suites": suites}))
    return 0 if passed else 1


def run(args, config, archive):
    site_id = config["site_id"]
    if args.observatory_command == "serve-alpaca":
        from . import alpaca_monitor

        return alpaca_monitor.serve(archive, site_id, bind=args.bind, port=args.port, device_id=args.device_id)
    if args.observatory_command == "ingest":
        content = getattr(sys.stdin, "buffer", sys.stdin).read(MAX_TELEMETRY_BYTES + 1)
        try:
            return print(json.dumps(record(archive, site_id, decode(content))))
        except sqlite3.Error as exc:
            raise ValueError("could not update the site's observatory telemetry store") from exc
    if args.observatory_command in ("poll-alpaca", "watch-alpaca", "preflight-alpaca"):
        from . import alpaca

        options = {"safety_url": args.safety_url, "conditions_url": args.conditions_url,
                   "safety_device": args.safety_device, "conditions_device": args.conditions_device}
        if args.observatory_command == "preflight-alpaca":
            from . import alpaca_preflight

            result = alpaca_preflight.preflight(archive, site_id, **options, expect=args.expect,
                                                monitor_url=args.monitor_url, monitor_device=args.monitor_device)
            print(json.dumps(result))
            return 0 if result["commissioning_passed"] else 1
        try:
            if args.observatory_command == "watch-alpaca":
                previous = signal.signal(signal.SIGTERM, interrupted)
                try:
                    watch_alpaca(archive, site_id, interval_seconds=args.interval_seconds, stop=Event(), **options)
                except KeyboardInterrupt:
                    pass
                finally:
                    signal.signal(signal.SIGTERM, previous)
                return 0
            gate = alpaca.poll(archive, site_id, **options)
        except sqlite3.Error as exc:
            raise ValueError("could not update the site's observatory telemetry store") from exc
    else:
        gate = evaluate(archive, site_id)
    print(json.dumps(gate))
    return 0 if gate["weather_permitted"] else 1

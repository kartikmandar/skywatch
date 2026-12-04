"""Persist opt-in weather advisory transitions for one saved exposure."""

import json
import os
import sqlite3
import stat
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from uuid import uuid4
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from . import observatory, planning
from .web_store import run_key, valid_site_id


DATABASE_NAME = "weather-alerts.sqlite3"
MAX_EXPOSURE = timedelta(hours=26)
RESET_AFTER = timedelta(seconds=30)
LOST_EVIDENCE_LIFETIME = timedelta(minutes=3)
LEVELS = {"unverified": 1, "rain_nearby": 2, "controller_hold": 3, "rain_detected": 4}
EVENT_KINDS = {"unverified": "weather_evidence_lost"}
MESSAGES = {
    "unverified": "Onsite weather evidence is no longer verified. Check the telescope and local conditions.",
    "controller_hold": "The onsite controller reports a weather hold. Check the telescope and local conditions.",
    "rain_detected": "The onsite sensor reports rain. Check the telescope and local conditions.",
}
EXPIRED_FIELDS = ("subscription", "pending", "radar_evidence", "last_alert")


@dataclass(frozen=True)
class Signal:
    state: str
    observed_at: datetime | None = None
    expires_at: datetime | None = None
    message: str | None = None


def _selection(site_id, run_id, snapshot, now):
    try:
        night_text, mode = run_key(run_id)
        night = date.fromisoformat(night_text)
        config = snapshot["config"]
        zone = ZoneInfo(config["timezone"])
        start, end = map(observatory.timestamp, snapshot["exposure"])
        issued = observatory.timestamp(snapshot["generated_utc"])
        today = now.astimezone(zone).date()
        next_day = night + timedelta(days=1)
        if (snapshot.get("synthetic") or config.get("site_id") != site_id
                or snapshot["mode"] != mode or snapshot["night"] != night_text
                or night not in (today, today - timedelta(days=1))
                or start.astimezone(zone).date() not in (night, next_day)
                or end.astimezone(zone).date() != next_day
                or issued.astimezone(zone).date() not in (night, next_day)
                or issued > now or issued >= end or end <= now
                or not timedelta() < end - start <= MAX_EXPOSURE):
            raise ValueError("exposure is outside the current observing night")
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError, ZoneInfoNotFoundError) as exc:
        raise ValueError("Choose a current completed site forecast with a remaining exposure.") from exc
    return {
        "run_id": run_id, "arm_id": uuid4().hex, "armed_utc": now.isoformat(),
        "exposure_start_utc": start.isoformat(), "exposure_end_utc": end.isoformat(),
        "signal": "unverified", "signal_expires_utc": None, "last_observed_utc": None,
        "last_checked_utc": None, "seen_permit": False, "permit_since_utc": None,
        "episode_level": 0, "pending": None, "subscription": None, "radar_evidence": None, "last_alert": None,
    }


def _subscription(value):
    if value is None:
        return None
    if not isinstance(value, dict) or not {"endpoint", "keys"} <= value.keys() <= {"endpoint", "keys", "expirationTime"}:
        raise ValueError("Expected one browser push subscription.")
    keys = value["keys"]
    expiry = value.get("expirationTime")
    if (not isinstance(keys, dict) or keys.keys() != {"p256dh", "auth"}
            or any(not isinstance(item, str) or not item for item in (value["endpoint"], *keys.values()))
            or (expiry is not None and (not planning.valid(expiry) or expiry < 0))
            or len(json.dumps(value, allow_nan=False)) > 4096):
        raise ValueError("Expected one browser push subscription.")
    return value


def _phase(state, now):
    if state is None:
        return "idle"
    if now >= observatory.timestamp(state["exposure_end_utc"]):
        return "expired"
    if now < max(observatory.timestamp(state["armed_utc"]), observatory.timestamp(state["exposure_start_utc"])):
        return "waiting"
    return "armed"


def _device(state, now):
    if _phase(state, now) not in ("waiting", "armed") or state["subscription"] is None:
        return None
    subscription = state["subscription"]
    expires_ms = subscription.get("expirationTime")
    return subscription if expires_ms is None or now.timestamp() * 1000 < expires_ms else None


def _view(state, now):
    phase = _phase(state, now)
    subscribed = _device(state, now) is not None
    state = state or {}
    expiry = state.get("signal_expires_utc")
    signal = state.get("signal", "unverified")
    if phase != "armed" or (expiry is not None and now >= observatory.timestamp(expiry)):
        signal = "unverified"
    return {
        "status": phase, "run_id": state.get("run_id"), "arm_id": state.get("arm_id"),
        "exposure_start_utc": state.get("exposure_start_utc"), "exposure_end_utc": state.get("exposure_end_utc"),
        "signal": signal, "last_observed_utc": state.get("last_observed_utc"),
        "push_subscribed": subscribed, "last_alert": state.get("last_alert") if phase == "armed" else None,
        "cleanup_needed": phase == "expired" and any(state.get(key) is not None for key in EXPIRED_FIELDS),
    }


def _local_signal(gate, site_id, now):
    try:
        if gate["site_id"] != site_id:
            return Signal("unverified")
        sample = observatory.validate(gate["telemetry"], site_id)
        observed = observatory.timestamp(sample["observed_utc"])
        expires = (observatory.timestamp(sample[observatory.LEASE_FIELD]) if observatory.LEASE_FIELD in sample
                   else observed + observatory.MAX_AGE)
    except (KeyError, TypeError, ValueError):
        return Signal("unverified")
    if not observed <= now < expires:
        return Signal("unverified")
    if sample["rain"] == "wet":
        return Signal("rain_detected", observed, expires)
    if sample["controller_safe"] is False:
        return Signal("controller_hold", observed, expires)
    if sample["rain"] == "dry" and sample["controller_safe"] is True and gate.get("weather_permitted") is True:
        return Signal("permit", observed, expires)
    return Signal("unverified", observed, expires)


def _rain_signal(detection, now):
    if detection is None:
        return None
    try:
        observed = observatory.timestamp(detection.observed_at)
        expires = observatory.timestamp(detection.expires_at)
        distance = detection.nearest_rain_km
        radius = detection.radius_km
    except (AttributeError, TypeError, ValueError):
        return None
    if (not observed <= now < expires or not planning.valid(distance) or not planning.valid(radius)
            or not 0 <= distance <= radius):
        return None
    message = f"Regional radar detected rain about {distance:.0f} km from the site. Check local conditions."
    return Signal("rain_nearby", observed, expires, message)


def _update_radar(state, detection, now):
    fresh = _rain_signal(detection, now)
    saved = state.get("radar_evidence")
    if fresh and (saved is None or fresh.observed_at >= observatory.timestamp(saved["observed_utc"])):
        state["radar_evidence"] = {
            "observed_utc": fresh.observed_at.isoformat(), "expires_utc": fresh.expires_at.isoformat(),
            "message": fresh.message,
        }
        return fresh
    if saved is not None:
        observed = observatory.timestamp(saved["observed_utc"])
        expires = observatory.timestamp(saved["expires_utc"])
        if observed <= now < expires:
            return Signal("rain_nearby", observed, expires, saved["message"])
        state["radar_evidence"] = None
    return None


def _advance(state, local, signal, site_id, now):
    prior_expiry = state["signal_expires_utc"]
    if local.state == "permit":
        state["seen_permit"] = True
    if local.observed_at is not None:
        state["last_observed_utc"] = local.observed_at.isoformat()
    state["last_checked_utc"] = now.isoformat()
    state["signal"] = signal.state
    state["signal_expires_utc"] = signal.expires_at.isoformat() if signal.expires_at else None
    if signal.state == "permit":
        first = state["permit_since_utc"]
        if first is None or prior_expiry is None or signal.observed_at > observatory.timestamp(prior_expiry):
            state["permit_since_utc"] = signal.observed_at.isoformat()
        elif signal.observed_at - observatory.timestamp(first) >= RESET_AFTER:
            state["episode_level"] = 0
        state["pending"] = None
        return []

    state["permit_since_utc"] = None
    level = LEVELS[signal.state]
    if signal.state == "unverified" and not state["seen_permit"]:
        level = 0
    event = state["pending"]
    kind = EVENT_KINDS.get(signal.state, signal.state)
    if event is not None and event["kind"] != kind:
        state["pending"] = event = None
    expires = min(observatory.timestamp(state["exposure_end_utc"]), signal.expires_at or now + LOST_EVIDENCE_LIFETIME)
    observed = signal.observed_at.isoformat() if signal.observed_at else None
    if level > state["episode_level"]:
        event = {
            "event_id": uuid4().hex, "site_id": site_id, "run_id": state["run_id"], "kind": kind,
            "message": signal.message or MESSAGES[signal.state], "created_utc": now.isoformat(),
            "observed_utc": observed, "expires_utc": expires.isoformat(),
        }
        state["episode_level"] = level
        state["pending"] = event
        state["last_alert"] = {key: event[key] for key in ("kind", "message", "created_utc", "expires_utc")}
        return [event]
    if event is not None and signal.state != "unverified":
        # A continuing, freshly observed hazard keeps its original event ID.
        event.update(observed_utc=observed, expires_utc=expires.isoformat(), message=signal.message or MESSAGES[signal.state])
    last_alert = state.get("last_alert")
    if last_alert is not None and last_alert["kind"] == kind and signal.state != "unverified":
        last_alert.update(expires_utc=expires.isoformat(), message=signal.message or MESSAGES[signal.state])
    return []


def _pending(state, now):
    if _phase(state, now) != "armed":
        return None
    event = state["pending"]
    if event and observatory.timestamp(event["created_utc"]) <= now < observatory.timestamp(event["expires_utc"]):
        return event
    return None


class AlertStore:
    """Store the current exposure and at most one relevant unsent event."""

    def __init__(self, archive, site_id, *, clock=None):
        self.archive = Path(archive)
        self.site_id = valid_site_id(site_id)
        self.clock = clock or (lambda: datetime.now(UTC))

    def _time(self, now):
        return observatory.timestamp(self.clock() if now is None else now)

    def _path(self):
        if self.archive.is_symlink() or self.archive.is_junction():
            raise ValueError("The weather alert archive must not be a link.")
        path = self.archive.resolve() / DATABASE_NAME
        for suffix in ("", "-journal", "-wal", "-shm"):
            file = path.with_name(path.name + suffix)
            try:
                mode = file.lstat().st_mode
            except FileNotFoundError:
                continue
            if not stat.S_ISREG(mode):
                raise ValueError("The weather alert store requires regular files.")
        return path

    @contextmanager
    def _database(self, *, write=False, create=False):
        path = self._path()
        if create:
            path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
            try:
                os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
            except FileExistsError:
                pass
            path = self._path()
        else:
            try:
                if path.stat().st_size == 0:
                    yield None
                    return
            except FileNotFoundError:
                yield None
                return
        mode = "rw" if write else "ro"
        with closing(sqlite3.connect(path.as_uri() + f"?mode={mode}", uri=True, timeout=1)) as database, database:
            if write:
                database.execute("PRAGMA secure_delete = ON")
            database.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            if create:
                database.execute("CREATE TABLE IF NOT EXISTS watches (site_id TEXT PRIMARY KEY, payload TEXT NOT NULL)")
            yield database

    def _load(self, database):
        if database is None:
            return None
        row = database.execute("SELECT payload FROM watches WHERE site_id = ?", (self.site_id,)).fetchone()
        return json.loads(row[0]) if row else None

    def _save(self, database, state):
        if state is None:
            database.execute("DELETE FROM watches WHERE site_id = ?", (self.site_id,))
        else:
            database.execute("INSERT OR REPLACE INTO watches VALUES (?, ?)", (self.site_id, json.dumps(state)))

    def arm(self, run_id, snapshot, *, now=None, subscription=None):
        now = self._time(now)
        selection = _selection(self.site_id, run_id, snapshot, now)
        subscription = _subscription(subscription)
        with self._database(write=True, create=True) as database:
            previous = self._load(database)
            if previous and all(previous[field] == selection[field] for field in
                                ("run_id", "exposure_start_utc", "exposure_end_utc")):
                selection = previous
            if subscription is not None:
                selection["subscription"] = subscription
            self._save(database, selection)
        return _view(selection, now)

    def disarm(self):
        with self._database(write=True) as database:
            if database is not None:
                self._save(database, None)
        return _view(None, self._time(None))

    def status(self, *, now=None):
        now = self._time(now)
        with self._database() as database:
            return _view(self._load(database), now)

    def tick(self, *, now=None, gate=None, radar=None, arm_id=None):
        now = self._time(now)
        with self._database(write=True) as database:
            state = self._load(database)
            if _phase(state, now) != "armed" or (arm_id is not None and state["arm_id"] != arm_id):
                return []
            checked = state["last_checked_utc"]
            if checked is not None and now < observatory.timestamp(checked):
                return []
            if gate is None:
                gate = observatory.evaluate(self.archive, self.site_id, now=now)
            local = _local_signal(gate, self.site_id, now)
            nearby = _update_radar(state, radar, now)
            signal = nearby if nearby and local.state in ("permit", "unverified") else local
            events = _advance(state, local, signal, self.site_id, now)
            self._save(database, state)
            return events

    def pending(self, *, now=None):
        now = self._time(now)
        with self._database() as database:
            event = _pending(self._load(database), now)
            return [event] if event else []

    def push_subscription(self, *, now=None):
        now = self._time(now)
        with self._database() as database:
            return _device(self._load(database), now)

    def delivery(self, event_id, *, now=None):
        now = self._time(now)
        with self._database() as database:
            state = self._load(database)
            event = _pending(state, now)
            subscription = _device(state, now)
            if event and event["event_id"] == event_id and subscription is not None:
                return {"event": event, "subscription": subscription}
        return None

    def acknowledge(self, event_id, *, subscription=None):
        with self._database(write=True) as database:
            state = self._load(database)
            event = state and state["pending"]
            if (event and event["event_id"] == event_id
                    and (subscription is None or state["subscription"] == subscription)):
                state["pending"] = None
                self._save(database, state)
                return True
        return False

    def expire_device(self, event_id, subscription, *, now=None):
        now = self._time(now)
        with self._database(write=True) as database:
            state = self._load(database)
            event = _pending(state, now)
            if (event and event["event_id"] == event_id and subscription is not None
                    and state["subscription"] == subscription):
                self._save(database, None)
                return True
        return False

    def clear_expired_device(self, *, now=None, arm_id=None):
        now = self._time(now)
        with self._database(write=True) as database:
            state = self._load(database)
            if _phase(state, now) != "expired" or (arm_id is not None and state["arm_id"] != arm_id):
                return False
            if all(state.get(key) is None for key in EXPIRED_FIELDS):
                return False
            state.update(subscription=None, pending=None, radar_evidence=None, last_alert=None)
            self._save(database, state)
            return True

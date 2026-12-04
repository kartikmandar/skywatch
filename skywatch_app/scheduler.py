"""Opt-in forecasts and morning evidence for an always-on Sky Watch dashboard."""

import asyncio
import logging
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, time, timedelta
from threading import Lock
from zoneinfo import ZoneInfo

from . import morning, planning, service, sources


LOGGER = logging.getLogger(__name__)
POLL_SECONDS = 30
RETRY_DELAY = timedelta(minutes=5)


def daily_schedule(profile, now, field="daily_report_at"):
    clock = profile.get(field)
    if clock is None:
        return None
    zone = ZoneInfo(profile["timezone"])
    night = now.astimezone(zone).date()
    return night, planning.scheduled_utc(night, time.fromisoformat(clock), zone)


def already_reported(store, site_id, night, due, now):
    return any(run["mode"] == "report" and run["night"] == night.isoformat()
               and due <= datetime.fromisoformat(run["generated_utc"]) <= now
               for run in store.runs(site_id))


@dataclass
class DailyAttempt:
    due: datetime
    job_id: str | None = None
    retry_at: datetime | None = None
    complete: bool = False


@dataclass
class MorningAttempt:
    due: datetime
    future: Future | None = None
    retry_at: datetime | None = None
    complete: bool = False


class DailyScheduler:
    def __init__(self, dashboard, *, clock=None):
        self.dashboard = dashboard
        self.clock = clock or service.utc_now
        self.attempts = {}
        self.morning_attempts = {}
        self.collector = ThreadPoolExecutor(max_workers=1, thread_name_prefix="skywatch-morning")
        self.lock = Lock()

    def close(self):
        self.collector.shutdown(wait=True, cancel_futures=True)

    def tick(self):
        with self.lock:
            now = self.clock()
            store = self.dashboard.store
            try:
                sites = store.profiles()
            except (OSError, ValueError, TypeError):
                LOGGER.warning("Could not read the sites for daily forecast scheduling")
                return
            current_sites = {site["site_id"] for site in sites}
            self.attempts = {site_id: state for site_id, state in self.attempts.items() if site_id in current_sites}
            self.morning_attempts = {site_id: state for site_id, state in self.morning_attempts.items()
                                     if site_id in current_sites}
            for site in sites:
                site_id = site["site_id"]
                try:
                    profile = store.profile(site_id)
                    schedule = daily_schedule(profile, now)
                    morning = (daily_schedule(profile, now, "morning_review_at")
                               if sources.uses_local_weather(profile) else None)
                except (KeyError, OSError, ValueError, TypeError):
                    LOGGER.warning("Could not read the daily forecast schedule for %s", site_id)
                    continue
                if schedule is None:
                    self.attempts.pop(site_id, None)
                elif now >= schedule[1]:
                    self.check_due(site_id, schedule, now)
                if morning is None:
                    self.morning_attempts.pop(site_id, None)
                elif now >= morning[1]:
                    self.check_morning(site_id, morning, now)

    def check_due(self, site_id, schedule, now):
        night, due = schedule
        attempt = self.attempts.get(site_id)
        if attempt is None or attempt.due != due:
            attempt = self.attempts[site_id] = DailyAttempt(due)
        if attempt.complete or (attempt.retry_at is not None and now < attempt.retry_at):
            return
        if attempt.job_id is not None:
            try:
                job = self.dashboard.job(site_id, attempt.job_id)
            except KeyError:
                job = None
            if job is not None and job["status"] in ("queued", "running"):
                return
            attempt.job_id = None
            if job is not None and job["mode"] == "report" and job["status"] == "failed":
                attempt.retry_at = now + RETRY_DELAY
                LOGGER.warning("Daily report for %s on %s failed. Retrying in five minutes", site_id, night)
                return
        try:
            job = self.dashboard.start(site_id, {"mode": "report"}, scheduled_for=schedule)
        except (KeyError, OSError, ValueError, TypeError):
            attempt.retry_at = now + RETRY_DELAY
            LOGGER.warning("Could not queue the daily report for %s on %s. Retrying in five minutes", site_id, night)
            return
        if job is None:
            attempt.complete = True
        else:
            attempt.job_id = job["id"]

    def check_morning(self, site_id, schedule, now):
        today, due = schedule
        attempt = self.morning_attempts.get(site_id)
        if attempt is None or attempt.due != due:
            attempt = self.morning_attempts[site_id] = MorningAttempt(due)
        if attempt.complete or (attempt.retry_at is not None and now < attempt.retry_at):
            return
        if attempt.future is not None:
            if not attempt.future.done():
                return
            try:
                status = attempt.future.result()
            except Exception:
                status = "failed"
            attempt.future = None
            if status in ("collected", "unsupported", "expired"):
                attempt.complete = True
                return
            attempt.retry_at = now + RETRY_DELAY
            LOGGER.warning("Morning collection for %s on %s returned %s. Retrying in five minutes",
                           site_id, today, status)
            return
        attempt.future = self.collector.submit(self.collect_morning, site_id, schedule)

    def collect_morning(self, site_id, schedule):
        today, due = schedule
        store = self.dashboard.store
        profile = store.profile(site_id)
        now = self.clock()
        if now < due or daily_schedule(profile, now, "morning_review_at") != schedule:
            return "expired"
        if not sources.uses_local_weather(profile):
            return "unsupported"
        night = today - timedelta(days=1)
        midnight = planning.scheduled_utc(today, time.min, ZoneInfo(profile["timezone"]))
        if morning.has_collected(store, site_id, night, due=midnight, now=now):
            return "collected"
        result = morning.collect_site(store, site_id, night, now=now)
        LOGGER.info("Morning collection for %s on %s returned %s", site_id, today, result["status"])
        return result["status"]

    async def run(self, stop):
        try:
            while not stop.is_set():
                await asyncio.to_thread(self.tick)
                try:
                    await asyncio.wait_for(stop.wait(), timeout=POLL_SECONDS)
                except TimeoutError:
                    continue
        finally:
            await asyncio.to_thread(self.close)

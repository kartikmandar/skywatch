"""Run hosted weather watches without delaying forecast or morning jobs."""

import asyncio
import json
import logging
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timedelta
from hashlib import sha256
from threading import Event

from . import alert_radar, service, sources, weather_alerts, web_push


LOGGER = logging.getLogger(__name__)
POLL_SECONDS = 5
RADAR_INTERVAL = timedelta(minutes=5)
RADAR_WORKERS = 2
PUSH_WORKERS = 2
MAX_PUSH_ATTEMPTS = 256


@dataclass(frozen=True)
class RadarCheck:
    arm_id: str
    future: Future


@dataclass
class PushAttempt:
    event_id: str
    subscription_id: bytes
    expires_at: datetime
    retry_at: datetime | None
    future: Future | None = None
    failures: int = 0


class WeatherAlertWorker:
    """Poll local evidence, radar and Web Push on independent worker pools."""

    def __init__(self, store, origin, *, clock=None, probe=None, transport=None, poll_seconds=POLL_SECONDS):
        self.store = store
        self.clock = clock or service.utc_now
        self.probe = probe or alert_radar.detect_rain
        self.transport = transport if transport is not None else web_push.PushDelivery(store.data_dir, origin)
        self.poll_seconds = poll_seconds
        self._stop = Event()
        self._local = ThreadPoolExecutor(max_workers=1, thread_name_prefix="skywatch-alerts")
        self._radar = ThreadPoolExecutor(max_workers=RADAR_WORKERS, thread_name_prefix="skywatch-alert-radar")
        self._push = ThreadPoolExecutor(max_workers=PUSH_WORKERS, thread_name_prefix="skywatch-alert-push")
        self._radar_checks = {}
        self._radar_due = {}
        self._push_attempts = {}

    async def run(self, stop):
        loop = asyncio.get_running_loop()
        try:
            while not stop.is_set():
                await loop.run_in_executor(self._local, self.tick)
                try:
                    await asyncio.wait_for(stop.wait(), timeout=self.poll_seconds)
                except TimeoutError:
                    continue
        finally:
            self._stop.set()
            await asyncio.to_thread(self.close)

    def close(self):
        self._stop.set()
        for pool in (self._local, self._radar, self._push):
            pool.shutdown(wait=True, cancel_futures=True)

    def tick(self):
        if self._stop.is_set():
            return
        now = self.clock()
        radar_ready = self._reap_radar()
        self._reap_push(now)
        self._radar_due = {site_id: state for site_id, state in self._radar_due.items() if now < state[1]}
        try:
            sites = self.store.profiles()
        except Exception:
            LOGGER.warning("Could not read the sites for weather alerts")
            return
        current_sites = {site["site_id"] for site in sites}
        for site_id in self._push_attempts.keys() - current_sites:
            self._forget_push(site_id)
        for summary in sites:
            if self._stop.is_set():
                return
            site_id = summary["site_id"]
            try:
                self._tick_site(summary, now, radar_ready.get(site_id))
            except Exception:
                LOGGER.warning("Could not check the weather watch for %s", site_id)
        for site_id, attempt in tuple(self._push_attempts.items()):
            if attempt.expires_at <= now:
                self._forget_push(site_id)

    def _tick_site(self, summary, now, radar_ready):
        site_id = summary["site_id"]
        alerts = weather_alerts.AlertStore(self.store.archive(site_id), site_id, clock=self.clock)
        status = alerts.status(now=now)
        if status["status"] != "armed":
            self._radar_due.pop(site_id, None)
            self._forget_push(site_id)
            if status["cleanup_needed"]:
                alerts.clear_expired_device(now=now, arm_id=status["arm_id"])
            return
        subscribed = status["push_subscribed"]
        arm_id = status["arm_id"]
        radar_enabled = subscribed and sources.uses_local_weather(summary)
        detection = None
        if radar_enabled and radar_ready is not None and radar_ready[0] == arm_id:
            location, sample = radar_ready[1]
            if self._radar_location(self.store.profile(site_id)) == location:
                detection = sample
        alerts.tick(now=now, radar=detection, arm_id=arm_id)
        if subscribed:
            self._schedule_push(site_id, alerts, now)
        else:
            self._forget_push(site_id)
        if radar_enabled:
            self._schedule_radar(site_id, alerts, arm_id, now)
        else:
            self._radar_due.pop(site_id, None)

    def _reap_radar(self):
        ready = {}
        for site_id, check in tuple(self._radar_checks.items()):
            if not check.future.done():
                continue
            del self._radar_checks[site_id]
            try:
                detection = check.future.result()
            except Exception:
                LOGGER.warning("Could not check radar for the weather watch at %s", site_id)
                continue
            if detection is not None:
                ready[site_id] = check.arm_id, detection
        return ready

    def _schedule_radar(self, site_id, alerts, arm_id, now):
        if site_id in self._radar_checks or len(self._radar_checks) >= RADAR_WORKERS:
            return
        previous = self._radar_due.get(site_id)
        if previous is not None and previous[0] == arm_id:
            return
        self._radar_due[site_id] = arm_id, now + RADAR_INTERVAL
        future = self._radar.submit(self._probe, site_id, alerts, arm_id)
        self._radar_checks[site_id] = RadarCheck(arm_id, future)

    @staticmethod
    def _radar_location(config):
        return config["provider_preset"], config["latitude"], config["longitude"]

    def _probe(self, site_id, alerts, arm_id):
        status = alerts.status(now=self.clock())
        if self._stop.is_set() or status["arm_id"] != arm_id or not status["push_subscribed"]:
            return None
        try:
            snapshot, _, _ = self.store.run(site_id, status["run_id"])
            profile = self.store.profile(site_id)
        except KeyError:
            return None
        config = snapshot["config"]
        location = self._radar_location(config)
        if snapshot.get("synthetic") or location != self._radar_location(profile):
            return None
        now = self.clock()
        current = alerts.status(now=now)
        if (self._stop.is_set() or current["status"] != "armed" or current["arm_id"] != arm_id
                or not current["push_subscribed"] or not sources.uses_local_weather(config)):
            return None
        detection = self.probe(config, now=now)
        return (location, detection) if detection is not None else None

    def _forget_push(self, site_id):
        attempt = self._push_attempts.get(site_id)
        if attempt is not None and attempt.future is None:
            del self._push_attempts[site_id]

    def _reap_push(self, now):
        for site_id, attempt in tuple(self._push_attempts.items()):
            if attempt.future is not None and attempt.future.done():
                try:
                    result = attempt.future.result()
                except Exception:
                    LOGGER.warning("Could not attempt weather alert delivery for %s", site_id)
                    result = web_push.DeliveryResult("retry")
                attempt.future = None
                if result is None:
                    attempt.retry_at = now
                elif result.status == "retry":
                    attempt.failures = min(attempt.failures + 1, 5)
                    delay = max(10 * 2 ** (attempt.failures - 1), result.retry_after_seconds or 0)
                    attempt.retry_at = now + timedelta(seconds=delay)
                else:
                    attempt.retry_at = None

    @staticmethod
    def _subscription_id(subscription):
        return sha256(json.dumps(subscription, sort_keys=True).encode()).digest()

    def _schedule_push(self, site_id, alerts, now):
        attempt = self._push_attempts.get(site_id)
        if attempt is not None and attempt.future is not None:
            return
        if attempt is None and len(self._push_attempts) >= MAX_PUSH_ATTEMPTS:
            return
        pending = alerts.pending(now=now)
        delivery = alerts.delivery(pending[0]["event_id"], now=now) if pending else None
        if delivery is None:
            self._forget_push(site_id)
            return
        event = delivery["event"]
        event_id = event["event_id"]
        subscription_id = self._subscription_id(delivery["subscription"])
        expires_at = datetime.fromisoformat(event["expires_utc"])
        if attempt is None or (attempt.event_id, attempt.subscription_id) != (event_id, subscription_id):
            attempt = self._push_attempts[site_id] = PushAttempt(event_id, subscription_id, expires_at, now)
        # Fresh samples can extend an existing event without resetting its delivery backoff.
        attempt.expires_at = expires_at
        if attempt.retry_at is None or not attempt.retry_at <= now < expires_at:
            return
        if sum(item.future is not None for item in self._push_attempts.values()) >= PUSH_WORKERS:
            return
        attempt.future = self._push.submit(self._deliver, site_id, alerts, event_id, subscription_id)

    def _deliver(self, site_id, alerts, event_id, subscription_id):
        now = self.clock()
        delivery = alerts.delivery(event_id, now=now)
        if (delivery is None or self._stop.is_set()
                or self._subscription_id(delivery["subscription"]) != subscription_id):
            return None
        expires_at = datetime.fromisoformat(delivery["event"]["expires_utc"])
        ttl = min(3600, int((expires_at - self.clock()).total_seconds()))
        if ttl <= 0:
            return None
        subscription = delivery["subscription"]
        # The outbox deduplicates events, so delivery needs no provider-specific topic.
        result = self.transport.send(subscription, ttl=ttl)
        try:
            if result.status == "sent":
                alerts.acknowledge(event_id, subscription=subscription)
            elif result.status == "expired":
                alerts.expire_device(event_id, subscription, now=self.clock())
            elif result.status in ("rejected", "unavailable"):
                LOGGER.warning("Weather alert push for %s is %s (HTTP %s, reason %s)",
                               site_id, result.status, result.http_status, result.reason)
        except Exception:
            LOGGER.warning("Could not record the weather alert delivery result for %s", site_id)
        return result

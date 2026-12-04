"""Exercise the background weather worker with a private temporary archive."""

import asyncio
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Event
from unittest.mock import Mock

from skywatch_app import alert_worker, history, observatory, service, weather_alerts
from skywatch_app.alert_radar import RainDetection
from skywatch_app.web_push import DeliveryResult
from skywatch_app.web_store import SiteStore


NOW = datetime(2026, 12, 2, 18, tzinfo=UTC)
SITE = "roof"
RUN = "2026-12-02_20261202T173000.000000Z_report"
PROFILE = {
    "schema_version": 1,
    "site_id": SITE,
    "provider_preset": "catania",
    "location": "Fixture roof",
    "latitude": 37.5,
    "longitude": 15.1,
    "timezone": "Europe/Rome",
}
SUBSCRIPTION = {"endpoint": "https://example.test/first", "keys": {"p256dh": "key", "auth": "token"}}
REPLACEMENT = {**SUBSCRIPTION, "endpoint": "https://example.test/second"}


class WeatherAlertWorkerTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.store = SiteStore(root / "profiles", root / "data")
        self.store.save(PROFILE)
        self.now = NOW
        self.archive = self.store.archive(SITE)
        self.alerts = weather_alerts.AlertStore(self.archive, SITE, clock=self.clock)
        self.snapshot = {
            "mode": "report", "night": "2026-12-02", "generated_utc": (NOW - timedelta(minutes=30)).isoformat(),
            "config": service.validate_profile(PROFILE) | {"radar_radius_km": 23},
            "exposure": [(NOW - timedelta(minutes=5)).isoformat(), (NOW + timedelta(hours=9)).isoformat()],
        }
        self.write_snapshot()
        self.probe = Mock(return_value=None)
        self.transport = Mock()
        self.transport.send.return_value = DeliveryResult("sent")
        self.worker = alert_worker.WeatherAlertWorker(
            self.store, "https://skywatch.example.test", clock=self.clock, probe=self.probe, transport=self.transport)
        self.addCleanup(self.worker.close)

    def clock(self):
        return self.now

    def write_snapshot(self):
        self.archive.mkdir(parents=True, exist_ok=True)
        history.write_json(self.archive / f"{RUN}.json", self.snapshot)
        (self.archive / f"{RUN}.md").write_text("Fixture forecast\n", encoding="utf-8")

    def record_wet(self):
        observatory.record(self.archive, SITE, {
            "schema_version": 1, "site_id": SITE, "observed_utc": self.now.isoformat(),
            "rain": "wet", "controller_safe": True,
        }, now=self.now)

    def arm(self, subscription=SUBSCRIPTION):
        return self.alerts.arm(RUN, self.snapshot, subscription=subscription)

    def wait_for_push(self):
        self.worker._push_attempts[SITE].future.result(timeout=3)

    def wait_for_radar(self):
        self.worker._radar_checks[SITE].future.result(timeout=3)

    def test_idle_waiting_synthetic_and_unsubscribed_use_no_network(self):
        self.worker.tick()
        self.assertFalse((self.archive / weather_alerts.DATABASE_NAME).exists())
        with self.assertRaises(ValueError):
            self.alerts.arm(RUN, self.snapshot | {"synthetic": True}, subscription=SUBSCRIPTION)
        future_exposure = [(NOW + timedelta(minutes=1)).isoformat(), self.snapshot["exposure"][1]]
        self.alerts.arm(RUN, self.snapshot | {"exposure": future_exposure}, subscription=SUBSCRIPTION)
        self.worker.tick()
        self.alerts.disarm()
        self.arm(subscription=None)
        self.record_wet()
        self.worker.tick()
        self.assertEqual(self.alerts.status()["signal"], "rain_detected")
        self.assertEqual(len(self.alerts.pending()), 1)
        self.probe.assert_not_called()
        self.transport.send.assert_not_called()

    def test_expired_exposure_removes_device_without_contacting_providers(self):
        self.arm()
        self.now += timedelta(hours=9)
        self.assertTrue(self.alerts.status()["cleanup_needed"])
        self.worker.tick()
        self.assertEqual(self.alerts.status()["status"], "expired")
        self.assertFalse(self.alerts.status()["cleanup_needed"])
        self.probe.assert_not_called()
        self.transport.send.assert_not_called()

    def test_radar_uses_the_selected_report_and_polls_every_five_minutes(self):
        self.arm()
        self.worker.tick()
        self.wait_for_radar()
        self.assertEqual(self.probe.call_args.args[0]["radar_radius_km"], 23)
        self.now += alert_worker.RADAR_INTERVAL - timedelta(seconds=1)
        self.worker.tick()
        self.assertEqual(self.probe.call_count, 1)
        self.now += timedelta(seconds=1)
        self.worker.tick()
        self.wait_for_radar()
        self.assertEqual(self.probe.call_count, 2)
        self.store.save(PROFILE | {"latitude": 38.0}, SITE)
        self.now += alert_worker.RADAR_INTERVAL
        self.worker.tick()
        self.wait_for_radar()
        self.assertEqual(self.probe.call_count, 2)

    def test_fresh_radar_reaches_the_armed_site(self):
        self.probe.return_value = RainDetection(NOW, NOW + timedelta(minutes=5), 12, 23)
        self.arm()
        self.worker.tick()
        self.wait_for_radar()
        self.worker.tick()
        self.wait_for_push()
        self.assertEqual(self.alerts.status()["signal"], "rain_nearby")
        self.transport.send.assert_called_once_with(SUBSCRIPTION, ttl=300)

    def test_delivery_skips_evidence_with_less_than_a_second_remaining(self):
        self.arm()
        self.record_wet()
        event, = self.alerts.tick()
        self.now += timedelta(seconds=59, milliseconds=500)
        subscription_id = self.worker._subscription_id(SUBSCRIPTION)

        result = self.worker._deliver(SITE, self.alerts, event["event_id"], subscription_id)

        self.assertIsNone(result)
        self.transport.send.assert_not_called()
        self.assertEqual(self.alerts.pending(), [event])

    def test_waiting_radar_does_not_delay_push_and_old_arm_radar_is_discarded(self):
        ready, release = Event(), Event()
        self.addCleanup(release.set)

        def probe(config, *, now):
            ready.set()
            if not release.wait(5):
                raise TimeoutError("test probe was not released")
            return RainDetection(now, now + timedelta(minutes=10), 12, config["radar_radius_km"])

        self.probe.side_effect = probe
        first = self.arm()
        self.worker.tick()
        self.assertTrue(ready.wait(3))
        self.record_wet()
        self.worker.tick()
        self.wait_for_push()
        self.transport.send.assert_called_once()
        self.assertEqual(self.alerts.pending(), [])
        self.alerts.disarm()
        second = self.arm()
        self.assertNotEqual(first["arm_id"], second["arm_id"])
        self.now += timedelta(minutes=2)
        release.set()
        self.wait_for_radar()
        self.probe.side_effect = None
        self.worker.tick()
        self.assertEqual(self.alerts.status()["signal"], "unverified")
        self.assertEqual(self.transport.send.call_count, 1)

    def test_retry_after_survives_fresh_samples_and_ttl_tracks_expiry(self):
        self.transport.send.side_effect = [DeliveryResult("retry", 90), DeliveryResult("sent")]
        self.arm()
        self.record_wet()
        self.worker.tick()
        self.wait_for_push()
        self.worker.tick()
        self.transport.send.assert_called_once_with(SUBSCRIPTION, ttl=60)
        self.now += timedelta(seconds=35)
        self.record_wet()
        self.worker.tick()
        self.now += timedelta(seconds=40)
        self.record_wet()
        self.worker.tick()
        self.assertEqual(self.transport.send.call_count, 1)
        self.now += timedelta(seconds=15)
        self.worker.tick()
        self.wait_for_push()
        self.transport.send.assert_called_with(SUBSCRIPTION, ttl=45)
        self.assertEqual(self.alerts.pending(), [])

    def test_retry_is_abandoned_after_evidence_expires(self):
        self.transport.send.return_value = DeliveryResult("retry", 90)
        self.arm()
        self.record_wet()
        self.worker.tick()
        self.wait_for_push()
        self.worker.tick()
        self.now += timedelta(seconds=90)
        self.worker.tick()
        self.assertEqual(self.transport.send.call_count, 1)
        self.assertEqual(self.worker._push_attempts, {})

    def test_old_device_failure_cannot_clear_replacement_subscription(self):
        ready, release = Event(), Event()
        self.addCleanup(release.set)

        def dispatch(subscription, **options):
            if subscription == SUBSCRIPTION:
                ready.set()
                if not release.wait(5):
                    raise TimeoutError("test push was not released")
                return DeliveryResult("expired")
            return DeliveryResult("sent")

        self.transport.send.side_effect = dispatch
        self.arm()
        self.record_wet()
        self.worker.tick()
        self.assertTrue(ready.wait(3))
        self.arm(REPLACEMENT)
        release.set()
        self.wait_for_push()
        self.assertEqual(self.alerts.push_subscription(), REPLACEMENT)
        self.worker.tick()
        self.wait_for_push()
        self.assertEqual(self.transport.send.call_args.args[0], REPLACEMENT)
        self.assertEqual(self.alerts.pending(), [])

    def test_permanent_failure_keeps_event_without_resending(self):
        self.transport.send.return_value = DeliveryResult("rejected")
        self.arm()
        self.record_wet()
        with self.assertLogs(alert_worker.LOGGER, "WARNING"):
            self.worker.tick()
            self.wait_for_push()
        self.now += timedelta(seconds=35)
        self.record_wet()
        self.worker.tick()
        self.now += timedelta(seconds=40)
        self.record_wet()
        self.worker.tick()
        self.assertEqual(self.transport.send.call_count, 1)
        self.assertEqual(len(self.alerts.pending()), 1)

    async def test_run_stops_and_drains_inflight_delivery(self):
        ready, release = Event(), Event()
        self.addCleanup(release.set)

        def dispatch(subscription, **options):
            ready.set()
            if not release.wait(5):
                raise TimeoutError("test push was not released")
            return DeliveryResult("sent")

        self.transport.send.side_effect = dispatch
        self.arm()
        self.record_wet()
        stop = asyncio.Event()
        task = asyncio.create_task(self.worker.run(stop))
        try:
            self.assertTrue(await asyncio.to_thread(ready.wait, 3))
            stop.set()
            self.assertFalse(task.done())
        finally:
            stop.set()
            release.set()
            await asyncio.wait_for(task, timeout=3)
        self.assertEqual(self.alerts.pending(), [])
        self.worker.tick()
        self.transport.send.assert_called_once()


if __name__ == "__main__":
    unittest.main()

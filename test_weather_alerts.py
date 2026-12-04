import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory

from skywatch_app import observatory, weather_alerts
from skywatch_app.alert_radar import RainDetection


START = datetime(2026, 12, 1, 18, tzinfo=UTC)
END = START + timedelta(hours=12)
RUN = "2026-12-01_20261201T170000Z_report"
SITE = "roof"
SUBSCRIPTION = {"endpoint": "https://example.test/one", "keys": {"auth": "first", "p256dh": "key"}}


def report():
    return {
        "night": "2026-12-01", "mode": "report", "generated_utc": (START - timedelta(hours=1)).isoformat(),
        "config": {"site_id": SITE, "timezone": "Europe/Rome", "provider_preset": "global"},
        "exposure": [START.isoformat(), END.isoformat()],
        "assessment": {"outdoor_call": "ATTENDED IMAGING ONLY", "rain_verification": "unavailable"},
    }


def sample(observed, *, rain="dry", safe=True, site_id=SITE):
    return {"schema_version": 1, "site_id": site_id, "rain": rain, "controller_safe": safe,
            "observed_utc": observed.isoformat()}


def gate(observed, *, rain="dry", safe=True, site_id=SITE):
    return {"site_id": site_id, "telemetry": sample(observed, rain=rain, safe=safe, site_id=site_id),
            "weather_permitted": rain == "dry" and safe is True}


class WeatherAlertTests(unittest.TestCase):
    def setUp(self):
        home = self.enterContext(TemporaryDirectory())
        self.archive = Path(home) / SITE
        self.store = weather_alerts.AlertStore(self.archive, SITE)

    def arm(self, *, now=START, subscription=SUBSCRIPTION):
        return self.store.arm(RUN, report(), now=now, subscription=subscription)

    def test_idle_waiting_and_forecast_only_never_create_events(self):
        self.assertEqual(self.store.status(now=START)["status"], "idle")
        self.assertEqual(self.store.tick(now=START), [])
        self.assertFalse(self.archive.exists())
        waiting = START - timedelta(minutes=5)
        self.assertEqual(self.arm(now=waiting)["status"], "waiting")
        self.assertEqual(self.store.tick(now=waiting, gate=gate(waiting, rain="wet")), [])
        self.assertEqual(self.store.tick(now=START), [])
        self.assertEqual(self.store.tick(now=START, gate=gate(START)), [])
        self.assertEqual(self.store.pending(now=START), [])
        self.assertEqual(self.store.status(now=START)["signal"], "permit")
        self.assertNotIn("endpoint", str(self.store.status(now=START)))
        self.assertEqual(self.store.status(now=END)["status"], "expired")
        self.assertIsNone(self.store.push_subscription(now=END))

    def test_persisted_transitions_expire_and_escalate_without_repeat(self):
        self.arm()
        observatory.record(self.archive, SITE, sample(START), now=START)
        self.assertEqual(self.store.tick(now=START), [])
        stale = START + observatory.MAX_AGE
        lost, = self.store.tick(now=stale)
        self.assertEqual(lost["kind"], "weather_evidence_lost")
        hold_at = stale + timedelta(seconds=1)
        observatory.record(self.archive, SITE, sample(hold_at, safe=False), now=hold_at)
        hold, = self.store.tick(now=hold_at)
        self.assertEqual(hold["kind"], "controller_hold")
        self.assertIsNone(self.store.delivery(lost["event_id"], now=hold_at))
        wet_at = hold_at + timedelta(seconds=1)
        observatory.record(self.archive, SITE, sample(wet_at, rain="wet", safe=False), now=wet_at)
        wet, = self.store.tick(now=wet_at)
        self.assertEqual(wet["kind"], "rain_detected")

        restarted = weather_alerts.AlertStore(self.archive, SITE)
        self.assertEqual(restarted.tick(now=wet_at), [])
        self.assertEqual(restarted.pending(now=wet_at), [wet])
        self.assertEqual(restarted.delivery(wet["event_id"], now=wet_at), {"event": wet, "subscription": SUBSCRIPTION})
        self.assertIsNone(restarted.delivery(wet["event_id"], now=wet_at + observatory.MAX_AGE))
        self.assertTrue(restarted.acknowledge(wet["event_id"]))
        self.assertEqual(restarted.status(now=wet_at)["last_alert"], {
            key: wet[key] for key in ("kind", "message", "created_utc", "expires_utc")
        })
        self.assertEqual(restarted.tick(now=wet_at + timedelta(seconds=1)), [])

        dry = wet_at + timedelta(seconds=10)
        self.assertEqual(restarted.tick(now=dry, gate=gate(dry)), [])
        flicker = dry + timedelta(seconds=5)
        self.assertEqual(restarted.tick(now=flicker, gate=gate(flicker, rain="wet")), [])
        stable = flicker + timedelta(seconds=10)
        confirmed = stable + weather_alerts.RESET_AFTER
        self.assertEqual(restarted.tick(now=stable, gate=gate(stable)), [])
        self.assertEqual(restarted.tick(now=confirmed, gate=gate(confirmed)), [])
        next_wet = confirmed + timedelta(seconds=1)
        repeated, = restarted.tick(now=next_wet, gate=gate(next_wet, rain="wet"))
        self.assertNotEqual(repeated["event_id"], wet["event_id"])

    def test_positive_radar_survives_local_ticks_and_old_arm_is_rejected(self):
        original = self.arm()
        fresh = RainDetection(START - timedelta(minutes=1), START + timedelta(minutes=4), 12.4, 40)
        nearby, = self.store.tick(now=START, radar=fresh, arm_id=original["arm_id"])
        self.assertEqual(nearby["kind"], "rain_nearby")
        self.assertIn("12 km", nearby["message"])
        self.assertEqual(self.store.tick(now=START + timedelta(seconds=5)), [])
        self.assertEqual(self.store.pending(now=START + timedelta(seconds=5)), [nearby])
        self.assertEqual(self.store.pending(now=fresh.expires_at), [])

        self.store.disarm()
        replacement = self.arm()
        self.assertNotEqual(replacement["arm_id"], original["arm_id"])
        self.assertEqual(self.store.tick(now=START, radar=fresh, arm_id=original["arm_id"]), [])
        stale = RainDetection(START - timedelta(minutes=5), START, 4, 40)
        self.assertEqual(self.store.tick(now=START, radar=stale, arm_id=replacement["arm_id"]), [])
        bad_site = gate(START, rain="wet", site_id="elsewhere")
        self.assertEqual(self.store.tick(now=START, gate=bad_site), [])

    def test_only_exact_current_event_and_device_can_be_expired(self):
        self.arm()
        event, = self.store.tick(now=START, gate=gate(START, rain="wet"))
        replacement = SUBSCRIPTION | {"endpoint": "https://example.test/replacement"}
        self.arm(subscription=replacement)
        self.assertFalse(self.store.expire_device(event["event_id"], SUBSCRIPTION, now=START))
        self.assertFalse(self.store.acknowledge(event["event_id"], subscription=SUBSCRIPTION))
        self.assertEqual(self.store.delivery(event["event_id"], now=START)["subscription"], replacement)
        self.assertTrue(self.store.expire_device(event["event_id"], replacement, now=START))
        self.assertEqual(self.store.status(now=START)["status"], "idle")
        self.arm()
        self.assertIsNone(self.store.delivery(event["event_id"], now=START))
        self.assertFalse(self.store.expire_device(event["event_id"], SUBSCRIPTION, now=START))

    def test_expired_device_and_concurrent_ticks(self):
        expiry = START + timedelta(seconds=1)
        subscription = SUBSCRIPTION | {"expirationTime": int(expiry.timestamp() * 1000)}
        self.arm(subscription=subscription)

        def wet_tick(_):
            store = weather_alerts.AlertStore(self.archive, SITE)
            return store.tick(now=START, gate=gate(START, rain="wet"))

        with ThreadPoolExecutor(max_workers=2) as pool:
            created = [event for result in pool.map(wet_tick, range(2)) for event in result]
        self.assertEqual(len(created), 1)
        event_id = created[0]["event_id"]
        self.assertEqual(self.store.pending(now=START), created)
        self.assertIsNotNone(self.store.delivery(event_id, now=START))
        self.assertIsNone(self.store.delivery(event_id, now=expiry))
        self.assertFalse(self.store.status(now=expiry)["push_subscribed"])

    def test_disarm_and_exposure_end_reject_dispatch_and_invalid_selections(self):
        for invalid in (report() | {"synthetic": True}, report() | {"config": {"site_id": "other"}},
                        report() | {"generated_utc": (START + timedelta(seconds=1)).isoformat()}):
            with self.assertRaises(ValueError):
                self.store.arm(RUN, invalid, now=START)
        with self.assertRaises(ValueError):
            self.arm(now=END)
        last = END - timedelta(seconds=1)
        arm_id = self.arm(now=last)["arm_id"]
        event, = self.store.tick(now=last, gate=gate(last, rain="wet"))
        self.assertEqual(event["expires_utc"], END.isoformat())
        self.assertIsNone(self.store.delivery(event["event_id"], now=END))
        self.assertFalse(self.store.clear_expired_device(now=last, arm_id=arm_id))
        self.assertFalse(self.store.clear_expired_device(now=END, arm_id="other-arm"))
        self.assertTrue(self.store.clear_expired_device(now=END, arm_id=arm_id))
        self.assertFalse(self.store.clear_expired_device(now=END, arm_id=arm_id))
        expired = self.store.status(now=END)
        self.assertEqual(expired["run_id"], RUN)
        self.assertIsNone(expired["last_alert"])
        self.store.disarm()
        self.assertIsNone(self.store.delivery(event["event_id"], now=last))

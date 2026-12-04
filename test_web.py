"""Exercise dashboard authentication, real profiles, synthetic forecasts, and archives."""

import json
import tempfile
import threading
import time
import unittest
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from importlib.util import find_spec
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

from PIL import Image

from skywatch_app import allsky, capture, observatory, sources
from skywatch_app.demo_replay import SYDNEY_NOW, SYDNEY_PROFILE, clear_forecast


ORIGIN = "http://127.0.0.1:8123"
HEADERS = {"Authorization": "Bearer example-session", "Origin": ORIGIN}
HOSTED_HOST = "test-host.example.ts.net:8444"
HOSTED_ORIGIN = f"https://{HOSTED_HOST}"
HOSTED_LOGIN = "owner@example.test"
HOSTED_IDENTITY = {"Tailscale-User-Login": HOSTED_LOGIN}
API = "/api/v1"


def synthetic_provider(config, exposure, bedtime, now, *, local_checks=True):
    return clear_forecast(exposure, now, sources.forecast_models(config)), {}


@unittest.skipUnless(find_spec("fastapi") and find_spec("httpx"), "optional web testing dependencies")
class DashboardTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="Sky Watch Ü ")))
        self.profile = json.loads(SYDNEY_PROFILE.read_text(encoding="utf-8")) | {"location": "Sydney Ü"}

    def client(self, *, provider=synthetic_provider, initial_profile=None, clock=None):
        from fastapi.testclient import TestClient

        from skywatch_app.web import create_app

        app = create_app(origin=ORIGIN, token="example-session", profiles_dir=self.root / "profiles",
                         data_dir=self.root / "data", initial_profile=initial_profile,
                         clock=clock or (lambda: SYDNEY_NOW), provider=provider)
        return TestClient(app, base_url=ORIGIN, headers=HEADERS)

    def hosted_client(self, *, provider=None, initial_profile=None, clock=None):
        from fastapi.testclient import TestClient

        from skywatch_app.web import create_app

        app = create_app(
            origin=HOSTED_ORIGIN, tailscale_users=(HOSTED_LOGIN,),
            profiles_dir=self.root / "profiles", data_dir=self.root / "data",
            initial_profile=initial_profile, clock=clock or (lambda: SYDNEY_NOW),
            provider=provider or (lambda *args: self.fail("demo used a live provider")),
        )
        return TestClient(app, base_url=ORIGIN, headers={"Host": HOSTED_HOST})

    def wait_for_job(self, client, job, site="sydney", expected="complete", *, headers=None):
        until = time.monotonic() + 15
        while time.monotonic() < until:
            response = client.get(f"{API}/sites/{site}/jobs/{job['id']}", headers=headers)
            self.assertEqual(response.status_code, 200)
            job = response.json()
            if job["status"] in ("complete", "failed"):
                self.assertEqual(job["status"], expected, job["error"])
                return job
            time.sleep(.025)
        self.fail(f"The {job['mode']} job did not finish")

    def wait_for_hosted_reports(self, client, site, count):
        until = time.monotonic() + 15
        while time.monotonic() < until:
            response = client.get(f"{API}/sites/{site}/runs", headers=HOSTED_IDENTITY)
            self.assertEqual(response.status_code, 200)
            runs = response.json()["runs"]
            self.assertLessEqual(len(runs), count)
            if len(runs) == count:
                return runs
            time.sleep(.025)
        self.fail(f"Expected {count} completed forecasts for {site}")

    def test_demo_requires_session_for_data_and_runs_without_a_provider(self):
        with self.client(provider=lambda *args: self.fail("demo used a live provider")) as client:
            shell = client.get("/")
            self.assertEqual(shell.status_code, 200)
            self.assertIn("Sky Watch", shell.text)
            self.assertIn("frame-ancestors 'none'", shell.headers["Content-Security-Policy"])
            self.assertEqual(client.get("/assets/app.js").status_code, 200)
            self.assertEqual(client.get(f"{API}/demo", headers={"Authorization": ""}).status_code, 401)
            self.assertEqual(client.get(f"{API}/demo", headers={
                "Authorization": "", **HOSTED_IDENTITY,
            }).status_code, 401)
            self.assertEqual(client.get(f"{API}/demo", headers={"Origin": "http://example.test"}).status_code, 403)
            self.assertEqual(client.get(f"{API}/demo", headers={"Host": "example.test"}).status_code, 403)
            self.assertEqual(client.post(f"{API}/sites", headers={"Origin": ""}, json=self.profile).status_code, 403)
            demo = client.get(f"{API}/demo").json()
            self.assertIn("Offline demo using synthetic weather", demo["markdown"])
            self.assertEqual(demo["assessment"]["rain_verification"], "unavailable")
            self.assertTrue(demo["assessment"]["target_windows"])
            self.assertTrue(client.get(demo["chart_url"]).content.startswith(b"\x89PNG\r\n\x1a\n"))
            self.assertEqual(client.get(demo["report_url"]).status_code, 200)
            self.assertFalse((self.root / "data").exists())

    def test_hosted_health_is_public_and_dashboard_resources_require_identity(self):
        with self.hosted_client() as client:
            health = client.get("/healthz", headers={"Host": "127.0.0.1:8123"})
            self.assertEqual(health.status_code, 200)
            self.assertEqual(health.text, "ok\n")
            self.assertEqual(client.post("/healthz").status_code, 403)
            for path in ("/", "/assets/app.js", "/assets/styles.css", f"{API}/sites",
                         f"{API}/demo", f"{API}/demo/chart", f"{API}/demo/report"):
                with self.subTest(path=path):
                    self.assertEqual(client.get(path).status_code, 403)
            self.assertIn("Sky Watch", client.get("/", headers=HOSTED_IDENTITY).text)
            self.assertEqual(client.get("/assets/app.js", headers=HOSTED_IDENTITY).status_code, 200)
            response = client.get(f"{API}/demo", headers=HOSTED_IDENTITY)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.headers["Cache-Control"], "no-store")
            demo = response.json()
            self.assertEqual(demo["assessment"]["outdoor_call"], "ATTENDED IMAGING ONLY")
            self.assertEqual(demo["assessment"]["rain_verification"], "unavailable")
            self.assertTrue(client.get(demo["chart_url"], headers=HOSTED_IDENTITY)
                            .content.startswith(b"\x89PNG\r\n\x1a\n"))
            self.assertFalse((self.root / "data").exists())

    def test_hosted_auth_uses_exact_identity_host_and_origin(self):
        with self.hosted_client() as client:
            for headers in (
                {"Tailscale-User-Login": "guest@example.test"},
                {"Tailscale-User-Login": HOSTED_LOGIN.upper()},
                {"Authorization": f"Bearer {HOSTED_LOGIN}", "X-Forwarded-User": HOSTED_LOGIN},
                [("Tailscale-User-Login", HOSTED_LOGIN), ("Tailscale-User-Login", "guest@example.test")],
                {**HOSTED_IDENTITY, "Host": "test-host.example.ts.net", "X-Forwarded-Host": HOSTED_HOST},
                {**HOSTED_IDENTITY, "Origin": "https://other.example.test:8444"},
                [("Host", HOSTED_HOST), ("Host", "other.example.test:8444"), *HOSTED_IDENTITY.items()],
                [("Origin", HOSTED_ORIGIN), ("Origin", "https://other.example.test:8444"), *HOSTED_IDENTITY.items()],
            ):
                with self.subTest(headers=headers):
                    self.assertEqual(client.get(f"{API}/sites", headers=headers).status_code, 403)
            self.assertEqual(client.get(f"{API}/sites", headers=HOSTED_IDENTITY).json(), {"sites": []})

    @unittest.skipUnless(find_spec("playwright"), "optional browser testing dependency")
    def test_hosted_browser_limits_morning_schedule_to_catania(self):
        from playwright.sync_api import Error, expect, sync_playwright

        before_schedules = datetime(2026, 12, 2, 6, tzinfo=ZoneInfo("Australia/Sydney"))
        with self.hosted_client(clock=lambda: before_schedules) as client, sync_playwright() as playwright:
            profile = self.profile | {"daily_report_at": "17:00", "morning_review_at": "09:00"}
            write_headers = HOSTED_IDENTITY | {"Origin": HOSTED_ORIGIN}
            client.post(f"{API}/sites", json=profile, headers=write_headers).raise_for_status()
            options = {} if Path(playwright.chromium.executable_path).is_file() else {"channel": "chrome"}
            try:
                browser = playwright.chromium.launch(**options)
            except Error as exc:
                if "Executable doesn't exist" in str(exc) or "is not found" in str(exc):
                    self.skipTest("Chromium or Chrome is needed for the browser test")
                raise
            page = browser.new_page(viewport={"width": 390, "height": 844}, service_workers="block")

            def forward_to_dashboard(route):
                request = route.request
                if not request.url.startswith(f"{HOSTED_ORIGIN}/"):
                    route.abort()
                    return
                headers = request.headers | {"host": HOSTED_HOST, "tailscale-user-login": HOSTED_LOGIN}
                response = client.request(request.method, request.url.removeprefix(HOSTED_ORIGIN),
                                          headers=headers, content=request.post_data_buffer)
                route.fulfill(status=response.status_code, headers=dict(response.headers), body=response.content)

            def save_and_load(site_id):
                page.get_by_role("button", name="Save site", exact=True).click()
                expect(page.locator("#site-status")).to_contain_text("Saved")
                return client.get(f"{API}/sites/{site_id}", headers=HOSTED_IDENTITY).raise_for_status().json()["profile"]

            page.route("**/*", forward_to_dashboard)
            page.goto(f"{HOSTED_ORIGIN}/#sites")
            page.get_by_role("button", name=f"Edit {profile['location']}", exact=True).click()
            preset = page.get_by_label("Weather preset")
            daily = page.get_by_label("Daily forecast")
            morning = page.locator("#site-morning-review")
            unavailable = page.locator("#site-morning-unavailable")
            expect(daily).to_have_value("17:00")
            expect(morning).to_be_hidden()
            expect(morning).to_be_disabled()
            expect(unavailable).to_be_visible()
            preset.select_option("catania")
            expect(morning).to_be_enabled()
            expect(morning).to_have_value("09:00")
            expect(unavailable).to_be_hidden()
            morning.fill("08:45")
            preset.select_option("global")
            daily.fill("17:30")
            saved = save_and_load(profile["site_id"])
            self.assertEqual(saved["morning_review_at"], "09:00")
            self.assertEqual(saved["daily_report_at"], "17:30")

            preset.select_option("catania")
            morning.fill("09:15")
            self.assertEqual(save_and_load(profile["site_id"])["morning_review_at"], "09:15")
            morning.fill("")
            self.assertNotIn("morning_review_at", save_and_load(profile["site_id"]))

            page.get_by_role("button", name="New site", exact=True).click()
            expect(preset).to_have_value("global")
            expect(morning).to_be_hidden()
            for label, value in (("Site name", "Fresh global"), ("Site ID", "fresh-global"),
                                 ("Latitude (°)", "-33.87"), ("Longitude (°)", "151.21"),
                                 ("IANA time zone", "Australia/Sydney")):
                page.get_by_label(label, exact=True).fill(value)
            preset.select_option("catania")
            morning.fill("09:30")
            preset.select_option("global")
            self.assertNotIn("morning_review_at", save_and_load("fresh-global"))
            page.get_by_role("link", name="Review", exact=True).click()
            expect(page.get_by_role("button", name="Save observation")).to_be_enabled()
            browser.close()

    def test_hosted_profile_writes_require_exact_origin_and_keep_site_data_isolated(self):
        with self.hosted_client() as client:
            sites = f"{API}/sites"
            for headers in (
                {"Origin": HOSTED_ORIGIN},
                HOSTED_IDENTITY,
                {**HOSTED_IDENTITY, "Origin": f"http://{HOSTED_HOST}"},
                {**HOSTED_IDENTITY, "Origin": "https://test-host.example.ts.net"},
            ):
                with self.subTest(headers=headers):
                    self.assertEqual(client.post(sites, headers=headers, json=self.profile).status_code, 403)
            self.assertFalse((self.root / "profiles").exists())
            write_headers = {**HOSTED_IDENTITY, "Origin": HOSTED_ORIGIN}
            response = client.post(sites, headers=write_headers, json=self.profile)
            self.assertEqual(response.status_code, 201)
            self.assertEqual(response.json()["profile"], self.profile)
            profile_path = self.root / "profiles" / "sydney.json"
            self.assertEqual(json.loads(profile_path.read_text(encoding="utf-8")), self.profile)
            self.assertNotIn("latitude", client.get(sites, headers=HOSTED_IDENTITY).json()["sites"][0])

            site = f"{sites}/sydney"
            updated = self.profile | {"location": "Updated Sydney Ü"}
            self.assertEqual(client.get(site).status_code, 403)
            self.assertEqual(client.put(site, headers=HOSTED_IDENTITY, json=updated).status_code, 403)
            self.assertEqual(json.loads(profile_path.read_text(encoding="utf-8")), self.profile)
            self.assertEqual(client.put(site, headers=write_headers, json=updated).status_code, 200)
            self.assertEqual(client.get(site, headers=HOSTED_IDENTITY).json()["profile"], updated)
            self.assertFalse((self.root / "data").exists())

    def test_daily_times_require_strict_hours_and_minutes(self):
        with self.hosted_client() as client:
            headers = {**HOSTED_IDENTITY, "Origin": HOSTED_ORIGIN}
            valid_times = {"daily_report_at": "23:59", "morning_review_at": "09:00"}
            for field in valid_times:
                for value in ("7:00", "17:0", "24:00", "17:60", "17:00:00", " 17:00", "17:00\n", 1700):
                    with self.subTest(field=field, value=value):
                        response = client.post(f"{API}/sites", headers=headers, json=self.profile | {field: value})
                        self.assertEqual(response.status_code, 422)
            self.assertFalse((self.root / "profiles").exists())
            valid = self.profile | valid_times
            self.assertEqual(client.post(f"{API}/sites", headers=headers, json=valid).status_code, 201)
            site = f"{API}/sites/sydney"
            self.assertEqual(client.get(site, headers=HOSTED_IDENTITY).json()["profile"], valid)
            disabled = valid | dict.fromkeys(valid_times)
            self.assertEqual(client.put(site, headers=headers, json=disabled).status_code, 200)
            self.assertEqual(client.get(site, headers=HOSTED_IDENTITY).json()["profile"], disabled)

    def test_hosted_daily_forecast_uses_local_due_time_and_deduplicates_after_restart(self):
        profile = self.profile | {
            "site_id": "catania", "location": "Catania test site",
            "latitude": 37.5, "longitude": 15.09, "timezone": "Europe/Rome",
            "daily_report_at": "17:00",
        }
        now = datetime(2026, 10, 24, 14, 59, tzinfo=UTC)  # 16:59 CEST before the autumn time change.
        calls = []

        def provider(config, exposure, bedtime, issued, **kwargs):
            calls.append((config["site_id"], bedtime, issued))
            return synthetic_provider(config, exposure, bedtime, issued, **kwargs)

        headers = {**HOSTED_IDENTITY, "Origin": HOSTED_ORIGIN}
        site = f"{API}/sites/catania"
        with self.hosted_client(provider=provider, initial_profile=profile, clock=lambda: now) as client:
            client.app.state.daily_scheduler.tick()
            self.assertEqual(client.app.state.dashboard.jobs, {})
            self.assertEqual(client.get(f"{site}/runs", headers=HOSTED_IDENTITY).json(), {"runs": []})

            manual = client.post(f"{site}/jobs", headers=headers, json={"mode": "report"})
            self.assertEqual(manual.status_code, 202)
            self.wait_for_job(client, manual.json(), site="catania", headers=HOSTED_IDENTITY)
            now += timedelta(minutes=1)
            client.app.state.daily_scheduler.tick()
            runs = self.wait_for_hosted_reports(client, "catania", 2)
            self.assertEqual([run["mode"] for run in runs], ["report", "report"])
            self.assertEqual(datetime.fromisoformat(runs[0]["generated_utc"]), now)
            report = client.get(f"{site}/runs/{runs[0]['id']}", headers=HOSTED_IDENTITY).json()
            self.assertTrue(report["assessment"]["hourly"])
            chart = client.get(report["chart_url"], headers=HOSTED_IDENTITY)
            self.assertEqual(chart.status_code, 200)
            self.assertTrue(chart.content.startswith(b"\x89PNG\r\n\x1a\n"))
            self.assertEqual(client.get(report["report_url"], headers=HOSTED_IDENTITY).status_code, 200)

        original_artifacts = {
            path: sha256(path.read_bytes()).digest()
            for path in (self.root / "data" / "sites" / "catania").glob("2026-10-24_*")
        }
        self.assertEqual(len(original_artifacts), 6)
        now += timedelta(hours=2)
        with self.hosted_client(provider=provider, initial_profile=profile, clock=lambda: now) as restarted:
            scheduler = restarted.app.state.daily_scheduler
            scheduler.tick()
            self.assertEqual(restarted.app.state.dashboard.jobs, {})
            self.assertEqual(restarted.get(f"{site}/runs", headers=HOSTED_IDENTITY).json()["runs"], runs)

            now = datetime(2026, 10, 25, 15, 59, tzinfo=UTC)  # 16:59 CET.
            scheduler.tick()
            self.assertEqual(restarted.app.state.dashboard.jobs, {})

        now += timedelta(minutes=8)  # Same-local-date catch-up at 17:07.
        with self.hosted_client(provider=provider, initial_profile=profile, clock=lambda: now) as after_due:
            catchup = self.wait_for_hosted_reports(after_due, "catania", 3)[0]
            self.assertEqual(catchup["night"], "2026-10-25")
            self.assertEqual(datetime.fromisoformat(catchup["generated_utc"]), now)
            self.assertEqual(catchup["mode"], "report")

        self.assertEqual(calls, [
            ("catania", False, datetime(2026, 10, 24, 14, 59, tzinfo=UTC)),
            ("catania", False, datetime(2026, 10, 24, 15, tzinfo=UTC)),
            ("catania", False, datetime(2026, 10, 25, 16, 7, tzinfo=UTC)),
        ])
        self.assertEqual({path: sha256(path.read_bytes()).digest() for path in original_artifacts},
                         original_artifacts)

    def test_hosted_morning_review_collects_previous_night_and_reuses_evidence(self):
        profile = self.profile | {
            "site_id": "catania", "location": "Catania test site", "provider_preset": "catania",
            "latitude": 37.5, "longitude": 15.09, "timezone": "Europe/Rome",
        }
        now = datetime(2026, 12, 1, 16, tzinfo=UTC)
        night = "2026-12-01"
        due = datetime(2026, 12, 2, 8, tzinfo=UTC)  # 09:00 CET.
        site = f"{API}/sites/catania"
        headers = {**HOSTED_IDENTITY, "Origin": HOSTED_ORIGIN}

        def nearby_evidence(collected_at, windows, config):
            start = min(left for left, _ in windows)
            end = max(right for _, right in windows)
            return {
                "collected_utc": collected_at, "start": start, "end": end,
                "rain_source": "Synthetic nearby radar", "rain_grid": [
                    {"start": start, "end": start + timedelta(hours=3), "mm": 0},
                ],
                "airport": "LICC", "airport_distance_km": 10.0, "metars": [],
                "airport_error": None, "satellite": {},
            }

        with self.hosted_client(provider=synthetic_provider, initial_profile=profile, clock=lambda: now) as evening:
            forecast = evening.post(f"{site}/jobs", headers=headers, json={"mode": "report"})
            self.assertEqual(forecast.status_code, 202)
            self.wait_for_job(evening, forecast.json(), site="catania", headers=HOSTED_IDENTITY)
            runs = self.wait_for_hosted_reports(evening, "catania", 1)
            self.assertEqual(runs[0]["night"], night)

        profile["morning_review_at"] = "09:00"
        now = due - timedelta(minutes=1)
        with patch("skywatch_app.history.observations.collect", side_effect=nearby_evidence) as collect:
            with self.hosted_client(initial_profile=profile, clock=lambda: now) as client:
                scheduler = client.app.state.daily_scheduler
                scheduler.tick()
                before = client.get(f"{site}/review", headers=HOSTED_IDENTITY)
                self.assertEqual(before.status_code, 200)
                self.assertEqual(before.json()["night"], night)
                self.assertEqual(before.json()["timezone"], "Europe/Rome")
                self.assertTrue(before.json()["pending"])
                self.assertIsNone(before.json()["nearby_collected_utc"])
                collect.assert_not_called()

                now = due
                scheduler.tick()
                attempt = scheduler.morning_attempts["catania"]
                future = attempt.future
                if future is not None:
                    self.assertEqual(future.result(timeout=15), "collected")
                scheduler.tick()
                self.assertTrue(attempt.complete)
                after = client.get(f"{site}/review", headers=HOSTED_IDENTITY).json()
                self.assertEqual(after["night"], night)
                self.assertEqual(datetime.fromisoformat(after["nearby_collected_utc"]), due)
                self.assertIn("Nearby observations", after["markdown"])
                self.assertTrue(after["pending"])
                self.assertIsNone(after["observation"])

            nearby = self.root / "data" / "sites" / "catania" / "nearby"
            records = list(nearby.glob("*.json"))
            self.assertEqual(len(records), 1)
            snapshot = records[0].read_bytes()
            self.assertEqual(json.loads(snapshot)["forecast_runs"], [runs[0]["id"]])
            collect.assert_called_once()
            self.assertEqual(collect.call_args.args[0], due)

            now += timedelta(minutes=7)
            with self.hosted_client(initial_profile=profile, clock=lambda: now) as restarted:
                scheduler = restarted.app.state.daily_scheduler
                scheduler.tick()
                attempt = scheduler.morning_attempts["catania"]
                future = attempt.future
                if future is not None:
                    self.assertEqual(future.result(timeout=15), "collected")
                scheduler.tick()
                self.assertTrue(attempt.complete)
                self.assertEqual(restarted.get(f"{site}/review", headers=HOSTED_IDENTITY).json(), after)
                self.assertEqual(restarted.get(f"{site}/runs", headers=HOSTED_IDENTITY).json()["runs"], runs)
            collect.assert_called_once()
            self.assertEqual(list(nearby.glob("*.json")), records)
            self.assertEqual(records[0].read_bytes(), snapshot)

    def test_hosted_review_and_firsthand_observations_require_valid_identity_origin_and_input(self):
        now = SYDNEY_NOW
        site = f"{API}/sites/sydney"
        headers = {**HOSTED_IDENTITY, "Origin": HOSTED_ORIGIN}
        night = "2026-08-12"
        notes = "Cloud at dawn <img data-test='skywatch-note-marker' src='data:,'>"
        entry = {"night": night, "observed": {"cloud": "patchy", "session": "skipped"}, "notes": notes}
        with self.hosted_client(provider=synthetic_provider, initial_profile=self.profile, clock=lambda: now) as client:
            forecast = client.post(f"{site}/jobs", headers=headers, json={"mode": "report"})
            self.assertEqual(forecast.status_code, 202)
            self.wait_for_job(client, forecast.json(), headers=HOSTED_IDENTITY)
            run = self.wait_for_hosted_reports(client, "sydney", 1)[0]

            now = datetime(2026, 8, 12, 23, tzinfo=UTC)  # 09:00 AEST the following day.
            self.assertEqual(client.get(f"{site}/review").status_code, 403)
            invalid_headers = ({"Origin": HOSTED_ORIGIN}, HOSTED_IDENTITY,
                               {**HOSTED_IDENTITY, "Origin": "https://elsewhere.example.test"})
            for wrong_headers in invalid_headers:
                with self.subTest(headers=wrong_headers):
                    response = client.post(f"{site}/observe", headers=wrong_headers, json=entry)
                    self.assertEqual(response.status_code, 403)

            review = client.get(f"{site}/review", headers=HOSTED_IDENTITY)
            self.assertEqual(review.status_code, 200)
            before = review.json()
            self.assertEqual((before["night"], before["timezone"]), (night, "Australia/Sydney"))
            self.assertTrue(before["pending"])
            self.assertIsNone(before["observation"])
            self.assertIsNone(before["nearby_collected_utc"])
            self.assertIn(run["id"], before["markdown"])

            for invalid_night in ("2026-08-32", "2026-08-14"):
                with self.subTest(night=invalid_night):
                    response = client.get(f"{site}/review", params={"night": invalid_night}, headers=HOSTED_IDENTITY)
                    self.assertEqual(response.status_code, 422)
                    response = client.post(f"{site}/observe", headers=headers, json=entry | {"night": invalid_night})
                    self.assertEqual(response.status_code, 422)
            for invalid_fields in ({"cloud": "mostly clear"}, {"unknown_field": "unknown"}):
                with self.subTest(observed=invalid_fields):
                    response = client.post(f"{site}/observe", headers=headers, json=entry | {"observed": invalid_fields})
                    self.assertEqual(response.status_code, 422)
            archive = self.root / "data" / "sites" / "sydney"
            self.assertFalse((archive / "observations").exists())

            saved = client.post(f"{site}/observe", headers=headers, json=entry)
            self.assertEqual(saved.status_code, 200)
            self.assertEqual(saved.headers["Content-Type"], "application/json")
            self.assertEqual(saved.headers["X-Content-Type-Options"], "nosniff")
            after = saved.json()
            self.assertFalse(after["pending"])
            self.assertEqual(after["observation"]["observed"], {
                "rain": "unknown", "cloud": "patchy", "dew": "unknown", "session": "skipped", "comparison": "unknown",
            })
            self.assertEqual(after["observation"]["notes"], notes)
            self.assertIn(run["id"], after["markdown"])
            self.assertEqual(client.get(f"{site}/review", params={"night": night}, headers=HOSTED_IDENTITY).json(), after)
            records = list((archive / "observations").glob(f"{night}_*.json"))
            self.assertEqual(len(records), 1)
            record = json.loads(records[0].read_text(encoding="utf-8"))
            self.assertEqual(record["forecast_runs"], [run["id"]])
            self.assertEqual(record["notes"], notes)

    def test_local_dashboard_does_not_run_the_hosted_schedules(self):
        profile = self.profile | {"daily_report_at": "17:00", "morning_review_at": "09:00"}
        with self.client(initial_profile=profile,
                         provider=lambda *args: self.fail("local dashboard scheduled a forecast")) as client:
            self.assertIsNone(getattr(client.app.state, "daily_scheduler", None))
            self.assertEqual(client.app.state.dashboard.jobs, {})
            self.assertEqual(client.get(f"{API}/sites/sydney/runs").json(), {"runs": []})
            self.assertFalse((self.root / "data").exists())

    def test_profile_import_round_trip_and_skyline_exports(self):
        with self.client(initial_profile=self.profile) as client:
            site_url = f"{API}/sites/sydney"
            self.assertEqual(client.get(site_url).json()["profile"], self.profile)
            self.assertEqual(client.post(f"{API}/sites", json=self.profile).status_code, 409)
            self.assertEqual(client.put(site_url, json=self.profile | {"timezone": 15}).status_code, 422)
            self.assertEqual(client.post(f"{API}/horizon", json={"text": "0 nope"}).status_code, 422)
            request = client.post(f"{API}/horizon", json={"text": "\ufeff0 15\n90 25\n180 18\n270 42\n360 15\n"})
            self.assertEqual(request.status_code, 200)
            updated = self.profile | request.json() | {
                "observer_elevation_m": 32,
                "unrelated_note": "Keep me",
                "skyline_margin_deg": 0,
                "skyline_ceiling": [[45, 70], [225, 85]],
                "rig": {"focal_length_mm": 250, "sensor_width_mm": 5.6, "sensor_height_mm": 3.2,
                        "pixel_size_um": 2.9, "camera_note": "Keep this too"},
            }
            self.assertEqual(client.put(site_url, json=updated).json()["profile"], updated)
            preview = client.post(f"{API}/horizon/preview", json=updated)
            self.assertEqual(preview.status_code, 200)
            self.assertIn(b"<svg", preview.content)
            horizon = client.get(f"{site_url}/horizon")
            self.assertEqual(horizon.status_code, 200)
            self.assertIn("360 15.0", horizon.text)
            self.assertNotIn("\n45.0 70.0\n", horizon.text)
            self.assertEqual(client.get(f"{API}/sites").json()["sites"][0]["site_id"], "sydney")
        with self.client(initial_profile=self.profile) as restarted:
            self.assertEqual(restarted.get(site_url).json()["profile"], updated)

    def test_site_save_validates_changed_rig_and_preserves_legacy_rig(self):
        legacy = self.profile | {"rig": {"focal_length_mm": 250}}
        with self.client(initial_profile=legacy) as client:
            site_url = f"{API}/sites/sydney"
            self.assertEqual(client.get(site_url).json()["profile"], legacy)
            renamed = legacy | {"location": "Renamed Sydney"}
            self.assertEqual(client.put(site_url, json=renamed).json()["profile"], renamed)
            rig = {"focal_length_mm": 250, "sensor_width_mm": 5.6, "sensor_height_mm": 3.2}
            for invalid in ({}, rig | {"sensor_height_mm": 0}, rig | {"pixel_size_um": True}):
                with self.subTest(rig=invalid):
                    self.assertEqual(client.put(site_url, json=renamed | {"rig": invalid}).status_code, 422)
            self.assertEqual(client.post(f"{API}/sites", json=legacy | {"site_id": "invalid-rig"}).status_code, 422)
            self.assertEqual(client.get(site_url).json()["profile"], renamed)
            self.assertEqual(client.put(site_url, json=renamed | {"rig": rig}).json()["profile"]["rig"], rig)
            cleared = {key: value for key, value in renamed.items() if key != "rig"}
            self.assertEqual(client.put(site_url, json=cleared).json()["profile"], cleared)

    def test_jobs_archive_named_downloads_and_week(self):
        started = threading.Event()
        unblock = threading.Event()

        def provider(config, exposure, bedtime, now, **kwargs):
            if bedtime:
                raise OSError("test forecast fetch failed")
            started.set()
            if not unblock.wait(10):
                raise TimeoutError("test did not release its provider")
            return synthetic_provider(config, exposure, bedtime, now, **kwargs)

        with self.client(provider=provider) as client:
            sites_url = f"{API}/sites"
            self.assertEqual(client.post(sites_url, json=self.profile).status_code, 201)
            second = self.profile | {"site_id": "other"}
            self.assertEqual(client.post(sites_url, json=second).status_code, 201)
            site_url = f"{sites_url}/sydney"
            self.assertEqual(client.post(f"{site_url}/jobs", json={"mode": "report", "can_retrieve": True}).status_code, 422)
            queued = client.post(f"{site_url}/jobs", json={"mode": "report"})
            self.assertEqual(queued.status_code, 202)
            try:
                self.assertTrue(started.wait(5))
                duplicate = client.post(f"{site_url}/jobs", json={"mode": "report"})
                self.assertEqual(queued.json()["id"], duplicate.json()["id"])
                self.assertEqual(client.get(f"{site_url}/runs").json(), {"runs": []})
            finally:
                unblock.set()
            report = self.wait_for_job(client, queued.json())["report"]
            self.assertEqual(report["assessment"]["rain_verification"], "unavailable")
            self.assertTrue(report["assessment"]["hourly"])
            self.assertNotIn("config", report)
            self.assertNotIn("data", report)
            run_id = report["id"]
            self.assertEqual(client.get(f"{sites_url}/other/runs/{run_id}/report").status_code, 404)
            self.assertEqual(client.get(report["report_url"]).status_code, 200)
            self.assertTrue(client.get(report["chart_url"]).content.startswith(b"\x89PNG"))
            with self.assertLogs("skywatch_app.web", level="ERROR"):
                bedtime = client.post(f"{site_url}/jobs", json={"mode": "bedtime"})
                self.wait_for_job(client, bedtime.json(), expected="failed")
            self.assertEqual(len(client.get(f"{site_url}/runs").json()["runs"]), 1)
            self.assertEqual(client.get(report["report_url"]).status_code, 200)
            week = client.post(f"{site_url}/jobs", json={"mode": "week"})
            completed = self.wait_for_job(client, week.json())["week"]
            self.assertEqual(len(completed["rows"]), 7)
            calendar = client.get(completed["calendar_url"])
            self.assertEqual(calendar.status_code, 200)
            self.assertTrue(calendar.content.startswith(b"BEGIN:VCALENDAR\r\n"))
            self.assertNotIn(b"\r", calendar.content.replace(b"\r\n", b""))
        with self.client() as restarted:
            self.assertEqual(restarted.get(f"{site_url}/runs").json()["runs"][0]["id"], run_id)
            self.assertEqual(restarted.get(f"{site_url}/runs/{run_id}").json()["assessment"], report["assessment"])

    def test_archive_tools_use_the_selected_run_and_private_site(self):
        rig = {"focal_length_mm": 250, "sensor_width_mm": 11, "sensor_height_mm": 7}
        with self.client(initial_profile=self.profile | {"rig": rig}) as client:
            site = f"{API}/sites/sydney"
            queued = client.post(f"{site}/jobs", json={"mode": "report"})
            self.assertEqual(queued.status_code, 202)
            report = self.wait_for_job(client, queued.json())["report"]
            run = f"{site}/runs/{report['id']}"
            detail = client.get(run + "/targets/0").json()
            target = report["assessment"]["target_windows"][0]["target"]
            self.assertEqual(detail["target"]["code"], target)
            self.assertGreater(len(detail["track"]), 1)
            self.assertTrue(detail["framing"]["preview"]["url"].startswith("https://alasky.cds.unistra.fr/"))
            self.assertEqual(client.get(run + "/targets/-1").status_code, 404)
            self.assertEqual(client.get(f"{API}/demo/targets/0").status_code, 200)
            search = client.get(run + "/target-search", params={"name": target}).json()
            self.assertEqual(search["target"]["code"], target)
            self.assertTrue(search["windows"])
            self.assertEqual(client.get(site + "/cloud-skill").json()["status"], "unsupported")
            self.assertEqual(client.get(site + "/cloud-skill?days=91").status_code, 422)
            self.assertEqual(client.get(site + "/capture-progress").json()["rows"], [])
            archive = self.root / "data" / "sites" / "sydney"
            gate = site + "/observatory"
            self.assertEqual(client.get(gate).json()["status"], "hold")
            observatory.record(archive.resolve(), "sydney", {
                "schema_version": 1, "site_id": "sydney", "observed_utc": SYDNEY_NOW.isoformat(),
                "rain": "dry", "controller_safe": True,
            }, now=SYDNEY_NOW)
            self.assertTrue(client.get(gate).json()["weather_permitted"])
            with capture.connection(archive, write=True) as database:
                database.execute("INSERT INTO goals VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                                 (target, "L", 1800, 60, 0, 0, 1, 1))
            night = report["night"]
            progress = client.get(f"{site}/capture-progress?night={night}").json()["rows"]
            self.assertEqual(len(progress), 1)
            self.assertEqual(progress[0]["remaining_seconds"], 1800)
            plan = client.get(run + "/capture-plan").json()
            self.assertEqual(plan["run_id"], report["id"])
            self.assertTrue(plan["attended_only"])
            self.assertEqual(plan["blocks"][0]["target"], target)
            self.assertIn("integration_seconds", plan["csv"])

    def test_target_week_coalesces_only_the_same_target_and_leaves_history_alone(self):
        started = threading.Event()
        unblock = threading.Event()

        def provider(*args, **kwargs):
            started.set()
            if not unblock.wait(10):
                raise TimeoutError("test did not release its provider")
            return synthetic_provider(*args, **kwargs)

        with self.client(provider=provider, initial_profile=self.profile) as client:
            site = f"{API}/sites/sydney"
            endpoint = site + "/jobs"
            selected = {"mode": "week", "name": "M 8"}
            self.assertEqual(client.post(endpoint, json={"mode": "report", "name": "NGC 3372"}).status_code, 422)
            job = client.post(endpoint, json=selected)
            self.assertEqual(job.status_code, 202)
            try:
                self.assertTrue(started.wait(5))
                self.assertEqual(client.post(endpoint, json=selected).json()["id"], job.json()["id"])
                self.assertEqual(client.post(endpoint, json={"mode": "week"}).status_code, 409)
            finally:
                unblock.set()
            week = self.wait_for_job(client, job.json())["week"]
            self.assertIn("M8", week["selected_target"])
            self.assertTrue(all("target_status" in row for row in week["rows"]))
            calendar = client.get(week["calendar_url"]).content
            self.assertIn(b"M8", calendar)
            self.assertNotIn(b"BEGIN:VALARM", calendar)
            reminder = client.get(week["calendar_url"], params={"reminder": 15})
            self.assertEqual(reminder.status_code, 200)
            self.assertIn(b"TRIGGER:-PT15M\r\n", reminder.content)
            self.assertEqual(client.get(week["calendar_url"], params={"reminder": 1}).status_code, 422)
            self.assertEqual(client.get(site + "/runs").json()["runs"], [])

    def test_capture_retry_camera_and_explicit_advisories_stay_site_scoped(self):
        with self.client(initial_profile=self.profile) as client:
            site = f"{API}/sites/sydney"
            night = SYDNEY_NOW.astimezone(ZoneInfo(self.profile["timezone"])).date().isoformat()
            goal = {"target": "NGC 3372", "filter": "L", "minutes": 20, "sub_seconds": 60}
            self.assertEqual(client.post(site + "/capture-goals", json=goal).status_code, 200)
            frames = {"night": night, "target": goal["target"], "filter": "L", "sub_seconds": 60,
                      "count": 2, "request_id": "same-batch"}
            self.assertFalse(client.post(site + "/capture-frames", json=frames).json()["duplicate"])
            self.assertTrue(client.post(site + "/capture-frames", json=frames).json()["duplicate"])
            self.assertEqual(client.post(site + "/capture-frames", json=frames | {"count": 3}).status_code, 409)
            rows = client.get(site + "/capture-progress", params={"night": night}).json()["rows"]
            self.assertEqual(rows[0]["usable_frames"], 2)
            with patch("skywatch_app.capture_web.import_fits_headers", return_value={"imported": 1}) as import_fits:
                fits = {"night": night, "headers": ["fixture"]}
                self.assertEqual(client.post(site + "/capture-fits", headers={"Origin": ""}, json=fits).status_code, 403)
                self.assertEqual(client.post(f"{API}/sites/unknown/capture-fits", json=fits).status_code, 404)
                import_fits.assert_not_called()
                self.assertEqual(client.post(site + "/capture-fits", json=fits).json()["imported"], 1)
                self.assertEqual(import_fits.call_args.args[1], fits)
                self.assertEqual(import_fits.call_args.kwargs["zone"], ZoneInfo(self.profile["timezone"]))
            xisf = {"night": night, "entries": [{"image_type": "LIGHT", "OBJECT": "NGC 3372",
                     "DATE-OBS": SYDNEY_NOW.isoformat(), "FILTER": "L", "EXPTIME": "60"}]}
            self.assertEqual(client.post(site + "/capture-xisf", headers={"Origin": ""}, json=xisf).status_code, 403)
            self.assertEqual(client.post(site + "/capture-xisf", json=xisf).json()["imported"], 1)
            self.assertEqual(client.post(site + "/capture-xisf", json=xisf).json()["duplicates"], 1)

            source = self.root / "camera.jpg"
            Image.new("RGB", (40, 30)).save(source)
            archive = self.root / "data" / "sites" / "sydney"
            expected = allsky.ingest(archive, "sydney", source, SYDNEY_NOW, now=SYDNEY_NOW)
            image = client.get(site + "/allsky").json()["frame"]
            self.assertEqual(image["frame_id"], expected["frame_id"])
            self.assertEqual(client.get(image["image_url"]).headers["content-type"], "image/jpeg")
            other = client.post(f"{API}/sites", json=self.profile | {"site_id": "other"})
            self.assertEqual(other.status_code, 201)
            self.assertEqual(client.get(image["image_url"].replace("/sydney/", "/other/")).status_code, 404)

            job = client.post(site + "/jobs", json={"mode": "report"}).json()
            report = self.wait_for_job(client, job)["report"]
            run = f"{site}/runs/{report['id']}"
            with patch("skywatch_app.web_advisory.describe", return_value={"status": "partial"}) as adviser:
                self.assertEqual(client.get(run + "/sky-quality").status_code, 405)
                self.assertEqual(client.post(run + "/sky-quality", headers={"Origin": "http://other.test"}).status_code, 403)
                adviser.assert_not_called()
                self.assertEqual(client.post(run + "/sky-quality").json()["status"], "partial")
                self.assertEqual(client.post(run + "/targets/0/directional-cloud").status_code, 200)
                self.assertEqual(adviser.call_args.kwargs["target_index"], 0)
                self.assertEqual(adviser.call_args.args[0]["night"], report["night"])
            with patch("skywatch_app.web_models.describe", return_value={"status": "available"}) as compare:
                self.assertEqual(client.get(run + "/cloud-models").status_code, 405)
                self.assertEqual(client.post(run + "/cloud-models", headers={"Origin": ""}).status_code, 403)
                compare.assert_not_called()
                self.assertEqual(client.post(run + "/cloud-models").json()["status"], "available")
                self.assertEqual(compare.call_args.args[0]["night"], report["night"])

    @unittest.skipUnless(find_spec("http_ece") and find_spec("py_vapid"), "optional push dependencies")
    def test_hosted_weather_alert_routes_require_opt_in_and_hide_device(self):
        private_key_store = self.root / "data" / "push-vapid.sqlite3"
        host_headers = HOSTED_IDENTITY | {"Origin": HOSTED_ORIGIN}
        site = f"{API}/sites/sydney"
        subscription = {"endpoint": "https://fcm.googleapis.com/wp/synthetic",
                        "keys": {"p256dh": "fixture-key", "auth": "fixture-auth"}}
        with self.hosted_client(initial_profile=self.profile, provider=synthetic_provider) as client:
            status = client.get(site + "/weather-alerts", headers=HOSTED_IDENTITY).json()
            self.assertEqual((status["available"], status["status"]), (True, "idle"))
            self.assertFalse(private_key_store.exists())
            self.assertEqual(client.post(f"{API}/push-key", headers=HOSTED_IDENTITY).status_code, 403)
            self.assertFalse(private_key_store.exists())
            public = client.post(f"{API}/push-key", headers=host_headers).json()["public_key"]
            self.assertEqual(len(public), 87)
            self.assertTrue(private_key_store.is_file())
            self.assertEqual(client.get("/skywatch-worker.js", headers=HOSTED_IDENTITY).status_code, 200)

            job = client.post(site + "/jobs", headers=host_headers, json={"mode": "report"}).json()
            run = self.wait_for_job(client, job, headers=HOSTED_IDENTITY)["report"]["id"]
            packet = {"run_id": run, "subscription": subscription}
            self.assertEqual(client.post(site + "/weather-alerts", headers=host_headers, json=packet).status_code, 422)
            with patch("skywatch_app.web_push.validate_subscription", return_value=subscription):
                response = client.post(site + "/weather-alerts", headers=host_headers, json=packet)
            self.assertEqual(response.status_code, 200, response.text)
            self.assertTrue(response.json()["push_subscribed"])
            self.assertNotIn(subscription["endpoint"], response.text)
            self.assertEqual(client.post(site + "/weather-alerts/stop", headers=HOSTED_IDENTITY).status_code, 403)
            stopped = client.post(site + "/weather-alerts/stop", headers=host_headers).json()
            self.assertEqual((stopped["status"], stopped["push_subscribed"]), ("idle", False))


if __name__ == "__main__":
    unittest.main()

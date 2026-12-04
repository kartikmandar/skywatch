import json
import signal
import subprocess
import sys
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from queue import Queue
from threading import Thread
from unittest.mock import patch

from skywatch_app import alpaca, alpaca_monitor, alpaca_preflight, observatory
from skywatch_app.demo_replay import SYDNEY_PROFILE


NOW = datetime(2026, 12, 2, 18, tzinfo=UTC)
SAFETY = "/api/v1/safetymonitor/3"
CONDITIONS = "/api/v1/observingconditions/4"
IS_SAFE = SAFETY + "/issafe"
DEVICE_STATE = SAFETY + "/devicestate"
SAFETY_CONNECTED = SAFETY + "/connected"
RAIN_CONNECTED = CONDITIONS + "/connected"
RAIN_AGE = CONDITIONS + "/timesincelastupdate?SensorName=RainRate"
RAIN_RATE = CONDITIONS + "/rainrate"


def state(value=True, timestamp=NOW.isoformat()):
    return [{"Name": "IsSafe", "Value": value}, {"Name": "TimeStamp", "Value": timestamp}]


def envelope(value):
    return json.dumps({"Value": value, "ErrorNumber": 0, "ErrorMessage": ""}).encode()


class AlpacaTests(unittest.TestCase):
    def setUp(self):
        self.archive = Path(self.enterContext(tempfile.TemporaryDirectory())) / "site"
        self.requests = []
        self.responses = {IS_SAFE: envelope(True), DEVICE_STATE: envelope(state()),
                          RAIN_AGE: envelope(1), RAIN_RATE: envelope(0.0),
                          SAFETY_CONNECTED: envelope(True), RAIN_CONNECTED: envelope(True)}

        class Fixture(BaseHTTPRequestHandler):
            def do_GET(handler):
                self.requests.append((handler.command, handler.path))
                response = self.responses.get(handler.path, (404, b""))
                code, body = response if isinstance(response, tuple) else (200, response)
                handler.send_response(code)
                handler.send_header("Content-Type", "application/json")
                handler.send_header("Content-Length", str(len(body)))
                if code == 302:
                    handler.send_header("Location", "/unexpected")
                handler.end_headers()
                handler.wfile.write(body)

            def log_message(handler, format, *args):
                pass

        server = self.enterContext(ThreadingHTTPServer(("127.0.0.1", 0), Fixture))
        self.address = f"http://127.0.0.1:{server.server_port}"
        worker = Thread(target=server.serve_forever, kwargs={"poll_interval": .01}, daemon=True)
        worker.start()
        self.addCleanup(worker.join, 2)
        self.addCleanup(server.shutdown)

    def poll(self, now=NOW):
        return alpaca.poll(self.archive, "example", safety_url=self.address, conditions_url=self.address,
                           safety_device=3, conditions_device=4, clock=lambda: now)

    def preflight(self, expect="ready", *, monitor_url=None):
        return alpaca_preflight.preflight(self.archive, "example", safety_url=self.address, conditions_url=self.address,
                                          safety_device=3, conditions_device=4, clock=lambda: NOW,
                                          expect=expect, monitor_url=monitor_url)

    def stored_gate(self, archive, *, rain="dry", safe=True, observed=NOW, site_id="example", expires=None):
        sample = {"schema_version": 1, "site_id": site_id, "observed_utc": observed.isoformat(), "rain": rain,
                  "controller_safe": safe}
        if expires is not None:
            sample[observatory.LEASE_FIELD] = expires.isoformat()
        observatory.record(archive, site_id, sample, now=observed)

    def monitor(self, archive):
        server = self.enterContext(alpaca_monitor.MonitorServer(("127.0.0.1", 0), archive, "example", clock=lambda: NOW))
        worker = Thread(target=server.serve_forever, kwargs={"poll_interval": .01}, daemon=True)
        worker.start()
        self.addCleanup(worker.join, 2)
        self.addCleanup(server.shutdown)
        return f"http://127.0.0.1:{server.server_port}"

    def test_preflight_observes_ready_inputs_without_creating_a_gate(self):
        result = self.preflight()
        self.assertTrue(result["checks"]["expected_inputs"])
        self.assertFalse(result["checks"]["stored_gate"])
        self.assertFalse(result["commissioning_passed"])
        self.assertIsNone(result["checks"]["monitor_agrees"])
        self.assertFalse(self.archive.exists())
        paths = (SAFETY_CONNECTED, RAIN_CONNECTED, IS_SAFE, DEVICE_STATE, RAIN_AGE, RAIN_RATE)
        self.assertEqual(self.requests, [("GET", path) for path in paths])

    def test_preflight_expected_faults_must_match_live_and_archived_evidence(self):
        cases = (
            ("ready", {}, "dry", True, NOW, True),
            ("stale-telemetry", {}, "dry", True, NOW - observatory.MAX_AGE, False),
            ("rain", {RAIN_RATE: envelope(.1)}, "wet", True, NOW, False),
            ("controller-unsafe", {IS_SAFE: envelope(False), DEVICE_STATE: envelope(state(False))}, "dry", False, NOW, False),
            ("disconnected", {SAFETY_CONNECTED: envelope(False)}, "dry", None, NOW, False),
            ("disconnected", {RAIN_CONNECTED: envelope(False)}, "unknown", True, NOW, False),
        )
        base = self.archive
        for index, (expect, replies, rain, safe, observed, permitted) in enumerate(cases):
            with self.subTest(expect=expect, replies=list(replies)), patch.dict(self.responses, replies):
                self.archive = base / str(index)
                self.stored_gate(self.archive, rain=rain, safe=safe, observed=observed)
                path = self.archive / observatory.DATABASE_NAME
                before = path.read_bytes()
                result = self.preflight(expect, monitor_url=self.monitor(self.archive))
                self.assertTrue(result["commissioning_passed"], result)
                self.assertEqual(result["schema_version"], 1)
                self.assertEqual(result["expected"], expect)
                self.assertIs(result["monitor"]["is_safe"], permitted)
                self.assertIs(result["local_gate"]["weather_permitted"], permitted)
                self.assertEqual(path.read_bytes(), before)
                alternative = "rain" if expect == "ready" else "ready"
                self.assertFalse(self.preflight(alternative)["commissioning_passed"])

    def test_preflight_disconnected_case_does_not_pass_for_unreachable_or_unrelated_hold(self):
        self.stored_gate(self.archive, safe=None)
        with patch.dict(self.responses, {SAFETY_CONNECTED: (503, b""), IS_SAFE: (503, b"")}):
            result = self.preflight("disconnected")
        self.assertIsNone(result["inputs"]["controller_connected"])
        self.assertFalse(result["commissioning_passed"])
        self.assertFalse(self.preflight("controller-unsafe")["commissioning_passed"])

    def test_preflight_reports_outgoing_monitor_disagreement_and_unsupported_management(self):
        self.stored_gate(self.archive)
        unrelated = self.archive.parent / "unrelated"
        result = self.preflight(monitor_url=self.monitor(unrelated))
        self.assertTrue(result["checks"]["expected_inputs"])
        self.assertTrue(result["checks"]["stored_gate"])
        self.assertFalse(result["checks"]["monitor_agrees"])
        self.assertIn("monitor_gate_disagreement", result["monitor"]["issues"])
        result = self.preflight(monitor_url=self.address)
        self.assertFalse(result["commissioning_passed"])
        self.assertIn("monitor_protocol_unverified", result["monitor"]["issues"])

        self.stored_gate(unrelated)
        wrong_monitor = self.monitor(unrelated)
        self.archive = self.archive.parent / "stale"
        self.stored_gate(self.archive, observed=NOW - observatory.MAX_AGE)
        result = self.preflight("stale-telemetry", monitor_url=wrong_monitor)
        self.assertTrue(result["checks"]["stored_gate"])
        self.assertTrue(result["monitor"]["is_safe"])
        self.assertFalse(result["commissioning_passed"])
        self.assertIn("monitor_gate_disagreement", result["monitor"]["issues"])

        self.stored_gate(self.archive, expires=NOW + timedelta(seconds=20))
        result = self.preflight(monitor_url=wrong_monitor)
        self.assertTrue(result["checks"]["stored_gate"])
        self.assertFalse(result["commissioning_passed"])
        self.assertIn("monitor_claims_newer_evidence", result["monitor"]["issues"])

    def test_reads_only_device_methods_and_lease_uses_older_observation(self):
        self.responses[DEVICE_STATE] = envelope(state(timestamp=(NOW - timedelta(seconds=12)).isoformat()))
        self.responses[RAIN_AGE] = envelope(4.5)
        result = self.poll()
        paths = (SAFETY_CONNECTED, RAIN_CONNECTED, IS_SAFE, DEVICE_STATE, RAIN_AGE, RAIN_RATE)
        self.assertEqual(self.requests, [("GET", path) for path in paths])
        self.assertTrue(result["weather_permitted"])
        self.assertEqual(result["expires_utc"], (NOW + timedelta(seconds=48)).isoformat())
        self.assertEqual(result["alpaca"]["rain_observed_utc"], (NOW - timedelta(seconds=4.5)).isoformat())
        self.assertEqual(result["telemetry"]["rain"], "dry")
        expiry = observatory.evaluate(self.archive, "example", now=NOW + timedelta(seconds=48))
        self.assertFalse(expiry["weather_permitted"])
        self.assertEqual(expiry["reasons"][0]["code"], "telemetry_stale")

    def test_connection_state_overrides_successful_cached_measurements(self):
        self.assertTrue(self.poll()["weather_permitted"])
        for offset, (base, response, expected) in enumerate((
            (SAFETY, envelope(False), "safety_disconnected"),
            (CONDITIONS, envelope(False), "rain_disconnected"),
            (SAFETY, envelope(1), "safety_connection_unavailable"),
            (CONDITIONS, (503, b""), "rain_connection_unavailable"),
        ), start=1):
            with self.subTest(expected=expected), patch.dict(self.responses, {base + "/connected": response}):
                self.requests.clear()
                gate = self.poll(NOW + timedelta(seconds=offset))
                self.assertFalse(gate["weather_permitted"])
                self.assertEqual(gate["alpaca"]["issues"], [expected])
                self.assertEqual([path for _, path in self.requests if path.startswith(base + "/")],
                                 [base + "/connected"])

    def test_unqualified_missing_or_stale_safety_timestamp_holds(self):
        replacements = (
            (state(timestamp="2026-12-02T18:00:00"), "safety_timestamp_unavailable"),
            (state(timestamp=None), "safety_timestamp_unavailable"),
            (state(timestamp=(NOW - observatory.MAX_AGE).isoformat()), "safety_stale"),
            (state(timestamp=(NOW + timedelta(minutes=5)).isoformat()), "safety_future"),
            (state() + [{"Name": "IsSafe", "Value": True}], "safety_invalid"),
        )
        for offset, (data, expected) in enumerate(replacements):
            with self.subTest(data=data):
                self.responses[DEVICE_STATE] = envelope(data)
                gate = self.poll(NOW + timedelta(seconds=offset))
                self.assertFalse(gate["weather_permitted"])
                self.assertIsNone(gate["telemetry"]["controller_safe"])
                self.assertEqual(gate["alpaca"]["issues"], [expected])

    def test_disagreeing_controller_held_and_wet_overwrites_permission(self):
        self.assertTrue(self.poll()["weather_permitted"])
        self.responses[IS_SAFE] = envelope(False)
        self.responses[RAIN_RATE] = envelope(0.001)
        gate = self.poll(NOW + timedelta(seconds=1))
        self.assertFalse(gate["weather_permitted"])
        self.assertEqual(gate["alpaca"]["issues"], ["safety_disagreement"])
        self.assertFalse(gate["telemetry"]["controller_safe"])
        self.assertEqual(gate["telemetry"]["rain"], "wet")

    def test_failed_or_invalid_rain_response_overwrites_permission(self):
        self.assertTrue(self.poll()["weather_permitted"])
        replacements = (
            (RAIN_AGE, envelope(-1), "rain_invalid"),
            (RAIN_AGE, envelope(60), "rain_stale"),
            (RAIN_RATE, envelope(True), "rain_invalid"),
            (RAIN_RATE, envelope(float("nan")), "rain_invalid"),
            (RAIN_RATE, (302, b""), "rain_unavailable"),
            (RAIN_RATE, b"X" * (observatory.MAX_TELEMETRY_BYTES + 1), "rain_unavailable"),
            (RAIN_RATE, b'{"Value":0,"ErrorNumber":1024,"ErrorMessage":"Not implemented"}', "rain_unavailable"),
        )
        for offset, (path, response, expected) in enumerate(replacements, 1):
            with self.subTest(path=path, expected=expected):
                with patch.dict(self.responses, {path: response}):
                    now = NOW + timedelta(seconds=offset)
                    result = self.poll(now)
                    self.assertFalse(result["weather_permitted"])
                    self.assertEqual(result["telemetry"]["rain"], "unknown")
                    self.assertIn(expected, result["alpaca"]["issues"])
                    self.assertFalse(observatory.evaluate(self.archive, "example", now=now)["weather_permitted"])
        self.assertNotIn(("GET", "/unexpected"), self.requests)

    def test_legacy_monitor_response_without_device_state_stays_unknown(self):
        self.responses[DEVICE_STATE] = 404, b""
        gate = self.poll()
        self.assertFalse(gate["weather_permitted"])
        self.assertEqual(gate["alpaca"]["issues"], ["safety_unavailable"])
        self.assertIsNone(gate["telemetry"]["controller_safe"])

    def test_operator_origins_and_numbers_checked_before_connect(self):
        for invalid in ("file:///tmp/test", "http://user:pass@example.com", "http://127.0.0.1/get",
                        "http://127.0.0.1#tag", "http://127.0.0.1?query", "http://127.0.0.1:0", "http://host:",
                        "http://host:99999", "http://host\n", "http://host%2fother", "http://host\\other"):
            with self.subTest(origin=invalid), self.assertRaises(ValueError):
                alpaca.poll(self.archive, "example", safety_url=self.address, conditions_url=invalid)
        with self.assertRaises(ValueError):
            alpaca.poll(self.archive, "example", safety_url=self.address, conditions_url=self.address, safety_device=-1)
        self.assertEqual(self.requests, [])
        self.assertFalse(self.archive.exists())

    def test_source_cli_reports_permit_and_hold(self):
        source = Path(__file__).resolve().with_name("skywatch.py")
        command = [sys.executable, str(source), "observatory", "poll-alpaca", "--site", str(SYDNEY_PROFILE),
                   "--data-dir", str(self.archive.parent), "--safety-url", self.address, "--conditions-url",
                   self.address, "--safety-device", "3", "--conditions-device", "4"]
        self.responses[DEVICE_STATE] = envelope(state(timestamp=datetime.now(UTC).isoformat()))
        allowed = subprocess.run(command, capture_output=True, text=True, timeout=30)
        self.assertEqual(allowed.returncode, 0, allowed.stderr)
        self.assertTrue(json.loads(allowed.stdout)["weather_permitted"])
        self.responses[RAIN_RATE] = envelope(.1)
        held = subprocess.run(command, capture_output=True, text=True, timeout=30)
        self.assertEqual(held.returncode, 1, held.stderr)
        self.assertEqual(json.loads(held.stdout)["telemetry"]["rain"], "wet")

    def test_source_cli_preflight_success_can_describe_an_expected_hold(self):
        source = Path(__file__).resolve().with_name("skywatch.py")
        root = self.archive.parent
        command = [sys.executable, str(source), "observatory", "preflight-alpaca", "--site", str(SYDNEY_PROFILE),
                   "--data-dir", str(root), "--safety-url", self.address, "--conditions-url", self.address,
                   "--safety-device", "3", "--conditions-device", "4", "--expect"]
        now = datetime.now(UTC)
        self.responses[DEVICE_STATE] = envelope(state(timestamp=now.isoformat()))
        self.responses[RAIN_RATE] = envelope(.1)
        self.stored_gate(root / "sites" / "sydney", rain="wet", observed=now, site_id="sydney")
        verified = subprocess.run([*command, "rain"], capture_output=True, text=True, timeout=30)
        self.assertEqual(verified.returncode, 0, verified.stderr)
        result = json.loads(verified.stdout)
        self.assertTrue(result["commissioning_passed"])
        self.assertFalse(result["local_gate"]["weather_permitted"])
        mismatch = subprocess.run([*command, "ready"], capture_output=True, text=True, timeout=30)
        self.assertEqual(mismatch.returncode, 1, mismatch.stderr)
        self.assertFalse(json.loads(mismatch.stdout)["commissioning_passed"])

    @unittest.skipIf(sys.platform == "win32", "Windows terminates a subprocess for SIGTERM without running its handler")
    def test_source_cli_watch_retries_feed_failure_and_holds_on_sigterm(self):
        source = Path(__file__).resolve().with_name("skywatch.py")
        root = self.archive.parent
        archive = root / "sites" / "sydney"
        command = [sys.executable, str(source), "observatory", "watch-alpaca", "--site", str(SYDNEY_PROFILE),
                   "--data-dir", str(root), "--safety-url", self.address, "--conditions-url", self.address,
                   "--safety-device", "3", "--conditions-device", "4", "--interval-seconds", "1"]
        self.responses[DEVICE_STATE] = envelope(state(timestamp=datetime.now(UTC).isoformat()))
        output = Queue()
        with subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as process:
            def read_lines():
                for line in process.stdout:
                    output.put(json.loads(line))

            reader = Thread(target=read_lines, daemon=True)
            reader.start()
            try:
                startup = output.get(timeout=10)
                self.assertEqual(startup["watch_event"], "startup")
                self.assertFalse(startup["weather_permitted"])
                self.assertTrue(output.get(timeout=10)["weather_permitted"])
                self.responses[RAIN_RATE] = 503, b""
                hold = output.get(timeout=10)
                self.assertFalse(hold["weather_permitted"])
                self.assertIn("rain_unavailable", hold["alpaca"]["issues"])
                self.assertFalse(observatory.evaluate(archive, "sydney")["weather_permitted"])
                self.responses[RAIN_RATE] = envelope(0.0)
                self.assertTrue(output.get(timeout=10)["weather_permitted"])
                process.send_signal(signal.SIGTERM)
                self.assertEqual(process.wait(timeout=10), 0)
                shutdown = output.get(timeout=10)
                self.assertEqual(shutdown["watch_event"], "shutdown")
                self.assertFalse(shutdown["weather_permitted"])
                self.assertFalse(observatory.evaluate(archive, "sydney")["weather_permitted"])
            finally:
                if process.poll() is None:
                    process.kill()
                    process.wait(timeout=10)
                reader.join(timeout=1)


if __name__ == "__main__":
    unittest.main()

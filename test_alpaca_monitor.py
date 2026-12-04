import json
import subprocess
import sys
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from http.client import HTTPConnection
from pathlib import Path
from queue import Empty, Queue
from threading import Thread
from unittest.mock import patch
from uuid import UUID

from skywatch_app import alpaca_monitor, observatory
from skywatch_app.demo_replay import SYDNEY_PROFILE


NOW = datetime(2026, 12, 2, 18, tzinfo=UTC)
SITE = "sydney"
DEVICE = alpaca_monitor.DEVICE_PATH
DEVICE_ID = "3cf0365f-bb57-45a6-861a-5e86d4bbb691"


def request(port, path, *, method="GET", body=None):
    connection = HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        connection.request(method, path, body=body)
        with connection.getresponse() as response:
            data = response.read()
            return response.status, response.headers, json.loads(data) if data else None
    finally:
        connection.close()


class AlpacaMonitorTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.archive = self.root / "sites" / SITE
        self.now = NOW

    def start_server(self, *, device_id=DEVICE_ID):
        server = self.enterContext(alpaca_monitor.MonitorServer(("127.0.0.1", 0), self.archive, SITE,
                                                               device_id=device_id, clock=lambda: self.now))
        worker = Thread(target=server.serve_forever, kwargs={"poll_interval": .01}, daemon=True)
        worker.start()
        self.addCleanup(worker.join, 2)
        self.addCleanup(server.shutdown)
        return server.server_port

    def report(self, *, rain="dry", safe=True, lease=None):
        sample = {"schema_version": 1, "site_id": SITE, "observed_utc": self.now.isoformat(),
                  "rain": rain, "controller_safe": safe}
        if lease is not None:
            sample[observatory.LEASE_FIELD] = lease.isoformat()
        observatory.record(self.archive, SITE, sample, now=self.now)

    def test_is_safe_and_state_recheck_freshness_without_touching_storage(self):
        port = self.start_server()
        code, headers, result = request(port, DEVICE + "issafe?clientid=7&CLIENTTRANSACTIONID=5")
        self.assertEqual(code, 200)
        self.assertEqual(headers.get_content_type(), "application/json")
        self.assertEqual(headers["Cache-Control"], "no-store")
        self.assertEqual(result["ClientTransactionID"], 5)
        self.assertEqual(result["ErrorNumber"], 0)
        self.assertIs(result["Value"], False)
        self.assertFalse(self.archive.exists())

        self.report(lease=NOW + timedelta(seconds=30))
        _, _, permitted = request(port, DEVICE + "issafe")
        self.assertIs(permitted["Value"], True)
        self.assertGreater(permitted["ServerTransactionID"], result["ServerTransactionID"])
        _, _, state = request(port, DEVICE + "devicestate")
        states = {field["Name"]: field["Value"] for field in state["Value"]}
        self.assertIs(states["IsSafe"], True)
        self.assertEqual(states["TimeStamp"], (NOW - timedelta(seconds=30)).isoformat())
        self.now = NOW + timedelta(seconds=30)
        _, _, held = request(port, DEVICE + "issafe")
        self.assertIs(held["Value"], False)
        _, _, state = request(port, DEVICE + "devicestate")
        states = {field["Name"]: field["Value"] for field in state["Value"]}
        self.assertIs(states["IsSafe"], False)
        self.assertEqual(states["TimeStamp"], self.now.isoformat())

    def test_management_device_reads_and_identifier(self):
        port = self.start_server()
        for path, expected in (
            ("/management/apiversions", [1]),
            ("/management/v1/description", {"ServerName": alpaca_monitor.DEVICE_NAME, "Manufacturer": "Sky Watch",
                                           "ManufacturerVersion": "1.0", "Location": ""}),
            ("/management/v1/configureddevices", [{"DeviceName": alpaca_monitor.DEVICE_NAME,
                                                    "DeviceType": "SafetyMonitor", "DeviceNumber": 0,
                                                    "UniqueID": DEVICE_ID}]),
            (DEVICE + "interfaceversion", 3), (DEVICE + "connected", True), (DEVICE + "connecting", False),
            (DEVICE + "supportedactions", []), (DEVICE + "driverversion", "1.0"),
        ):
            with self.subTest(path=path):
                code, _, result = request(port, path)
                self.assertEqual(code, 200)
                self.assertEqual(result["Value"], expected)
        other = self.start_server(device_id=None)
        _, _, devices = request(other, "/management/v1/configureddevices")
        self.assertNotEqual(devices["Value"][0]["UniqueID"], DEVICE_ID)
        UUID(devices["Value"][0]["UniqueID"])

    def test_unsupported_routes_methods_and_bad_transaction_do_not_change_gate(self):
        port = self.start_server()
        self.report()
        for path in ("/api/v1/safetymonitor/1/issafe", "/api/v1/telescope/0/park", DEVICE + "IsSafe"):
            self.assertEqual(request(port, path)[0], 404)
        for query in ("ClientTransactionID=-1", "ClientID=4294967296", "ClientID=1&clientid=2"):
            self.assertEqual(request(port, DEVICE + "issafe?" + query)[0], 400)
        for method in ("PUT", "POST", "DELETE", "PATCH", "OPTIONS"):
            code, headers, result = request(port, DEVICE + "connected", method=method, body="Connected=false")
            self.assertEqual(code, 405)
            self.assertEqual(headers["Allow"], "GET")
            self.assertNotEqual(result["ErrorNumber"], 0)
        self.assertIs(request(port, DEVICE + "issafe")[2]["Value"], True)
        self.now += timedelta(seconds=1)
        self.report(rain="wet")
        self.assertIs(request(port, DEVICE + "issafe")[2]["Value"], False)

    def test_invalid_binding_and_port_are_rejected(self):
        for address, port in (("example.net", 11111), ("127.0.0.1", 65536), ("127.0.0.1", -1)):
            with self.subTest(address=address, port=port), self.assertRaises(ValueError):
                alpaca_monitor.MonitorServer((address, port), self.archive, SITE)

    def test_numeric_listener_binds_without_reverse_dns(self):
        with patch("socket.getfqdn", side_effect=AssertionError("unexpected reverse DNS")):
            port = self.start_server()
        self.assertIs(request(port, DEVICE + "issafe")[2]["Value"], False)

    def test_source_cli_starts_read_only_loopback_monitor(self):
        launcher = Path(__file__).resolve().with_name("skywatch.py")
        diagnostic_launcher = (
            "import faulthandler, runpy, sys\n"
            "faulthandler.dump_traceback_later(15)\n"
            "sys.argv = sys.argv[1:]\n"
            "runpy.run_path(sys.argv[0], run_name='__main__')\n"
        )
        command = [sys.executable, "-c", diagnostic_launcher, str(launcher),
                   "observatory", "serve-alpaca", "--site", str(SYDNEY_PROFILE),
                   "--data-dir", str(self.root), "--port", "0", "--device-id", DEVICE_ID]
        output = Queue()
        diagnostics = self.root / "monitor-stderr.log"
        with (diagnostics.open("wb") as errors,
              subprocess.Popen(command, stdout=subprocess.PIPE, stderr=errors, text=True) as process):
            reader = Thread(target=lambda: output.put(process.stdout.readline()), daemon=True)
            reader.start()
            try:
                try:
                    line = output.get(timeout=30).strip()
                except Empty:
                    self.fail("SafetyMonitor readiness timed out. " + diagnostics.read_text(encoding="utf-8", errors="replace"))
                self.assertIn("http://127.0.0.1:", line, diagnostics.read_text(encoding="utf-8", errors="replace"))
                port = int(line.rsplit(":", 1)[1])
                self.assertIs(request(port, DEVICE + "issafe")[2]["Value"], False)
                self.now = datetime.now(UTC)
                self.report()
                self.assertIs(request(port, DEVICE + "issafe")[2]["Value"], True)
            finally:
                process.terminate()
                process.wait(timeout=10)
                reader.join(timeout=1)


if __name__ == "__main__":
    unittest.main()

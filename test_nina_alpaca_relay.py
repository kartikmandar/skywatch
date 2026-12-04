import json
import socket
import tempfile
import unittest
from contextlib import closing
from datetime import UTC, datetime, timedelta
from http.client import HTTPConnection, RemoteDisconnected
from itertools import count
from pathlib import Path
from threading import Event, Thread

from skywatch_app import alpaca_monitor, observatory
from tools import nina_alpaca_relay as relay


DEVICE = alpaca_monitor.DEVICE_PATH
SITE = "nina-rehearsal"
DEVICE_ID = "56c47660-e501-4c50-a61e-58db2d217e82"
FORM = {"Content-Type": "application/x-www-form-urlencoded"}


class NinaAlpacaRelayTests(unittest.TestCase):
    def setUp(self):
        self.archive = Path(self.enterContext(tempfile.TemporaryDirectory())) / SITE
        self.now = datetime(2026, 12, 3, 18, tzinfo=UTC)
        self.upstream = self.start_server(alpaca_monitor.MonitorServer(
            (relay.LOOPBACK, 0), self.archive, SITE, device_id=DEVICE_ID, clock=lambda: self.now,
        ))
        self.relay = self.start_server(relay.RelayServer(
            (relay.LOOPBACK, 0), self.upstream.server_address, {relay.LOOPBACK}, count(1),
        ))

    def start_server(self, server):
        self.enterContext(server)
        worker = Thread(target=server.serve_forever, kwargs={"poll_interval": .02}, daemon=True)
        worker.start()
        self.addCleanup(worker.join, 1)
        self.addCleanup(server.shutdown)
        return server

    def request(self, method, path, *, body=None, headers=None):
        with closing(HTTPConnection(*self.relay.server_address, timeout=3)) as connection:
            connection.request(method, path, body=body, headers=headers or {})
            with connection.getresponse() as response:
                return response.status, response.headers, json.loads(response.read())

    def record(self, rain):
        observatory.record(self.archive, SITE, {
            "schema_version": 1,
            "site_id": SITE,
            "observed_utc": self.now.isoformat(),
            "rain": rain,
            "controller_safe": True,
            observatory.LEASE_FIELD: (self.now + timedelta(seconds=5)).isoformat(),
        }, now=self.now)

    def assert_safety(self, expected):
        status, headers, safety = self.request("GET", DEVICE + "issafe?ClientID=7&ClientTransactionID=9")
        self.assertEqual(status, 200)
        self.assertEqual(headers["Cache-Control"], "no-store")
        self.assertEqual(safety["ClientTransactionID"], 9)
        self.assertIs(safety["Value"], expected)
        status, _, state = self.request("GET", DEVICE + "devicestate")
        self.assertEqual(status, 200)
        self.assertIs({field["Name"]: field["Value"] for field in state["Value"]}["IsSafe"], expected)

    def test_native_connection_and_actual_weather_gate(self):
        status, _, devices = self.request("GET", "/management/v1/configureddevices")
        self.assertEqual(status, 200)
        self.assertEqual(devices["Value"][0]["UniqueID"], DEVICE_ID)
        status, _, handshake = self.request("PUT", DEVICE + "connected", headers=FORM,
                                            body="Connected=True&ClientID=7&ClientTransactionID=8")
        self.assertEqual(status, 200)
        self.assertEqual(handshake["ErrorNumber"], 0)
        self.assertEqual(handshake["ClientTransactionID"], 8)
        self.assertFalse(self.archive.exists())

        self.record("dry")
        self.assert_safety(True)
        self.now += timedelta(seconds=1)
        self.record("wet")
        self.assert_safety(False)
        self.now += timedelta(seconds=1)
        self.record("dry")
        self.assert_safety(True)
        self.now += timedelta(seconds=5)
        self.assert_safety(False)

    def test_transport_loss_cannot_reuse_safe_or_connect(self):
        self.record("dry")
        self.assert_safety(True)
        self.upstream.shutdown()
        self.upstream.server_close()
        for method, path, body in (
            ("GET", DEVICE + "issafe", None),
            ("GET", DEVICE + "devicestate", None),
            ("PUT", DEVICE + "connected", "Connected=True"),
        ):
            with self.subTest(path=path, method=method), self.assertLogs(relay.LOG, "WARNING"):
                with self.assertRaises(RemoteDisconnected):
                    self.request(method, path, body=body, headers=FORM)
        status, _, reply = self.request("PUT", DEVICE + "connected", body="Connected=False", headers=FORM)
        self.assertEqual(status, 200)
        self.assertEqual(reply["ErrorNumber"], 0)

    def test_rejects_unrelated_routes_and_ambiguous_connections(self):
        for method, path, status, body in (
            ("GET", "/api/v1/telescope/0/park", 404, None),
            ("GET", DEVICE + "issafe?ClientID=2&clientid=3", 400, None),
            ("PUT", DEVICE + "issafe", 405, "Connected=true"),
            ("PUT", DEVICE + "connect", 405, "Connected=true"),
            ("PUT", DEVICE + "connected", 400, "Connected=true&connected=false"),
            ("PUT", DEVICE + "connected", 400, "Connected=true&ClientTransactionID=4294967296"),
            ("PUT", DEVICE + "connected", 400, "Connected=on"),
        ):
            with self.subTest(method=method, path=path, body=body):
                code, _, data = self.request(method, path, body=body, headers=FORM)
                self.assertEqual(code, status)
                self.assertNotEqual(data["ErrorNumber"], 0)

    def test_udp_discovery_advertises_the_relay_port(self):
        listener = self.enterContext(relay.discovery_socket(0))
        stop = Event()
        worker = Thread(target=relay.discover, args=(listener, {relay.LOOPBACK}, self.relay.server_port, stop),
                        daemon=True)
        worker.start()
        self.addCleanup(worker.join, 1)
        self.addCleanup(stop.set)
        address = (relay.LOOPBACK, listener.getsockname()[1])
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sender:
            sender.settimeout(1)
            sender.sendto(b"alpacadiscovery1\0", address)
            response, peer = sender.recvfrom(1024)
            self.assertEqual(peer, address)
            self.assertEqual(json.loads(response), {"AlpacaPort": self.relay.server_port})
            sender.settimeout(.2)
            sender.sendto(b"alpacadiscovery2", address)
            with self.assertRaises(TimeoutError):
                sender.recvfrom(1024)

    def test_upstream_requires_a_private_ipv4_http_origin(self):
        self.assertEqual(relay.upstream_address("http://10.211.55.2:14711"), ("10.211.55.2", 14711))
        for url in ("http://0.0.0.0:14711", "http://example.test:14711", "http://8.8.8.8:14711",
                    "https://10.211.55.2:14711", "http://10.211.55.2", "http://10.211.55.2:14711/path",
                    "http://10.211.55.2:14711?", "http://guest@10.211.55.2:14711"):
            with self.subTest(url=url), self.assertRaises(ValueError):
                relay.upstream_address(url)


if __name__ == "__main__":
    unittest.main()

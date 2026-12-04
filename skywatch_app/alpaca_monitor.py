"""Expose the local weather gate as the read-only Alpaca SafetyMonitor API."""

import json
import re
import socket
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, HTTPServer
from ipaddress import ip_address
from itertools import count
from socketserver import TCPServer, ThreadingMixIn
from urllib.parse import parse_qsl, urlsplit
from uuid import UUID, uuid4

from . import observatory


DEVICE_PATH = "/api/v1/safetymonitor/0/"
DEVICE_NAME = "Sky Watch SafetyMonitor"
DRIVER_VERSION = "1.0"
MAX_TRANSACTION = 2**32 - 1
DEVICE_READS = {
    "name": DEVICE_NAME,
    "description": "Sky Watch site-local observatory weather gate",
    "driverinfo": "Read-only ASCOM Alpaca API v1 SafetyMonitor V3 properties",
    "driverversion": DRIVER_VERSION,
    "interfaceversion": 3,
    "connected": True,
    "connecting": False,
    "supportedactions": [],
}
MANAGEMENT_READS = {
    "/management/apiversions": [1],
    "/management/v1/description": {
        "ServerName": DEVICE_NAME,
        "Manufacturer": "Sky Watch",
        "ManufacturerVersion": DRIVER_VERSION,
        "Location": "",
    },
}


def client_transaction(query):
    numbers = {}
    for key, value in parse_qsl(query, keep_blank_values=True):
        key = key.lower()
        if key not in ("clientid", "clienttransactionid"):
            continue
        if key in numbers or not re.fullmatch(r"[0-9]{1,10}", value) or int(value) > MAX_TRANSACTION:
            raise ValueError("Invalid Alpaca transaction parameters")
        numbers[key] = int(value)
    return numbers.get("clienttransactionid", 0)


def device_state(gate):
    is_safe = gate["weather_permitted"]
    # A provider may set a shorter lease based on older sensor measurements.
    # Use its conservative observation time rather than making it look newer.
    stamp = gate["checked_utc"]
    if is_safe:
        expires = observatory.timestamp(gate["expires_utc"])
        stamp = (expires - observatory.MAX_AGE).isoformat()
    return [{"Name": "IsSafe", "Value": is_safe}, {"Name": "TimeStamp", "Value": stamp}]


class NumericHTTPServer(HTTPServer):
    def server_bind(self):
        # HTTPServer resolves a hostname here. Keep this numeric listener independent of DNS.
        TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]


class MonitorServer(ThreadingMixIn, NumericHTTPServer):
    daemon_threads = True

    def __init__(self, address, archive, site_id, *, device_id=None, clock=None):
        host, port = address
        ip = ip_address(host)
        if type(port) is not int or not 0 <= port <= 65535:
            raise ValueError("Alpaca port must be between 0 and 65535")
        self.address_family = socket.AF_INET6 if ip.version == 6 else socket.AF_INET
        self.archive = archive
        self.site_id = site_id
        self.clock = clock
        self.device_id = str(UUID(device_id) if device_id is not None else uuid4())
        self.transactions = count(1)
        super().__init__((str(ip), port), MonitorRequest)

    def gate(self):
        return observatory.evaluate(self.archive, self.site_id, now=self.clock() if self.clock else None)


class MonitorRequest(BaseHTTPRequestHandler):
    server_version = "SkyWatch-Alpaca/" + DRIVER_VERSION
    sys_version = ""

    def setup(self):
        super().setup()
        self.connection.settimeout(3)

    def log_message(self, format, *args):
        # Per-request diagnostics are available through the Alpaca envelope.
        pass

    def response(self, status, *, transaction=0, value=None, error=0, message=""):
        payload = {
            "ClientTransactionID": transaction,
            "ServerTransactionID": next(self.server.transactions) & MAX_TRANSACTION,
            "ErrorNumber": error,
            "ErrorMessage": message,
        }
        if value is not None:
            payload["Value"] = value
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        if status == HTTPStatus.METHOD_NOT_ALLOWED:
            self.send_header("Allow", "GET")
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def do_GET(self):
        try:
            url = urlsplit(self.path)
            if url.scheme or url.netloc or url.fragment:
                raise ValueError("Invalid Alpaca request path")
            transaction = client_transaction(url.query)
        except ValueError:
            self.response(HTTPStatus.BAD_REQUEST, error=0x401, message="Invalid Alpaca request")
            return

        path = url.path
        if path in MANAGEMENT_READS:
            value = MANAGEMENT_READS[path]
        elif path == "/management/v1/configureddevices":
            value = [{"DeviceName": DEVICE_NAME, "DeviceType": "SafetyMonitor", "DeviceNumber": 0,
                      "UniqueID": self.server.device_id}]
        elif path == DEVICE_PATH + "issafe":
            value = self.server.gate()["weather_permitted"]
        elif path == DEVICE_PATH + "devicestate":
            value = device_state(self.server.gate())
        elif path.startswith(DEVICE_PATH) and path.removeprefix(DEVICE_PATH) in DEVICE_READS:
            value = DEVICE_READS[path.removeprefix(DEVICE_PATH)]
        else:
            self.response(HTTPStatus.NOT_FOUND, transaction=transaction, error=0x400, message="Unknown Alpaca endpoint")
            return
        self.response(HTTPStatus.OK, transaction=transaction, value=value)

    def do_PUT(self):
        self.response(HTTPStatus.METHOD_NOT_ALLOWED, error=0x400, message="This SafetyMonitor is read-only")

    do_POST = do_DELETE = do_PATCH = do_HEAD = do_OPTIONS = do_PUT


def serve(archive, site_id, *, bind="127.0.0.1", port=11111, device_id=None):
    with MonitorServer((bind, port), archive, site_id, device_id=device_id) as server:
        host = f"[{bind}]" if server.address_family == socket.AF_INET6 else bind
        print(f"Sky Watch Alpaca SafetyMonitor 0 on http://{host}:{server.server_port}", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            return

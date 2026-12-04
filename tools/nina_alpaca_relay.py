"""Relay the Sky Watch SafetyMonitor to N.I.N.A. on the same Windows guest."""

import argparse
import json
import logging
import re
import socket
from contextlib import ExitStack, closing
from http import HTTPStatus
from http.client import HTTPConnection, HTTPException
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from ipaddress import IPv4Address, IPv4Network
from itertools import count
from threading import Event, Thread
from urllib.parse import parse_qsl, urlencode, urlsplit


LOG = logging.getLogger(__name__)
LOOPBACK = "127.0.0.1"
PRIVATE_NETWORKS = tuple(IPv4Network(network) for network in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"))
DISCOVERY_MESSAGE = b"alpacadiscovery1"
MONITOR = "/api/v1/safetymonitor/0/"
CONNECTED = MONITOR + "connected"
READ_PATHS = {
    "/management/apiversions", "/management/v1/description", "/management/v1/configureddevices",
    *(MONITOR + name for name in (
        "name", "description", "driverinfo", "driverversion", "interfaceversion", "connected",
        "connecting", "supportedactions", "issafe", "devicestate",
    )),
}
TRANSACTION_KEYS = {"clientid", "clienttransactionid"}
MAX_TRANSACTION = 2**32 - 1
MAX_PARAMETERS_BYTES = 1024
MAX_RESPONSE_BYTES = 65536
UPSTREAM_TIMEOUT = 1.5


def private_ipv4(raw):
    address = IPv4Address(raw)
    if str(address) == LOOPBACK or any(address in network for network in PRIVATE_NETWORKS):
        return str(address)
    raise ValueError("Use 127.0.0.1 or a private IPv4 address")


def upstream_address(raw):
    address = urlsplit(raw)
    if (address.scheme != "http" or not address.hostname or address.username is not None
            or address.path not in ("", "/") or "?" in raw or "#" in raw or not address.port):
        raise ValueError("Use http://PRIVATE_IPV4:PORT")
    return private_ipv4(address.hostname), address.port


def parameters(raw, *, connected=False):
    if len(raw) > MAX_PARAMETERS_BYTES:
        raise ValueError("Too many parameter bytes")
    parsed = {}
    for key, value in parse_qsl(raw, keep_blank_values=True, strict_parsing=True,
                                max_num_fields=3 if connected else 2, encoding="ascii", errors="strict"):
        key = key.lower()
        if key in parsed:
            raise ValueError("Duplicate parameter")
        if key in TRANSACTION_KEYS:
            if not re.fullmatch(r"[0-9]{1,10}", value) or int(value) > MAX_TRANSACTION:
                raise ValueError("Invalid Alpaca transaction number")
            parsed[key] = int(value)
        elif connected and key == "connected" and value.lower() in {"true", "false"}:
            parsed[key] = value.lower() == "true"
        else:
            raise ValueError("Unknown or invalid parameter")
    if connected and "connected" not in parsed:
        raise ValueError("Missing Connected value")
    return parsed


class RelayServer(ThreadingHTTPServer):
    def __init__(self, address, upstream, local_addresses, transactions):
        self.upstream = upstream
        self.local_addresses = local_addresses
        self.transactions = transactions
        super().__init__(address, RelayRequest)

    def verify_request(self, request, client_address):
        return client_address[0] in self.local_addresses


class RelayRequest(BaseHTTPRequestHandler):
    server_version = "SkyWatch-NINA-Alpaca-Relay"
    sys_version = ""

    def setup(self):
        super().setup()
        self.connection.settimeout(3)

    def log_message(self, format, *args):
        LOG.debug(format, *args)

    def target(self):
        url = urlsplit(self.path)
        if url.scheme or url.netloc or "#" in self.path:
            raise ValueError("Invalid Alpaca request path")
        return url.path, url.query

    def reply(self, status, body, *, allow=None):
        self.send_response(status)
        if allow:
            self.send_header("Allow", allow)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def envelope(self, status, *, transaction=0, error=0, message="", allow=None):
        body = json.dumps({
            "ClientTransactionID": transaction,
            "ServerTransactionID": next(self.server.transactions) & MAX_TRANSACTION,
            "ErrorNumber": error,
            "ErrorMessage": message,
        }).encode("utf-8")
        self.reply(status, body, allow=allow)

    def read_upstream(self, path, query):
        if query:
            path = f"{path}?{urlencode(query)}"
        with closing(HTTPConnection(*self.server.upstream, timeout=UPSTREAM_TIMEOUT)) as connection:
            connection.request("GET", path)
            with connection.getresponse() as response:
                body = response.read(MAX_RESPONSE_BYTES + 1)
                if response.status != HTTPStatus.OK or len(body) > MAX_RESPONSE_BYTES or response.length:
                    raise ValueError("Invalid Sky Watch HTTP response")
        data = json.loads(body)
        if (not isinstance(data, dict) or type(data.get("ErrorNumber")) is not int
                or data.get("ClientTransactionID") != query.get("clienttransactionid", 0)):
            raise ValueError("Invalid Sky Watch Alpaca response")
        return body, data

    def upstream_lost(self, path, error):
        LOG.warning("Sky Watch did not provide %s (%s)", path, error)
        # A dropped TCP exchange gives N.I.N.A. the same signal as losing the monitor directly.
        self.close_connection = True

    def do_GET(self):
        try:
            path, query = self.target()
            query = parameters(query)
        except ValueError:
            self.envelope(HTTPStatus.BAD_REQUEST, error=0x401, message="Invalid Alpaca request")
            return
        if path not in READ_PATHS:
            self.envelope(HTTPStatus.NOT_FOUND, transaction=query.get("clienttransactionid", 0),
                          error=0x400, message="Unknown Alpaca endpoint")
            return
        try:
            body, data = self.read_upstream(path, query)
            if not data["ErrorNumber"]:
                value = data.get("Value")
                if path in {CONNECTED, MONITOR + "issafe"} and type(value) is not bool:
                    raise ValueError("Invalid boolean safety response")
                if path == MONITOR + "devicestate":
                    if not isinstance(value, list) or not all(isinstance(state, dict) for state in value):
                        raise ValueError("Invalid device state response")
                    safety = [state.get("Value") for state in value if state.get("Name") == "IsSafe"]
                    if len(safety) != 1 or type(safety[0]) is not bool:
                        raise ValueError("Invalid DeviceState IsSafe value")
        except (HTTPException, OSError, ValueError) as error:
            self.upstream_lost(path, error)
            return
        self.reply(HTTPStatus.OK, body)

    def connection_parameters(self):
        lengths = self.headers.get_all("Content-Length", [])
        if (self.headers.get("Transfer-Encoding") or len(lengths) != 1
                or not re.fullmatch(r"[0-9]{1,4}", lengths[0])
                or self.headers.get_content_type() != "application/x-www-form-urlencoded"):
            raise ValueError("Expected an Alpaca form body")
        size = int(lengths[0])
        if size > MAX_PARAMETERS_BYTES:
            raise ValueError("Alpaca form is too large")
        body = self.rfile.read(size)
        if len(body) != size:
            raise ValueError("Incomplete Alpaca form")
        return parameters(body.decode("ascii"), connected=True)

    def do_PUT(self):
        try:
            path, query = self.target()
            if query:
                raise ValueError("Expected Alpaca parameters in the form body")
            if path != CONNECTED:
                self.method_not_allowed(path)
                return
            params = self.connection_parameters()
        except (OSError, ValueError):
            self.envelope(HTTPStatus.BAD_REQUEST, error=0x401, message="Invalid Alpaca connection request")
            return
        transaction = params.get("clienttransactionid", 0)
        if params["connected"]:
            try:
                _, data = self.read_upstream(CONNECTED, {})
            except (HTTPException, OSError, ValueError) as error:
                self.upstream_lost(CONNECTED, error)
                return
            if data["ErrorNumber"] or data.get("Value") is not True:
                self.envelope(HTTPStatus.OK, transaction=transaction, error=0x407,
                              message="Sky Watch monitor is unavailable")
                return
        LOG.info("N.I.N.A. Connected=%s", params["connected"])
        self.envelope(HTTPStatus.OK, transaction=transaction)

    def method_not_allowed(self, path=None):
        self.envelope(HTTPStatus.METHOD_NOT_ALLOWED, error=0x400, message="Unsupported relay method",
                      allow="GET, PUT" if path == CONNECTED else "GET")

    do_POST = do_DELETE = do_PATCH = do_HEAD = do_OPTIONS = method_not_allowed


def discovery_socket(port):
    listener = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        # The ASCOM client sends IPv4 broadcasts on each interface, so a unicast bind can miss discovery.
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        listener.bind(("", port))
        listener.settimeout(.25)
    except OSError:
        listener.close()
        raise
    return listener


def discover(listener, local_addresses, alpaca_port, stop):
    response = json.dumps({"AlpacaPort": alpaca_port}).encode("ascii")
    while not stop.is_set():
        try:
            message, peer = listener.recvfrom(1024)
            if peer[0] in local_addresses and message.rstrip(b"\0 \t\r\n") == DISCOVERY_MESSAGE:
                listener.sendto(response, peer)
                LOG.debug("Discovered local N.I.N.A. client from %s", peer[0])
        except (TimeoutError, ConnectionResetError):
            # Winsock can report an ICMP response from a closed discovery client.
            continue


def serve(upstream, guest_address, port, discovery_port):
    local_addresses = {LOOPBACK, guest_address}
    transactions = count(1)
    stop = Event()
    with ExitStack() as stack:
        listener = stack.enter_context(discovery_socket(discovery_port))
        servers = [stack.enter_context(RelayServer((host, port), upstream, local_addresses, transactions))
                   for host in sorted(local_addresses)]
        for server in servers:
            worker = Thread(target=server.serve_forever, kwargs={"poll_interval": .25}, daemon=True)
            worker.start()
            stack.callback(worker.join)
            stack.callback(server.shutdown)
        discovery = Thread(target=discover, args=(listener, local_addresses, port, stop), daemon=True)
        discovery.start()
        stack.callback(discovery.join)
        stack.callback(stop.set)
        LOG.info("Listening on %s:%s, discovery UDP %s, upstream http://%s:%s",
                 ", ".join(sorted(local_addresses)), port, discovery_port, *upstream)
        while discovery.is_alive():
            stop.wait(1)
        raise OSError("Alpaca discovery listener stopped")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--upstream", required=True, metavar="http://PRIVATE_IPV4:PORT",
                        help="Sky Watch SafetyMonitor HTTP address")
    parser.add_argument("--guest-address", default=LOOPBACK,
                        help="This guest's private IPv4 address for discovery, in addition to loopback")
    parser.add_argument("--port", type=int, default=14712, help="Relay HTTP port (default: 14712)")
    parser.add_argument("--discovery-port", type=int, default=32227, help="Alpaca discovery UDP port (default: 32227)")
    parser.add_argument("--verbose", action="store_true", help="Log discovery and HTTP requests")
    args = parser.parse_args(argv)
    try:
        upstream = upstream_address(args.upstream)
        guest = private_ipv4(args.guest_address)
    except ValueError as error:
        parser.error(str(error))
    if any(not 1024 <= port <= 65535 for port in (args.port, args.discovery_port)):
        parser.error("The relay and discovery ports must be between 1024 and 65535")
    if upstream[0] in {LOOPBACK, guest} and upstream[1] == args.port:
        parser.error("The upstream must be different from the relay listener")
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")
    try:
        serve(upstream, guest, args.port, args.discovery_port)
    except KeyboardInterrupt:
        return 0
    except OSError as error:
        parser.exit(1, f"Unable to run the Alpaca relay: {error}\n")


if __name__ == "__main__":
    raise SystemExit(main())

"""Run an isolated Sky Watch SafetyMonitor for N.I.N.A. simulator drills."""

import argparse
import json
import time
from datetime import UTC, datetime, timedelta
from ipaddress import ip_address, ip_network
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import Lock, Thread

from skywatch_app import alpaca_monitor, observatory


SITE = "nina-rehearsal"
DEVICE_ID = "56c47660-e501-4c50-a61e-58db2d217e82"
MODES = ("dry", "rain", "stale", "off")
LEASE_SECONDS = 5
PRIVATE_NETWORKS = tuple(ip_network(name) for name in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"))


def endpoints(bind, peer):
    host = ip_address(bind)
    client = ip_address(peer or bind)
    if host.version == client.version == 4:
        if host.is_loopback and host == client:
            return str(host), str(client)
        if peer and host != client and all(
            any(address in network for network in PRIVATE_NETWORKS) for address in (host, client)
        ):
            return str(host), str(client)
    raise ValueError("use loopback, or supply both a private IPv4 bind address and one private IPv4 guest")


class Rehearsal:
    def __init__(self, state_dir):
        state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.archive = state_dir / SITE
        self.mode_path = state_dir / "mode"
        self.log_path = state_dir / "events.ndjson"
        self.log_lock = Lock()

    def mode(self):
        try:
            mode = self.mode_path.read_text(encoding="ascii").strip()
        except FileNotFoundError:
            return "off"
        return mode if mode in MODES else "off"

    def set_mode(self, mode):
        with NamedTemporaryFile(
            mode="w", encoding="ascii", dir=self.mode_path.parent, delete=False,
        ) as file:
            file.write(mode + "\n")
        Path(file.name).replace(self.mode_path)

    def publish(self, mode, now):
        sample = {
            "schema_version": 1,
            "site_id": SITE,
            "observed_utc": now.isoformat(),
            "rain": "dry" if mode == "dry" else "wet",
            "controller_safe": True,
        }
        if mode == "dry":
            sample[observatory.LEASE_FIELD] = (now + timedelta(seconds=LEASE_SECONDS)).isoformat()
        observatory.record(self.archive, SITE, sample, now=now)

    def log(self, event, **fields):
        line = json.dumps({"utc": datetime.now(UTC).isoformat(), "event": event, **fields})
        with self.log_lock, self.log_path.open("a", encoding="utf-8") as file:
            file.write(line + "\n")
            print(line, flush=True)

    def serve(self, address, peer):
        server = thread = None
        previous_mode = previous_gate = None
        next_sample = 0
        print(f"N.I.N.A. rehearsal requested on {address[0]}:{address[1]} for {peer}", flush=True)
        try:
            while True:
                mode = self.mode()
                if mode != previous_mode:
                    if mode == "off" and server is not None:
                        server.shutdown()
                        thread.join()
                        server.server_close()
                        server = thread = None
                    if mode in ("dry", "rain"):
                        self.publish(mode, datetime.now(UTC))
                        next_sample = time.monotonic() + 1
                    if mode != "off" and server is None:
                        server = RehearsalMonitor(address, self, peer)
                        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": .025}, daemon=True)
                        thread.start()
                    gate = observatory.evaluate(self.archive, SITE)
                    self.log("mode", mode=mode, listener=server is not None, **gate_details(gate))
                    previous_mode = mode
                if mode == "dry" and time.monotonic() >= next_sample:
                    self.publish(mode, datetime.now(UTC))
                    next_sample = time.monotonic() + 1
                if server is not None:
                    details = gate_details(observatory.evaluate(self.archive, SITE))
                    gate_key = details["permitted"], details["reasons"]
                    if gate_key != previous_gate:
                        self.log("gate", mode=mode, **details)
                        previous_gate = gate_key
                time.sleep(.15)
        except KeyboardInterrupt:
            return
        finally:
            if server is not None:
                server.shutdown()
                thread.join()
                server.server_close()


def gate_details(gate):
    return {
        "permitted": gate["weather_permitted"],
        "expires_utc": gate["expires_utc"],
        "reasons": [reason["code"] for reason in gate["reasons"]],
    }


class RehearsalMonitor(alpaca_monitor.MonitorServer):
    def __init__(self, address, rehearsal, peer):
        self.peer = peer
        self.rehearsal = rehearsal
        super().__init__(address, rehearsal.archive, SITE, device_id=DEVICE_ID)

    def verify_request(self, request, client_address):
        return client_address[0] == self.peer

    def gate(self):
        gate = super().gate()
        self.rehearsal.log("gate_read", **gate_details(gate))
        return gate


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-dir", type=Path, required=True, help="directory for synthetic telemetry and trace")
    commands = parser.add_subparsers(dest="command", required=True)
    serve = commands.add_parser("serve")
    serve.add_argument("--bind", default="127.0.0.1")
    serve.add_argument("--guest-peer", help="exact private guest IPv4 address for a non-loopback bind")
    serve.add_argument("--port", type=int, default=14711)
    write = commands.add_parser("set")
    write.add_argument("mode", choices=MODES)
    commands.add_parser("status")
    args = parser.parse_args(argv)
    if args.command == "serve":
        try:
            host, peer = endpoints(args.bind, args.guest_peer)
            if not 1024 <= args.port <= 65535:
                raise ValueError("use an unprivileged fixed TCP port")
        except ValueError as exc:
            parser.error(str(exc))
        Rehearsal(args.state_dir).serve((host, args.port), peer)
    else:
        rehearsal = Rehearsal(args.state_dir)
        if args.command == "set":
            rehearsal.set_mode(args.mode)
            print(json.dumps({"requested_mode": args.mode}))
        else:
            gate = observatory.evaluate(rehearsal.archive, SITE)
            print(json.dumps({"requested_mode": rehearsal.mode(), **gate_details(gate)}))


if __name__ == "__main__":
    main()

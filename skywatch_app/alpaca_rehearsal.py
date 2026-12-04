"""Rehearse the weather chain with disposable storage and loopback devices."""

import json
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread

from . import alpaca, alpaca_monitor, alpaca_preflight, observatory


SITE = "rehearsal"
START = datetime(2000, 1, 1, tzinfo=UTC)
RAIN_AGE = 15
WAIT = timedelta(seconds=1)


@dataclass
class SimulatedDevices:
    now: datetime = START
    rain_rate: float = 0
    controller_safe: bool = True
    safety_connected: bool | None = True
    rain_connected: bool = True

    def clock(self):
        return self.now

    def response(self, path):
        if path == "/api/v1/safetymonitor/0/connected":
            if self.safety_connected is None:
                raise ConnectionError
            return self.safety_connected
        if path == "/api/v1/observingconditions/0/connected":
            return self.rain_connected
        # A disconnected device can still answer from a dry/safe cache.
        if path == "/api/v1/safetymonitor/0/issafe":
            return self.controller_safe
        if path == "/api/v1/safetymonitor/0/devicestate":
            return [
                {"Name": "IsSafe", "Value": self.controller_safe},
                {"Name": "TimeStamp", "Value": (self.now - timedelta(seconds=5)).isoformat()},
            ]
        if path == "/api/v1/observingconditions/0/timesincelastupdate?SensorName=RainRate":
            return RAIN_AGE
        if path == "/api/v1/observingconditions/0/rainrate":
            return self.rain_rate
        raise KeyError(path)


class FixtureRequest(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        pass

    def do_GET(self):
        status = HTTPStatus.OK
        try:
            result = {"ErrorNumber": 0, "ErrorMessage": "", "Value": self.server.devices.response(self.path)}
        except ConnectionError:
            status = HTTPStatus.SERVICE_UNAVAILABLE
            result = {"ErrorNumber": 0x407, "ErrorMessage": "Simulated connection query unavailable"}
        except KeyError:
            status = HTTPStatus.NOT_FOUND
            result = {"ErrorNumber": 0x400, "ErrorMessage": "Unknown simulated property"}
        body = json.dumps(result).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


@contextmanager
def loopback(server):
    with server:
        runner = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        runner.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}"
        finally:
            server.shutdown()
            runner.join()


def rehearse():
    """Run the actual Alpaca poll, stored weather gate, and outgoing monitor against simulated weather."""
    devices = SimulatedDevices()
    scenarios = []
    with TemporaryDirectory(prefix="skywatch-alpaca-rehearsal-") as directory:
        archive = Path(directory) / SITE
        fixture = alpaca_monitor.NumericHTTPServer(("127.0.0.1", 0), FixtureRequest)
        fixture.devices = devices
        with loopback(fixture) as sensor_url:
            monitor = alpaca_monitor.MonitorServer(("127.0.0.1", 0), archive, SITE, clock=devices.clock)
            with loopback(monitor) as monitor_url:
                options = {"safety_url": sensor_url, "conditions_url": sensor_url, "clock": devices.clock}

                def check(name, *, expect="ready", permit=False, reasons=(), issues=(), preflight_passes=True, poll=True):
                    if poll:
                        alpaca.poll(archive, SITE, **options)
                    result = alpaca_preflight.preflight(archive, SITE, expect=expect, monitor_url=monitor_url, **options)
                    gate = result["local_gate"]
                    monitor_value = result["monitor"]["is_safe"]
                    observed = tuple(sorted(reason["code"] for reason in gate["reasons"]))
                    input_issues = result["inputs"]["issues"]
                    passed = (gate["weather_permitted"] is permit and monitor_value is permit
                              and result["commissioning_passed"] is preflight_passes
                              and result["checks"]["monitor_agrees"] is True and observed == reasons
                              and set(input_issues) == set(issues))
                    scenarios.append({
                        "name": name, "passed": passed,
                        "expected_weather_permitted": permit, "weather_permitted": gate["weather_permitted"],
                        "monitor_is_safe": monitor_value, "reasons": list(observed), "expected_reasons": list(reasons),
                        "preflight_checks": result["checks"], "preflight_passed": result["commissioning_passed"],
                        "input_issues": input_issues, "monitor_issues": result["monitor"]["issues"],
                        "checked_utc": gate["checked_utc"], "expires_utc": gate["expires_utc"],
                    })

                check("startup", reasons=("telemetry_missing",), preflight_passes=False, poll=False)
                check("ready", permit=True)
                devices.now += WAIT
                devices.rain_rate = 0.4
                check("rain", expect="rain", reasons=("rain_wet",))
                devices.now += WAIT
                devices.rain_rate = 0
                devices.controller_safe = False
                check("controller-unsafe", expect="controller-unsafe", reasons=("controller_unsafe",))
                devices.now += WAIT
                devices.controller_safe = True
                devices.safety_connected = False
                check("disconnected-safety", expect="disconnected", reasons=("controller_unknown",),
                      issues=("safety_disconnected",))
                devices.now += WAIT
                devices.safety_connected = True
                devices.rain_connected = False
                check("disconnected-rain", expect="disconnected", reasons=("rain_unknown",),
                      issues=("rain_disconnected",))
                devices.now += WAIT
                devices.rain_connected = True
                devices.safety_connected = None
                check("unavailable-safety", expect="disconnected", reasons=("controller_unknown",),
                      issues=("safety_connection_unavailable",), preflight_passes=False)
                devices.now += WAIT
                devices.safety_connected = True
                check("reconnected", permit=True)
                expiry = devices.now + observatory.MAX_AGE - timedelta(seconds=RAIN_AGE)
                devices.now = expiry - WAIT
                check("before-expiry", permit=True, poll=False)
                devices.now = expiry
                check("stale-telemetry", expect="stale-telemetry", reasons=("telemetry_stale",), poll=False)
                devices.now += WAIT
                check("recovered", permit=True)

    return {"schema_version": 1, "simulated": True, "passed": all(case["passed"] for case in scenarios),
            "scenarios": scenarios}

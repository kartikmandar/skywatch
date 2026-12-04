"""Read ASCOM Alpaca weather evidence without changing any device state."""

import re
import socket
from contextlib import closing
from datetime import UTC, datetime, timedelta
from http.client import HTTPConnection, HTTPException, HTTPSConnection
from ipaddress import IPv6Address
from math import isfinite
from threading import Timer
from urllib.parse import urlsplit

from . import observatory


REQUEST_TIMEOUT = 2
VALID_HOST = re.compile(r"[a-zA-Z0-9.-]+")
RESPONSE_ERRORS = (OSError, ValueError, HTTPException)


def origin(value):
    error = "Alpaca endpoints require an HTTP(S) origin without a path, credentials, query or fragment"
    if len(value) > 512 or any(char.isspace() or char in "\\?#" or ord(char) < 32 or ord(char) == 127 for char in value):
        raise ValueError(error)
    parsed = urlsplit(value)
    if (parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.path not in ("", "/")
            or parsed.username is not None or parsed.password is not None or parsed.netloc.endswith(":")):
        raise ValueError(error)
    if ":" in parsed.hostname:
        IPv6Address(parsed.hostname)
    elif not VALID_HOST.fullmatch(parsed.hostname):
        raise ValueError(error)
    if parsed.port == 0:
        raise ValueError("Alpaca endpoints require a nonzero port")
    return parsed


def device_number(value):
    if type(value) is not int or not 0 <= value <= 2**31 - 1:
        raise ValueError("Alpaca device numbers must be nonnegative integers")
    return value


def abort_request(connection_socket):
    try:
        connection_socket.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass


def read_value(endpoint, path):
    connection_type = HTTPSConnection if endpoint.scheme == "https" else HTTPConnection
    with closing(connection_type(endpoint.hostname, endpoint.port, timeout=REQUEST_TIMEOUT)) as connection:
        connection.connect()
        timer = Timer(REQUEST_TIMEOUT, abort_request, args=(connection.sock,))
        timer.daemon = True
        timer.start()
        try:
            connection.request("GET", path, headers={"Accept": "application/json", "Cache-Control": "no-cache"})
            with connection.getresponse() as response:
                if response.status != 200 or response.headers.get_content_type() != "application/json":
                    raise ValueError("Alpaca did not return HTTP 200 JSON")
                payload = observatory.decode(response.read(observatory.MAX_TELEMETRY_BYTES + 1))
        finally:
            timer.cancel()
    if (not isinstance(payload, dict) or type(payload.get("ErrorNumber")) is not int
            or payload["ErrorNumber"] != 0 or payload.get("ErrorMessage") != "" or "Value" not in payload):
        raise ValueError("Alpaca returned an error or invalid response")
    return payload["Value"]


def read_connection(endpoint, device, number):
    try:
        connected = read_value(endpoint, f"/api/v1/{device}/{number}/connected")
    except RESPONSE_ERRORS:
        return None
    return connected if type(connected) is bool else None


def read_safety(endpoint, number):
    base = f"/api/v1/safetymonitor/{number}"
    direct = None
    try:
        direct = read_value(endpoint, base + "/issafe")
        if type(direct) is not bool:
            return None, None, "safety_invalid"
        state = read_value(endpoint, base + "/devicestate")
    except RESPONSE_ERRORS:
        return False if direct is False else None, None, "safety_unavailable"

    fields = {}
    if not isinstance(state, list):
        return False if direct is False else None, None, "safety_invalid"
    for row in state:
        if (not isinstance(row, dict) or not isinstance(row.get("Name"), str)
                or "Value" not in row or row["Name"] in fields):
            return False if direct is False else None, None, "safety_invalid"
        fields[row["Name"]] = row["Value"]
    reported = fields.get("IsSafe")
    if type(reported) is not bool:
        return False if direct is False else None, None, "safety_invalid"
    if direct is not reported:
        return False, None, "safety_disagreement"
    try:
        if not isinstance(fields.get("TimeStamp"), str):
            raise ValueError("missing timestamp")
        observed = observatory.timestamp(fields["TimeStamp"])
    except ValueError:
        return False if direct is False else None, None, "safety_timestamp_unavailable"
    return direct, observed, None


def nonnegative_number(value):
    try:
        return type(value) in (float, int) and isfinite(value) and value >= 0
    except OverflowError:
        return False


def read_rain(endpoint, number, clock):
    base = f"/api/v1/observingconditions/{number}"
    # Read the age first. A fresh update after reading RainRate must not
    # give an older rain reading a newer timestamp.
    started = clock()
    try:
        age = read_value(endpoint, base + "/timesincelastupdate?SensorName=RainRate")
        rate = read_value(endpoint, base + "/rainrate")
    except RESPONSE_ERRORS:
        return None, None, "rain_unavailable"
    if not nonnegative_number(rate) or not nonnegative_number(age):
        return None, None, "rain_invalid"
    if age >= observatory.MAX_AGE.total_seconds():
        return rate, None, "rain_stale"
    return rate, started - timedelta(seconds=age), None


def read_observation(site_id, *, safety_url, conditions_url, safety_device=0, conditions_device=0, clock=None):
    """Read both sources and assemble an observation without writing it."""
    safety_endpoint, conditions_endpoint = origin(safety_url), origin(conditions_url)
    safety_device, conditions_device = device_number(safety_device), device_number(conditions_device)
    read_clock = clock or (lambda: datetime.now(UTC))
    started = read_clock()
    safety_connected = read_connection(safety_endpoint, "safetymonitor", safety_device)
    rain_connected = read_connection(conditions_endpoint, "observingconditions", conditions_device)
    if safety_connected is True:
        controller_safe, safety_time, safety_issue = read_safety(safety_endpoint, safety_device)
    else:
        controller_safe, safety_time = None, None
        safety_issue = "safety_disconnected" if safety_connected is False else "safety_connection_unavailable"
    if rain_connected is True:
        rate, rain_time, rain_issue = read_rain(conditions_endpoint, conditions_device, read_clock)
    else:
        rate, rain_time = None, None
        rain_issue = "rain_disconnected" if rain_connected is False else "rain_connection_unavailable"
    checked = read_clock()
    if safety_time is not None and not timedelta() <= checked - safety_time < observatory.MAX_AGE:
        safety_issue = "safety_future" if safety_time > checked else "safety_stale"
        if controller_safe is True:
            controller_safe = None
    if rain_time is not None and not timedelta() <= checked - rain_time < observatory.MAX_AGE:
        rain_issue = "rain_future" if rain_time > checked else "rain_stale"
    rain = "unknown" if rain_issue else "wet" if rate > 0 else "dry"
    sample = {"schema_version": 1, "site_id": site_id, "observed_utc": started.isoformat(),
              "rain": rain, "controller_safe": controller_safe}
    if rain == "dry" and controller_safe is True:
        expires = min(started, safety_time, rain_time) + observatory.MAX_AGE
        sample[observatory.LEASE_FIELD] = expires.isoformat()
    details = {
        "controller_connected": safety_connected,
        "rain_connected": rain_connected,
        "safety_observed_utc": safety_time.isoformat() if safety_time is not None else None,
        "rain_observed_utc": rain_time.isoformat() if rain_time is not None else None,
        "rain_rate_mm_h": rate,
        "issues": [issue for issue in (safety_issue, rain_issue) if issue],
    }
    return sample, details, checked


def poll(archive, site_id, *, safety_url, conditions_url, safety_device=0, conditions_device=0, clock=None):
    """Record one poll with an expiry bounded by both on-site measurements."""
    sample, details, checked = read_observation(site_id, safety_url=safety_url, conditions_url=conditions_url,
                                                 safety_device=safety_device, conditions_device=conditions_device,
                                                 clock=clock)
    recorded = observatory.record(archive, site_id, sample, now=checked)
    gate = observatory.evaluate(archive, site_id, now=clock() if clock is not None else None)
    if gate["telemetry"] != recorded:
        raise ValueError("could not verify the stored Alpaca observation")
    return gate | {"alpaca": details}

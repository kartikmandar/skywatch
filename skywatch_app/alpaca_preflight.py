"""Read-only commissioning checks for an Alpaca weather chain."""

from datetime import UTC, datetime, timedelta

from . import alpaca, observatory


EXPECTATIONS = ("ready", "rain", "controller-unsafe", "disconnected", "stale-telemetry")


def member(endpoint, path):
    try:
        return alpaca.read_value(endpoint, path)
    except alpaca.RESPONSE_ERRORS:
        return None


def fresh(stamp, now):
    return stamp is not None and timedelta() <= now - observatory.timestamp(stamp) < observatory.MAX_AGE


def monitor_readings(endpoint, number):
    versions = member(endpoint, "/management/apiversions")
    api_v1 = isinstance(versions, list) and any(type(value) is int and value == 1 for value in versions)
    devices = member(endpoint, "/management/v1/configureddevices")
    configured = [row for row in devices if isinstance(row, dict) and row.get("DeviceType") == "SafetyMonitor"
                  and type(row.get("DeviceNumber")) is int and row["DeviceNumber"] == number] if isinstance(devices, list) else []
    identity = configured[0].get("UniqueID") if len(configured) == 1 else None
    interface = member(endpoint, f"/api/v1/safetymonitor/{number}/interfaceversion")
    connected = alpaca.read_connection(endpoint, "safetymonitor", number)
    is_safe, observed, issue = alpaca.read_safety(endpoint, number)
    return {
        "api_v1": api_v1,
        "device_id": identity if isinstance(identity, str) and identity.strip() else None,
        "interface_version": interface if type(interface) is int and interface > 0 else None,
        "connected": connected,
        "is_safe": is_safe,
        "observed_utc": observed.isoformat() if observed is not None else None,
        "issue": issue,
    }


def gate_reasons(gate):
    return {reason["code"] for reason in gate["reasons"]}


def expected_inputs(expect, sample, safety_ok, rain_ok, safety_connected, rain_connected):
    rain = sample["rain"]
    controller = sample["controller_safe"]
    if expect == "disconnected":
        return ((safety_connected is False and rain_ok and rain == "dry" and controller is not True)
                or (rain_connected is False and safety_ok and rain == "unknown" and controller is True))
    if not (rain_ok and safety_ok):
        return False
    if expect == "rain":
        return rain == "wet"
    if expect == "controller-unsafe":
        return rain == "dry" and controller is False
    return rain == "dry" and controller is True


def saved_matches(expect, live, gate):
    stored = gate["telemetry"]
    if stored is None or any(stored[field] != live[field] for field in ("rain", "controller_safe")):
        return False
    reasons = gate_reasons(gate)
    if expect == "stale-telemetry":
        return reasons == {"telemetry_stale"} and not gate["weather_permitted"]
    if any(code.startswith("telemetry_") for code in reasons):
        return False
    expected_reasons = {
        "ready": set(),
        "rain": {"rain_wet"},
        "controller-unsafe": {"controller_unsafe"},
        "disconnected": {"rain_unknown"} if live["rain"] == "unknown"
        else {"controller_unsafe"} if live["controller_safe"] is False else {"controller_unknown"},
    }
    return expected_reasons[expect] <= reasons and gate["weather_permitted"] == (expect == "ready")


def verify_monitor(readings, before, gate, now):
    issues = []
    if not (readings["api_v1"] and readings["device_id"] and (readings["interface_version"] or 0) >= 3):
        issues.append("monitor_protocol_unverified")
    if readings["connected"] is not True:
        issues.append("monitor_disconnected" if readings["connected"] is False else "monitor_connection_unavailable")
    if readings["issue"] or not fresh(readings["observed_utc"], now):
        issues.append(readings["issue"] or "monitor_timestamp_not_fresh")
    if readings["is_safe"] is not gate["weather_permitted"]:
        issues.append("monitor_gate_disagreement")
    if before["weather_permitted"] != gate["weather_permitted"] or gate_reasons(before) != gate_reasons(gate):
        issues.append("local_gate_changed_during_check")
    if not issues and readings["is_safe"]:
        expires = observatory.timestamp(gate["expires_utc"])
        if observatory.timestamp(readings["observed_utc"]) > expires - observatory.MAX_AGE:
            issues.append("monitor_claims_newer_evidence")
    return issues


def preflight(archive, site_id, *, safety_url, conditions_url, safety_device=0, conditions_device=0,
              expect="ready", monitor_url=None, monitor_device=0, clock=None):
    if expect not in EXPECTATIONS:
        raise ValueError("unknown Alpaca preflight expectation")
    monitor_endpoint = alpaca.origin(monitor_url) if monitor_url is not None else None
    monitor_device = alpaca.device_number(monitor_device)
    sample, evidence, _ = alpaca.read_observation(site_id, safety_url=safety_url, conditions_url=conditions_url,
                                                 safety_device=safety_device, conditions_device=conditions_device,
                                                 clock=clock)
    safety_connected, rain_connected = evidence["controller_connected"], evidence["rain_connected"]
    before = observatory.evaluate(archive, site_id, now=clock() if clock is not None else None)
    readings = monitor_readings(monitor_endpoint, monitor_device) if monitor_endpoint is not None else None
    gate = observatory.evaluate(archive, site_id, now=clock() if clock is not None else None) if readings is not None else before
    checked = observatory.timestamp(gate["checked_utc"])
    safety_ok = (safety_connected is True and not any(issue.startswith("safety_") for issue in evidence["issues"])
                 and fresh(evidence["safety_observed_utc"], checked))
    rain_ok = (rain_connected is True and not any(issue.startswith("rain_") for issue in evidence["issues"])
               and fresh(evidence["rain_observed_utc"], checked))
    observed = expected_inputs(expect, sample, safety_ok, rain_ok, safety_connected, rain_connected)
    stored = saved_matches(expect, sample, gate)
    monitor_issues = verify_monitor(readings, before, gate, checked) if readings is not None else []
    return {
        "schema_version": 1,
        "site_id": site_id,
        "checked_utc": gate["checked_utc"],
        "expected": expect,
        "commissioning_passed": observed and stored and not monitor_issues,
        "checks": {"expected_inputs": observed, "stored_gate": stored,
                   "monitor_agrees": not monitor_issues if readings is not None else None},
        "inputs": {"controller_safe": sample["controller_safe"], "rain": sample["rain"], **evidence},
        "local_gate": gate,
        "monitor": readings | {"issues": monitor_issues} if readings is not None else None,
    }

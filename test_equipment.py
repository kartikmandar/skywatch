import unittest
from datetime import UTC, date, datetime, timedelta

from skywatch_app import equipment, service, sources
from skywatch_app.demo_replay import clear_forecast


NOW = datetime(2026, 11, 27, 20, tzinfo=UTC)
END = NOW + timedelta(hours=10)
CONFIG = {"radar_max_age_minutes": 20}


def frame(minutes_ago=5, **changes):
    return {
        "time": NOW - timedelta(minutes=minutes_ago),
        "coverage_pct": 100, "site_covered": True, "nearest_rain_km": None,
    } | changes


class EquipmentEvidenceTests(unittest.TestCase):
    def evidence(self, radar_data, *, exposure=(NOW, END), mode="bedtime", decision=equipment.LOWER_RISK_CALL):
        return equipment.describe(mode, decision, exposure, NOW, radar_data, CONFIG)

    def test_expiry_uses_scanned_time_and_exposure_end(self):
        radar_data = {"dpc": [frame(12)]}
        evidence = self.evidence(radar_data)
        self.assertEqual(evidence, {
            "status": "known", "exposure_start_utc": NOW.isoformat(), "exposure_end_utc": END.isoformat(),
            "valid_until_utc": (NOW + timedelta(minutes=8)).isoformat(),
            "radar_source": "dpc", "radar_frame_utc": (NOW - timedelta(minutes=12)).isoformat(),
        })
        end = NOW + timedelta(minutes=3)
        self.assertEqual(self.evidence(radar_data, exposure=(NOW, end))["valid_until_utc"], end.isoformat())
        self.assertEqual(self.evidence({"dpc": [frame(20)]})["valid_until_utc"], NOW.isoformat())

    def test_only_latest_fresh_covered_clear_frames_can_support_expiry(self):
        radar_data = {"dpc": [frame(1, coverage_pct=65), frame(2)], "opera": [frame(10, coverage_pct=95)]}
        self.assertEqual(self.evidence(radar_data)["radar_source"], "opera")
        radar_data["dpc"] = [frame(4)]
        self.assertEqual(self.evidence(radar_data)["radar_source"], "dpc")
        radar_data["opera"] = [frame(1, coverage_pct=65, nearest_rain_km=4)]
        self.assertEqual(self.evidence(radar_data)["status"], "unknown")
        radar_data["opera"] = [frame(21, nearest_rain_km=4)]
        self.assertEqual(self.evidence(radar_data)["radar_source"], "dpc")
        for invalid in (frame(21), frame(-1), frame(site_covered=False), frame(coverage_pct=94.9)):
            with self.subTest(frame=invalid):
                self.assertIsNone(self.evidence({"dpc": [invalid]})["valid_until_utc"])

    def test_prior_snapshot_can_be_replayed_and_missing_inputs_stay_unknown(self):
        snapshot = service.json_snapshot({
            "mode": "bedtime", "generated_utc": NOW, "exposure": (NOW, END), "config": CONFIG,
            "data": {"radar": {"opera": [frame()]}},
            "assessment": {"outdoor_call": equipment.LOWER_RISK_CALL},
        })
        expected = self.evidence({"opera": [frame()]})
        self.assertEqual(equipment.from_snapshot(snapshot), expected)
        self.assertEqual(equipment.from_snapshot(snapshot | {"data": {}})["status"], "unknown")
        self.assertEqual(equipment.from_snapshot(snapshot | {"config": {}})["status"], "unknown")
        self.assertEqual(equipment.from_snapshot(snapshot | {"assessment": None})["status"], "unknown")
        self.assertEqual(self.evidence({}, mode="report")["status"], "not_applicable")
        self.assertEqual(self.evidence({}, decision="BRING IT IN BEFORE BED")["status"], "not_applicable")
        self.assertEqual(equipment.from_snapshot(snapshot | {"data": {}, "assessment": {
            "outdoor_call": equipment.LOWER_RISK_CALL, "equipment_evidence": expected,
        }}), expected)

    def test_bedtime_report_archives_evidence_from_qualifying_radar(self):
        config = service.effective_config({}, service.DEFAULTS, explicit=False)
        exposure = (NOW, END)
        night = date(2026, 11, 27)
        data = clear_forecast(exposure, NOW, sources.forecast_models(config)) | {
            "radar": {"dpc": [frame(3, coverage_pct=90)], "opera": [frame(5)]},
            "Sicily bulletin": {"through_date": END.date(), "title": "Bulletin", "url": "https://example.test/"},
            "Etna VONA": {"code": "GREEN", "issued": NOW, "url": "https://example.test/"},
        }
        request = service.ReportRequest("bedtime", "clear", True)
        _, assessment = service.make_report(request, config, night, exposure, NOW, data, {})
        snapshot = service.report_snapshot(request, config, night, exposure, NOW, data, {}, assessment)
        self.assertEqual(snapshot["assessment"]["outdoor_call"], equipment.LOWER_RISK_CALL)
        self.assertEqual(snapshot["assessment"]["equipment_evidence"], self.evidence(data["radar"]))

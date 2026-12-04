import json
import unittest

from skywatch_app import enclosure_rehearsal as rehearsal


class EnclosureRehearsalTests(unittest.TestCase):
    def test_virtual_scenarios_pass_and_report_deterministic_traces(self):
        result = rehearsal.rehearse()
        failures = [
            (case["name"], step) for case in result["scenarios"]
            for step in case["steps"] if not step["passed"]
        ]
        self.assertEqual(failures, [])
        self.assertTrue(result["passed"])
        self.assertIs(result["simulated"], True)
        self.assertEqual(result["schema_version"], 1)
        self.assertEqual(json.loads(json.dumps(result)), rehearsal.rehearse())

    def test_every_close_requires_park_position_stopped_mount_and_safe_interlocks(self):
        for case in rehearsal.rehearse()["scenarios"]:
            for step in case["steps"]:
                commands = step["actual"]["commands"]
                self.assertNotIn("open_roof", commands)
                if "close_roof" not in commands:
                    continue
                with self.subTest(case=case["name"], step=step["reading"]["second"]):
                    reading = step["reading"]
                    self.assertIs(reading["mount_parked"], True)
                    self.assertIs(reading["mount_stopped"], True)
                    self.assertIs(reading["clearance_confirmed"], True)
                    self.assertIs(reading["obstructed"], False)
                    self.assertIs(reading["open_limit"], True)
                    self.assertIs(reading["closed_limit"], False)
                    self.assertLess(reading["interlock_age"], rehearsal.INTERLOCK_MAX_AGE)

    def test_park_timeout_ignores_late_confirmation_and_held_reset(self):
        trace = next(case["steps"] for case in rehearsal.rehearse()["scenarios"]
                     if case["name"] == "park-timeout-and-manual-recovery")
        decisions = [step["actual"] for step in trace]
        self.assertEqual(decisions[2]["commands"], ["stop_mount"])
        self.assertTrue(all(step["state"] == "fault" for step in decisions[2:6]))
        self.assertEqual(decisions[6], {"state": "secured", "reason": "manual-reset", "commands": []})
        self.assertEqual(decisions[7]["commands"], [])

    def test_virtual_time_cannot_rewind(self):
        simulator = rehearsal._Simulator()
        simulator.observe(rehearsal._Reading(1))
        with self.assertRaisesRegex(ValueError, "must advance"):
            simulator.observe(rehearsal._Reading(0))

    def test_virtual_first_scenario_uses_the_supplied_weather_hold(self):
        matching = rehearsal.rehearse(weather_cycle=(True, False, True))["scenarios"][0]
        self.assertTrue(matching["passed"])
        unsafe_mismatch = rehearsal.rehearse(weather_cycle=(True, True, True))["scenarios"][0]
        self.assertFalse(unsafe_mismatch["passed"])
        self.assertEqual(unsafe_mismatch["steps"][1]["actual"]["commands"], [])


if __name__ == "__main__":
    unittest.main()

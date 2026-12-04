import json
import unittest
from dataclasses import replace

from skywatch_app import v3_shutter_rehearsal as rehearsal


_CLOSED = rehearsal._Panel(open_limit=False, closed_limit=True)
_BETWEEN = rehearsal._Panel(open_limit=False, closed_limit=False)
_CLOSE_COMMANDS = {"close_shutter_a", "close_shutter_b"}


class V3ShutterRehearsalTests(unittest.TestCase):
    def test_weather_hold_requires_fresh_all_pose_clearance_without_waiting_for_park(self):
        moving = rehearsal._Reading(0, weather_permit=True, local_rain=True, scope_slewing=True, park_ack=None)
        for heading, park_ack in ((0, None), (137.5, False), (359.9, None)):
            with self.subTest(heading=heading, park_ack=park_ack):
                result = rehearsal._Simulator().observe(replace(moving, heading_deg=heading, park_ack=park_ack))
                self.assertEqual(result.state, "closing_a")
                self.assertIn("close_shutter_a", result.commands)
                self.assertNotIn("close_shutter_b", result.commands)
                self.assertFalse(any("park" in command for command in result.commands))

        for missing in ({"all_pose_clearance": False}, {"all_pose_clearance": None},
                        {"interlock_age": None}, {"interlock_age": 100}):
            with self.subTest(missing=missing):
                result = rehearsal._Simulator().observe(replace(moving, **missing))
                self.assertTrue(_CLOSE_COMMANDS.isdisjoint(result.commands))
                self.assertFalse(result.closure_complete)

    def test_second_shutter_waits_for_a_and_closure_waits_for_both_panels_and_latch(self):
        simulator = rehearsal._Simulator()
        rain = rehearsal._Reading(0, weather_permit=False)
        start = simulator.observe(rain)
        self.assertIn("close_shutter_a", start.commands)
        self.assertNotIn("close_shutter_b", start.commands)

        a_partial = simulator.observe(replace(rain, second=1, shutter_a=_BETWEEN))
        self.assertEqual(a_partial.state, "closing_a")
        self.assertNotIn("close_shutter_b", a_partial.commands)
        self.assertFalse(a_partial.closure_complete)

        a_closed = replace(rain, second=2, shutter_a=_CLOSED)
        start_b = simulator.observe(a_closed)
        self.assertIn("close_shutter_b", start_b.commands)
        self.assertNotIn("close_shutter_a", start_b.commands)
        b_partial = simulator.observe(replace(a_closed, second=3, shutter_b=_BETWEEN))
        self.assertEqual(b_partial.state, "closing_b")
        self.assertFalse(b_partial.closure_complete)

        both_closed = replace(a_closed, second=4, shutter_b=_CLOSED)
        before_latch = simulator.observe(both_closed)
        self.assertEqual(before_latch.state, "confirming_latch")
        self.assertFalse(before_latch.closure_complete)

        after_latch = simulator.observe(replace(both_closed, second=5, latch_confirmed=True))
        self.assertEqual(after_latch.state, "secured")
        self.assertTrue(after_latch.closure_complete)
        self.assertEqual((after_latch.shutter_a_position, after_latch.shutter_b_position), ("closed", "closed"))

    def test_azimuth_fault_at_a_confirmation_emits_stop_before_b_start(self):
        simulator = rehearsal._Simulator()
        rain = rehearsal._Reading(0, weather_permit=False)
        initial = simulator.observe(rain)
        self.assertIn("close_shutter_a", initial.commands)
        self.assertNotIn("stop_azimuth", initial.commands)

        in_travel = simulator.observe(replace(rain, second=1, shutter_a=_BETWEEN))
        self.assertNotIn("close_shutter_b", in_travel.commands)
        transition = simulator.observe(replace(rain, second=2, shutter_a=_CLOSED,
                                               azimuth_moving=True, azimuth_fault=True))
        self.assertEqual(transition.commands, ("stop_azimuth", "close_shutter_b"))
        self.assertFalse(transition.closure_complete)

    def test_obstruction_and_ambiguous_limits_stop_a_moving_shutter_despite_latch_signal(self):
        faults = (
            {"obstructed": True, "shutter_b": _BETWEEN},
            {"shutter_b": rehearsal._Panel(open_limit=None, closed_limit=True)},
            {"shutter_b": rehearsal._Panel(open_limit=True, closed_limit=True)},
            {"shutter_b": replace(_CLOSED, age=100)},
        )
        for fault in faults:
            with self.subTest(fault=fault):
                simulator = rehearsal._Simulator()
                rain = rehearsal._Reading(0, weather_permit=False)
                simulator.observe(rain)
                a_closed = replace(rain, second=1, shutter_a=_CLOSED)
                self.assertIn("close_shutter_b", simulator.observe(a_closed).commands)
                stopped = simulator.observe(replace(a_closed, second=2, latch_confirmed=True, **fault))
                self.assertEqual(stopped.state, "fault")
                self.assertIn("stop_shutter_b", stopped.commands)
                self.assertFalse(stopped.closure_complete)

    def test_held_reset_during_fault_needs_a_new_edge_after_return_to_safe_conditions(self):
        simulator = rehearsal._Simulator()
        rain = rehearsal._Reading(0, weather_permit=False)
        simulator.observe(rain)
        blocked = replace(rain, second=1, obstructed=True, shutter_a=_BETWEEN, manual_reset=True)
        self.assertEqual(simulator.observe(blocked).state, "fault")

        restored = rehearsal._Reading(2, shutter_a=_CLOSED, shutter_b=_CLOSED,
                                      latch_confirmed=True, manual_reset=True)
        held_reset = simulator.observe(restored)
        self.assertEqual(held_reset.state, "fault")
        self.assertFalse(held_reset.commands)
        self.assertEqual(simulator.observe(replace(restored, second=3, manual_reset=False)).state, "fault")

        fresh_reset = simulator.observe(replace(restored, second=4))
        self.assertEqual(fresh_reset.state, "secured")
        self.assertTrue(fresh_reset.closure_complete)
        self.assertFalse(fresh_reset.commands)

    def test_lost_link_defers_shutter_stop_until_control_returns_without_restarting(self):
        simulator = rehearsal._Simulator()
        rain = rehearsal._Reading(0, weather_permit=False)
        self.assertIn("close_shutter_a", simulator.observe(rain).commands)
        lost = replace(rain, second=1, shutter_a=_BETWEEN, rotary_link=None, manual_reset=True)
        left_unconfirmed = simulator.observe(lost)
        self.assertEqual(left_unconfirmed.commands, ())
        still_lost = simulator.observe(replace(lost, second=2))
        self.assertEqual(still_lost.commands, ())

        restored = replace(lost, second=3, weather_permit=True, rotary_link=True)
        stopped = simulator.observe(restored)
        self.assertEqual(stopped.commands, ("stop_shutter_a",))
        held_reset = simulator.observe(replace(restored, second=4))
        self.assertEqual(held_reset.commands, ())
        for result in (left_unconfirmed, still_lost, stopped, held_reset):
            self.assertEqual(result.state, "fault")
            self.assertEqual(result.shutter_a_position, "between")
            self.assertEqual(result.shutter_b_position, "open")
            self.assertFalse(result.closure_complete)

    def test_confirmed_link_loss_uses_qualified_reserve_with_a_live_rotary_supply(self):
        available = rehearsal._Reading(0, rotary_link=False, main_power=False, rotary_power=True,
                                       reserve_available=True, reserve_qualified=True)
        simulator = rehearsal._Simulator()
        result = simulator.observe(available)
        self.assertIn("close_shutter_a", result.commands)
        self.assertNotIn("close_shutter_b", result.commands)
        self.assertFalse(result.closure_complete)
        self.assertEqual((result.power_source, result.control_path), ("reserve", "rotating-local"))

        a_closed = replace(available, second=1, shutter_a=_CLOSED)
        self.assertIn("close_shutter_b", simulator.observe(a_closed).commands)
        secured = simulator.observe(replace(a_closed, second=2, shutter_b=_CLOSED, latch_confirmed=True))
        self.assertEqual(secured.state, "secured")
        self.assertTrue(secured.closure_complete)

        for failure in ({"reserve_available": False}, {"reserve_qualified": False}, {"rotary_power": False},
                        {"rotary_link": None, "weather_permit": False}):
            with self.subTest(failure=failure):
                result = rehearsal._Simulator().observe(replace(available, **failure))
                self.assertEqual(result.state, "fault")
                self.assertTrue(_CLOSE_COMMANDS.isdisjoint(result.commands))
                self.assertFalse(result.closure_complete)

    def test_rehearsal_report_is_deterministic_json(self):
        report = rehearsal.rehearse()
        self.assertIs(report["simulated"], True)
        self.assertTrue(report["passed"])
        self.assertTrue(report["scenarios"])
        self.assertEqual(json.loads(json.dumps(report)), report)
        self.assertEqual(json.dumps(rehearsal.rehearse()), json.dumps(report))

    def test_missing_supplied_weather_hold_fails_the_main_rain_scenario(self):
        report = rehearsal.rehearse(weather_cycle=(True, True, True))
        main_rain = next(case for case in report["scenarios"] if case["name"] == "rain-mid-slew")
        closure_trigger = next(step for step in main_rain["steps"]
                               if "close_shutter_a" in step["expected"]["commands"])
        self.assertIs(closure_trigger["reading"]["local_rain"], False)
        self.assertTrue(_CLOSE_COMMANDS.isdisjoint(closure_trigger["actual"]["commands"]))
        self.assertFalse(closure_trigger["passed"])
        self.assertFalse(main_rain["passed"])
        self.assertFalse(report["passed"])


if __name__ == "__main__":
    unittest.main()

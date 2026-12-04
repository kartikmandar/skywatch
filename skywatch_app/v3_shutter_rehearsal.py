"""Rehearse fictional V3 twin-shutter signals with virtual time and commands."""

from dataclasses import asdict, dataclass


# Fixture timings only. Hardware timings and overlap order need bench qualification.
SHUTTER_TIMEOUT = 12
LATCH_TIMEOUT = 5
MAX_SAMPLE_AGE = 3


def _fresh(age):
    return type(age) is int and 0 <= age < MAX_SAMPLE_AGE


@dataclass(frozen=True)
class _Panel:
    open_limit: bool | None = True
    closed_limit: bool | None = False
    age: int | None = 0
    jammed: bool | None = False

    @property
    def position(self):
        if not _fresh(self.age):
            return "stale"
        if self.open_limit is None or self.closed_limit is None:
            return "unknown"
        if self.open_limit and self.closed_limit:
            return "contradictory"
        if self.open_limit:
            return "open"
        return "closed" if self.closed_limit else "between"

    def blocker(self, label):
        if self.position in ("stale", "unknown", "contradictory"):
            return f"shutter-{label}-limits-{self.position}"
        if self.jammed is True:
            return f"shutter-{label}-jammed"
        if self.jammed is None:
            return f"shutter-{label}-jam-signal-unknown"
        return None


@dataclass(frozen=True)
class _Reading:
    second: int
    weather_permit: bool | None = True
    local_rain: bool | None = False
    all_pose_clearance: bool | None = True
    obstructed: bool | None = False
    interlock_age: int | None = 0
    heading_deg: int | None = 137
    scope_slewing: bool | None = True
    park_ack: bool | None = None
    azimuth_moving: bool | None = False
    azimuth_fault: bool | None = False
    rotary_link: bool | None = True
    main_power: bool | None = True
    reserve_available: bool | None = True
    reserve_qualified: bool | None = True
    rotary_power: bool | None = True
    shutter_a: _Panel = _Panel()
    shutter_b: _Panel = _Panel()
    latch_confirmed: bool | None = False
    manual_reset: bool = False

    @property
    def power_source(self):
        if self.rotary_power is not True:
            return None
        if self.main_power is True:
            return "main"
        if self.main_power is False and self.reserve_available is True and self.reserve_qualified is True:
            return "reserve"
        return None

    @property
    def control_path(self):
        if self.rotary_link is True:
            return "stationary"
        if self.rotary_link is False:
            return "rotating-local"
        return None

    @property
    def close_requested(self):
        return (self.weather_permit is not True or self.local_rain is not False
                or self.rotary_link is not True or self.main_power is not True
                or self.rotary_power is not True or self.azimuth_fault is not False
                or self.heading_deg is None)

    @property
    def closure_sensed(self):
        return (self.shutter_a.position == self.shutter_b.position == "closed"
                and self.latch_confirmed is True)

    def blocker(self):
        if self.rotary_power is not True:
            return "rotary-power-unavailable"
        if self.main_power is None:
            return "main-power-unknown"
        if self.power_source is None:
            return "reserve-unavailable" if self.reserve_available is not True else "reserve-unqualified"
        if self.control_path is None:
            return "rotary-link-unknown"
        if not _fresh(self.interlock_age):
            return "stale-interlocks"
        if self.all_pose_clearance is not True:
            return "all-pose-clearance-unconfirmed"
        if self.obstructed is not False:
            return "obstructed" if self.obstructed is True else "obstruction-unknown"
        return self.shutter_a.blocker("a") or self.shutter_b.blocker("b")


@dataclass(frozen=True)
class _Decision:
    state: str
    commands: tuple[str, ...]
    reason: str | None
    shutter_a_position: str
    shutter_b_position: str
    power_source: str | None
    control_path: str | None
    closure_complete: bool
    pending_stops: tuple[str, ...]

    def report(self):
        return asdict(self) | {"commands": list(self.commands), "pending_stops": list(self.pending_stops)}


class _Simulator:
    """Track only a simulated open session and its one-way closure."""

    def __init__(self):
        self.phase = "observing"
        self.started = None
        self.fault = None
        self.last_second = -1
        self.last_reset = False
        self.azimuth_stop_requested = False
        self.pending_stops = ()

    def _decision(self, reading, *commands, reason=None):
        return _Decision(self.phase, commands, reason, reading.shutter_a.position, reading.shutter_b.position,
                         reading.power_source, reading.control_path, self.phase == "secured", self.pending_stops)

    def _stop_azimuth(self, reading):
        azimuth_needs_stop = (reading.azimuth_moving is not False or reading.azimuth_fault is not False
                              or reading.heading_deg is None)
        if not azimuth_needs_stop or reading.main_power is not True:
            self.azimuth_stop_requested = False
            return ()
        if self.azimuth_stop_requested:
            return ()
        self.azimuth_stop_requested = True
        return ("stop_azimuth",)

    def _latch(self, reading, reason, *commands, stops=None):
        if stops is None:
            stops = {"closing_a": ("stop_shutter_a",), "closing_b": ("stop_shutter_b",)}.get(self.phase, ())
        self.phase = "fault"
        self.fault = reason
        if reading.power_source is None or reading.control_path is None:
            self.pending_stops = stops
            stops = ()
        return self._decision(reading, *stops, *commands, reason=reason)

    def _begin(self, reading, shutter, *commands):
        self.phase = f"closing_{shutter}"
        self.started = reading.second
        return self._decision(reading, *commands, f"close_shutter_{shutter}")

    def _observe_travel(self, reading, *commands):
        first = reading.shutter_a.position
        second = reading.shutter_b.position
        if self.phase == "closing_a":
            if second != "open":
                return self._latch(reading, "shutter-b-moved-out-of-order", *commands,
                                   stops=("stop_shutter_a", "stop_shutter_b"))
            if reading.second - self.started >= SHUTTER_TIMEOUT:
                return self._latch(reading, "shutter-a-timeout", *commands)
            if first == "closed":
                return self._begin(reading, "b", *commands)
            return self._decision(reading, *commands)

        if first != "closed":
            return self._latch(reading, "shutter-a-closed-lost", *commands)
        if reading.second - self.started >= SHUTTER_TIMEOUT:
            return self._latch(reading, "shutter-b-timeout", *commands)
        if second == "closed":
            self.phase = "secured" if reading.closure_sensed else "confirming_latch"
            self.started = reading.second
        return self._decision(reading, *commands)

    def observe(self, reading):
        if type(reading.second) is not int or reading.second <= self.last_second:
            raise ValueError("virtual observations must advance in whole seconds")
        self.last_second = reading.second
        reset_requested = reading.manual_reset and not self.last_reset
        self.last_reset = reading.manual_reset
        blocker = reading.blocker()

        if self.phase == "fault":
            if self.pending_stops:
                # Restoration permits a stop request. Physical closure still needs independent evidence.
                if reading.power_source is not None and reading.control_path is not None:
                    stops, self.pending_stops = self.pending_stops, ()
                    return self._decision(reading, *stops, reason=self.fault)
                return self._decision(reading, reason=self.fault)
            if (reset_requested and blocker is None and reading.closure_sensed
                    and not reading.close_requested and reading.azimuth_moving is False):
                self.phase = "secured"
                self.fault = None
                return self._decision(reading, reason="manual-reset")
            return self._decision(reading, reason=self.fault)

        traveling = self.phase in ("closing_a", "closing_b")
        azimuth_stop = self._stop_azimuth(reading) if traveling else ()
        if blocker:
            commands = ("hold_imaging", *self._stop_azimuth(reading)) if self.phase == "observing" else azimuth_stop
            return self._latch(reading, blocker, *commands)

        if self.phase == "observing":
            if reading.shutter_a.position != "open" or reading.shutter_b.position != "open":
                return self._latch(reading, "open-position-unconfirmed", "hold_imaging", *self._stop_azimuth(reading))
            if reading.close_requested:
                # A-before-B is a fixture assumption for a possible overlapping seam.
                return self._begin(reading, "a", "hold_imaging", *self._stop_azimuth(reading))
            return self._decision(reading)

        if traveling:
            return self._observe_travel(reading, *azimuth_stop)

        if self.phase == "confirming_latch":
            if reading.shutter_a.position != "closed" or reading.shutter_b.position != "closed":
                return self._latch(reading, "closed-position-lost")
            if reading.second - self.started >= LATCH_TIMEOUT:
                return self._latch(reading, "latch-unconfirmed")
            if reading.closure_sensed:
                self.phase = "secured"
            return self._decision(reading)

        if not reading.closure_sensed:
            return self._latch(reading, "secured-position-lost")
        return self._decision(reading)


def _step(second, state, commands=(), reason=None, *, positions=("open", "open"),
          power="main", control="stationary", pending_stops=(), **inputs):
    decision = _Decision(state, commands, reason, *positions, power, control, state == "secured", pending_stops)
    return _Reading(second, **inputs), decision


_IN_TRAVEL = _Panel(open_limit=False)
_CLOSED = _Panel(open_limit=False, closed_limit=True)
_BOTH_CLOSED = {"shutter_a": _CLOSED, "shutter_b": _CLOSED}
_SEALED = _BOTH_CLOSED | {"latch_confirmed": True}
_RAIN = _step(1, "closing_a", ("hold_imaging", "close_shutter_a"), weather_permit=False)
_A_CONFIRMED = _step(2, "closing_b", ("close_shutter_b",), positions=("closed", "open"), shutter_a=_CLOSED)
_B_JAMMED = _Panel(open_limit=False, jammed=True)


def _scenarios(weather_cycle):
    ready, rain, recovered = weather_cycle
    yield "rain-mid-slew", (
        _step(0, "observing", weather_permit=ready),
        _step(1, "closing_a", ("hold_imaging", "close_shutter_a"), weather_permit=rain),
        _step(2, "closing_a", positions=("between", "open"), weather_permit=rain, shutter_a=_IN_TRAVEL),
        _step(3, "closing_b", ("close_shutter_b",), positions=("closed", "open"),
              weather_permit=rain, shutter_a=_CLOSED),
        _step(4, "closing_b", positions=("closed", "between"), weather_permit=rain,
              shutter_a=_CLOSED, shutter_b=_IN_TRAVEL),
        _step(5, "confirming_latch", positions=("closed", "closed"), weather_permit=rain, **_BOTH_CLOSED),
        _step(6, "secured", positions=("closed", "closed"), weather_permit=rain, **_SEALED),
        _step(7, "secured", positions=("closed", "closed"), weather_permit=recovered, **_SEALED),
    )
    yield "local-rain-overrides-permit", (
        _step(0, "observing", azimuth_moving=True),
        _step(1, "closing_a", ("hold_imaging", "stop_azimuth", "close_shutter_a"),
              local_rain=True, azimuth_moving=True),
        _step(2, "closing_b", ("close_shutter_b",), positions=("closed", "open"), local_rain=True, shutter_a=_CLOSED),
        _step(3, "secured", positions=("closed", "closed"), local_rain=True, **_SEALED),
    )
    yield "azimuth-stall-without-heading-reference", (
        _step(0, "observing", azimuth_moving=True),
        _step(1, "closing_a", ("hold_imaging", "stop_azimuth", "close_shutter_a"),
              azimuth_fault=True, heading_deg=None, park_ack=False),
        _step(2, "closing_b", ("close_shutter_b",), positions=("closed", "open"),
              azimuth_fault=True, heading_deg=None, park_ack=False, shutter_a=_CLOSED),
        _step(3, "secured", positions=("closed", "closed"),
              azimuth_fault=True, heading_deg=None, park_ack=False, **_SEALED),
    )

    for name, changes, power, control in (
        ("confirmed-rotary-link-loss-uses-local-control", {"rotary_link": False}, "main", "rotating-local"),
        ("main-loss-uses-qualified-reserve", {"main_power": False}, "reserve", "stationary"),
        ("link-and-main-loss-use-local-reserve", {"rotary_link": False, "main_power": False},
         "reserve", "rotating-local"),
    ):
        yield name, (
            _step(0, "observing"),
            _step(1, "closing_a", ("hold_imaging", "close_shutter_a"), power=power, control=control, **changes),
            _step(2, "closing_b", ("close_shutter_b",), positions=("closed", "open"),
                  power=power, control=control, shutter_a=_CLOSED, **changes),
            _step(3, "secured", positions=("closed", "closed"), power=power, control=control, **_SEALED, **changes),
            _step(4, "secured", positions=("closed", "closed"), **_SEALED),
        )

    for reason, changes, positions, power, control in (
        ("reserve-unavailable", {"main_power": False, "reserve_available": False}, ("open", "open"),
         None, "stationary"),
        ("reserve-unqualified", {"main_power": False, "reserve_qualified": None}, ("open", "open"),
         None, "stationary"),
        ("rotary-power-unavailable", {"rotary_power": False, "rotary_link": False}, ("open", "open"),
         None, "rotating-local"),
        ("rotary-link-unknown", {"rotary_link": None}, ("open", "open"), "main", None),
        ("all-pose-clearance-unconfirmed", {"all_pose_clearance": None, "park_ack": True},
         ("open", "open"), "main", "stationary"),
        ("stale-interlocks", {"interlock_age": MAX_SAMPLE_AGE}, ("open", "open"), "main", "stationary"),
        ("obstructed", {"obstructed": True}, ("open", "open"), "main", "stationary"),
        ("obstruction-unknown", {"obstructed": None}, ("open", "open"), "main", "stationary"),
        ("shutter-b-limits-unknown", {"shutter_b": _Panel(closed_limit=None)},
         ("open", "unknown"), "main", "stationary"),
        ("shutter-a-limits-contradictory", {"shutter_a": _Panel(closed_limit=True)},
         ("contradictory", "open"), "main", "stationary"),
    ):
        yield f"close-blocked-{reason}", (
            _step(0, "observing"),
            _step(1, "fault", ("hold_imaging",), reason, positions=positions, power=power, control=control,
                  weather_permit=False, **changes),
        )

    yield "first-closure-not-fresh", (
        _RAIN,
        _step(2, "fault", ("stop_shutter_a",), "shutter-a-limits-stale", positions=("stale", "open"),
              shutter_a=_Panel(open_limit=False, closed_limit=True, age=MAX_SAMPLE_AGE)),
    )
    yield "second-shutter-moves-out-of-order", (
        _RAIN,
        _step(2, "fault", ("stop_shutter_a", "stop_shutter_b"), "shutter-b-moved-out-of-order",
              positions=("between", "between"), shutter_a=_IN_TRAVEL, shutter_b=_IN_TRAVEL),
    )
    yield "first-closed-confirmation-lost", (
        _RAIN,
        _A_CONFIRMED,
        _step(3, "fault", ("stop_shutter_b",), "shutter-a-closed-lost", positions=("between", "between"),
              shutter_a=_IN_TRAVEL, shutter_b=_IN_TRAVEL),
    )
    yield "obstruction-during-second-travel", (
        _RAIN,
        _A_CONFIRMED,
        _step(3, "fault", ("stop_shutter_b",), "obstructed", positions=("closed", "between"),
              shutter_a=_CLOSED, shutter_b=_IN_TRAVEL, obstructed=True),
    )
    yield "azimuth-fault-at-shutter-handoff", (
        _RAIN,
        _step(2, "closing_a", positions=("between", "open"), shutter_a=_IN_TRAVEL),
        _step(3, "closing_b", ("stop_azimuth", "close_shutter_b"), positions=("closed", "open"),
              shutter_a=_CLOSED, azimuth_fault=True, azimuth_moving=True),
        _step(4, "closing_b", positions=("closed", "between"),
              shutter_a=_CLOSED, shutter_b=_IN_TRAVEL, azimuth_fault=True, azimuth_moving=True),
        _step(5, "secured", positions=("closed", "closed"), azimuth_fault=True, **_SEALED),
    )
    yield "rotary-power-lost-mid-travel", (
        _RAIN,
        _A_CONFIRMED,
        _step(3, "fault", reason="rotary-power-unavailable", positions=("closed", "between"), power=None,
              pending_stops=("stop_shutter_b",), shutter_a=_CLOSED, shutter_b=_IN_TRAVEL, rotary_power=False),
    )
    yield "unknown-rotary-link-stops-on-restoration", (
        _RAIN,
        _A_CONFIRMED,
        _step(3, "fault", reason="rotary-link-unknown", positions=("closed", "between"), control=None,
              pending_stops=("stop_shutter_b",), shutter_a=_CLOSED, shutter_b=_IN_TRAVEL, rotary_link=None),
        _step(4, "fault", reason="rotary-link-unknown", positions=("closed", "closed"), control=None,
              pending_stops=("stop_shutter_b",), rotary_link=None, **_SEALED),
        _step(5, "fault", ("stop_shutter_b",), "rotary-link-unknown", positions=("closed", "closed"),
              manual_reset=True, **_SEALED),
        _step(6, "fault", reason="rotary-link-unknown", positions=("closed", "closed"), manual_reset=True, **_SEALED),
        _step(7, "fault", reason="rotary-link-unknown", positions=("closed", "closed"), **_SEALED),
        _step(8, "secured", reason="manual-reset", positions=("closed", "closed"), manual_reset=True, **_SEALED),
    )
    yield "shutter-a-timeout-rejects-late-closure", (
        _RAIN,
        _step(1 + SHUTTER_TIMEOUT, "fault", ("stop_shutter_a",), "shutter-a-timeout",
              positions=("closed", "open"), shutter_a=_CLOSED),
    )
    yield "shutter-b-timeout-rejects-late-closure", (
        _RAIN,
        _A_CONFIRMED,
        _step(2 + SHUTTER_TIMEOUT, "fault", ("stop_shutter_b",), "shutter-b-timeout",
              positions=("closed", "closed"), **_SEALED),
    )
    yield "closed-limits-without-latch", (
        _RAIN,
        _A_CONFIRMED,
        _step(3, "confirming_latch", positions=("closed", "closed"), **_BOTH_CLOSED),
        _step(3 + LATCH_TIMEOUT, "fault", reason="latch-unconfirmed", positions=("closed", "closed"), **_BOTH_CLOSED),
    )
    yield "jam-latches-until-fresh-manual-reset", (
        _RAIN,
        _A_CONFIRMED,
        _step(3, "fault", ("stop_shutter_b",), "shutter-b-jammed", positions=("closed", "between"),
              shutter_a=_CLOSED, shutter_b=_B_JAMMED),
        _step(4, "fault", reason="shutter-b-jammed", positions=("closed", "between"),
              shutter_a=_CLOSED, shutter_b=_IN_TRAVEL, manual_reset=True),
        _step(5, "fault", reason="shutter-b-jammed", positions=("closed", "closed"), manual_reset=True, **_SEALED),
        _step(6, "fault", reason="shutter-b-jammed", positions=("closed", "closed"), **_SEALED),
        _step(7, "fault", reason="shutter-b-jammed", positions=("closed", "closed"),
              interlock_age=MAX_SAMPLE_AGE, manual_reset=True, **_SEALED),
        _step(8, "fault", reason="shutter-b-jammed", positions=("closed", "closed"), **_SEALED),
        _step(9, "secured", reason="manual-reset", positions=("closed", "closed"), manual_reset=True, **_SEALED),
        _step(10, "secured", positions=("closed", "closed"), **_SEALED),
    )


def rehearse(*, weather_cycle=(True, None, True)):
    """Return expected and observed twin-shutter decisions for virtual scenarios."""
    scenarios = []
    for name, trajectory in _scenarios(weather_cycle):
        simulator = _Simulator()
        steps = []
        for reading, expected in trajectory:
            actual = simulator.observe(reading)
            steps.append({"reading": asdict(reading), "expected": expected.report(),
                          "actual": actual.report(), "passed": actual == expected})
        scenarios.append({"name": name, "passed": all(step["passed"] for step in steps), "steps": steps})
    return {"schema_version": 1, "simulated": True, "enclosure": "v3-twin-shutter",
            "passed": all(case["passed"] for case in scenarios), "scenarios": scenarios}

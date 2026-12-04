"""Rehearse enclosure interlocks using fictional readings and virtual time."""

from dataclasses import asdict, dataclass


# These are fixture timings. The real controller has its own measured deadlines.
PARK_TIMEOUT = 30
CLOSE_TIMEOUT = 20
INTERLOCK_MAX_AGE = 3


@dataclass(frozen=True)
class _Reading:
    second: int
    weather_permit: bool | None = True
    mount_parked: bool | None = False
    mount_stopped: bool | None = False
    clearance_confirmed: bool | None = True
    obstructed: bool | None = False
    open_limit: bool | None = True
    closed_limit: bool | None = False
    interlock_age: int | None = 0
    manual_reset: bool = False

    @property
    def park_confirmed(self):
        return self.mount_parked is True and self.mount_stopped is True

    @property
    def fresh_interlocks(self):
        return type(self.interlock_age) is int and 0 <= self.interlock_age < INTERLOCK_MAX_AGE

    @property
    def roof_position(self):
        if self.open_limit is None or self.closed_limit is None:
            return "roof-limits-unknown"
        if self.open_limit and self.closed_limit:
            return "roof-limits-contradictory"
        if self.open_limit:
            return "open"
        if self.closed_limit:
            return "closed"
        return "between"

    def close_blocker(self):
        if not self.park_confirmed:
            return "park-unconfirmed"
        if self.clearance_confirmed is not True:
            return "clearance-unconfirmed"
        if self.obstructed is not False:
            return "obstructed" if self.obstructed is True else "obstruction-unknown"
        if self.roof_position.startswith("roof-limits-"):
            return self.roof_position
        return None


@dataclass(frozen=True)
class _Decision:
    state: str
    commands: tuple[str, ...] = ()
    reason: str | None = None

    def report(self):
        return asdict(self) | {"commands": list(self.commands)}


class _Simulator:
    """Keep the rehearsal state in memory and emit virtual command names."""

    def __init__(self):
        self.phase = "observing"
        self.started = None
        self.fault = None
        self.last_second = -1
        self.last_reset = False

    def _latch(self, reason, *commands):
        self.phase = "fault"
        self.fault = reason
        return _Decision(self.phase, commands, reason)

    def _begin_close(self, reading, *commands):
        blocker = reading.close_blocker()
        if blocker:
            return self._latch(blocker, *commands)
        self.phase = "closing"
        self.started = reading.second
        return _Decision(self.phase, (*commands, "close_roof"))

    def observe(self, reading):
        if type(reading.second) is not int or reading.second <= self.last_second:
            raise ValueError("virtual observations must advance in whole seconds")
        self.last_second = reading.second
        reset_requested = reading.manual_reset and not self.last_reset
        self.last_reset = reading.manual_reset
        roof = reading.roof_position

        if self.phase == "fault":
            if (reset_requested and reading.weather_permit is True and reading.fresh_interlocks
                    and roof == "closed" and reading.close_blocker() is None):
                self.phase = "secured"
                self.fault = None
                return _Decision(self.phase, reason="manual-reset")
            return _Decision(self.phase, reason=self.fault)

        if not reading.fresh_interlocks:
            stops = {"observing": ("hold_imaging",), "parking": ("stop_mount",), "closing": ("stop_roof",)}
            return self._latch("stale-interlocks", *stops.get(self.phase, ()))

        if self.phase == "secured":
            if roof != "closed" or not reading.park_confirmed:
                return self._latch("secured-position-lost")
            return _Decision(self.phase)

        if self.phase == "closing":
            blocker = reading.close_blocker()
            if blocker:
                return self._latch(blocker, "stop_roof")
            if reading.second - self.started >= CLOSE_TIMEOUT:
                return self._latch("close-timeout", "stop_roof")
            if roof == "closed":
                self.phase = "secured"
            return _Decision(self.phase)

        if roof != "open":
            reason = roof if roof.startswith("roof-limits-") else "roof-not-open"
            return self._latch(reason, "stop_mount" if self.phase == "parking" else "hold_imaging")

        if self.phase == "parking":
            if reading.second - self.started >= PARK_TIMEOUT:
                return self._latch("park-timeout", "stop_mount")
            if reading.park_confirmed:
                return self._begin_close(reading)
            return _Decision(self.phase)

        if reading.weather_permit is True:
            return _Decision(self.phase)
        if reading.park_confirmed:
            return self._begin_close(reading, "hold_imaging")
        self.phase = "parking"
        self.started = reading.second
        return _Decision(self.phase, ("hold_imaging", "park_mount"))


def _step(second, state, commands=(), reason=None, **inputs):
    return _Reading(second, **inputs), _Decision(state, commands, reason)


_PARKED = {"mount_parked": True, "mount_stopped": True}
_BETWEEN = _PARKED | {"open_limit": False}
_CLOSED = _BETWEEN | {"closed_limit": True}
_HOLD = _step(1, "parking", ("hold_imaging", "park_mount"), weather_permit=False)
_CLOSE = _step(2, "closing", ("close_roof",), **_PARKED)
_CLOSURE_BLOCKERS = (
    ("clearance-unconfirmed", {"clearance_confirmed": None}),
    ("obstructed", {"obstructed": True}),
    ("obstruction-unknown", {"obstructed": None}),
    ("roof-limits-unknown", {"closed_limit": None}),
    ("roof-limits-contradictory", {"closed_limit": True}),
    ("stale-interlocks", {"interlock_age": INTERLOCK_MAX_AGE}),
)


def _scenarios(weather_cycle):
    ready, hold, recovered = weather_cycle
    yield "weather-hold-parks-before-close", (
        _step(0, "observing", weather_permit=ready),
        _step(1, "parking", ("hold_imaging", "park_mount"), weather_permit=hold),
        _step(2, "parking", weather_permit=hold, mount_parked=True, mount_stopped=False),
        _step(3, "parking", weather_permit=hold, mount_parked=None, mount_stopped=True),
        _step(4, "closing", ("close_roof",), weather_permit=hold, **_PARKED),
        _step(5, "closing", weather_permit=hold, **_BETWEEN),
        _step(6, "secured", weather_permit=hold, **_CLOSED),
        _step(7, "secured", weather_permit=recovered, **_CLOSED),
    )
    yield "already-parked-skips-parking", (
        _step(1, "closing", ("hold_imaging", "close_roof"), weather_permit=False, **_PARKED),
        _step(2, "secured", **_CLOSED),
    )
    yield "park-timeout-and-manual-recovery", (
        _HOLD,
        _step(PARK_TIMEOUT, "parking"),
        _step(1 + PARK_TIMEOUT, "fault", ("stop_mount",), "park-timeout", **_PARKED),
        _step(32, "fault", reason="park-timeout", manual_reset=True, **_PARKED),
        _step(33, "fault", reason="park-timeout", manual_reset=True, **_CLOSED),
        _step(34, "fault", reason="park-timeout", **_CLOSED),
        _step(35, "secured", reason="manual-reset", manual_reset=True, **_CLOSED),
        _step(36, "secured", **_CLOSED),
    )
    yield "roof-timeout-latches", (
        _HOLD,
        _CLOSE,
        _step(1 + CLOSE_TIMEOUT, "closing", **_BETWEEN),
        _step(2 + CLOSE_TIMEOUT, "fault", ("stop_roof",), "close-timeout", **_CLOSED),
        _step(3 + CLOSE_TIMEOUT, "fault", reason="close-timeout", **_CLOSED),
    )
    yield "roof-position-changed-during-park", (
        _HOLD,
        _step(2, "fault", ("stop_mount",), "roof-not-open", **_BETWEEN),
    )

    for reason, changes in _CLOSURE_BLOCKERS:
        # When positions are invalid during parking, stop the pending mount motion.
        commands = ("stop_mount",) if reason.startswith(("roof-limits-", "stale-")) else ()
        yield f"close-blocked-{reason}", (
            _HOLD,
            _step(2, "fault", commands, reason, **(_PARKED | changes)),
        )
    for reason, changes in _CLOSURE_BLOCKERS + (("park-unconfirmed", {"mount_stopped": False}),):
        yield f"closure-stopped-{reason}", (
            _HOLD,
            _CLOSE,
            _step(3, "closing", **_BETWEEN),
            _step(4, "fault", ("stop_roof",), reason, **(_PARKED | changes)),
        )


def rehearse(*, weather_cycle=(True, None, True)):
    """Return a self-contained audit of expected and observed virtual actions."""
    scenarios = []
    for name, trajectory in _scenarios(weather_cycle):
        simulator = _Simulator()
        steps = []
        for reading, expected in trajectory:
            actual = simulator.observe(reading)
            steps.append({"reading": asdict(reading), "expected": expected.report(),
                          "actual": actual.report(), "passed": actual == expected})
        scenarios.append({"name": name, "passed": all(step["passed"] for step in steps), "steps": steps})
    return {"schema_version": 1, "simulated": True, "passed": all(case["passed"] for case in scenarios),
            "scenarios": scenarios}

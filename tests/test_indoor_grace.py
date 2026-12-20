"""Tests for transient indoor-sensor dropout grace and learner step cadence."""

from __future__ import annotations

import ast
import logging
import math
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace


def _load_indoor_grace_harness():
    path = Path(__file__).parents[1] / "custom_components/truetemp/coordinator.py"
    tree = ast.parse(path.read_text())
    coord_cls = next(
        n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "TrueTempCoordinator"
    )
    top_names = {
        "LEARNER_STEP_TOLERANCE",
        "INDOOR_SENSOR_UNAVAILABLE_GRACE_SECONDS",
        "_entry_value",
        "_state_is_usable",
        "_as_float",
        "_aggregate_indoor_temps_c",
    }
    cls_names = {
        "_cancel_indoor_grace_timer",
        "_schedule_indoor_grace_timer",
        "_async_indoor_grace_expired",
        "record_indoor_state_change",
        "_read_indoor_temp_c",
        "_due_for_learner_step",
        "_pause_indoor_ready",
    }

    clock = {"mono": 1000.0, "utc": datetime(2026, 12, 17, 12, 0, 0, tzinfo=timezone.utc)}
    timers: list[tuple[float, object, list[bool]]] = []

    def fake_call_later(_hass, delay, cb):
        cancelled = [False]
        timers.append((delay, cb, cancelled))

        def unsub():
            cancelled[0] = True

        return unsub

    namespace = {
        "logging": logging,
        "math": math,
        "timedelta": timedelta,
        "time": SimpleNamespace(monotonic=lambda: clock["mono"]),
        "dt_util": SimpleNamespace(utcnow=lambda: clock["utc"]),
        "async_call_later": fake_call_later,
        "STATE_UNAVAILABLE": "unavailable",
        "STATE_UNKNOWN": "unknown",
        "UnitOfTemperature": SimpleNamespace(CELSIUS="°C"),
        "TemperatureConverter": SimpleNamespace(convert=lambda v, _u1, _u2: v),
        "CONF_INDOOR_TEMP_SENSOR": "indoor_temp_sensor",
        "CONF_INDOOR_TEMP_SENSORS_EXTRA": "indoor_temp_sensors_extra",
        "CONF_INDOOR_AGGREGATION": "indoor_aggregation",
        "DEFAULT_INDOOR_AGGREGATION": "average",
        "CONF_INDOOR_SENSOR_MAX_AGE_HOURS": "indoor_sensor_max_age_hours",
        "DEFAULT_INDOOR_SENSOR_MAX_AGE_HOURS": 6.0,
        "LEARNER_STEP_SECONDS": 900.0,
        "_aggregate_indoor_temps_c": lambda vals, mode: (
            max(vals) if mode == "highest" else sum(vals) / len(vals)
        ),
    }

    stmts = ast.parse("from __future__ import annotations").body
    for node in tree.body:
        if isinstance(node, ast.Assign):
            targets = [t.id for t in node.targets if isinstance(t, ast.Name)]
            if any(t in top_names for t in targets):
                stmts.append(node)
        elif isinstance(node, ast.FunctionDef) and node.name in top_names:
            stmts.append(node)
    for node in coord_cls.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name in cls_names:
            stmts.append(node)

    exec(compile(ast.Module(body=stmts, type_ignores=[]), str(path), "exec"), namespace)
    return namespace, clock, timers


class _FakeProblems:
    def __init__(self):
        self.active: set[str] = set()

    def problem(self, key, *_a, **_kw):
        self.active.add(key)

    def resolved(self, key, *_a, **_kw):
        self.active.discard(key)


class _FakeCoord:
    def __init__(self, ns, states, primary="sensor.sys", extra=("sensor.var",), max_age_h=6.0):
        self._ns = ns
        self._states = states
        self.hass = SimpleNamespace(states=SimpleNamespace(get=lambda eid: self._states.get(eid)))
        self.entry = SimpleNamespace(
            data={
                "indoor_temp_sensor": primary,
                "indoor_temp_sensors_extra": list(extra),
                "indoor_aggregation": "highest",
                "indoor_sensor_max_age_hours": max_age_h,
            },
            options={},
        )
        self._problems = _FakeProblems()
        self._starting_up = False
        self._indoor_last_valid = {}
        self._indoor_outage_since = {}
        self._indoor_held_sensors = frozenset()
        self._indoor_grace_timer_unsub = None
        self._learner_last_step_s = None
        self.indoor_sensor_readings = {}
        self.indoor_sensor_total_configured = 1 + len(extra)

    def _cancel_indoor_grace_timer(self):
        return self._ns["_cancel_indoor_grace_timer"](self)

    def _schedule_indoor_grace_timer(self, delay_s):
        return self._ns["_schedule_indoor_grace_timer"](self, delay_s)

    async def _async_indoor_grace_expired(self, now):
        return await self._ns["_async_indoor_grace_expired"](self, now)

    async def async_request_refresh(self):
        self.refresh_calls = getattr(self, "refresh_calls", 0) + 1

    def record_indoor_state_change(self, entity_id, old_state, new_state):
        return self._ns["record_indoor_state_change"](self, entity_id, old_state, new_state)

    def _read_indoor_temp_c(self):
        return self._ns["_read_indoor_temp_c"](self)

    def _due_for_learner_step(self):
        return self._ns["_due_for_learner_step"](self)

    def _pause_indoor_ready(self, contributing):
        return self._ns["_pause_indoor_ready"](self, contributing)


def _state(val, ts, unit="°C"):
    return SimpleNamespace(
        state=str(val),
        attributes={"unit_of_measurement": unit},
        last_reported=ts,
        last_updated=ts,
    )


def test_transient_outage_starts_grace_at_transition_and_recovers_cleanly():
    ns, clock, timers = _load_indoor_grace_harness()
    s_sys = _state(20.5, clock["utc"])
    s_var = _state(19.0, clock["utc"])
    coord = _FakeCoord(ns, {"sensor.sys": s_sys, "sensor.var": s_var})

    # Initial valid read.
    temp, ok, contrib, missing, unavail, readings = coord._read_indoor_temp_c()
    assert (temp, ok, contrib, missing, unavail) == (
        20.5,
        True,
        frozenset({"sensor.sys", "sensor.var"}),
        frozenset(),
        frozenset(),
    )
    assert coord._indoor_held_sensors == frozenset()

    # Quiet for 10 minutes (far longer than the 180 s grace), then sensor blips unavailable.
    clock["mono"] += 600.0
    clock["utc"] += timedelta(seconds=600)
    unavail_state = _state("unavailable", clock["utc"])
    coord._states["sensor.sys"] = unavail_state
    coord.record_indoor_state_change("sensor.sys", s_sys, unavail_state)

    # 20 s into the outage: still held at 20.5, no Repairs/problems, timer scheduled.
    clock["mono"] += 20.0
    clock["utc"] += timedelta(seconds=20)
    temp, ok, contrib, missing, unavail, readings = coord._read_indoor_temp_c()
    coord.indoor_sensor_readings = readings
    assert temp == 20.5
    assert ok is True
    assert contrib == frozenset({"sensor.sys", "sensor.var"})
    assert unavail == frozenset()
    assert coord._indoor_held_sensors == frozenset({"sensor.sys"})
    assert not coord._problems.active
    assert len(timers) == 1
    assert not timers[0][2][0]
    # Held sensor must NOT satisfy pause/excess-heat readiness.
    assert coord._pause_indoor_ready(contrib) is False

    # Transitioning unavailable -> unknown must NOT renew grace.
    clock["mono"] += 100.0
    clock["utc"] += timedelta(seconds=100)
    unknown_state = _state("unknown", clock["utc"])
    coord._states["sensor.sys"] = unknown_state
    coord.record_indoor_state_change("sensor.sys", unavail_state, unknown_state)
    # 120 s elapsed (< 180 s): still held.
    assert coord._read_indoor_temp_c()[0] == 20.5

    # Advance another 70 s (190 s total since first outage): grace expired -> drops to unavailable.
    clock["mono"] += 70.0
    clock["utc"] += timedelta(seconds=70)
    temp, ok, contrib, missing, unavail, readings = coord._read_indoor_temp_c()
    assert temp == 19.0
    assert contrib == frozenset({"sensor.var"})
    assert unavail == frozenset({"sensor.sys"})
    assert coord._indoor_held_sensors == frozenset()
    assert "indoor:sensor.sys" in coord._problems.active
    # Timer cancelled once no sensor is held.
    assert all(t[2][0] for t in timers)


def test_grace_enforces_max_age_and_excludes_missing_and_non_finite():
    ns, clock, _timers = _load_indoor_grace_harness()
    # Last valid reading is 5h59m old (max_age=6h -> only 60s of age left).
    old_ts = clock["utc"] - timedelta(hours=5, minutes=59)
    s_sys = _state(20.5, old_ts)
    s_var = _state(19.0, clock["utc"])
    coord = _FakeCoord(ns, {"sensor.sys": s_sys, "sensor.var": s_var}, max_age_h=6.0)
    coord._read_indoor_temp_c()

    unavail_state = _state("unavailable", clock["utc"])
    coord._states["sensor.sys"] = unavail_state
    coord.record_indoor_state_change("sensor.sys", s_sys, unavail_state)

    # 30 s later: within both grace and max_age -> held.
    clock["mono"] += 30.0
    clock["utc"] += timedelta(seconds=30)
    assert coord._read_indoor_temp_c()[0] == 20.5

    # 90 s after outage: within 180 s grace, but past 6 h max_age -> NOT held.
    clock["mono"] += 60.0
    clock["utc"] += timedelta(seconds=60)
    temp, _ok, contrib, _missing, unavail, _readings = coord._read_indoor_temp_c()
    assert temp == 19.0
    assert unavail == frozenset({"sensor.sys"})

    # Missing entity (None) is never graced.
    s_fresh = _state(20.5, clock["utc"])
    coord._states["sensor.sys"] = s_fresh
    coord._read_indoor_temp_c()
    coord._states["sensor.sys"] = None
    coord.record_indoor_state_change("sensor.sys", s_fresh, None)
    temp, _ok, _contrib, missing, _unavail, _readings = coord._read_indoor_temp_c()
    assert temp == 19.0
    assert missing == frozenset({"sensor.sys"})

    # Non-finite ("nan") is never graced.
    coord._states["sensor.sys"] = s_fresh
    coord._read_indoor_temp_c()
    coord._states["sensor.sys"] = _state("nan", clock["utc"])
    temp, _ok, _contrib, _missing, unavail, _readings = coord._read_indoor_temp_c()
    assert temp == 19.0
    assert unavail == frozenset({"sensor.sys"})


def test_learner_step_tolerance_098_gate():
    ns, clock, _timers = _load_indoor_grace_harness()
    assert ns["LEARNER_STEP_TOLERANCE"] == 0.98
    coord = _FakeCoord(ns, {})
    coord._learner_last_step_s = clock["mono"]

    # 870 s (30 s before 15-min poll): NOT due (old 0.90 would have fired at 810 s).
    clock["mono"] = 1000.0 + 870.0
    assert coord._due_for_learner_step() is False

    # 882 s (18 s before 15-min poll): due.
    clock["mono"] = 1000.0 + 882.0
    assert coord._due_for_learner_step() is True

    # Delayed refresh (930 s): due.
    clock["mono"] = 1000.0 + 930.0
    assert coord._due_for_learner_step() is True


def test_coalesced_recovery_resets_outage_clock_and_real_expiry_callback_refreshes():
    import asyncio

    ns, clock, timers = _load_indoor_grace_harness()
    s_sys = _state(20.5, clock["utc"])
    s_var = _state(19.0, clock["utc"])
    coord = _FakeCoord(ns, {"sensor.sys": s_sys, "sensor.var": s_var})
    coord._read_indoor_temp_c()

    # First outage at t=1000.
    unavail1 = _state("unavailable", clock["utc"])
    coord.record_indoor_state_change("sensor.sys", s_sys, unavail1)

    # 150 s later, sensor recovers then immediately drops again before a refresh runs.
    clock["mono"] += 150.0
    clock["utc"] += timedelta(seconds=150)
    recovered = _state(20.6, clock["utc"])
    coord.record_indoor_state_change("sensor.sys", unavail1, recovered)

    clock["mono"] += 10.0
    clock["utc"] += timedelta(seconds=10)
    unavail2 = _state("unavailable", clock["utc"])
    coord._states["sensor.sys"] = unavail2
    coord.record_indoor_state_change("sensor.sys", recovered, unavail2)

    # 100 s into the SECOND outage (260 s since the first): must still be held
    # at 20.6 because the recovery cleared the first outage clock.
    clock["mono"] += 100.0
    clock["utc"] += timedelta(seconds=100)
    temp, ok, _contrib, _missing, unavail, _readings = coord._read_indoor_temp_c()
    assert temp == 20.6
    assert ok is True
    assert unavail == frozenset()
    assert len(timers) == 1

    # Firing the real scheduled expiry callback clears the handle and requests refresh.
    _delay, cb, _cancelled = timers[-1]
    asyncio.run(cb(clock["utc"]))
    assert coord._indoor_grace_timer_unsub is None
    assert coord.refresh_calls == 1

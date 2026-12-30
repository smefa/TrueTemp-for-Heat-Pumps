"""Tests for outdoor temperature sanity bounds and clamped heat-curve offset output."""

from __future__ import annotations

import ast
import asyncio
from datetime import datetime, timedelta, timezone
import logging
import math
from pathlib import Path
import sys
import time
from types import MethodType, SimpleNamespace
from unittest.mock import AsyncMock

import pytest

sys.path.insert(0, str(Path(__file__).parent))
from loader import load  # noqa: E402

const = load("const")
excess_heat = load("excess_heat")
heuristic = load("heuristic")
outdoor_guard = load("outdoor_guard")


class FakeUpdateFailed(Exception):
    pass


def convert_temperature(value, from_unit, to_unit):
    if from_unit == to_unit:
        return value
    return value * 1.8 + 32 if to_unit == "F" else (value - 32) / 1.8


def _load_coordinator_helpers():
    path = Path(__file__).parent.parent / "custom_components/truetemp/coordinator.py"
    tree = ast.parse(path.read_text(encoding="utf-8"))
    coordinator = next(
        node
        for node in tree.body
        if isinstance(node, ast.ClassDef) and node.name == "TrueTempCoordinator"
    )
    top_names = {
        "OUTDOOR_TEMP_MIN_C",
        "OUTDOOR_TEMP_MAX_C",
        "HEAT_CURVE_OFFSET_FALLBACK_MIN_C",
        "HEAT_CURVE_OFFSET_FALLBACK_MAX_C",
        "_as_float",
    }
    method_names = {
        "_read_raw_outdoor_temp_c",
        "async_load_state",
        "_entity_bounds",
        "heat_curve_offset_value",
        "compensated_outdoor_value",
    }
    namespace = dict(
        math=math,
        dt_util=SimpleNamespace(utcnow=lambda: datetime(2026, 12, 21, 22, 0, tzinfo=timezone.utc)),
        timedelta=timedelta,
        UpdateFailed=FakeUpdateFailed,
        STATE_UNAVAILABLE="unavailable",
        STATE_UNKNOWN="unknown",
        UnitOfTemperature=SimpleNamespace(CELSIUS="°C", FAHRENHEIT="°F"),
        TemperatureConverter=SimpleNamespace(convert=convert_temperature),
        _entry_value=lambda entry, key, default: entry.get(key, default),
        CONF_OUTDOOR_TEMP_SENSOR=const.CONF_OUTDOOR_TEMP_SENSOR,
        CONF_OUTDOOR_SENSOR_MAX_AGE_HOURS=const.CONF_OUTDOOR_SENSOR_MAX_AGE_HOURS,
        CONF_EXCESS_HEAT_PAUSE_OFFSET_C=const.CONF_EXCESS_HEAT_PAUSE_OFFSET_C,
        DEFAULT_OUTDOOR_SENSOR_MAX_AGE_HOURS=const.DEFAULT_OUTDOOR_SENSOR_MAX_AGE_HOURS,
        DEFAULT_EXCESS_HEAT_PAUSE_OFFSET_C=const.DEFAULT_EXCESS_HEAT_PAUSE_OFFSET_C,
        OUTPUT_MODE_HEAT_CURVE_OFFSET=const.OUTPUT_MODE_HEAT_CURVE_OFFSET,
        OUTPUT_MODE_OUTDOOR_SPOOF=const.OUTPUT_MODE_OUTDOOR_SPOOF,
        OutdoorGuardState=outdoor_guard.GuardState,
        daily_pattern_from_dict=lambda _: None,
        excess_heat_from_dict=excess_heat.from_dict,
        time=time,
        outdoor_reference_from=lambda stored: (
            tuple(stored["outdoor_reference"])
            if isinstance(stored, dict) and "outdoor_reference" in stored
            else None
        ),
        learner_deserialize=lambda _: None,
        heat_curve_offset_c=heuristic.heat_curve_offset_c,
        heating_hard_limit_offset_c=heuristic.heating_hard_limit_offset_c,
        _LOGGER=logging.getLogger(__name__),
    )
    top_nodes = [
        node
        for node in tree.body
        if (
            isinstance(node, ast.FunctionDef) and node.name in top_names
        )
        or (
            isinstance(node, ast.Assign)
            and any(isinstance(t, ast.Name) and t.id in top_names for t in node.targets)
        )
    ]
    method_nodes = [
        node for node in coordinator.body if getattr(node, "name", None) in method_names
    ]
    body = ast.parse("from __future__ import annotations").body + top_nodes + method_nodes
    exec(compile(ast.Module(body=body, type_ignores=[]), str(path), "exec"), namespace)
    return namespace, method_names


def _make_coord(states: dict[str, SimpleNamespace] | None = None, **overrides):
    ns, method_names = _load_coordinator_helpers()
    states = states or {}
    coord = SimpleNamespace(
        entry={
            const.CONF_OUTDOOR_TEMP_SENSOR: "sensor.outdoor",
            const.CONF_OUTDOOR_SENSOR_MAX_AGE_HOURS: 6,
        },
        hass=SimpleNamespace(
            states=SimpleNamespace(get=lambda eid: states.get(eid)),
            config=SimpleNamespace(units=SimpleNamespace(temperature_unit="°C")),
        ),
        _store=SimpleNamespace(async_load=AsyncMock(return_value=None)),
        outdoor_guard_state=outdoor_guard.initial_state(),
        daily_pattern_state=None,
        excess_heat_state=excess_heat.ExcessHeatState(),
        is_active=True,
        output_mode=const.OUTPUT_MODE_HEAT_CURVE_OFFSET,
        heat_curve_offset_entity_id="climate.ivt_outdoor_temp_offset",
        heat_curve_offset_invert=True,
    )
    for k, v in overrides.items():
        setattr(coord, k, v)
    for name in method_names:
        setattr(coord, name, MethodType(ns[name], coord))
    return coord, ns


def _state(value, unit="°C", **attrs):
    now = datetime(2026, 12, 21, 22, 0, tzinfo=timezone.utc)
    return SimpleNamespace(
        state=str(value),
        attributes={"unit_of_measurement": unit, **attrs},
        last_updated=now,
        last_reported=now,
    )


class TestOutdoorTempBounds:
    @pytest.mark.parametrize("temp_c", [-60.0, -25.5, 0.0, 12.8, 60.0])
    def test_accepts_plausible_celsius_readings(self, temp_c):
        coord, _ = _make_coord({"sensor.outdoor": _state(temp_c)})
        assert coord._read_raw_outdoor_temp_c() == pytest.approx(temp_c)

    @pytest.mark.parametrize("temp_c", [-559.2, -60.1, 60.1, 85.0, 999.0])
    def test_rejects_out_of_range_celsius_readings(self, temp_c):
        coord, _ = _make_coord({"sensor.outdoor": _state(temp_c)})
        with pytest.raises(FakeUpdateFailed, match="outside plausible bounds"):
            coord._read_raw_outdoor_temp_c()

    @pytest.mark.parametrize("raw", ["nan", "inf", "-inf"])
    def test_rejects_non_finite_readings(self, raw):
        coord, _ = _make_coord({"sensor.outdoor": _state(raw)})
        with pytest.raises(FakeUpdateFailed, match="no numeric"):
            coord._read_raw_outdoor_temp_c()

    def test_fahrenheit_converted_before_bounds_check(self):
        # 140 °F == 60.0 °C (accepted); 141 °F == 60.56 °C (rejected)
        coord_ok, _ = _make_coord({"sensor.outdoor": _state(140.0, unit="°F")})
        assert coord_ok._read_raw_outdoor_temp_c() == pytest.approx(60.0)

        coord_hi, _ = _make_coord({"sensor.outdoor": _state(141.0, unit="°F")})
        with pytest.raises(FakeUpdateFailed, match="outside plausible bounds"):
            coord_hi._read_raw_outdoor_temp_c()

        coord_lo, _ = _make_coord({"sensor.outdoor": _state(-77.0, unit="°F")})
        with pytest.raises(FakeUpdateFailed, match="outside plausible bounds"):
            coord_lo._read_raw_outdoor_temp_c()

    def test_weather_entity_temperature_attribute_validated(self):
        now = datetime(2026, 12, 21, 22, 0, tzinfo=timezone.utc)
        weather_state = SimpleNamespace(
            state="cloudy",
            attributes={"temperature": -547.2, "temperature_unit": "°C"},
            last_updated=now,
            last_reported=now,
        )
        coord, _ = _make_coord(
            {"weather.home": weather_state},
            entry={
                const.CONF_OUTDOOR_TEMP_SENSOR: "weather.home",
                const.CONF_OUTDOOR_SENSOR_MAX_AGE_HOURS: 6,
            },
        )
        with pytest.raises(FakeUpdateFailed, match="outside plausible bounds"):
            coord._read_raw_outdoor_temp_c()

    @pytest.mark.parametrize("bad_ref", [-547.2, -60.1, 85.0, float("nan"), float("inf")])
    def test_load_state_ignores_out_of_range_outdoor_reference(self, bad_ref):
        coord, _ = _make_coord()
        coord._store.async_load = AsyncMock(
            return_value={"outdoor_reference": [bad_ref, 1_700_000_000.0]}
        )
        asyncio.run(coord.async_load_state())
        assert coord.outdoor_guard_state.accepted_c is None

    def test_load_state_restores_plausible_outdoor_reference(self):
        coord, _ = _make_coord()
        coord._store.async_load = AsyncMock(
            return_value={"outdoor_reference": [5.3, 1_700_000_000.0]}
        )
        asyncio.run(coord.async_load_state())
        assert coord.outdoor_guard_state.accepted_c == pytest.approx(5.3)


class TestHeatCurveOffsetValueClamping:
    def _result(self, **overrides):
        base = dict(
            raw_outdoor_temp_c=0.8,
            compensated_outdoor_temp_c=25.0,
            heating_hard_limit_engaged=False,
            heating_paused=False,
            excess_heat_source=None,
        )
        base.update(overrides)
        return SimpleNamespace(**base)

    def test_house_2_clamped_to_climate_entity_bounds(self):
        climate_state = SimpleNamespace(
            state="heat",
            attributes={"min_temp": -12.0, "max_temp": 12.0},
        )
        coord, _ = _make_coord(
            {"climate.ivt_outdoor_temp_offset": climate_state},
            heat_curve_offset_entity_id="climate.ivt_outdoor_temp_offset",
            heat_curve_offset_invert=True,
        )
        # Raw delta is 25.0 - 0.8 = 24.2 -> clamped to +12 (not 24 or 572).
        assert coord.heat_curve_offset_value(self._result()) == 12
        # Excess heat pause applies configured offset (default 15 -> clamped to +-12).
        assert coord.heat_curve_offset_value(
            self._result(excess_heat_source="fireplace")
        ) == 12
        coord.heat_curve_offset_invert = False
        assert coord.heat_curve_offset_value(
            self._result(excess_heat_source="fireplace")
        ) == -12
        # A smaller configured pause offset (e.g. 8 C) is respected instead of slamming to -12.
        coord.entry[const.CONF_EXCESS_HEAT_PAUSE_OFFSET_C] = 8.0
        assert coord.heat_curve_offset_value(
            self._result(excess_heat_source="fireplace")
        ) == -8
        coord.heat_curve_offset_invert = True
        assert coord.heat_curve_offset_value(
            self._result(excess_heat_source="fireplace")
        ) == 8

    def test_fallback_bounds_when_no_target_entity_configured(self):
        coord, _ = _make_coord(
            heat_curve_offset_entity_id=None,
            heat_curve_offset_invert=True,
        )
        assert coord.heat_curve_offset_value(self._result()) == 10

    def test_inactive_returns_zero_but_active_override_returns_clamped_recommendation(self):
        climate_state = SimpleNamespace(
            state="heat",
            attributes={"min_temp": -12.0, "max_temp": 12.0},
        )
        coord, _ = _make_coord(
            {"climate.ivt_outdoor_temp_offset": climate_state},
            is_active=False,
            heat_curve_offset_invert=True,
        )
        result = self._result()
        assert coord.heat_curve_offset_value(result) == 0
        assert coord.heat_curve_offset_value(result, active=True) == 12


class TestCompensatedOutdoorValue:
    def _result(self, **overrides):
        base = dict(
            raw_outdoor_temp_c=1.9,
            compensated_outdoor_temp_c=25.0,
            heating_hard_limit_engaged=False,
            heating_paused=False,
            excess_heat_source="fireplace",
        )
        base.update(overrides)
        return SimpleNamespace(**base)

    def test_heat_curve_offset_inverted_reflects_clamped_pump_temp(self):
        climate_state = SimpleNamespace(
            state="heat",
            attributes={"min_temp": -12.0, "max_temp": 12.0},
        )
        coord, _ = _make_coord(
            {"climate.ivt_outdoor_temp_offset": climate_state},
            output_mode=const.OUTPUT_MODE_HEAT_CURVE_OFFSET,
            heat_curve_offset_entity_id="climate.ivt_outdoor_temp_offset",
            heat_curve_offset_invert=True,
        )
        # Excess heat pause targets 25.0 internally, but +12 max offset gives 1.9 + 12 = 13.9.
        assert coord.compensated_outdoor_value(self._result()) == pytest.approx(13.9)
        # Normal operation: +1.92 delta rounds to +2 -> 1.9 + 2 = 3.9.
        normal = self._result(compensated_outdoor_temp_c=3.82, excess_heat_source=None)
        assert coord.compensated_outdoor_value(normal) == pytest.approx(3.9)
        # Cold clamp: -20.0 target (-21.9 delta) clamps to -12 -> 1.9 - 12 = -10.1.
        cold = self._result(compensated_outdoor_temp_c=-20.0, excess_heat_source=None)
        assert coord.compensated_outdoor_value(cold) == pytest.approx(-10.1)

    def test_heat_curve_offset_non_inverted_reflects_clamped_pump_temp(self):
        number_state = SimpleNamespace(
            state="0",
            attributes={"min": -10.0, "max": 10.0},
        )
        coord, _ = _make_coord(
            {"number.nibe_offset": number_state},
            output_mode=const.OUTPUT_MODE_HEAT_CURVE_OFFSET,
            heat_curve_offset_entity_id="number.nibe_offset",
            heat_curve_offset_invert=False,
        )
        # Excess heat pause pushes -10 (minimum heating) -> 1.9 - (-10) = 11.9.
        assert coord.compensated_outdoor_value(self._result()) == pytest.approx(11.9)
        # Normal heat call: -2.0 delta pushes +2 -> 1.9 - 2 = -0.1.
        warm_call = self._result(compensated_outdoor_temp_c=-0.1, excess_heat_source=None)
        assert coord.compensated_outdoor_value(warm_call) == pytest.approx(-0.1)

    def test_inactive_returns_raw_and_active_override_returns_clamped_recommendation(self):
        climate_state = SimpleNamespace(
            state="heat",
            attributes={"min_temp": -12.0, "max_temp": 12.0},
        )
        coord, _ = _make_coord(
            {"climate.ivt_outdoor_temp_offset": climate_state},
            is_active=False,
            output_mode=const.OUTPUT_MODE_HEAT_CURVE_OFFSET,
            heat_curve_offset_invert=True,
        )
        result = self._result()
        assert coord.compensated_outdoor_value(result) == pytest.approx(1.9)
        assert coord.compensated_outdoor_value(result, active=True) == pytest.approx(13.9)

    def test_outdoor_spoof_mode_keeps_full_compensated_outdoor(self):
        coord, _ = _make_coord(
            output_mode=const.OUTPUT_MODE_OUTDOOR_SPOOF,
            is_active=True,
        )
        result = self._result()
        assert coord.compensated_outdoor_value(result) == pytest.approx(25.0)
        coord.is_active = False
        assert coord.compensated_outdoor_value(result) == pytest.approx(1.9)

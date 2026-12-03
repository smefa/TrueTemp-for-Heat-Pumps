"""Unit tests for the vendor-neutral heat pump signal normaliser.

One case per signal shape named in docs/plan_heat_pump_power.md, so a new pump
family that reports differently shows up as a missing case here.
"""

from __future__ import annotations

import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))

from loader import load  # noqa: E402

hp = load("heat_pump")

T0 = datetime(2026, 12, 3, 12, 0, tzinfo=timezone.utc)


def at(minutes: float) -> datetime:
    return T0 + timedelta(minutes=minutes)


# --- power -------------------------------------------------------------------


@pytest.mark.parametrize(
    ("state", "unit", "expected"),
    [("1500", "W", 1.5), ("1.5", "kW", 1.5), ("0.0015", "MW", 1.5), (" 800 ", "w", 0.8)],
)
def test_power_units_convert_to_kw(state, unit, expected) -> None:
    assert hp.power_kw(state, {"unit_of_measurement": unit}) == pytest.approx(expected)


@pytest.mark.parametrize("state", ["unavailable", "unknown", "", None, "nan", "abc"])
def test_unusable_power_is_none(state) -> None:
    assert hp.power_kw(state, {"unit_of_measurement": "W"}) is None


def test_power_without_unit_is_refused_not_guessed() -> None:
    assert hp.power_kw("1500", {}) is None


def test_negative_power_clamps_to_zero() -> None:
    assert hp.power_kw("-20", {"unit_of_measurement": "W"}) == 0.0


def test_energy_counter_detection() -> None:
    assert hp.is_energy_counter({"unit_of_measurement": "kWh"})
    assert hp.is_energy_counter({"device_class": "energy"})
    assert not hp.is_energy_counter({"unit_of_measurement": "W"})
    assert hp.energy_kwh("2500", {"unit_of_measurement": "Wh"}) == pytest.approx(2.5)


# --- energy counter rate -----------------------------------------------------


def test_rate_needs_the_minimum_window() -> None:
    rate = hp.EnergyRate()
    rate.add(at(0), 100.0)
    assert rate.rate_kw() is None
    rate.add(at(2), 100.1)
    assert rate.rate_kw() is None
    rate.add(at(6), 100.2)
    assert rate.rate_kw() == pytest.approx(2.0)  # 0.2 kWh over 6 min


def test_rate_reads_zero_when_resting_counter_is_resampled() -> None:
    rate = hp.EnergyRate()
    rate.add(at(0), 50.0)
    rate.add(at(15), 50.5)
    assert rate.rate_kw() == pytest.approx(2.0)
    # The pump stops: the counter holds, the cycle keeps sampling it.
    rate.add(at(30), 50.5)
    rate.add(at(45), 50.5)
    assert rate.rate_kw() == 0.0


def test_rate_window_follows_a_step_up() -> None:
    rate = hp.EnergyRate()
    for minute in range(0, 31):
        rate.add(at(minute), 10.0 + minute * 0.05)  # 3 kW
    for minute in range(31, 47):
        rate.add(at(minute), 11.5 + (minute - 30) * 0.15)  # 9 kW, backup in
    assert rate.rate_kw() == pytest.approx(9.0, rel=0.1)


def test_counter_reset_clears_history() -> None:
    rate = hp.EnergyRate()
    rate.add(at(0), 900.0)
    rate.add(at(10), 901.0)
    rate.add(at(11), 0.2)
    assert rate.rate_kw() is None


def test_rate_ignores_none_and_out_of_order_samples() -> None:
    rate = hp.EnergyRate()
    rate.add(at(10), 5.0)
    rate.add(at(5), 5.0)
    rate.add(at(12), None)
    assert rate.rate_kw() is None


# --- backup heat -------------------------------------------------------------


@pytest.mark.parametrize(
    ("domain", "state", "expected"),
    [("binary_sensor", "on", True), ("binary_sensor", "off", False),
     ("switch", "on", True), ("input_boolean", "off", False),
     ("binary_sensor", "weird", None), ("sensor", "Active", True), ("sensor", "idle", False),
     ("sensor", "Blocked", False), ("sensor", "Alarm", None)],
)
def test_backup_on_off_shapes(domain, state, expected) -> None:
    assert hp.backup_reading(domain, state, {}) == (expected, None)


def test_backup_in_kw_reports_power() -> None:  # Nibe addition power
    assert hp.backup_reading("sensor", "3", {"unit_of_measurement": "kW"}) == (True, 3.0)
    assert hp.backup_reading("sensor", "0", {"unit_of_measurement": "kW"}) == (False, 0.0)
    assert hp.backup_reading("sensor", "4500", {"unit_of_measurement": "W"}) == (True, 4.5)


def test_backup_percent_or_step_only_says_on_off() -> None:  # IVT/Husdata, steps
    assert hp.backup_reading("sensor", "30", {"unit_of_measurement": "%"}) == (True, None)
    assert hp.backup_reading("sensor", "0", {"unit_of_measurement": "%"}) == (False, None)
    assert hp.backup_reading("sensor", "2", {}) == (True, None)


def test_backup_energy_counter_is_refused() -> None:  # would read as always on
    assert hp.backup_reading("sensor", "1234.5", {"unit_of_measurement": "kWh"}) == (None, None)
    assert hp.backup_reading("sensor", "12", {"device_class": "energy"}) == (None, None)


@pytest.mark.parametrize("state", ["unavailable", "unknown", None])
def test_backup_unusable(state) -> None:
    assert hp.backup_reading("sensor", state, {}) == (None, None)


# --- mode --------------------------------------------------------------------


def test_mode_maps_user_choices_case_insensitively() -> None:
    hot, defrost = ["Hot water"], ["DEFROSTING"]
    assert hp.mode_reading("hot water", hot, defrost) == hp.MODE_HOT_WATER
    assert hp.mode_reading("defrosting", hot, defrost) == hp.MODE_DEFROST
    assert hp.mode_reading("Heating", hot, defrost) == hp.MODE_OTHER
    assert hp.mode_reading("unavailable", hot, defrost) is None


def test_mode_heating_states() -> None:  # Nibe priority enum
    hot, defrost, heating = ["Hot water"], [], ["Heating"]
    assert hp.mode_reading("heating", hot, defrost, heating) == hp.MODE_HEATING
    assert hp.mode_reading("Hot water", hot, defrost, heating) == hp.MODE_HOT_WATER
    assert hp.mode_reading("Pool", hot, defrost, heating) == hp.MODE_OTHER
    # Picked in two lists: hot water wins.
    assert hp.mode_reading("Heating", ["Heating"], [], heating) == hp.MODE_HOT_WATER


def test_mode_on_off_valve() -> None:  # IVT switch valve, Panasonic 3-way valve
    assert hp.mode_reading("on", ["on"], []) == hp.MODE_HOT_WATER
    assert hp.mode_reading("off", ["on"], []) == hp.MODE_OTHER


def test_mode_choices() -> None:
    assert hp.mode_state_choices("sensor", "heat", {"options": ["heat", "hot_water"]}) == [
        "heat", "hot_water"]
    assert hp.mode_state_choices("binary_sensor", "off", {}) == ["on", "off"]
    assert hp.mode_state_choices("sensor", "Heating", {}) == ["Heating"]
    assert hp.mode_state_choices("sensor", "unavailable", {}) == []


# --- reading and event log ----------------------------------------------------


def test_record_only_has_values() -> None:
    assert hp.HeatPumpReading().as_record() == {}
    reading = hp.HeatPumpReading(power_kw=1.23456, backup_active=False, mode="other")
    assert reading.as_record() == {"power_kw": 1.235, "backup_active": False, "mode": "other"}


def test_event_log_throttles_power_but_not_edges() -> None:
    throttle = hp.EventLogThrottle()
    assert not throttle.due(at(0), hp.HeatPumpReading())
    assert throttle.due(at(0), hp.HeatPumpReading(power_kw=2.0, backup_active=False))
    # Same reading again: nothing new.
    assert not throttle.due(at(0.1), hp.HeatPumpReading(power_kw=2.0, backup_active=False))
    # Power-only change inside the interval is held back...
    assert not throttle.due(at(0.5), hp.HeatPumpReading(power_kw=2.5, backup_active=False))
    # ...a backup edge is not.
    assert throttle.due(at(0.6), hp.HeatPumpReading(power_kw=5.5, backup_active=True))
    assert not throttle.due(at(1.0), hp.HeatPumpReading(power_kw=5.6, backup_active=True))
    assert throttle.due(at(1.7), hp.HeatPumpReading(power_kw=5.6, backup_active=True))


def test_held_power_change_is_written_on_a_later_call() -> None:
    # The cycle calls through the throttle too, so a final 0 kW that arrived
    # inside the interval still reaches the event log.
    throttle = hp.EventLogThrottle()
    assert throttle.due(at(0), hp.HeatPumpReading(power_kw=2.0))
    assert not throttle.due(at(0.5), hp.HeatPumpReading(power_kw=0.0))
    assert throttle.due(at(15), hp.HeatPumpReading(power_kw=0.0))

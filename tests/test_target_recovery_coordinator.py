"""Exercise actual coordinator wiring without importing Home Assistant.

Compile the recovery/learning statements and learner method directly from the
coordinator AST. Only HA-facing services and the clock are replaced; control
decisions and the learner's inputs come from the production methods.
"""

from __future__ import annotations

import ast
import logging
import sys
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import MethodType, SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).parent))

from loader import load  # noqa: E402

heuristic = load("heuristic")
learner = load("learner")
lag = load("lag")
recovery = load("target_recovery")
price_recovery = load("price_recovery")
excess = load("excess_heat")
pause = load("heating_pause")
const = load("const")
load("holiday")
vacation = load("vacation")


@pytest.fixture
def coordinator():
    path = Path(__file__).parent.parent / "custom_components/truetemp/coordinator.py"
    tree = ast.parse(path.read_text(encoding="utf-8"))
    control = next(node for node in tree.body if isinstance(node, ast.ClassDef)
                   and node.name == "TrueTempCoordinator")
    advance = next(node for node in control.body
                   if getattr(node, "name", None) == "_advance_learning")
    update = next(node for node in control.body
                  if getattr(node, "name", None) == "_async_update_cycle")
    start = next(
        index for index, node in enumerate(update.body)
        if isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Attribute)
        and node.targets[0].attr == "_effective_target_c"
    )
    stop = next(
        index for index, node in enumerate(update.body)
        if isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Attribute)
        and node.targets[0].attr == "_learner_stepped"
    )
    refresh = ast.parse(
        "def refresh(self, indoor_temp_c=21.0, indoor_ok=True, "
        "indoor_contributing=frozenset(), raw_outdoor_temp_c=0.0, "
        "sun_elevation_deg=-10.0, sun_azimuth_deg=180.0, "
        "cloud_coverage_pct=100.0, cloud_ok=False):\n"
        "    return self._learner_stepped\n"
    ).body[0]
    preamble = ast.parse(
        "wind_speed_ms = 0.0\nwind_ok = False\n"
        "current_price = None\nprice_ok = False\nprice_forecast = None\n"
        "price_significance_factor = 1.0\ntoday_spread = None\n"
        "seasonal_reference_spread_c = None\n"
        "seasonal_ref_price_c = None\n"
        "forecast_read = SimpleNamespace(outdoor_series=None, wind_series=None, solar_series=None)"
    ).body
    refresh.body = preamble + update.body[start:stop + 1] + refresh.body
    excess_method = next(node for node in control.body
                         if getattr(node, "name", None) == "_advance_excess_heat")
    clock = [1000.0]
    inputs_seen = []
    # Price shift the heuristic reports this cycle; prices themselves are off.
    shift = [0.0]

    def compute(inputs, params):
        result = heuristic.compute(inputs, params)
        return replace(result, price_shift_applied_c=shift[0],
                       price_braking=abs(shift[0]) > 0.05)

    def step(state, inputs):
        inputs_seen.append(inputs)
        return learner.step(state, inputs)

    namespace = dict(
        replace=replace, SimpleNamespace=SimpleNamespace,
        timedelta=timedelta,
        dt_util=SimpleNamespace(utcnow=lambda: datetime.now(timezone.utc)),
        advance_excess_heat=excess.advance,
        advance_heating_pause=pause.advance,
        release_heating_pause=pause.release,
        HOLD_HYSTERESIS_C=pause.HOLD_HYSTERESIS_C,
        math=__import__("math"),
        _entry_value=lambda entry, key, default: entry.get(key, default),
        CONF_INDOOR_SENSOR_MAX_AGE_HOURS=const.CONF_INDOOR_SENSOR_MAX_AGE_HOURS,
        CONF_OUTDOOR_TEMP_SENSOR=const.CONF_OUTDOOR_TEMP_SENSOR,
        CONF_OUTDOOR_SENSOR_MAX_AGE_HOURS=const.CONF_OUTDOOR_SENSOR_MAX_AGE_HOURS,
        DEFAULT_INDOOR_SENSOR_MAX_AGE_HOURS=const.DEFAULT_INDOOR_SENSOR_MAX_AGE_HOURS,
        DEFAULT_OUTDOOR_SENSOR_MAX_AGE_HOURS=const.DEFAULT_OUTDOOR_SENSOR_MAX_AGE_HOURS,
        CONF_EXCESS_HEAT_MARGIN_C=const.CONF_EXCESS_HEAT_MARGIN_C,
        DEFAULT_EXCESS_HEAT_MARGIN_C=const.DEFAULT_EXCESS_HEAT_MARGIN_C,
        OUTPUT_MODE_OUTDOOR_SPOOF=const.OUTPUT_MODE_OUTDOOR_SPOOF,
        OUTPUT_MODE_INDOOR_CLIMATE=const.OUTPUT_MODE_INDOOR_CLIMATE,
        HeuristicInputs=heuristic.HeuristicInputs, compute=compute,
        bin_index_for=learner.bin_index_for,
        recoverable_sag_c=learner.recoverable_sag_c,
        TAU_I_LAG_MULTIPLE=learner.TAU_I_LAG_MULTIPLE,
        SOLAR_GAIN_C=heuristic.SOLAR_GAIN_C, solar_effect_of=heuristic.solar_effect_of,
        time=SimpleNamespace(monotonic=lambda: clock[0]),
        TargetRecovery=recovery.TargetRecovery,
        resolve_target_recovery=recovery.resolve,
        resolve_price_recovery=price_recovery.resolve,
        price_recovery_holding=price_recovery.holding,
        VACATION_ACTIVE_PHASES=vacation.ACTIVE_PHASES,
        SPOOF_PER_INDOOR_C=learner.SPOOF_PER_INDOOR_C,
        resolve_heating_hard_limit_engaged=heuristic.resolve_heating_hard_limit_engaged,
        lag_push=lag.push,
        lag_estimate=lag.estimate,
        lag_harvest=lag.harvest,
        learner_step=step,
        learner_refresh_proportional=learner.refresh_proportional,
        LearnerInputs=learner.LearnerInputs,
        _LOGGER=logging.getLogger(__name__),
    )
    module = ast.Module(
        body=[ast.ImportFrom(module="__future__", names=[ast.alias(name="annotations")],
                             level=0), advance, excess_method, refresh] + [
            node for node in control.body if getattr(node, "name", None) in (
                "_advance_heating_pause", "_pause_indoor_ready", "_pause_outdoor_ready",
                "_cancel_pause_timer", "_advance_price_recovery", "_recoverable_sag_for",
            )
        ],
        type_ignores=[],
    )
    exec(compile(ast.fix_missing_locations(module), str(path), "exec"), namespace)
    instance = SimpleNamespace(
        excess_heat_state=excess.ExcessHeatState(), excess_heat_enabled=False,
        heating_pause=pause.HeatingPause(), _pause_adjustment_c=0.0,
        _pause_since_learning=False,
        _pause_timer_unsub=None, comfort_min_c=18.0,
        entry={const.CONF_OUTDOOR_TEMP_SENSOR: "sensor.outdoor"},
        output_mode=const.OUTPUT_MODE_OUTDOOR_SPOOF,
        max_authority_c=learner.MAX_AUTHORITY_C,
        indoor_sensor_readings={}, indoor_sensor_total_configured=0,
        _indoor_held_sensors=frozenset(),
        hass=SimpleNamespace(states=SimpleNamespace(get=lambda _: None)),
        _last_solar_forecast=None,
        _next_sun_hold_c=lambda *args: 0.0,
        _params=lambda: heuristic.HeuristicParams(21.0, 18.0, False),
        learner_result=None,
        indoor_target_c=21.0,
        vacation_result=SimpleNamespace(phase="inactive", target_c=21.0),
        _target_recovery=recovery.TargetRecovery(21.0, was_enabled=True),
        _manual_target_adjustment_c=0.0,
        _manual_recovery_since_learning=False,
        _price_recovery=price_recovery.PriceRecovery(),
        _price_recovery_adjustment_c=0.0,
        _price_recovery_since_learning=False,
        price_enabled=True,
        _learner_last_step_s=100.0,
        _learner_result_target_c=None,
        _learner_proportional_pending=False,
        _last_indoor_sensor_set=None,
        is_active=True,
        data=None,
        solar_input_enabled=False,
        heating_type="radiators",
        lag_state=lag.initial_state(15.0),
        lag_result=lag.estimate(lag.initial_state(15.0), "radiators"),
        learner_state=learner.initial_state(),
        _lag_result=lambda: instance.lag_result,
        _schedule_state_save=lambda: None,
        _advance_daily_pattern=lambda *_: None,
        _daily_pattern_c=lambda: 0.0,
    )
    instance.price_shift = shift
    instance._advance_excess_heat = MethodType(namespace["_advance_excess_heat"], instance)
    for method in ("_advance_heating_pause", "_pause_indoor_ready", "_pause_outdoor_ready",
                   "_cancel_pause_timer", "_advance_price_recovery"):
        setattr(instance, method, MethodType(namespace[method], instance))
    instance._recoverable_sag_for = namespace["_recoverable_sag_for"]
    instance._advance_learning = MethodType(namespace["_advance_learning"], instance)
    instance._due_for_learner_step = (
        lambda: clock[0] - instance._learner_last_step_s >= 900.0
    )
    instance.refresh = MethodType(namespace["refresh"], instance)
    return instance, clock, inputs_seen


def test_price_brake_end_recovers_with_learning_frozen(coordinator):
    instance, clock, seen = coordinator
    instance._learner_last_step_s = clock[0]
    instance.price_shift[0] = 3.0
    assert not instance.refresh(indoor_temp_c=20.2)
    assert instance._price_recovery_adjustment_c == 0.0
    assert instance._price_recovery.shift_sign == 1.0

    # The cycle that publishes the end of the brake starts recovery.
    instance.price_shift[0] = 0.0
    clock[0] += 900.0
    assert instance.refresh(indoor_temp_c=20.2)
    assert instance._price_recovery_adjustment_c == pytest.approx(-1.6)
    assert seen[-1].price_recovery
    assert instance.learner_state.total_samples == 0

    # Ends near target; the sticky flag still freezes the next learner step.
    clock[0] += 60.0
    instance.refresh(indoor_temp_c=20.95)
    assert instance._price_recovery_adjustment_c == 0.0
    clock[0] += 900.0
    assert instance.refresh(indoor_temp_c=20.95)
    assert not seen[-1].price_recovery


def test_manual_assistance_takes_precedence_over_price_recovery(coordinator):
    instance, clock, _ = coordinator
    instance.price_shift[0] = 3.0
    instance.refresh(indoor_temp_c=20.2)
    instance.price_shift[0] = 0.0
    instance.indoor_target_c = 21.5
    instance.vacation_result.target_c = 21.5
    clock[0] += 60.0
    instance.refresh(indoor_temp_c=20.2)
    assert instance._manual_target_adjustment_c != 0.0
    assert instance._price_recovery_adjustment_c == 0.0


def test_shift_that_never_reached_the_pump_starts_no_recovery(coordinator):
    """Compensation off during the brake: the pump never saw it."""
    instance, clock, _ = coordinator
    instance.is_active = False
    instance.price_shift[0] = 3.0
    instance.refresh(indoor_temp_c=20.2)
    instance.is_active = True
    instance.price_shift[0] = 0.0
    for _ in range(2):
        clock[0] += 900.0
        instance.refresh(indoor_temp_c=20.2)
        assert instance._price_recovery_adjustment_c == 0.0
        assert not instance._price_recovery_since_learning


def test_manual_change_freezes_the_same_learning_step(coordinator):
    instance, _, seen = coordinator
    instance.indoor_target_c = 21.5
    instance.vacation_result.target_c = 21.5
    assert instance.refresh()
    assert instance._manual_target_adjustment_c == -1.0
    assert seen[-1].manual_target_recovery
    assert instance.learner_state.total_samples == 0


def prepare_room(instance, count=1):
    instance.indoor_sensor_total_configured = count
    instance.hass.states.get = lambda _: SimpleNamespace(last_updated=datetime.now(timezone.utc))
    instance.excess_heat_enabled = True


def test_fast_heat_freezes_same_learning_tick_and_preserves_table(coordinator):
    instance, clock, seen = coordinator
    prepare_room(instance)
    instance.indoor_sensor_readings = {"room": 21.0}
    instance.refresh(indoor_contributing=frozenset({"room"}))
    before = instance.learner_state
    for temp in (22.0, 22.5, 24.0, 23.0, 21.5):
        clock[0] += 900
        instance.indoor_sensor_readings = {"room": temp}
        instance.refresh(indoor_temp_c=temp, indoor_contributing=frozenset({"room"}))
        assert seen[-1].excess_heat
        assert instance.learner_state.bins == before.bins
        assert instance.learner_state.shared_offset_c == before.shared_offset_c
    assert not instance.excess_heat_state.source
    assert instance.learner_state.holdoff_until_s > clock[0]


def test_aggregated_trigger_coldest_floor_and_partial_sensor_failure(coordinator):
    instance, clock, _ = coordinator
    prepare_room(instance, count=2)
    # Aggregated indoor (23.0) triggers fireplace even when one room stays at target (21.0),
    # because the coldest room is above comfort_min_c (18.0).
    for _ in range(4):
        instance.indoor_sensor_readings = {"hot": 25.0, "cold": 21.0}
        instance.refresh(indoor_temp_c=23.0, indoor_contributing=frozenset({"hot", "cold"}))
        clock[0] += 900
    assert instance.excess_heat_state.source == "fireplace"
    # Coldest room hitting comfort_min_c releases immediately even while aggregate stays hot.
    instance.indoor_sensor_readings = {"hot": 28.0, "cold": 18.0}
    instance.refresh(indoor_temp_c=23.0, indoor_contributing=frozenset({"hot", "cold"}))
    assert not instance.excess_heat_state.source
    # Missing one configured sensor still prevents triggering.
    for _ in range(5):
        instance.indoor_sensor_readings = {"hot": 25.0}
        instance.refresh(indoor_temp_c=25.0, indoor_contributing=frozenset({"hot"}))
        clock[0] += 900
    assert not instance.excess_heat_state.source


def test_sensor_freshness_releases_pause_even_if_general_age_check_is_off(coordinator):
    instance, clock, _ = coordinator
    prepare_room(instance)
    instance.indoor_sensor_readings = {"room": 23.0}
    for _ in range(4):
        instance.refresh(indoor_temp_c=23.0, indoor_contributing=frozenset({"room"}))
        clock[0] += 900
    assert instance.excess_heat_state.source == "fireplace"
    instance.hass.states.get = lambda _: SimpleNamespace(
        last_updated=datetime.now(timezone.utc) - timedelta(hours=7),
    )
    instance.refresh(indoor_temp_c=23.0, indoor_contributing=frozenset({"room"}))
    assert not instance.excess_heat_state.source


@pytest.mark.parametrize("mode", [const.OUTPUT_MODE_HEAT_CURVE_OFFSET,
                                  const.OUTPUT_MODE_INDOOR_CLIMATE])
def test_all_output_modes_support_excess_heat_pause(coordinator, mode):
    instance, clock, _ = coordinator
    prepare_room(instance)
    instance.output_mode = mode
    for _ in range(4):
        instance.indoor_sensor_readings = {"room": 24.0}
        instance.refresh(indoor_temp_c=24.0, indoor_contributing=frozenset({"room"}))
        clock[0] += 900
    assert instance.excess_heat_state.source == "fireplace"
    instance.indoor_sensor_readings = {"room": 21.4}
    instance.refresh(indoor_temp_c=21.4, indoor_contributing=frozenset({"room"}))
    assert not instance.excess_heat_state.source


def test_existing_solar_toggle_gates_pause_and_releases_when_disabled(coordinator):
    instance, clock, _ = coordinator
    prepare_room(instance)
    instance.excess_heat_enabled = False
    instance.solar_input_enabled = True
    instance._params = lambda: heuristic.HeuristicParams(21.0, 18.0, False)
    for _ in range(4):
        instance.indoor_sensor_readings = {"room": 23.0}
        instance.refresh(indoor_temp_c=23.0, indoor_contributing=frozenset({"room"}),
                         sun_elevation_deg=30.0, cloud_coverage_pct=0.0, cloud_ok=True)
        clock[0] += 900
    assert instance.excess_heat_state.source == "solar"
    instance.solar_input_enabled = False
    instance.refresh(indoor_temp_c=23.0, indoor_contributing=frozenset({"room"}),
                     sun_elevation_deg=30.0, cloud_coverage_pct=0.0, cloud_ok=True)
    assert not instance.excess_heat_state.source


@pytest.mark.parametrize("deliberate", [
    {"precharge_active": True}, {"price_catchup_c": -1.0},
    {"weather_preramp_active": True},
])
def test_current_cycle_deliberate_heat_cannot_trigger(coordinator, deliberate):
    instance, clock, _ = coordinator
    prepare_room(instance)
    instance._effective_target_c = 21.0
    instance.indoor_sensor_readings = {"room": 24.0}
    values = dict(
        indoor_temp_c=24.0,
        solar_effect=0.0, cloud_data_available=False,
        indoor_data_available=True, heating_hard_limit_engaged=False,
        precharge_active=False, price_catchup_c=0.0, weather_preramp_active=False,
    )
    values.update(deliberate)
    for _ in range(5):
        instance._advance_excess_heat(SimpleNamespace(**values), frozenset({"room"}))
        clock[0] += 900
    assert not instance.excess_heat_state.source
    assert not instance.excess_heat_state.slow_since_s


@pytest.mark.parametrize("deliberate", [
    {"precharge_active": True}, {"price_catchup_c": -1.0},
    {"weather_preramp_active": True}, {"_price_recovery_adjustment_c": -1.0},
])
def test_deliberate_heat_preview_does_not_release_active_excess_heat_pause(coordinator, deliberate):
    instance, clock, _ = coordinator
    prepare_room(instance)
    instance._effective_target_c = 21.0
    instance.indoor_sensor_readings = {"room": 23.0}
    base = dict(
        indoor_temp_c=23.0,
        solar_effect=0.0, cloud_data_available=False,
        indoor_data_available=True, heating_hard_limit_engaged=False,
        precharge_active=False, price_catchup_c=0.0, weather_preramp_active=False,
    )
    # Trigger fireplace pause cleanly (4 ticks x 15 min = 45 min).
    for _ in range(4):
        instance._advance_excess_heat(SimpleNamespace(**base), frozenset({"room"}))
        clock[0] += 900
    assert instance.excess_heat_state.source == "fireplace"

    # Deliberate pre-heating in preview must not release the active pause
    # while the house is still +1.2 C above target.
    instance.indoor_sensor_readings = {"room": 22.2}
    with_deliberate = dict(base, indoor_temp_c=22.2)
    for key, val in deliberate.items():
        if key.startswith("_"):
            setattr(instance, key, val)
        else:
            with_deliberate[key] = val
    instance._advance_excess_heat(SimpleNamespace(**with_deliberate), frozenset({"room"}))
    assert instance.excess_heat_state.source == "fireplace"

    # Once room cools to target + 0.5, pause releases normally.
    clock[0] += 900
    instance.indoor_sensor_readings = {"room": 21.5}
    cooled = dict(with_deliberate, indoor_temp_c=21.5)
    instance._advance_excess_heat(SimpleNamespace(**cooled), frozenset({"room"}))
    assert instance.excess_heat_state.source is None


@pytest.mark.parametrize("phase", vacation.ACTIVE_PHASES)
def test_vacation_phases_take_precedence_and_do_not_replay_change(coordinator, phase):
    instance, _, _ = coordinator
    instance.vacation_result.phase = phase
    instance.indoor_target_c = 21.5
    instance.refresh()
    assert instance._manual_target_adjustment_c == 0.0
    instance.vacation_result.phase = "inactive"
    instance.refresh()
    assert instance._manual_target_adjustment_c == 0.0


def test_hard_cutoff_cancels_manual_assistance(coordinator):
    instance, _, _ = coordinator
    instance.indoor_target_c = 21.5
    instance.refresh(raw_outdoor_temp_c=30.0)
    assert instance._manual_target_adjustment_c == 0.0
    instance.refresh(raw_outdoor_temp_c=0.0)
    assert instance._manual_target_adjustment_c == 0.0


def test_sensor_loss_suppresses_then_resumes_without_new_deadline(coordinator):
    instance, _, _ = coordinator
    instance.indoor_target_c = 21.5
    instance.refresh()
    deadline = instance._target_recovery.deadline_s
    instance.refresh(indoor_temp_c=None, indoor_ok=False)
    assert instance._manual_target_adjustment_c == 0.0
    assert instance._target_recovery.deadline_s == deadline
    instance.refresh()
    assert instance._manual_target_adjustment_c == -1.0
    assert instance._target_recovery.deadline_s == deadline


def test_recovery_ending_between_learning_ticks_still_freezes_next_step(coordinator):
    instance, clock, seen = coordinator
    instance._learner_last_step_s = clock[0]
    instance.indoor_target_c = 21.5
    instance.refresh()
    assert not seen
    instance.refresh(indoor_temp_c=21.5)
    instance.refresh(indoor_temp_c=21.5)
    assert instance._manual_target_adjustment_c == 0.0
    assert instance._manual_recovery_since_learning
    clock[0] += 900.0
    instance.refresh(indoor_temp_c=21.5)
    assert seen[-1].manual_target_recovery
    assert not instance._manual_recovery_since_learning
    clock[0] += 900.0
    instance.refresh(indoor_temp_c=21.5)
    assert not seen[-1].manual_target_recovery


def test_restored_target_is_consumed_before_manual_changes(coordinator):
    instance, _, _ = coordinator
    instance.is_active = False
    instance.refresh()
    instance.indoor_target_c = 21.5
    instance.is_active = True
    instance.refresh()
    assert instance._manual_target_adjustment_c == 0.0
    instance.indoor_target_c = 22.0
    instance.refresh()
    assert instance._manual_target_adjustment_c < 0.0


@pytest.mark.parametrize("mode", [const.OUTPUT_MODE_OUTDOOR_SPOOF,
                                  const.OUTPUT_MODE_HEAT_CURVE_OFFSET,
                                  const.OUTPUT_MODE_INDOOR_CLIMATE])
def test_external_pause_freezes_learning_in_every_output_mode(coordinator, mode):
    instance, clock, seen = coordinator
    prepare_room(instance)
    instance.output_mode = mode
    instance.indoor_sensor_readings = {"room": 20.0}
    instance.heating_pause = pause.request(pause.HeatingPause(), clock[0], 7200)
    before = instance.learner_state
    instance.refresh(indoor_temp_c=20.0, indoor_contributing=frozenset({"room"}))
    assert instance.heating_pause.active
    assert seen[-1].heating_pause
    assert seen[-1].indoor_climate_output == (mode == const.OUTPUT_MODE_INDOOR_CLIMATE)
    assert instance.learner_state.bins == before.bins
    assert instance.learner_state.total_samples == before.total_samples
    assert not instance.lag_state.indoors_c


def test_external_pause_releases_on_partial_sensor_loss(coordinator):
    instance, clock, _ = coordinator
    prepare_room(instance, count=2)
    instance.indoor_sensor_readings = {"room": 20.0}
    instance.heating_pause = pause.request(pause.HeatingPause(), clock[0], 7200)
    instance.refresh(indoor_temp_c=20.0, indoor_contributing=frozenset({"room"}))
    assert not instance.heating_pause.active
    assert instance._pause_adjustment_c == 0.0


def test_external_recovery_and_settling_preserve_offsets(coordinator):
    instance, clock, seen = coordinator
    prepare_room(instance)
    instance.indoor_sensor_readings = {"room": 20.0}
    instance.heating_pause = pause.request(pause.HeatingPause(), clock[0], 900)
    instance.refresh(indoor_temp_c=20.0, indoor_contributing=frozenset({"room"}))
    before = instance.learner_state
    clock[0] += 900
    instance.refresh(indoor_temp_c=20.0, indoor_contributing=frozenset({"room"}))
    assert not instance.heating_pause.active
    assert instance._pause_adjustment_c == -2.0
    assert seen[-1].heating_pause
    instance.indoor_sensor_readings = {"room": 21.0}
    clock[0] += 900
    instance.refresh(indoor_contributing=frozenset({"room"}))
    assert instance._pause_adjustment_c == 0.0
    assert seen[-1].heating_pause
    assert instance.learner_state.bins == before.bins
    assert instance.learner_state.total_samples == before.total_samples


def test_pause_between_learning_ticks_still_freezes_next_tick(coordinator):
    instance, clock, seen = coordinator
    instance._learner_last_step_s = clock[0]
    prepare_room(instance)
    instance.indoor_sensor_readings = {"room": 21.0}
    instance.heating_pause = pause.request(pause.HeatingPause(), clock[0], 1)
    instance.refresh(indoor_contributing=frozenset({"room"}))
    instance.heating_pause = pause.HeatingPause()
    clock[0] += 900
    instance.refresh(indoor_contributing=frozenset({"room"}))
    assert seen[-1].heating_pause
    assert not instance._pause_since_learning


def test_external_pause_holds_past_duration_using_excess_heat_margin(coordinator):
    instance, clock, _ = coordinator
    prepare_room(instance)
    instance.excess_heat_enabled = True
    # Default excess_heat_margin_c = 1.5 -> hold threshold = 1.0 C above 21.0 = 22.0 C.
    instance.indoor_sensor_readings = {"room": 22.1}
    instance.heating_pause = pause.request(pause.HeatingPause(), clock[0], 3600)
    clock[0] += 3600
    instance.refresh(indoor_temp_c=22.1, indoor_contributing=frozenset({"room"}))
    assert instance.heating_pause.active
    # Drops to 22.0 C -> releases with no recovery boost.
    instance.indoor_sensor_readings = {"room": 22.0}
    clock[0] += 300
    instance.refresh(indoor_temp_c=22.0, indoor_contributing=frozenset({"room"}))
    assert not instance.heating_pause.active
    assert instance.heating_pause.release_reason == "duration elapsed"
    assert instance._pause_adjustment_c == 0.0


def test_external_pause_does_not_hold_when_excess_heat_disabled(coordinator):
    instance, clock, _ = coordinator
    prepare_room(instance)
    instance.excess_heat_enabled = False
    instance.indoor_sensor_readings = {"room": 23.0}
    instance.heating_pause = pause.request(pause.HeatingPause(), clock[0], 3600)
    clock[0] += 3600
    instance.refresh(indoor_temp_c=23.0, indoor_contributing=frozenset({"room"}))
    assert not instance.heating_pause.active
    assert instance.heating_pause.release_reason == "duration elapsed"


def _with_readings(instance, rise_minutes=240.0, count=3):
    """Give the instance clean rise readings, as if measured earlier."""
    now = datetime.now(timezone.utc).timestamp()
    instance.lag_state = replace(
        instance.lag_state,
        readings=tuple(lag.LagReading("rise", rise_minutes, now) for _ in range(count)),
    )


def test_external_pause_preserves_measured_response_estimate(coordinator):
    instance, clock, _ = coordinator
    prepare_room(instance)
    instance.indoor_sensor_readings = {"room": 20.0}
    _with_readings(instance)
    expected = lag.estimate(instance.lag_state, "radiators").rise_minutes
    assert expected > 90.0
    instance.heating_pause = pause.request(pause.HeatingPause(), clock[0], 900)
    instance.refresh(indoor_temp_c=20.0, indoor_contributing=frozenset({"room"}))
    assert instance.lag_result.rise_minutes == expected
    clock[0] += 900
    instance.refresh(indoor_temp_c=20.0, indoor_contributing=frozenset({"room"}))
    assert instance.lag_result.rise_minutes == expected
    window_h = min(6.0, max(2.0, 2.0 * expected / 60.0))
    assert instance.heating_pause.recovery_until_s == clock[0] + window_h * 3600
    instance.heating_pause = pause.HeatingPause()
    instance._pause_since_learning = False
    clock[0] += 900
    instance.refresh(indoor_temp_c=20.0, indoor_contributing=frozenset({"room"}))
    assert instance.lag_result.rise_minutes == expected
    assert instance.lag_result.rise_measured
    assert instance.lag_result.rise_events == 3


def test_unavailable_indoor_sensor_keeps_measured_response(coordinator):
    instance, clock, _ = coordinator
    prepare_room(instance)
    instance.indoor_sensor_readings = {"room": 20.0}
    _with_readings(instance, 150.0, 5)
    expected = lag.estimate(instance.lag_state, "radiators").rise_minutes
    instance.lag_state = lag.push(instance.lag_state, 0.0, 20.0, 21.0)
    # The indoor aggregate disappears: the buffer is wiped, the readings are not.
    instance.indoor_sensor_readings = {}
    for _ in range(3):
        clock[0] += 900
        instance.refresh(indoor_temp_c=None, indoor_contributing=frozenset())
    assert instance.lag_state.indoors_c == ()
    assert instance.lag_result.rise_minutes == expected
    assert instance.lag_result.rise_measured
    assert not instance.lag_result.fall_measured


def test_stale_outdoor_sensor_releases_external_pause(coordinator):
    instance, clock, _ = coordinator
    prepare_room(instance)
    instance.indoor_sensor_readings = {"room": 20.0}
    instance.hass.states.get = lambda entity_id: SimpleNamespace(
        last_updated=datetime.now(timezone.utc) - timedelta(
            hours=7 if entity_id == "sensor.outdoor" else 0),
    )
    instance.heating_pause = pause.request(pause.HeatingPause(), clock[0], 7200)
    instance.refresh(indoor_temp_c=20.0, indoor_contributing=frozenset({"room"}))
    assert not instance.heating_pause.active
    assert instance.heating_pause.release_reason == "outdoor sensor stale or unavailable"
    assert instance._pause_adjustment_c == 0


def test_pause_recovery_converts_indoor_assistance_to_spoof_units(coordinator):
    instance, clock, _ = coordinator
    prepare_room(instance)
    instance.indoor_sensor_readings = {"room": 20.5}
    instance.heating_pause = pause.release(
        pause.HeatingPause(deadline_s=clock[0] + 7200), clock[0], 1, "action",
    )
    instance._advance_heating_pause.__func__.__globals__["SPOOF_PER_INDOOR_C"] = 2.0
    instance.refresh(indoor_temp_c=20.5, indoor_contributing=frozenset({"room"}))
    assert instance._pause_adjustment_c == -2.0


def test_held_indoor_sensor_defers_learning_and_blocks_excess_heat(coordinator):
    instance, clock, _ = coordinator
    prepare_room(instance)
    instance.excess_heat_enabled = True
    instance.indoor_sensor_readings = {"room": 22.5}
    # Take an initial fresh step so lag buffer has 1 sample.
    instance.refresh(indoor_temp_c=22.5, indoor_contributing=frozenset({"room"}))
    assert instance._learner_stepped is True
    assert len(instance.lag_state.indoors_c) == 1

    # Now mark the sensor as transiently held in grace (with a warm reading):
    # even after 15+ min, learning/lag must be deferred (not stepped, not wiped)
    # and excess-heat suppression must NOT engage on held data.
    instance._indoor_held_sensors = frozenset({"room"})
    for _ in range(3):
        clock[0] += 900
        instance.refresh(indoor_temp_c=22.5, indoor_contributing=frozenset({"room"}))
        assert instance._learner_stepped is False
        assert len(instance.lag_state.indoors_c) == 1
        assert instance.excess_heat_state.source is None

    # Once fresh data returns, learning steps cleanly without wiping the buffer.
    instance._indoor_held_sensors = frozenset()
    clock[0] += 20
    instance.refresh(indoor_temp_c=22.5, indoor_contributing=frozenset({"room"}))
    assert instance._learner_stepped is True
    assert len(instance.lag_state.indoors_c) == 2


def test_target_change_between_steps_refreshes_proportional_without_clearing_holdoff(
    coordinator,
):
    instance, clock, seen = coordinator
    # Step 1: learner runs at target 24.0 while indoor is 20.4 -> negative P (more heat).
    instance.indoor_target_c = 24.0
    instance.vacation_result = SimpleNamespace(phase="inactive", target_c=24.0)
    instance._target_recovery = recovery.TargetRecovery(24.0, was_enabled=True)
    assert instance.refresh(indoor_temp_c=20.4) is True
    assert instance.learner_result is not None
    assert instance.learner_result.proportional_c < 0.0
    assert instance.learner_result.offset_c < 0.0
    assert instance.learner_state.prev_target_c == 24.0

    # 90 seconds later (between learner steps), user reverts target to 19.5:
    # proportional_c must immediately flip positive (less heat) instead of
    # fighting the reversal for 15 minutes, while learner_state.prev_target_c
    # stays at 24.0 so the next scheduled step still triggers hold-off.
    clock[0] += 90
    instance.indoor_target_c = 19.5
    instance.vacation_result = SimpleNamespace(phase="inactive", target_c=19.5)
    assert instance.refresh(indoor_temp_c=20.4) is False
    assert instance.learner_result.proportional_c > 0.0
    assert instance.learner_result.offset_c > 0.0
    assert instance.learner_state.prev_target_c == 24.0

    # Changing target back to 24.0 before the next learner step also refreshes cleanly.
    clock[0] += 30
    instance.indoor_target_c = 24.0
    instance.vacation_result = SimpleNamespace(phase="inactive", target_c=24.0)
    assert instance.refresh(indoor_temp_c=20.4) is False
    assert instance.learner_result.proportional_c < 0.0
    assert instance.learner_result.offset_c < 0.0

    # Back to 19.5 and advance past the learner step interval: learner steps
    # and triggers target-change hold-off from prev_target_c (24.0 -> 19.5).
    clock[0] += 900
    instance.indoor_target_c = 19.5
    instance.vacation_result = SimpleNamespace(phase="inactive", target_c=19.5)
    assert instance.refresh(indoor_temp_c=20.4) is True
    assert instance.learner_state.prev_target_c == 19.5
    assert instance.learner_result.frozen is True
    assert "target" in (instance.learner_result.freeze_reason or "").lower()


def test_target_change_during_sensor_loss_retries_proportional_on_recovery(
    coordinator,
):
    instance, clock, _ = coordinator
    instance.indoor_target_c = 24.0
    instance.vacation_result = SimpleNamespace(phase="inactive", target_c=24.0)
    instance._target_recovery = recovery.TargetRecovery(24.0, was_enabled=True)
    assert instance.refresh(indoor_temp_c=20.4) is True
    assert instance.learner_result.proportional_c < 0.0

    # Target changes while indoor sensor is unavailable: proportional clears to 0
    # and stays pending until a usable reading returns.
    clock[0] += 60
    instance.indoor_target_c = 19.5
    instance.vacation_result = SimpleNamespace(phase="inactive", target_c=19.5)
    assert instance.refresh(indoor_temp_c=None, indoor_ok=False) is False
    assert instance.learner_result.proportional_c == 0.0
    assert instance._learner_proportional_pending is True

    # Indoor sensor recovers before the next learner step: proportional is
    # recomputed for 19.5 without waiting for the 15-minute learner clock.
    clock[0] += 60
    assert instance.refresh(indoor_temp_c=20.4, indoor_ok=True) is False
    assert instance.learner_result.proportional_c > 0.0
    assert instance._learner_proportional_pending is False


def test_recoverable_sag_ignores_stale_outdoor_bin_cache(coordinator):
    instance, _, _ = coordinator
    cold_bin = learner.bin_index_for(-16.0)
    cached = SimpleNamespace(bin_index=cold_bin, close_rate_c_per_h=0.5)

    assert instance._recoverable_sag_for(None, -16.0, 3.0) == 0.0
    assert instance._recoverable_sag_for(cached, -16.0, 3.0) == pytest.approx(1.5)
    # Outdoor has moved into a different bin between learner steps: ignore
    # the cached bin's rate rather than applying it to the new bin.
    assert instance._recoverable_sag_for(cached, -2.0, 3.0) == 0.0

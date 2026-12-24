"""Exercise the production full-reset method without importing Home Assistant."""

from __future__ import annotations

import ast
import asyncio
from datetime import datetime, timezone
import sys
import time
from pathlib import Path
from types import MethodType, SimpleNamespace
from unittest.mock import AsyncMock

import pytest

sys.path.insert(0, str(Path(__file__).parent))

from loader import load  # noqa: E402

heuristic = load("heuristic")
lag = load("lag")
learner = load("learner")
store = load("learner_store")
daily_pattern = load("daily_pattern")
excess_heat = load("excess_heat")
target_recovery = load("target_recovery")


@pytest.fixture
def coordinator():
    path = Path(__file__).parent.parent / "custom_components/truetemp/coordinator.py"
    tree = ast.parse(path.read_text(encoding="utf-8"))
    control = next(node for node in tree.body if isinstance(node, ast.ClassDef)
                   and node.name == "TrueTempCoordinator")
    methods = [
        next(node for node in control.body if getattr(node, "name", None) == name)
        for name in ("async_reset_learning", "async_reset_response_time", "_state_payload")
    ]
    namespace = dict(
        learner_initial_state=learner.initial_state,
        lag_initial_state=lag.initial_state,
        lag_clear_readings=lag.clear_readings,
        learner_serialize=store.serialize,
        daily_pattern_initial_state=daily_pattern.initial_state,
        daily_pattern_to_dict=daily_pattern.to_dict,
        excess_heat_to_dict=excess_heat.to_dict,
        time=time,
        dt_util=SimpleNamespace(utcnow=lambda: datetime(2026, 12, 24, 13, 0, tzinfo=timezone.utc)),
        LearnerState=learner.LearnerState,
        LagState=lag.LagState,
        DailyPatternState=daily_pattern.DailyPatternState,
        TargetRecovery=target_recovery.TargetRecovery,
        UPDATE_INTERVAL_MINUTES=15.0,
    )
    exec(compile(ast.Module(body=methods, type_ignores=[]), str(path), "exec"), namespace)
    instance = SimpleNamespace(
        learner_state=learner.LearnerState(
            bins=tuple(learner.OutdoorBin(hold_offset_c=-5.0, samples=100)
                       for _ in range(learner.N_BINS)),
            baseline_bins=tuple(learner.BaselineBin(indoor_c=18.0, samples=20)
                                for _ in range(learner.N_BINS)),
            shared_offset_c=-5.0,
            total_samples=800,
        ),
        lag_state=lag.LagState(
            offsets_c=(-5.0,), indoors_c=(20.0,), targets_c=(21.0,),
            readings=(lag.LagReading("rise", 225.0, 1000.0),),
            heating_type="radiators", sample_counter=500, evaluated_through=400,
        ),
        daily_pattern_state=daily_pattern.update(
            daily_pattern.initial_state(), "2026-11-30", False, 20.5, 0.3, 1.0
        ),
        excess_heat_state=excess_heat.ExcessHeatState(),
        learner_result=object(),
        lag_result=object(),
        daily_pattern_result=object(),
        _learner_last_step_s=1000.0,
        _learner_result_target_c=21.0,
        _learner_proportional_pending=True,
        indoor_target_c=19.5,
        max_authority_c=learner.MAX_AUTHORITY_C,
        _target_recovery=target_recovery.TargetRecovery(
            previous_target_c=19.5,
            was_enabled=True,
            direction=-1.0,
            deadline_s=9999.0,
            within_c=0.1,
        ),
        _manual_target_adjustment_c=1.8,
        _manual_recovery_since_learning=True,
        price_spread_history=heuristic.PriceSpreadHistory(
            daily_spreads_c=(0.5,), daily_medians_c=(0.3,)
        ),
        _outdoor_reference=lambda: None,
        _store=SimpleNamespace(async_save=AsyncMock()),
        async_request_refresh=AsyncMock(),
    )
    instance._state_payload = MethodType(namespace["_state_payload"], instance)
    instance.async_reset_learning = MethodType(namespace["async_reset_learning"], instance)
    instance.async_reset_response_time = MethodType(
        namespace["async_reset_response_time"], instance
    )
    return instance


def test_full_reset_zeroes_every_band_and_persists_it(coordinator):
    asyncio.run(coordinator.async_reset_learning())

    assert coordinator.learner_state == learner.initial_state()
    assert coordinator.lag_state == lag.initial_state(15.0)
    assert coordinator.learner_result is None
    assert coordinator.lag_result is None
    assert coordinator.lag_state.readings == ()
    assert coordinator.daily_pattern_state == daily_pattern.initial_state()
    assert coordinator.daily_pattern_result is None
    assert coordinator._learner_last_step_s is None
    assert coordinator._learner_result_target_c is None
    assert coordinator._learner_proportional_pending is False
    assert coordinator._target_recovery == target_recovery.TargetRecovery(
        19.5, was_enabled=True
    )
    assert coordinator._manual_target_adjustment_c == 0.0
    assert coordinator._manual_recovery_since_learning is False
    coordinator._store.async_save.assert_awaited_once()
    coordinator.async_request_refresh.assert_awaited_once()
    payload = coordinator._store.async_save.call_args.args[0]
    restored, restored_lag, restored_prices = store.deserialize(payload)
    assert daily_pattern.from_dict(payload["daily_pattern"]) == daily_pattern.initial_state()
    assert restored == coordinator.learner_state
    assert restored_lag == coordinator.lag_state
    assert restored_prices == coordinator.price_spread_history
    for outdoor in (-30.0, -15.0, -7.5, 0.0, 7.5, 15.0, 30.0):
        assert learner.hold_offset_at(restored.bins, restored.shared_offset_c, outdoor) == 0.0


def test_full_reset_save_failure_preserves_existing_learning(coordinator):
    previous = vars(coordinator).copy()
    coordinator._store.async_save.side_effect = OSError("save failed")

    with pytest.raises(OSError, match="save failed"):
        asyncio.run(coordinator.async_reset_learning())

    for attribute in ("learner_state", "lag_state", "learner_result", "lag_result",
                      "_learner_last_step_s", "_learner_result_target_c",
                      "_learner_proportional_pending",
                      "_target_recovery", "_manual_target_adjustment_c",
                      "_manual_recovery_since_learning", "price_spread_history",
                      "daily_pattern_state", "daily_pattern_result"):
        assert getattr(coordinator, attribute) is previous[attribute]
    coordinator.async_request_refresh.assert_not_awaited()


def test_reset_response_time_clears_only_readings_and_buffer(coordinator):
    learner_before = coordinator.learner_state
    prices_before = coordinator.price_spread_history
    pattern_before = coordinator.daily_pattern_state
    asyncio.run(coordinator.async_reset_response_time())

    assert coordinator.learner_state is learner_before
    assert coordinator.price_spread_history is prices_before
    assert coordinator.lag_state.readings == ()
    assert coordinator.lag_state.indoors_c == ()
    assert coordinator.lag_result is None
    coordinator.async_request_refresh.assert_awaited_once()
    payload = coordinator._store.async_save.call_args.args[0]
    restored, restored_lag, _ = store.deserialize(payload)
    assert coordinator.daily_pattern_state is pattern_before
    assert daily_pattern.from_dict(payload["daily_pattern"]) == pattern_before
    assert restored == learner_before
    assert restored_lag == coordinator.lag_state
    assert restored_lag.readings == ()
    # Back at the default until new clean readings arrive.
    result = lag.estimate(restored_lag, "radiators")
    assert (result.rise_minutes, result.fall_minutes) == lag.fallback_minutes("radiators")


def test_reset_response_time_save_failure_changes_nothing(coordinator):
    previous = vars(coordinator).copy()
    coordinator._store.async_save.side_effect = OSError("save failed")
    with pytest.raises(OSError, match="save failed"):
        asyncio.run(coordinator.async_reset_response_time())
    for attribute in ("learner_state", "lag_state", "lag_result"):
        assert getattr(coordinator, attribute) is previous[attribute]
    coordinator.async_request_refresh.assert_not_awaited()

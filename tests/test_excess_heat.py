"""Measured warm-up patterns, latch safety and learning recovery."""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))
from loader import load  # noqa: E402

heat = load("excess_heat")


def tick(state, minute, indoor=23.0, **kw):
    inputs = dict(
        now_s=minute * 60, indoor_c=indoor, target_c=21.5,
        sensors=frozenset({"room"}), available=True, fireplace_enabled=True,
        solar_enabled=False, solar_gain_c=0.0, solar_falling=False,
        excluded=False, rise_hours=0.75,
    )
    inputs.update(kw)
    return heat.advance(state, **inputs)


def slow(**kw):
    state = heat.ExcessHeatState()
    for minute in (0, 15, 30, 45):
        state = tick(state, minute, **kw)
    return state


def test_slow_flat_reporting_sensor_can_pause_all_evening():
    state = slow()
    assert state.source == "fireplace"
    for minute in range(60, 601, 15):
        state = tick(state, minute)
        assert state.source == "fireplace"


def test_fast_freezes_before_trigger_and_releases_with_rise_holdoff():
    state = tick(heat.ExcessHeatState(), 0, 21.5)
    state = tick(state, 15, 22.5)
    assert state.learning_frozen(900) and not state.source
    state = tick(state, 30, 23.0)
    assert state.source == "fireplace"
    state = tick(state, 45, 22.0)
    assert state.source is None
    assert state.learning_frozen(45 * 60 + 2699)
    assert not state.learning_frozen(90 * 60)


def test_fast_below_target_freezes_then_holds_without_pause():
    state = tick(heat.ExcessHeatState(), 0, 20.0)
    state = tick(state, 15, 20.5)
    assert state.fast_rise and not state.source
    state = tick(state, 30, 20.5)
    assert not state.fast_rise and not state.source
    assert state.learning_frozen(31 * 60)


def test_dip_resets_slow_timer_and_cooking_burst_does_not_trigger():
    state = tick(heat.ExcessHeatState(), 0, 21.5)
    state = tick(state, 15, 23.0)
    state = tick(state, 25, 22.4)
    assert not state.source and state.fast_since_s is None
    for minute in (30, 45, 60):
        state = tick(state, minute)
    assert state.source is None
    state = tick(state, 75)
    assert state.source == "fireplace"


@pytest.mark.parametrize("overrides", [
    {"available": False}, {"indoor_c": None}, {"excluded": True},
    {"fireplace_enabled": False}, {"target_c": 22.0},
    {"sensors": frozenset({"other"})},
])
def test_pause_releases_on_invalid_inputs_or_control_change(overrides):
    state = tick(slow(), 60, **overrides)
    assert not state.source
    assert state.learning_frozen(60 * 60)


def test_detect_excluded_blocks_trigger_without_releasing_active_pause():
    # Blocks starting a new pause and resets pre-trigger timers.
    blocked = slow(detect_excluded=True)
    assert not blocked.source and blocked.slow_since_s is None

    # Clears fast_rise with learning holdoff when pre-heating begins.
    fast = tick(heat.ExcessHeatState(), 0, 21.5)
    fast = tick(fast, 15, 22.5)
    assert fast.fast_rise and not fast.source
    cleared = tick(fast, 20, 23.0, detect_excluded=True)
    assert not cleared.fast_rise and not cleared.source
    assert cleared.learning_frozen(20 * 60)

    # Does not release an already-active pause while room stays warm.
    active = slow()
    assert active.source == "fireplace"
    kept = tick(active, 60, indoor=22.7, detect_excluded=True)
    assert kept.source == "fireplace"
    # Normal cooling release still works even while detect_excluded is True.
    released = tick(kept, 75, indoor=22.0, detect_excluded=True)
    assert released.source is None
    assert released.learning_frozen(75 * 60)


def test_gap_resets_evidence_and_releases_active_pause():
    assert not tick(slow(), 90).source
    state = tick(heat.ExcessHeatState(), 0)
    state = tick(state, 60)
    assert not state.source and state.slow_since_s == 3600


@pytest.mark.parametrize("pattern", ["fast", "slow"])
def test_solar_alone_supports_both_patterns(pattern):
    kw = dict(fireplace_enabled=False, solar_enabled=True, solar_gain_c=0.5)
    if pattern == "slow":
        state = slow(**kw)
    else:
        state = tick(heat.ExcessHeatState(), 0, 21.5, **kw)
        state = tick(state, 15, 22.5, **kw)
        state = tick(state, 30, 23.0, **kw)
    assert state.source == "solar"
    state = tick(state, 45 if pattern == "fast" else 60, 22.5, **kw)
    assert state.source == "solar"  # Still sunny / not falling.
    state = tick(state, 60 if pattern == "fast" else 75, 22.5, solar_falling=True, **kw)
    assert not state.source


@pytest.mark.parametrize("gain,enabled", [(0.0, True), (0.5, False)])
def test_sunset_or_disabling_solar_releases_even_when_hot(gain, enabled):
    state = slow(fireplace_enabled=False, solar_enabled=True, solar_gain_c=0.5)
    state = tick(state, 60, 24.0, fireplace_enabled=False,
                 solar_enabled=enabled, solar_gain_c=gain)
    assert not state.source


def test_solar_never_keeps_heat_paused_once_room_cools_even_if_forecast_rises():
    state = slow(fireplace_enabled=False, solar_enabled=True, solar_gain_c=0.5)
    state = tick(state, 60, 22.0, fireplace_enabled=False,
                 solar_enabled=True, solar_gain_c=1.0, solar_falling=False)
    assert not state.source
    assert state.learning_frozen(3600)


def test_outdoor_failure_drops_pause_but_preserves_recovery():
    state = heat.source_lost(slow(), 3600, 0.75)
    assert not state.source
    assert state.holdoff_until_s == 6300
    state = heat.source_lost(state, 3700, 0.75)
    assert state.holdoff_until_s == 6300  # Repeated failures do not extend forever.
    state = tick(state, 75)
    assert state.learning_frozen(4500)


def test_disabled_features_leave_learning_alone():
    state = heat.ExcessHeatState()
    for minute in range(0, 61, 15):
        state = tick(state, minute, 23 + minute / 15, fireplace_enabled=False)
        assert not state.source and not state.learning_frozen(minute * 60)


def test_high_frequency_refreshes_keep_rate_history_bounded():
    state = heat.ExcessHeatState()
    for second in range(3601):
        state = tick(state, second / 60, 20 + second / 3600)
    assert state.fast_rise
    assert state.drift_c_per_h == pytest.approx(1.0)
    assert len(state.samples) <= 31


def test_source_change_does_not_inherit_another_sources_timer():
    state = heat.ExcessHeatState()
    for minute in (0, 15, 30):
        state = tick(state, minute)
    state = tick(state, 45, solar_enabled=True, solar_gain_c=0.5)
    assert not state.source
    assert state.slow_since_s == 45 * 60


def test_slow_margin_is_configurable():
    assert not slow(margin_c=2.0).source


def test_low_slow_margin_does_not_immediately_release_on_falling_solar():
    kw = dict(fireplace_enabled=False, solar_enabled=True, solar_gain_c=0.5, margin_c=0.6)
    state = slow(indoor=22.1, solar_falling=True, **kw)  # target 21.5 + 0.6
    assert state.source == "solar"
    # Stays paused at trigger margin even while solar is falling.
    state = tick(state, 60, indoor=22.1, solar_falling=True, **kw)
    assert state.source == "solar"
    # Releases once indoor drops to target + 0.5.
    state = tick(state, 75, indoor=22.0, solar_falling=True, **kw)
    assert not state.source


def test_coldest_room_floor_blocks_start_and_releases_active_pause():
    # Coldest room at/below floor prevents triggering even when aggregate is hot.
    blocked = slow(indoor=24.0, coldest_c=18.0, minimum_c=18.0)
    assert not blocked.source and blocked.slow_since_s is None

    # Above floor allows normal pause on aggregated temperature.
    active = slow(indoor=24.0, coldest_c=19.5, minimum_c=18.0)
    assert active.source == "fireplace"

    # Dropping coldest room to floor releases immediately with learning holdoff.
    released = tick(active, 60, indoor=24.0, coldest_c=18.0, minimum_c=18.0)
    assert not released.source
    assert released.learning_frozen(60 * 60)

    # Missing coldest reading when a floor is configured also releases.
    missing = tick(active, 60, indoor=24.0, coldest_c=None, minimum_c=18.0)
    assert not missing.source
    assert missing.learning_frozen(60 * 60)


def test_fast_rise_cleared_with_holdoff_when_coldest_hits_floor():
    state = tick(heat.ExcessHeatState(), 0, 21.5, coldest_c=19.0, minimum_c=18.0)
    state = tick(state, 15, 22.5, coldest_c=19.0, minimum_c=18.0)
    assert state.fast_rise and not state.source
    state = tick(state, 20, 23.0, coldest_c=18.0, minimum_c=18.0)
    assert not state.fast_rise and not state.source
    assert state.learning_frozen(20 * 60)


def test_persist_roundtrip_keeps_active_fireplace_pause_across_short_restart():
    active = slow()  # fireplace active at minute 45 (now_s=2700)
    payload = heat.to_dict(active, now_s=2700.0, wall_s=1_700_000_000.0)
    assert payload is not None
    assert payload["source"] == "fireplace"

    # Restart takes 2 minutes; new process monotonic clock starts low (10s).
    restored = heat.from_dict(payload, now_s=10.0, wall_s=1_700_000_120.0)
    assert restored is not None
    assert restored.source == "fireplace"
    assert restored.learning_frozen(10.0)

    # First refresh 30s after load with room still hot keeps pause active.
    after = tick(restored, 40 / 60, indoor=23.0)
    assert after.source == "fireplace"
    assert after.learning_frozen(40.0)


def test_persist_restored_pause_releases_immediately_if_room_already_cooled():
    active = slow()
    payload = heat.to_dict(active, now_s=2700.0, wall_s=1_700_000_000.0)
    restored = heat.from_dict(payload, now_s=10.0, wall_s=1_700_000_120.0)
    assert restored is not None

    # Indoor already cooled to target + 0.5 -> releases on first tick with holdoff.
    after = tick(restored, 15 / 60, indoor=22.0)
    assert after.source is None
    assert after.learning_frozen(15.0)


def test_persist_discards_active_pause_after_long_outage_or_clock_rollback():
    active = slow()
    payload = heat.to_dict(active, now_s=2700.0, wall_s=1_700_000_000.0)
    # 21 minutes > MAX_GAP_S (20 min) -> pause discarded.
    assert heat.from_dict(payload, now_s=10.0, wall_s=1_700_001_260.0) is None
    # Clock went backwards -> discarded.
    assert heat.from_dict(payload, now_s=10.0, wall_s=1_699_999_900.0) is None


def test_persist_preserves_remaining_learning_holdoff_across_restart():
    released = tick(slow(), 60, indoor=22.0)  # holdoff = 3600 + 2700 = 6300
    assert released.source is None
    assert released.learning_frozen(3600.0)

    payload = heat.to_dict(released, now_s=3600.0, wall_s=1_700_000_000.0)
    assert payload is not None
    assert "source" not in payload
    assert payload["holdoff_remaining_s"] == pytest.approx(2700.0)

    # 30 minutes elapsed during outage: pause wouldn't survive, but 15 min holdoff remains.
    restored = heat.from_dict(payload, now_s=50.0, wall_s=1_700_001_800.0)
    assert restored is not None
    assert restored.source is None
    assert restored.learning_frozen(50.0)
    assert restored.learning_frozen(50.0 + 899.0)
    assert not restored.learning_frozen(50.0 + 901.0)


def test_persist_ignores_idle_or_pre_trigger_state():
    idle = heat.ExcessHeatState()
    assert heat.to_dict(idle, now_s=100.0, wall_s=1_700_000_000.0) is None

    # 30 minutes of slow rise (not yet triggered at 45 min) -> not persisted.
    pending = tick(tick(tick(heat.ExcessHeatState(), 0), 15), 30)
    assert pending.source is None
    assert heat.to_dict(pending, now_s=1800.0, wall_s=1_700_000_000.0) is None


def test_persist_rejects_malformed_payloads():
    for bad in (
        None,
        "bad",
        {},
        {"saved_at_s": True},
        {"saved_at_s": float("nan")},
        {"saved_at_s": 1_700_000_000.0, "source": "bogus", "target_c": 21.0, "sensors": ["a"]},
        {"saved_at_s": 1_700_000_000.0, "source": "fireplace", "target_c": 21.0, "sensors": []},
    ):
        assert heat.from_dict(bad, now_s=10.0, wall_s=1_700_000_010.0) is None

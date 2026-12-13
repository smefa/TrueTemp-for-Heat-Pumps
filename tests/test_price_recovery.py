"""Recovery after a price brake or precharge closes the gap it left, then stops."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))

from loader import load  # noqa: E402

recovery = load("price_recovery")
PriceRecovery = recovery.PriceRecovery
holding = recovery.holding


def resolve(state=None, **overrides):
    inputs = dict(
        now_s=100.0,
        shift_c=0.0,
        target_c=21.0,
        indoor_temp_c=20.2,
        indoor_available=True,
        enabled=True,
        rise_hours=1.5,
    )
    inputs.update(overrides)
    return recovery.resolve(state or PriceRecovery(shift_sign=1.0), **inputs)


@pytest.mark.parametrize(
    "sign, indoor, expected",
    [(1.0, 20.2, -1.6), (1.0, 20.0, -2.0), (-1.0, 21.5, 1.0)],
)
def test_end_of_shift_pushes_toward_target_within_cap(sign, indoor, expected):
    state, adjustment = resolve(PriceRecovery(shift_sign=sign), indoor_temp_c=indoor)
    assert adjustment == pytest.approx(expected)
    assert state.direction == sign


@pytest.mark.parametrize("shift", [3.0, -0.4])
def test_while_shifted_no_push_and_direction_is_remembered(shift):
    state, adjustment = resolve(PriceRecovery(), shift_c=shift, indoor_temp_c=19.0)
    assert adjustment == 0.0
    assert state.shift_sign == (1.0 if shift > 0 else -1.0)
    assert not holding(state)


def test_tiny_shift_is_not_a_shift():
    state, _ = resolve(PriceRecovery(), shift_c=0.04)
    assert state == PriceRecovery()


def test_gap_that_arrives_after_the_end_still_starts_recovery():
    """Dead time: the brake ends before the rooms have cooled."""
    state, adjustment = resolve(indoor_temp_c=20.95)
    assert adjustment == 0.0
    assert holding(state)
    state, adjustment = resolve(state, now_s=1000.0, indoor_temp_c=20.5)
    assert adjustment == pytest.approx(-1.0)
    assert holding(state)


def test_watch_period_ends_after_one_rise_time_without_a_gap():
    state, _ = resolve(indoor_temp_c=21.0)
    assert state.pending_until_s == pytest.approx(100.0 + 1.5 * 3600.0)
    state, adjustment = resolve(state, now_s=state.pending_until_s, indoor_temp_c=21.0)
    assert adjustment == 0.0
    assert state == PriceRecovery()


def test_gap_against_the_shift_is_left_to_normal_control():
    state, adjustment = resolve(indoor_temp_c=21.5)
    assert adjustment == 0.0
    assert state.direction == 0.0


def test_without_prior_shift_nothing_starts():
    state, adjustment = resolve(PriceRecovery(), indoor_temp_c=19.0)
    assert adjustment == 0.0
    assert state == PriceRecovery()


def test_tapers_then_stops_near_target():
    state, first = resolve()
    state, second = resolve(state, now_s=200.0, indoor_temp_c=20.7)
    assert first < second < 0.0
    state, done = resolve(state, now_s=300.0, indoor_temp_c=20.92)
    assert done == 0.0
    assert state == PriceRecovery()


def test_crossing_target_stops():
    state, _ = resolve()
    state, adjustment = resolve(state, now_s=200.0, indoor_temp_c=21.2)
    assert adjustment == 0.0
    assert state == PriceRecovery()


@pytest.mark.parametrize("rise_hours, window_h", [(0.5, 2.0), (1.5, 3.0), (5.0, 6.0)])
def test_deadline_is_bounded(rise_hours, window_h):
    state, _ = resolve(rise_hours=rise_hours)
    assert state.deadline_s == pytest.approx(100.0 + window_h * 3600.0)
    state, adjustment = resolve(state, now_s=state.deadline_s)
    assert adjustment == 0.0
    assert state == PriceRecovery()


def test_new_shift_cancels_recovery():
    state, _ = resolve()
    state, adjustment = resolve(state, now_s=200.0, shift_c=2.0)
    assert adjustment == 0.0
    assert state == PriceRecovery(shift_sign=1.0)


def test_disabled_resets():
    state, _ = resolve()
    state, adjustment = resolve(state, now_s=200.0, enabled=False)
    assert adjustment == 0.0
    assert state == PriceRecovery()


def test_missing_indoor_holds_without_pushing():
    state, _ = resolve()
    held, adjustment = resolve(state, now_s=200.0, indoor_available=False)
    assert adjustment == 0.0
    assert held == state


def test_missing_indoor_at_end_of_shift_keeps_watching():
    pending, adjustment = resolve(indoor_available=False)
    assert adjustment == 0.0
    assert holding(pending)
    _, adjustment = resolve(pending, now_s=200.0)
    assert adjustment < 0.0


def test_expired_watch_does_not_start_when_indoor_returns_late():
    pending, _ = resolve(rise_hours=1.0, indoor_available=False)
    held, _ = resolve(pending, now_s=100.0 + 0.5 * 3600.0, indoor_available=False)
    assert holding(held)
    state, adjustment = resolve(held, now_s=100.0 + 1.5 * 3600.0, indoor_temp_c=20.0)
    assert adjustment == 0.0
    assert state == PriceRecovery()

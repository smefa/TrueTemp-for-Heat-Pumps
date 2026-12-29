"""Unit tests for the acting daily pattern."""

from __future__ import annotations

import datetime as dt
import json
import math
import random
from dataclasses import replace
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))

from loader import load  # noqa: E402

dp = load("daily_pattern")
heuristic = load("heuristic")
learner = load("learner")

MONDAY = dt.date(2026, 11, 2)


def evening(hour):
    """Too warm in the evening, too cold in the morning."""
    return 0.3 * math.cos((hour - 21.0) / 24.0 * 2.0 * math.pi)


def _feed(days, warmth, state=None, start=MONDAY, skip_hours=(), seed=1, noise=0.0,
          level=0.0):
    """Feed `days` of 15-minute samples; `warmth(hour, date)` is the true pattern."""
    rng = random.Random(seed)
    state = state or dp.initial_state()
    for d in range(days):
        date = start + dt.timedelta(days=d)
        for step in range(96):
            hour = step / 4.0
            if int(hour) in skip_hours:
                continue
            value = warmth(hour) + level + rng.gauss(0.0, noise)
            state = dp.update(state, date.isoformat(), date.weekday() >= 5, hour, value, 1.0)
    return state


def _close(state, date):
    """Close the open day by starting the next one with a single sample."""
    return dp.update(state, date.isoformat(), date.weekday() >= 5, 0.0, 0.0, 1.0)


def test_new_install_adds_nothing_until_a_day_is_finished():
    state = _feed(1, evening)
    result = dp.evaluate(state, 21.0, False)
    assert result.offset_c == 0.0
    assert result.days_learned == 0
    assert result.reason.startswith("Learning")


def test_learns_shape_from_finished_days_and_acts_on_it():
    state = _close(_feed(5, evening), MONDAY + dt.timedelta(days=5))
    assert state.weekday.days == 5
    slots = state.weekday.slots_c
    assert sum(slots) == pytest.approx(0.0, abs=1e-9)
    # Too warm in the evening means less heat then, too cold mornings more.
    assert slots[21] > 0.1
    assert slots[9] < -0.1
    result = dp.evaluate(state, 21.5, False)
    assert result.offset_c == pytest.approx(slots[21])
    assert "less heat" in result.reason


def test_one_day_moves_the_table_by_the_gain():
    state = _close(_feed(1, evening), MONDAY + dt.timedelta(days=1))
    # Hour 21 covers 21:00-21:45, centred near 21.375.
    expected = dp.GAIN * sum(evening(21 + q / 4) for q in range(4)) / 4
    assert state.weekday.slots_c[21] == pytest.approx(expected, abs=0.01)


def test_day_level_teaches_nothing():
    state = _close(_feed(3, lambda h: 0.0, level=0.8), MONDAY + dt.timedelta(days=3))
    assert max(abs(v) for v in state.weekday.slots_c) < 1e-9
    assert state.weekday.days == 3


def test_poorly_covered_day_is_skipped():
    state = _close(_feed(1, evening, skip_hours=range(0, 5)), MONDAY + dt.timedelta(days=1))
    assert state.weekday.days == 0
    assert max(abs(v) for v in state.weekday.slots_c) == 0.0


def test_no_fade_between_days():
    state = _close(_feed(5, evening), MONDAY + dt.timedelta(days=5))
    before = state.weekday.slots_c
    # Days with no pattern at all leave a learned table unchanged.
    later = _close(_feed(1, lambda h: 0.0, state=state, start=MONDAY + dt.timedelta(days=7)),
                   MONDAY + dt.timedelta(days=8))
    assert later.weekday.slots_c == pytest.approx(before)


def test_slots_are_capped():
    big = lambda h: 4.0 * math.cos((h - 21.0) / 24.0 * 2.0 * math.pi)  # noqa: E731
    state = _close(_feed(5, big), MONDAY + dt.timedelta(days=5))
    assert max(abs(v) for v in state.weekday.slots_c) <= dp.CAP_C + 1e-9


def test_weekend_starts_from_weekdays_then_learns_its_own():
    state = _feed(5, evening)
    weekday_slots = _close(state, MONDAY + dt.timedelta(days=5)).weekday.slots_c
    # Before any weekend day is finished, a weekend hour reads the weekday table.
    assert dp.evaluate(state, 21.5, True).offset_c == pytest.approx(
        dp.evaluate(state, 21.5, False).offset_c
    )
    morning = lambda h: -evening(h)  # noqa: E731
    state = _feed(2, morning, state=state, start=MONDAY + dt.timedelta(days=5))
    state = _close(state, MONDAY + dt.timedelta(days=7))
    assert state.weekend.days == 2
    assert state.weekday.slots_c == pytest.approx(weekday_slots)
    assert state.weekend.slots_c[21] < weekday_slots[21]


def test_offset_is_taken_from_the_target_moments_table():
    state = dp.DailyPatternState(
        weekday=dp.DayTable(slots_c=tuple(0.5 if i == 1 else 0.0 for i in range(24)), days=3),
        weekend=dp.DayTable(slots_c=tuple(-0.5 if i == 1 else 0.0 for i in range(24)), days=1),
    )
    assert dp.evaluate(state, 1.5, False).offset_c == pytest.approx(0.5)
    assert dp.evaluate(state, 1.5, True).offset_c == pytest.approx(-0.5)
    # Halfway between hour centres 1.5 and 2.5.
    assert dp.evaluate(state, 2.0, False).offset_c == pytest.approx(0.25)


def test_brake_halves_tables_when_the_swing_grows():
    state = _feed(10, evening, noise=0.01)
    state = _close(state, MONDAY + dt.timedelta(days=10))
    assert state.brakes == 0
    slots = state.weekday.slots_c
    worse = lambda h: 4.0 * evening(h)  # noqa: E731
    later = _feed(3, worse, state=state, start=MONDAY + dt.timedelta(days=10))
    later = _close(later, MONDAY + dt.timedelta(days=13))
    assert later.brakes >= 1
    assert max(abs(v) for v in later.weekday.slots_c) < max(abs(v) for v in slots) * 2


def test_round_trip_through_json():
    state = _feed(3, evening, noise=0.05)
    raw = json.loads(json.dumps(dp.to_dict(state)))
    assert dp.from_dict(raw) == state


@pytest.mark.parametrize(
    "mutate",
    [
        lambda raw: raw["weekday"].update(slots_c=[0.0] * 23),
        lambda raw: raw["weekday"].update(days=-1),
        lambda raw: raw.update(sums_c=[float("nan")] * 24),
        lambda raw: raw.update(counts=[True] * 24),
        lambda raw: raw.pop("weekend"),
        lambda raw: raw.update(day=5),
    ],
)
def test_corrupt_store_is_discarded(mutate):
    raw = dp.to_dict(_feed(1, evening))
    mutate(raw)
    assert dp.from_dict(raw) is None


def test_absent_store_is_none():
    assert dp.from_dict(None) is None
    assert dp.from_dict([]) is None


def _shadow_store(samples=100, hours=24):
    return {
        "bins": [
            {"mean_c": evening(i + 0.5), "mean_sq_c2": evening(i + 0.5) ** 2,
             "samples": samples if i < hours else 0}
            for i in range(24)
        ],
        "level_c": 0.1,
        "score_base_sq_c2": 0.0,
        "score_shadow_sq_c2": 0.0,
        "score_samples": 0,
    }


def test_old_shadow_store_seeds_both_tables():
    state = dp.from_dict(_shadow_store())
    assert state.weekday.seeded and state.weekend.seeded
    assert state.weekday.days == 0
    assert state.weekday.slots_c[21] == pytest.approx(dp.SEED_GAIN * evening(21.5), abs=0.01)
    assert state.weekend.slots_c == state.weekday.slots_c
    result = dp.evaluate(state, 21.5, True)
    assert result.offset_c > 0.1
    assert not result.reason.startswith("Learning")


def test_seeded_weekend_is_not_overwritten_by_weekday_learning():
    state = dp.from_dict(_shadow_store())
    state = _feed(1, lambda h: 0.0, state=state, start=MONDAY + dt.timedelta(days=5))
    state = _close(state, MONDAY + dt.timedelta(days=6))
    assert state.weekend.days == 1
    assert state.weekend.slots_c[21] == pytest.approx(dp.SEED_GAIN * evening(21.5), abs=0.01)


def test_thin_shadow_store_starts_empty():
    state = dp.from_dict(_shadow_store(hours=10))
    assert state == dp.initial_state()


def test_heuristic_adds_pattern_to_output_and_reason():
    params = heuristic.HeuristicParams(
        indoor_target_c=21.0, comfort_min_c=18.0, enable_price_compensation=False,
    )
    inputs = heuristic.HeuristicInputs(
        indoor_temp_c=21.0, indoor_data_available=True, raw_outdoor_temp_c=0.0,
        wind_speed_ms=0.0, wind_data_available=True, sun_elevation_deg=0.0,
        sun_azimuth_deg=180.0, cloud_coverage_pct=0.0, cloud_data_available=True,
        current_price=None, price_data_available=False, learned_offset_c=1.0,
    )
    base = heuristic.compute(inputs, params)
    with_pattern = heuristic.compute(replace(inputs, daily_pattern_c=0.4), params)
    assert with_pattern.compensated_outdoor_temp_c == pytest.approx(
        base.compensated_outdoor_temp_c + 0.4
    )
    assert with_pattern.daily_pattern_c == 0.4
    assert "daily pattern +0.40" in with_pattern.reason


def _bins(samples):
    return tuple(replace(learner.OutdoorBin(), samples=n) for n in samples)


def test_pattern_learns_where_learned_bands_carry_half_the_blend():
    done = learner.BAND_LEARNED_SAMPLES
    bins = _bins([0, 0, done - 7, done, done, done, done, done])
    # 2.5 °C is the centre of 0..5: only that band is read.
    assert learner.bands_learned_at(bins, 2.5)
    # -1 °C blends 0..5 with -5..0; both learned.
    assert learner.bands_learned_at(bins, -1.0)
    # -4 °C is 70% on -5..0 (learned) and 30% on -10..-5: nearer band wins.
    assert learner.bands_learned_at(bins, -4.0)
    # -6 °C is 70% on -10..-5, which is not learned yet.
    assert not learner.bands_learned_at(bins, -6.0)
    assert not learner.bands_learned_at(bins, -7.5)


def test_seeded_band_without_samples_does_not_count():
    bins = tuple(replace(learner.OutdoorBin(), seeded=True) for _ in range(8))
    assert not learner.bands_learned_at(bins, 2.5)


def test_capping_keeps_the_table_centred():
    slots = dp._centre_and_cap([0.05] * 23 + [-1.15])
    assert sum(slots) == pytest.approx(0.0, abs=1e-6)
    assert min(slots) >= -dp.CAP_C - 1e-9


def test_day_closes_on_rollover_without_a_new_sample():
    state = _feed(1, evening)
    state = dp.roll_over(state, (MONDAY + dt.timedelta(days=1)).isoformat(), False, 1.0)
    assert state.weekday.days == 1
    assert state.counts == (0,) * 24


@pytest.mark.parametrize(
    "mutate",
    [
        lambda raw: raw.update(version=99),
        lambda raw: raw.update(day_weekend="false"),
        lambda raw: raw["weekend"].update(seeded="false"),
    ],
)
def test_unsupported_version_or_mistyped_flag_is_discarded(mutate):
    raw = dp.to_dict(_feed(1, evening))
    mutate(raw)
    assert dp.from_dict(raw) is None


def _coordinator_methods(utc_now, rise_minutes=120.0):
    """Compile the coordinator's pattern methods without Home Assistant."""
    import ast
    import logging
    from types import MethodType, SimpleNamespace
    from zoneinfo import ZoneInfo

    path = Path(__file__).parent.parent / "custom_components/truetemp/coordinator.py"
    tree = ast.parse(path.read_text(encoding="utf-8"))
    cls = next(n for n in tree.body if isinstance(n, ast.ClassDef)
               and n.name == "TrueTempCoordinator")
    wanted = ("_advance_daily_pattern", "_evaluate_daily_pattern")
    methods = [n for n in cls.body if getattr(n, "name", None) in wanted]
    module = ast.Module(
        body=[ast.ImportFrom(module="__future__", names=[ast.alias(name="annotations")],
                             level=0)] + methods,
        type_ignores=[],
    )
    zone = ZoneInfo("Europe/Stockholm")
    namespace = dict(
        dt_util=SimpleNamespace(utcnow=lambda: utc_now, as_local=lambda t: t.astimezone(zone)),
        timedelta=dt.timedelta,
        daily_pattern_update=dp.update, daily_pattern_roll_over=dp.roll_over,
        daily_pattern_evaluate=dp.evaluate, bands_learned_at=learner.bands_learned_at,
        SPOOF_PER_INDOOR_C=1.0, _LOGGER=logging.getLogger(__name__),
    )
    exec(compile(ast.fix_missing_locations(module), str(path), "exec"), namespace)
    instance = SimpleNamespace(
        daily_pattern_state=dp.initial_state(), daily_pattern_result=None,
        learner_step_active=True, learner_result=None,
        learner_state=learner.initial_state(),
        _lag_result=lambda: SimpleNamespace(rise_minutes=rise_minutes),
    )
    for name in wanted:
        setattr(instance, name, MethodType(namespace[name], instance))
    return instance


def test_arrival_hour_follows_summer_time_change():
    # 2026-03-29 01:30 CET (00:30 UTC); clocks jump 02:00 -> 03:00, so two
    # hours later is 04:30 local, not 03:30.
    instance = _coordinator_methods(dt.datetime(2026, 3, 29, 0, 30, tzinfo=dt.timezone.utc))
    instance._advance_daily_pattern(0.0)
    assert instance.daily_pattern_result.target_hour == pytest.approx(4.5)


@pytest.mark.parametrize(
    ("hold_offset_c", "offset_c", "authority_c", "ceiling_c", "saturated", "should_learn"),
    [
        (1.8, 2.0, 5.0, 5.0, False, True),
        (5.0, 5.0, 5.0, 5.0, False, False),     # warm-side authority clamp
        (-5.0, -5.0, 5.0, 5.0, False, False),   # cold-side authority clamp
        (-3.0, -3.0, 5.0, 3.0, True, False),    # cold-side capacity saturation
        (-3.0, -3.06, 5.0, 3.0, False, False),  # pinned at band ceiling without saturated flag
    ],
)
def test_daily_pattern_freezes_when_learner_clamped_or_saturated(
    hold_offset_c, offset_c, authority_c, ceiling_c, saturated, should_learn
):
    from types import SimpleNamespace

    instance = _coordinator_methods(dt.datetime(2026, 12, 18, 12, 0, tzinfo=dt.timezone.utc))
    learned_bins = tuple(
        learner.OutdoorBin(hold_offset_c=0.0, samples=learner.BAND_LEARNED_SAMPLES)
        for _ in range(learner.N_BINS)
    )
    instance.learner_state = learner.LearnerState(bins=learned_bins)
    instance.learner_result = SimpleNamespace(
        frozen=False,
        saturated=saturated,
        hold_offset_c=hold_offset_c,
        offset_c=offset_c,
        authority_c=authority_c,
        ceiling_c=ceiling_c,
        error_c=-0.8 if offset_c >= 0 else 0.8,
    )
    instance._advance_daily_pattern(2.0)
    assert (sum(instance.daily_pattern_state.counts) > 0) is should_learn


def test_coordinator_closes_day_even_when_the_band_is_not_learned():
    instance = _coordinator_methods(dt.datetime(2026, 11, 3, 6, 0, tzinfo=dt.timezone.utc))
    instance.daily_pattern_state = _feed(1, evening)
    instance._advance_daily_pattern(0.0)  # fresh learner: no band is learned
    assert instance.daily_pattern_state.weekday.days == 1
    assert sum(instance.daily_pattern_state.counts) == 0

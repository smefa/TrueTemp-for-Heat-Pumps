"""Tests for the hourly outdoor-offset forecast (`shift_forecast.py`).

The forecast replays `heuristic.compute()` at future times; these tests check
the replay plumbing (which inputs move with time, which are held), not the
heuristic itself, which `test_heuristic.py` covers.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))

from loader import load  # noqa: E402

heuristic = load("heuristic")
learner = load("learner")
sf = load("shift_forecast")


def make_params(**overrides):
    defaults = dict(
        indoor_target_c=21.0,
        user_indoor_target_c=21.0,
        comfort_min_c=18.0,
        enable_price_compensation=False,
    )
    defaults.update(overrides)
    return heuristic.HeuristicParams(**defaults)


def make_inputs(**overrides):
    defaults = dict(
        indoor_temp_c=21.0,
        indoor_data_available=True,
        raw_outdoor_temp_c=3.0,
        wind_speed_ms=0.0,
        wind_data_available=True,
        sun_elevation_deg=0.0,
        sun_azimuth_deg=180.0,
        cloud_coverage_pct=0.0,
        cloud_data_available=True,
        current_price=None,
        price_data_available=False,
    )
    defaults.update(overrides)
    return heuristic.HeuristicInputs(**defaults)


def run(**overrides):
    kwargs = dict(
        base_inputs=make_inputs(),
        params=make_params(),
        first_hour_h=0.0,
        outdoor_forecast=None,
        wind_forecast_ms=None,
        cloud_forecast_pct=None,
        solar_forecast=None,
        price_slots=(),
        price_history=heuristic.initial_price_spread_history(),
        price_significance_floor_c=0.0,
        sun_at=lambda t: (-10.0, 0.0),
        learned_offset_at=lambda outdoor: 0.0,
        target_at=lambda t: 21.0,
    )
    kwargs.update(overrides)
    return sf.forecast_offsets(**kwargs)


def spiky_slots(peak_hour: int = 30, hours: int = 48, base: float = 1.0, peak: float = 5.0):
    """Hourly prices for today (hours 0-23) and tomorrow (24-47), one spike."""
    return tuple(
        sf.PriceSlot(float(h), peak if h == peak_hour else base, "d0" if h < 24 else "d1")
        for h in range(hours)
    )


class TestHelpers:
    def test_value_at_interpolates_and_holds_ends(self):
        series = ((0.0, 0.0), (2.0, 4.0))
        assert sf.value_at(series, -1.0) == 0.0
        assert sf.value_at(series, 1.0) == pytest.approx(2.0)
        assert sf.value_at(series, 5.0) == 4.0
        assert sf.value_at(None, 1.0) is None

    def test_shift_series_keeps_latest_past_entry(self):
        series = ((0.0, 1.0), (1.0, 2.0), (2.0, 3.0), (3.0, 4.0))
        assert sf.shift_series(series, 1.5) == ((-0.5, 2.0), (0.5, 3.0), (1.5, 4.0))
        assert sf.shift_series(series, -1.0) == (
            (1.0, 1.0), (2.0, 2.0), (3.0, 3.0), (4.0, 4.0)
        )
        assert sf.shift_series((), 1.0) is None

    def test_price_until_uses_shortest_gap(self):
        assert sf.price_until_h(()) is None
        assert sf.price_until_h((sf.PriceSlot(0.0, 1.0, "d"),)) == 1.0
        quarter = tuple(sf.PriceSlot(i * 0.25, 1.0, "d") for i in range(8))
        assert sf.price_until_h(quarter) == pytest.approx(2.0)

    def test_sample_times_cover_each_hour_four_times(self):
        times = sf.sample_times_h(-0.5, hours=2)
        assert times == (-0.5, -0.25, 0.0, 0.25, 0.5, 0.75, 1.0, 1.25)


class TestForecast:
    def test_flat_setup_forecasts_zero_for_48_hours(self):
        result = run()
        assert result.offsets_c == (0.0,) * 48
        assert result.price_until_h is None

    def test_learned_offset_follows_forecast_outdoor(self):
        outdoor = ((0.0, -10.0), (47.0, 5.0))
        result = run(
            outdoor_forecast=outdoor,
            learned_offset_at=lambda o: -2.0 if o < 0.0 else 1.0,
        )
        assert result.offsets_c[0] == -2.0
        assert result.offsets_c[-1] == 1.0

    def test_daily_pattern_follows_the_hour_not_the_current_value(self):
        result = run(
            base_inputs=make_inputs(daily_pattern_c=1.5),
            daily_pattern_at=lambda t: 1.0 if t < 24.0 else -1.0,
        )
        assert result.offsets_c[0] == 1.0
        assert result.offsets_c[-1] == -1.0

    def test_hourly_average_and_rounding(self):
        # Offset follows sample time inside the hour: 0, 0.25, 0.5, 0.75 of a
        # degree → mean 0.375 → 0.38.
        result = run(
            outdoor_forecast=((0.0, 0.0), (48.0, 48.0)),
            learned_offset_at=lambda o: o - int(o),
            hours=1,
        )
        assert result.offsets_c == (0.38,)

    def test_negative_zero_is_normalised(self):
        result = run(learned_offset_at=lambda o: -0.001, hours=1)
        assert str(result.offsets_c[0]) == "0.0"

    def test_vacation_setback_forecasts_feedforward(self):
        # Setback to 16 °C for hours 10-20: the offset rises (less heat) only there.
        result = run(target_at=lambda t: 16.0 if 10.0 <= t < 20.0 else 21.0)
        assert result.offsets_c[5] == 0.0
        assert result.offsets_c[15] > 0.0
        assert result.offsets_c[25] == 0.0

    def test_price_acts_only_while_price_is_published(self):
        slots = spiky_slots(peak_hour=30, hours=36)
        result = run(
            params=make_params(enable_price_compensation=True),
            price_slots=slots,
        )
        assert result.price_until_h == 36.0
        # The spike is braked (warmer spoof) relative to the cheap hours.
        assert result.offsets_c[30] > result.offsets_c[20]
        # No price after the last slot.
        assert all(offset == 0.0 for offset in result.offsets_c[36:])

    def test_price_off_without_compensation_enabled(self):
        result = run(price_slots=spiky_slots(peak_hour=30))
        assert result.offsets_c == (0.0,) * 48

    def test_hard_limit_engages_on_warm_forecast(self):
        warm = heuristic.HEATING_HARD_LIMIT_C + 1.0
        result = run(
            outdoor_forecast=((0.0, 0.0), (10.0, 0.0), (11.0, warm), (48.0, warm)),
        )
        assert result.offsets_c[5] == 0.0
        # Forced to the 25 °C ceiling: offset = 25 - raw.
        assert result.offsets_c[20] == pytest.approx(25.0 - warm)

    def test_recoverable_sag_follows_forecast_outdoor_bin(self):
        """A mild-weather live recoverable_sag_c must not leak into a colder
        forecast hour when recoverable_sag_at provides per-bin evidence."""
        slots = spiky_slots(peak_hour=10, hours=24)
        # Forecast is -16 °C at hour 10; low cold caution has ramp=(-16--20)/8=0.5.
        outdoor = ((0.0, 2.0), (10.0, -16.0), (24.0, -16.0))
        params = make_params(
            enable_price_compensation=True,
            price_comfort_tier="high",
            cold_caution="low",
        )
        # Base inputs carry a tiny mild-weather recoverable sag (0.4 °C), while
        # the cold bin has no measured limit (0.0 -> neutral feasibility).
        with_lookup = run(
            base_inputs=make_inputs(raw_outdoor_temp_c=2.0, recoverable_sag_c=0.4),
            params=params,
            outdoor_forecast=outdoor,
            price_slots=slots,
            recoverable_sag_at=lambda o: 0.4 if o > -5.0 else 0.0,
            hours=24,
        )
        without_lookup = run(
            base_inputs=make_inputs(raw_outdoor_temp_c=2.0, recoverable_sag_c=0.4),
            params=params,
            outdoor_forecast=outdoor,
            price_slots=slots,
            hours=24,
        )
        assert with_lookup.offsets_c[10] > without_lookup.offsets_c[10]


class TestLearnerForecastOffset:
    def test_fresh_learner_forecasts_zero(self):
        assert learner.forecast_hold_offset(learner.initial_state(), 0.0) == 0.0

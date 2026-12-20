"""Forecast of the outdoor offset TrueTemp will publish, hour by hour.

The offset is `compensated outdoor - raw outdoor`: what TrueTemp adds to the
real outdoor temperature before the heat pump sees it. An external planner
(EMHASS, for example) that already models heat demand from the weather
forecast adds this offset to its forecast temperature to see the price brake,
pre-charge, learned offset, wind, sun, pre-ramps and vacation setback ahead of
time.

How: replay `heuristic.compute()` at future times, open loop. Each hour is
sampled every 15 minutes, like the live update cycle, and averaged. Per sample:

- Weather (outdoor, wind, cloud) is read off the hourly forecast at that time,
  and the forecast series are shifted so the pre-ramps look ahead from it.
- Learned offset is the learner's steady offset at the forecast outdoor
  temperature (`learner.forecast_hold_offset`).
- Price uses the slots the live code would see then: that day's and any later
  day already published. Past the last published slot price contributes 0.
- Vacation target is the plan's target at that time.
- Indoor is assumed to sit on target, so there is no catch-up, proportional
  term, manual recovery or sun pre-cool hold. Excess heat and heating pauses
  are not forecast.

Pure module, like `heuristic.py`: no Home Assistant and no datetime. Times are
hours from now; the coordinator converts.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, replace

# Package-relative import at runtime; the bare fallback is for tests, which
# load the pure modules by path (see tests/loader.py).
try:  # pragma: no cover - trivial import shim
    from .heuristic import (
        HeuristicInputs,
        HeuristicParams,
        PriceSpreadHistory,
        compute,
        price_significance,
        seasonal_reference_price_c,
        today_price_spread_and_median_c,
        update_price_spread_history,
    )
except ImportError:  # pragma: no cover
    from heuristic import (  # type: ignore[no-redef]
        HeuristicInputs,
        HeuristicParams,
        PriceSpreadHistory,
        compute,
        price_significance,
        seasonal_reference_price_c,
        today_price_spread_and_median_c,
        update_price_spread_history,
    )

FORECAST_HOURS = 48
SAMPLES_PER_HOUR = 4
# Weather fetched for the forecast must reach past the last sample plus the
# longest look-ahead the replay can do from there: the outdoor pre-ramp reads
# the same hours one day later (`heuristic.DAILY_CYCLE_H`).
WEATHER_HORIZON_HOURS = FORECAST_HOURS + 30.0

Series = tuple[tuple[float, float], ...]


@dataclass(frozen=True)
class PriceSlot:
    """One price slot: start in hours from now, price, and its local date as
    an ISO string (only compared, never parsed)."""

    start_h: float
    price: float
    day: str


@dataclass(frozen=True)
class ForecastResult:
    """Hourly offsets, rounded to 0.01 °C, and where price stops counting."""

    offsets_c: tuple[float, ...]
    # End of the last published price slot, hours from now. None without
    # price data. Offsets after this carry no price term.
    price_until_h: float | None


def sample_times_h(first_hour_h: float, hours: int = FORECAST_HOURS) -> tuple[float, ...]:
    """Every sample time, hours from now, for `hours` hours from `first_hour_h`
    (the start of the current hour, so <= 0)."""
    step = 1.0 / SAMPLES_PER_HOUR
    return tuple(
        first_hour_h + hour + i * step
        for hour in range(hours)
        for i in range(SAMPLES_PER_HOUR)
    )


def value_at(series: Series | None, t_h: float) -> float | None:
    """Linear interpolation, holding the end values outside the series' span."""
    if not series:
        return None
    if t_h <= series[0][0]:
        return series[0][1]
    for (t0, v0), (t1, v1) in zip(series, series[1:]):
        if t0 <= t_h <= t1:
            if t1 == t0:
                return v0
            return v0 + (v1 - v0) * (t_h - t0) / (t1 - t0)
    return series[-1][1]


def shift_series(series: Series | None, t_h: float) -> Series | None:
    """The series as seen from `t_h`: times relative to it, keeping one entry
    at or before it (the latest), like the coordinator's `_forecast_offsets`."""
    if not series:
        return None
    shifted = [(t - t_h, v) for t, v in series]
    last_past = -1
    for index, (t, _v) in enumerate(shifted):
        if t > 0:
            break
        last_past = index
    if last_past > 0:
        shifted = shifted[last_past:]
    return tuple(shifted)


def price_until_h(slots: tuple[PriceSlot, ...]) -> float | None:
    """End of the last price slot, hours from now, or None without slots.
    Slot length is the shortest gap between starts (hourly or 15-minute
    prices), one hour when there is only one slot."""
    if not slots:
        return None
    starts = sorted(s.start_h for s in slots)
    gaps = [b - a for a, b in zip(starts, starts[1:]) if b > a]
    return starts[-1] + (min(gaps) if gaps else 1.0)


class _PriceView:
    """What the live price logic would see at a future time."""

    def __init__(
        self,
        slots: tuple[PriceSlot, ...],
        history: PriceSpreadHistory,
        significance_floor_c: float,
    ) -> None:
        self._slots = tuple(sorted(slots, key=lambda s: s.start_h))
        self._history = history
        self._floor = significance_floor_c
        self._significance: dict[str, tuple[float, float | None, float | None, float | None]] = {}
        self.until_h = price_until_h(self._slots)

    def _day_significance(
        self, day: str, visible: Series
    ) -> tuple[float, float | None, float | None, float | None]:
        """(factor, today spread, seasonal spread, seasonal price) for `day`,
        as the live cycle would compute them, with that day folded into the
        history the way `update_price_spread_history` would by then."""
        cached = self._significance.get(day)
        if cached is not None:
            return cached
        result: tuple[float, float | None, float | None, float | None] = (1.0, None, None, None)
        band = today_price_spread_and_median_c(visible)
        if band is not None:
            spread, median = band
            history = update_price_spread_history(self._history, day, spread, median)
            factor, seasonal_spread = price_significance(spread, median, history, self._floor)
            result = (factor, spread, seasonal_spread, seasonal_reference_price_c(history))
        self._significance[day] = result
        return result

    def inputs_at(self, t_h: float) -> dict:
        """HeuristicInputs price fields at `t_h`."""
        off = {
            "current_price": None,
            "price_data_available": False,
            "price_forecast": None,
            "price_significance_factor": 1.0,
            "today_price_spread_c": None,
            "seasonal_reference_spread_c": None,
            "seasonal_reference_price_c": None,
        }
        if self.until_h is None or t_h >= self.until_h:
            return off
        current = None
        for slot in self._slots:
            if slot.start_h > t_h:
                break
            current = slot
        if current is None:
            return off
        visible = tuple(
            (s.start_h - t_h, s.price) for s in self._slots if s.day >= current.day
        )
        factor, spread, seasonal_spread, seasonal_price = self._day_significance(
            current.day, visible
        )
        return {
            "current_price": current.price,
            "price_data_available": True,
            "price_forecast": visible,
            "price_significance_factor": factor,
            "today_price_spread_c": spread,
            "seasonal_reference_spread_c": seasonal_spread,
            "seasonal_reference_price_c": seasonal_price,
        }


def forecast_offsets(
    *,
    base_inputs: HeuristicInputs,
    params: HeuristicParams,
    first_hour_h: float,
    outdoor_forecast: Series | None,
    wind_forecast_ms: Series | None,
    cloud_forecast_pct: Series | None,
    solar_forecast: Series | None,
    price_slots: tuple[PriceSlot, ...],
    price_history: PriceSpreadHistory,
    price_significance_floor_c: float,
    sun_at: Callable[[float], tuple[float, float]],
    learned_offset_at: Callable[[float], float],
    target_at: Callable[[float], float],
    daily_pattern_at: Callable[[float], float] = lambda _t_h: 0.0,
    recoverable_sag_at: Callable[[float], float] | None = None,
    hours: int = FORECAST_HOURS,
) -> ForecastResult:
    """Replay `compute()` over the next `hours` hours. See the module docstring.

    `base_inputs` carries this cycle's values that the forecast holds fixed:
    the lag timings, recoverable sag, the current outdoor reading (used when
    there is no outdoor forecast) and the current wind/cloud reading (used
    when the forecast has none). `sun_at(t_h)` returns (elevation, azimuth),
    `target_at(t_h)` the vacation-effective indoor target, and
    `learned_offset_at(outdoor_c)` the learner's steady offset and
    `daily_pattern_at(t_h)` the daily pattern's offset for that moment.
    """
    prices = _PriceView(price_slots, price_history, price_significance_floor_c)
    prev_hard_limit = base_inputs.prev_heating_hard_limit_engaged
    per_hour: list[list[float]] = [[] for _ in range(hours)]
    times = sample_times_h(first_hour_h, hours)

    for index, t_h in enumerate(times):
        raw_c = value_at(outdoor_forecast, t_h)
        if raw_c is None:
            raw_c = base_inputs.raw_outdoor_temp_c
        wind_ms = value_at(wind_forecast_ms, t_h)
        cloud_pct = value_at(cloud_forecast_pct, t_h)
        elevation, azimuth = sun_at(t_h)
        inputs = replace(
            base_inputs,
            indoor_temp_c=None,
            indoor_data_available=False,
            raw_outdoor_temp_c=raw_c,
            wind_speed_ms=base_inputs.wind_speed_ms if wind_ms is None else wind_ms,
            wind_data_available=base_inputs.wind_data_available or wind_ms is not None,
            sun_elevation_deg=elevation,
            sun_azimuth_deg=azimuth,
            cloud_coverage_pct=(
                base_inputs.cloud_coverage_pct if cloud_pct is None else cloud_pct
            ),
            cloud_data_available=base_inputs.cloud_data_available or cloud_pct is not None,
            outdoor_forecast=shift_series(outdoor_forecast, t_h),
            wind_forecast_ms=shift_series(wind_forecast_ms, t_h),
            solar_forecast=shift_series(solar_forecast, t_h),
            sun_precool_hold_c=0.0,
            learned_offset_c=learned_offset_at(raw_c),
            daily_pattern_c=daily_pattern_at(t_h),
            recoverable_sag_c=(
                base_inputs.recoverable_sag_c
                if recoverable_sag_at is None
                else recoverable_sag_at(raw_c)
            ),
            prev_heating_hard_limit_engaged=prev_hard_limit,
            excess_heat_source=None,
            **prices.inputs_at(t_h),
        )
        step_params = replace(
            params,
            indoor_target_c=target_at(t_h),
            enable_vacation_catchup=False,
            manual_target_adjustment_c=0.0,
            # A transient push after a price brake (compute() also drops it
            # without an indoor reading): not part of any future hour.
            price_recovery_adjustment_c=0.0,
        )
        result = compute(inputs, step_params)
        prev_hard_limit = result.heating_hard_limit_engaged
        per_hour[index // SAMPLES_PER_HOUR].append(
            result.compensated_outdoor_temp_c - result.raw_outdoor_temp_c
        )

    return ForecastResult(
        offsets_c=tuple(round(sum(v) / len(v), 2) + 0.0 for v in per_hour),
        price_until_h=prices.until_h,
    )

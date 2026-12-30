"""DataUpdateCoordinator for TrueTemp.

Reads indoor/outdoor temperature, an optional weather forecast (wind and cloud
only), sun geometry and an optional day-ahead price; advances the offset
learner and the lag estimator; and composes the published compensated outdoor
temperature via the pure `heuristic.compute()`.

## The one timing rule that matters

The learner advances on a FIXED cadence and nothing else. Home Assistant
refreshes this coordinator both on its polling interval and whenever a watched
source entity changes state, and the second kind can fire many times a minute.
The 2026-08-07 validation traced its single largest data-quality failure to
exactly that: an estimator stepped on every event-driven refresh saw a median
6.6-minute interval against a 0.1 degC sensor resolution, which left 63% of its
transitions reading exactly zero change.

So `_async_update_data` always recomposes and republishes the output — a source
recovering should be reflected immediately — but only calls into `learner.step`
and `lag.push` once `LEARNER_STEP_SECONDS` have genuinely elapsed.
"""

from __future__ import annotations

from functools import partial
import logging
import math
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime, timedelta

import aiohttp
from homeassistant.exceptions import ServiceValidationError
from astral.sun import azimuth as astral_azimuth
from astral.sun import elevation as astral_elevation
from homeassistant.components import persistent_notification
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import (
    ATTR_TEMPERATURE,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
    UnitOfSpeed,
    UnitOfTemperature,
)
from homeassistant.core import CoreState, HomeAssistant, State
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.storage import Store
try:
    from homeassistant.helpers.sun import get_astral_observer
except ImportError:  # pragma: no cover - Home Assistant before get_astral_observer

    def get_astral_observer(hass: HomeAssistant):  # type: ignore[no-redef]
        """Observer for the configured location, from the older helper."""
        from homeassistant.helpers.sun import get_astral_location

        location, _ = get_astral_location(hass)
        return location.observer

from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util
from homeassistant.util.unit_conversion import SpeedConverter, TemperatureConverter

from .log_once import ProblemLog
from .excess_heat import (
    ExcessHeatState,
    advance as advance_excess_heat,
    from_dict as excess_heat_from_dict,
    source_lost as excess_heat_source_lost,
    to_dict as excess_heat_to_dict,
)
from .heating_pause import (
    HeatingPause,
    DEFAULT_DURATION_S,
    DEFAULT_EXCESS_HEAT_DURATION_S,
    HOLD_HYSTERESIS_C,
    advance as advance_heating_pause,
    request as request_heating_pause,
    release as release_heating_pause,
)
from .const import (
    CONF_ENABLE_EXCESS_HEAT,
    CONF_EXCESS_HEAT_MARGIN_C,
    CONF_EXCESS_HEAT_PAUSE_OFFSET_C,
    DEFAULT_ENABLE_EXCESS_HEAT,
    DEFAULT_EXCESS_HEAT_MARGIN_C,
    DEFAULT_EXCESS_HEAT_PAUSE_OFFSET_C,
    CURVE_LIMIT_ERROR_C,
    CURVE_LIMIT_MARGIN_C,
    CURVE_LIMIT_MESSAGE_MAX,
    CURVE_LIMIT_MESSAGE_MIN,
    CURVE_LIMIT_NOTIFY_HOURS,
    CURVE_LIMIT_TITLE,
    CONF_COMFORT_MIN_C,
    CONF_BACKUP_HEAT_ENTITY,
    CONF_DEFROST_STATES,
    CONF_ENABLE_DATA_LOGGING,
    CONF_HEAT_PUMP_POWER_ENTITY,
    CONF_HEATING_STATES,
    CONF_HOT_WATER_STATES,
    CONF_PUMP_MODE_ENTITY,
    CONF_ENABLE_PRICE_COMPENSATION,
    CONF_ENABLE_SOLAR_INPUT,
    CONF_ENABLE_WIND_INPUT,
    CONF_ENABLE_WEATHER_LOOKAHEAD,
    CONF_HEAT_CURVE_OFFSET_ENTITY,
    CONF_HEAT_CURVE_OFFSET_INVERT,
    CONF_HEATING_TYPE,
    CONF_INDOOR_AGGREGATION,
    CONF_INDOOR_CLIMATE_ENTITY,
    CONF_INDOOR_TARGET_TEMPERATURE,
    CONF_INDOOR_TEMP_SENSOR,
    CONF_INDOOR_TEMP_SENSORS_EXTRA,
    CONF_NORDPOOL_PRICE_ENTITY,
    CONF_OHMONWIFI_HOST,
    CONF_INDOOR_SENSOR_MAX_AGE_HOURS,
    CONF_OUTDOOR_SENSOR_MAX_AGE_HOURS,
    CONF_OUTDOOR_TEMP_SENSOR,
    CONF_OUTPUT_MODE,
    CONF_OUTPUT_NUMBER_ENTITY,
    CONF_PRICE_SIGNIFICANCE_FLOOR,
    CONF_VACATION_PLANS,
    CONF_MAX_AUTHORITY_C,
    CONF_WEATHER_ENTITY,
    DATA_LIVE_OPTIONS_SKIP_RELOAD,
    DEFAULT_COMFORT_MIN_C,
    DEFAULT_ENABLE_DATA_LOGGING,
    DEFAULT_ENABLE_PRICE_COMPENSATION,
    DEFAULT_ENABLE_SOLAR_INPUT,
    DEFAULT_ENABLE_WIND_INPUT,
    DEFAULT_OUTDOOR_SENSOR_MAX_AGE_HOURS,
    DEFAULT_ENABLE_WEATHER_LOOKAHEAD,
    DEFAULT_HEAT_CURVE_OFFSET_INVERT,
    DEFAULT_INDOOR_AGGREGATION,
    DEFAULT_INDOOR_SENSOR_MAX_AGE_HOURS,
    DEFAULT_INDOOR_TARGET_TEMPERATURE,
    DEFAULT_MAX_AUTHORITY_C,
    DEFAULT_OUTPUT_MODE,
    DEFAULT_PRICE_SIGNIFICANCE_FLOOR,
    DOMAIN,
    LEARNER_STEP_SECONDS,
    MAX_CONFIGURABLE_AUTHORITY_C,
    MIN_CONFIGURABLE_AUTHORITY_C,
    OUTPUT_MODE_HEAT_CURVE_OFFSET,
    OUTPUT_MODE_INDOOR_CLIMATE,
    OUTPUT_MODE_OUTDOOR_SPOOF,
    STARTUP_GRACE_PERIOD_MINUTES,
    UPDATE_INTERVAL_MINUTES,
)
from .data_logger import async_log_record, log_file_path
from .heat_pump import (
    EnergyRate,
    EventLogThrottle,
    HeatPumpReading,
    backup_reading,
    energy_kwh,
    is_energy_counter,
    mode_reading,
    power_kw,
)
from .heuristic import (
    COLD_CAUTION_MID,
    OUTPUT_SANITY_MAX_C,
    OUTPUT_SANITY_MIN_C,
    PRICE_TIER_MID,
    SOLAR_GAIN_C,
    HeuristicInputs,
    HeuristicParams,
    HeuristicResult,
    PriceSpreadHistory,
    compute,
    heat_curve_offset_c,
    heating_hard_limit_offset_c,
    indoor_setpoint,
    initial_price_spread_history,
    price_significance,
    resolve_heating_hard_limit_engaged,
    resolve_pause_outdoor_temp_c,
    seasonal_reference_price_c,
    solar_effect_of,
    today_price_spread_and_median_c,
    update_price_spread_history,
)
from .sun_hold import SunHoldState
from .sun_hold import next_hold as next_sun_hold
from .holiday import (
    HOLIDAY_PHASE_RAMPING,
    HOLIDAY_PHASE_SETBACK,
    HolidayResult,
)
from .daily_pattern import (
    DailyPatternResult,
    DailyPatternState,
    evaluate as daily_pattern_evaluate,
    from_dict as daily_pattern_from_dict,
    initial_state as daily_pattern_initial_state,
    roll_over as daily_pattern_roll_over,
    to_dict as daily_pattern_to_dict,
    update as daily_pattern_update,
)
from .indoor_aggregation import aggregate as _aggregate_indoor_temps_c
from .lag import (
    DEFAULT_HEATING_TYPE,
    LagResult,
    LagState,
    clear_readings as lag_clear_readings,
    estimate as lag_estimate,
    harvest as lag_harvest,
    initial_state as lag_initial_state,
    push as lag_push,
)
from .learner import (
    SPOOF_PER_INDOOR_C,
    TAU_I_LAG_MULTIPLE,
    LearnerInputs,
    LearnerResult,
    LearnerState,
    initial_state as learner_initial_state,
    forecast_hold_offset,
    bands_learned_at,
    bin_index_for,
    recoverable_sag_c,
    refresh_proportional as learner_refresh_proportional,
    reset_bin as learner_reset_bin,
    step as learner_step,
    widen_unlearned_ceilings as learner_widen_unlearned_ceilings,
)
from .learner_store import (
    STORAGE_VERSION as LEARNER_STORAGE_VERSION,
    deserialize as learner_deserialize,
    outdoor_reference_from,
    serialize as learner_serialize,
    store_key as learner_store_key,
)
from .outdoor_guard import (
    GuardResult as OutdoorGuardResult,
    GuardState as OutdoorGuardState,
    check as outdoor_guard_check,
    confirm_due_s as outdoor_guard_confirm_due_s,
    source_lost as outdoor_guard_source_lost,
)
from .shift_forecast import (
    FORECAST_HOURS as SHIFT_FORECAST_HOURS,
    WEATHER_HORIZON_HOURS as SHIFT_FORECAST_WEATHER_HORIZON_HOURS,
    PriceSlot,
    forecast_offsets,
    price_until_h as shift_forecast_price_until_h,
)
from .price_recovery import (
    PriceRecovery,
    holding as price_recovery_holding,
    resolve as resolve_price_recovery,
)
from .target_recovery import TargetRecovery, resolve as resolve_target_recovery
from .vacation import (
    ACTIVE_PHASES as VACATION_ACTIVE_PHASES,
    VacationPlan,
    VacationRecovery,
    VacationReturnRamp,
    deserialize_plans,
    resolve_recovery,
    resolve_vacation_with_return_ramp,
    should_start_recovery,
    start_recovery,
    start_return_ramp,
)

_LOGGER = logging.getLogger(__name__)

# Debounce window for persisting learned state. `Store.async_delay_save`
# coalesces every request inside this window into one disk write and always
# flushes on Home Assistant shutdown. The real purpose is to collapse the burst
# of extra refreshes a recovering source can trigger within a few seconds.
LEARNER_STATE_SAVE_DELAY_SECONDS = 30.0

# Skip re-pushing to an output target when the value has not meaningfully moved
# since that channel's last successful push, so a real hardware register is not
# rewritten every cycle for sub-noise changes.
OUTPUT_WRITE_TOLERANCE_C = 0.1

# Force a re-push after this many cycles even when the value has not moved,
# so a target reset by something outside this integration (the OhmOnWifi
# device power-cycling, another integration touching the same number entity,
# a restart of the target's own integration) is noticed and corrected
# instead of being skipped forever by OUTPUT_WRITE_TOLERANCE_C.
OUTPUT_REASSERT_AFTER_CYCLES = 4

# Timeout for the direct OhmOnWifi local-API push. A plain HTTP GET to a device
# on the local network, so a short timeout is right — no point blocking a whole
# cycle on a device that has gone unreachable.
OHMONWIFI_REQUEST_TIMEOUT_SECONDS = 10.0

# How long the outdoor sensor must stay unavailable before the OhmOnWifi relay
# is switched to bypass. Cloud-backed sensors drop out for a cycle or two; a
# short gap shouldn't flip the relay off and on again.
OHMONWIFI_FAILSAFE_GRACE = timedelta(minutes=60)

# Physical sanity bounds for outdoor temperature readings. Any real climate
# sits well inside -60..+60 °C; values outside this range are sensor faults
# (e.g. DS18B20's 85 °C power-on reading, Modbus error sentinels, or a
# misconfigured template feedback loop) and are treated as unavailable.
OUTDOOR_TEMP_MIN_C = -60.0
OUTDOOR_TEMP_MAX_C = 60.0

# Fallback range for the heat-curve-offset dial when the target entity's own
# `min`/`max` attributes cannot be read (entity briefly unavailable, or an
# `input_number` with no configured bounds). Matches the worked example this
# output mode was built against (NIBE's dial is -10..+10) — real entity
# bounds are always preferred and read fresh on every push.
HEAT_CURVE_OFFSET_FALLBACK_MIN_C = -10.0
HEAT_CURVE_OFFSET_FALLBACK_MAX_C = 10.0

# Fallback range for a climate entity's target temperature when its own
# `min_temp`/`max_temp` attributes cannot be read. Matches HA core's own
# `ClimateEntity` defaults, so it's the same bound such an entity would report
# anyway once available.
INDOOR_CLIMATE_FALLBACK_MIN_C = 7.0
INDOOR_CLIMATE_FALLBACK_MAX_C = 35.0
# Climate entity attribute (homeassistant.components.climate.ATTR_TARGET_TEMP_STEP).
ATTR_TARGET_TEMP_STEP = "target_temp_step"

# Tolerance on the learner cadence. HA's scheduler jitters by a second or two,
# and demanding the full interval would drop roughly every other step. 0.98
# gives 18 s of margin on 15 min without opening a wide window for sensor
# events to step the learner early.
LEARNER_STEP_TOLERANCE = 0.98

# Grace window for a transiently `unavailable`/`unknown` indoor sensor before
# dropping it from the aggregate, raising Repairs, or wiping the lag buffer.
# Timed from the start of the outage, while still enforcing `max_age_hours`
# on the original valid reading.
INDOOR_SENSOR_UNAVAILABLE_GRACE_SECONDS = 180.0

# Window of hourly forecast knots cached per (weather entity, field) so a
# mid-hour publish that drops the current hour (e.g. SMHI) keeps its own
# forecast-only reference knot without falling back to live observations.
FORECAST_KNOT_CACHE_PAST_HOURS = 1.0
FORECAST_KNOT_CACHE_FUTURE_HOURS = 2.0

# How far ahead to keep forecast entries for the weather lookahead. A fetch
# bound, not a control coefficient: the pre-ramp's real window is the MEASURED
# rise time (`heuristic._term_preramp_c`), which is far shorter than this, and
# this only stops an integration that publishes a week of hourly data from
# handing `compute()` a pointlessly long series every cycle. It must reach a
# day past the rise time: the outdoor pre-ramp reads the normal daily drop off
# tomorrow's same hours (`heuristic.DAILY_CYCLE_H`).
WEATHER_LOOKAHEAD_HORIZON_HOURS = 36.0
# The sun pre-cool hold's "is any sun still coming" check looks only this far
# ahead, so tomorrow's sun cannot keep today's hold alive.
SUN_HOLD_AHEAD_HOURS = 12.0


@dataclass(frozen=True)
class ForecastRead:
    """One cycle's read of the optional weather entity.

    The scalars are the "now" values the steady-state wind and solar terms
    have always used. The series are the hourly lookahead feed, and come from
    the `hourly` forecast ONLY: the `daily` fallback below still backfills a
    missing scalar, but a 24-hour-granularity series inside a 1-4 hour lead
    would be actively misleading rather than merely coarse.
    """

    wind_speed_ms: float
    wind_ok: bool
    cloud_coverage_pct: float | None
    cloud_ok: bool
    outdoor_series: tuple[tuple[float, float], ...] | None = None
    wind_series: tuple[tuple[float, float], ...] | None = None
    solar_series: tuple[tuple[float, float], ...] | None = None


def _forecast_offsets(
    entries: list,
    now: datetime,
    field: str,
    convert: Callable[[float], float],
    horizon_h: float = WEATHER_LOOKAHEAD_HORIZON_HOURS,
) -> tuple[tuple[float, float], ...] | None:
    """One forecast field as sorted `(hours_from_now, value)` pairs, or None.

    The same float-offset conversion `_price_forecast_offsets` does, for the
    same reason: `heuristic.py` stays free of any datetime dependency. Entries
    missing the field or carrying an unparseable `datetime` are skipped
    individually rather than discarding the whole series — not every
    integration fills every field on every hour.

    Exactly one entry at or before `now` is kept — the most recent — as the
    reference the pre-ramp differences against (see `heuristic._term_preramp_c`
    on why that must be the forecast's own value and never the wall sensor's).
    Older past entries are dropped: some integrations publish their hourly
    series starting at local midnight, and differencing against an entry hours
    stale would misdate the "now" the pre-ramp measures from.
    """
    offsets: list[tuple[float, float]] = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        raw = entry.get(field)
        when = entry.get("datetime")
        if raw is None or when is None:
            continue
        if isinstance(when, str):
            when = dt_util.parse_datetime(when)
        if when is None:
            continue
        try:
            value = convert(float(raw))
        except (TypeError, ValueError):
            continue
        hours = (dt_util.as_utc(when) - dt_util.as_utc(now)).total_seconds() / 3600.0
        if hours > horizon_h:
            continue
        offsets.append((hours, value))
    if not offsets:
        return None
    offsets.sort(key=lambda item: item[0])
    last_past = -1
    for index, (hours, _value) in enumerate(offsets):
        if hours > 0:
            break
        last_past = index
    if last_past > 0:
        offsets = offsets[last_past:]
    return tuple(offsets)


def _record_and_anchor_forecast_series(
    cache: dict[tuple[str, str], dict[datetime, float]],
    entity_id: str,
    field: str,
    entries: list,
    series: tuple[tuple[float, float], ...] | None,
    now: datetime,
    convert: Callable[[float], float],
) -> tuple[tuple[float, float], ...] | None:
    """Cache recent hourly forecast knots and anchor a mid-hour gap.

    Some weather integrations (e.g. SMHI) drop the current hour from their
    hourly forecast mid-hour, leaving `series[0][0]` in `(0, 1]` hours. When
    that happens, prepend the most recent cached forecast knot for the same
    `(entity_id, field)` with its original timestamp (within the past hour)
    so interpolation stays forecast-only and never mixes live observations
    with forecast values.
    """
    for stale_key in [k for k in cache if k[0] != entity_id]:
        del cache[stale_key]

    key = (entity_id, field)
    bucket = cache.setdefault(key, {})
    now_utc = dt_util.as_utc(now)
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        raw = entry.get(field)
        when = entry.get("datetime")
        if raw is None or when is None:
            continue
        if isinstance(when, str):
            when = dt_util.parse_datetime(when)
        if when is None:
            continue
        try:
            value = convert(float(raw))
        except (TypeError, ValueError):
            continue
        if not math.isfinite(value):
            continue
        utc_when = dt_util.as_utc(when)
        hours = (utc_when - now_utc).total_seconds() / 3600.0
        if -FORECAST_KNOT_CACHE_PAST_HOURS <= hours <= FORECAST_KNOT_CACHE_FUTURE_HOURS:
            bucket[utc_when] = value

    min_dt = now_utc - timedelta(hours=FORECAST_KNOT_CACHE_PAST_HOURS)
    max_dt = now_utc + timedelta(hours=FORECAST_KNOT_CACHE_FUTURE_HOURS + 1.0)
    for dt_key in [k for k in bucket if k < min_dt or k > max_dt]:
        del bucket[dt_key]
    if not bucket:
        cache.pop(key, None)
        return series

    if series and 0.0 < series[0][0] <= FORECAST_KNOT_CACHE_PAST_HOURS:
        past_knots = [
            (dt_key, val)
            for dt_key, val in bucket.items()
            if min_dt <= dt_key <= now_utc
        ]
        if past_knots:
            latest_dt, latest_val = max(past_knots, key=lambda item: item[0])
            hours = (latest_dt - now_utc).total_seconds() / 3600.0
            series = ((hours, latest_val), *series)
    return series


def _entry_value(entry: ConfigEntry, key: str, default):
    """Options override data, both fall back to `default`."""
    return entry.options.get(key, entry.data.get(key, default))


def _state_is_usable(state: State | None) -> bool:
    return state is not None and state.state not in (STATE_UNAVAILABLE, STATE_UNKNOWN)


def _as_float(state: State, attribute: str | None = None) -> float | None:
    raw = state.attributes.get(attribute) if attribute else state.state
    if raw is None:
        return None
    try:
        return float(raw)
    except (TypeError, ValueError):
        return None


def _sanitize_non_finite(value):
    """Replace NaN/Infinity floats with `None`, recursing into dicts and
    lists, so `_build_log_record`'s output round-trips through strict JSON
    (`json.dumps(..., allow_nan=False)` in data_logger.py) instead of
    emitting the bare `NaN`/`Infinity` tokens that break replay parsers."""
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, dict):
        return {k: _sanitize_non_finite(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_sanitize_non_finite(v) for v in value]
    return value


class TrueTempCoordinator(DataUpdateCoordinator[HeuristicResult]):
    """Fetches inputs each cycle, advances learning on a fixed clock, and
    composes the published result."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        self.entry = entry
        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            update_interval=timedelta(minutes=UPDATE_INTERVAL_MINUTES),
        )
        # Input problems (an unavailable sensor, a missing forecast) are
        # warned about once per outage, not every cycle; see log_once.py.
        self._problems = ProblemLog(_LOGGER)

        # --- Learned state ---------------------------------------------------
        # The offset table and the lag buffer are the only things this
        # integration learns. Both are persisted; neither is ever invalidated
        # by a configuration change, unlike the estimator state this replaced.
        self.learner_state: LearnerState = learner_initial_state(self.max_authority_c)
        self.lag_state: LagState = lag_initial_state(UPDATE_INTERVAL_MINUTES)
        self.learner_result: LearnerResult | None = None
        self.lag_result: LagResult | None = None
        # Hourly offsets for weekdays and weekends, learned once a day and added to the output.
        self.daily_pattern_state: DailyPatternState = daily_pattern_initial_state()
        self.daily_pattern_result: DailyPatternResult | None = None
        self._learner_last_step_s: float | None = None
        self._learner_result_target_c: float | None = None
        self._learner_proportional_pending: bool = False
        # `is_active` as the last learner step saw it. The learner runs on a
        # 15-minute clock, so after a toggle its result still describes the old
        # state; the sensor compares this to the live flag.
        self.learner_step_active: bool | None = None
        # The contributing indoor sensor set from the last learner-step cycle.
        # `None` means "no prior cycle yet" — deliberately distinct from
        # `frozenset()` so the very first cycle is never flagged as a
        # composition change; see `_advance_learning` and
        # docs/plan_multi_indoor_sensor.md §2.4.
        self._last_indoor_sensor_set: frozenset[str] | None = None
        # Per-sensor readings from the most recent cycle, contributing sensors
        # only (entity_id -> converted degC). Surfaced on the status sensor and
        # in diagnostics so the spread between rooms is visible, not just the
        # aggregate. See docs/plan_multi_indoor_sensor.md §2.6.
        self.indoor_sensor_readings: dict[str, float] = {}
        # Optional heat pump signals, read and logged only (heat_pump.py,
        # docs/plan_heat_pump_power.md step 1). Refreshed every cycle and on
        # each state change of the configured entities.
        self.heat_pump_reading = HeatPumpReading()
        self._heat_pump_energy = EnergyRate()
        self._heat_pump_log_throttle = EventLogThrottle()
        # Whether the learner advanced on the most recent cycle. Recorded in
        # the log so an offline replay can separate decision cycles from bare
        # republishes — see `_build_log_record`.
        self._learner_stepped: bool = False
        # Rolling record of past days' price spread, the seasonal half of
        # `heuristic.price_significance()`. Persisted alongside the learner and
        # lag state (same Store, same payload — see `learner_store.py`) but
        # updated every cycle rather than on the learner's fixed cadence: it is
        # a running max, which only ever needs sampling more often, never
        # produces the zero-transition noise a rate estimator would from
        # irregular polling. See `_async_update_data`.
        self.price_spread_history: PriceSpreadHistory = initial_price_spread_history()
        # Holds an outdoor reading that jumps until it proves real; see
        # outdoor_guard.py. Its last good value is persisted with the learner.
        self.outdoor_guard_state = OutdoorGuardState()
        self.outdoor_guard_result: OutdoorGuardResult | None = None
        # A held reading is re-checked when it becomes confirmable rather than
        # at the next 15-minute poll; a sensor that does not change sends no
        # state event to trigger it.
        self._outdoor_confirm_unsub: Callable[[], None] | None = None
        entry.async_on_unload(self._cancel_outdoor_confirm)
        self._store: Store[dict] = Store(
            hass, LEARNER_STORAGE_VERSION, learner_store_key(entry.entry_id)
        )

        # --- Error tracking ----------------------------------------------------
        # HA's DataUpdateCoordinator.last_exception is sticky - it is set on
        # failure but never cleared on a later successful update - so reading
        # it directly for a "last error" display would show a stale message
        # forever after the sensor recovers. Track our own timestamp instead,
        # scoped to the complete update, and clear it only after a successful
        # cycle. Keep bounded evidence separately after recovery.
        self.last_error_at: datetime | None = None
        self.update_events: deque[dict] = deque(maxlen=100)

        # When this coordinator was constructed, i.e. this config entry's setup
        # (HA start, integration reload, or an options change). Used to hold off
        # Repairs issues for a short grace period — see `_sync_source_issue`.
        self._setup_at: datetime = dt_util.utcnow()

        # --- Output push channels -------------------------------------------
        # Independent, and both pushed every cycle when configured. Each tracks
        # its own last-written value so an unchanged value does not keep
        # rewriting a device register, and so one channel failing never
        # suppresses a retry on the other.
        self._last_ohmonwifi_value_c: float | None = None
        self._last_output_number_value_c: float | None = None
        self._last_heat_curve_offset_value_c: int | None = None
        # Indoor-climate channel: in the HA unit system, unlike the others.
        self._last_indoor_climate_value: float | None = None
        # The setpoint move (HA unit) sent last cycle, for the step
        # hysteresis in `heuristic.indoor_setpoint_move`.
        self._indoor_setpoint_move: float | None = None
        # What the indoor-climate channel last worked out, in degC, for the
        # diagnostic sensor. None until the first push in that mode.
        self.indoor_climate_setpoint_c: float | None = None
        # When each channel last wrote successfully, so a stale-but-unchanged
        # cached value can be force-reasserted after OUTPUT_REASSERT_AFTER_CYCLES
        # even though it looks unchanged from here.
        self._last_ohmonwifi_pushed_at: datetime | None = None
        self._last_output_number_pushed_at: datetime | None = None
        self._last_heat_curve_offset_pushed_at: datetime | None = None
        self._last_indoor_climate_pushed_at: datetime | None = None
        # Which end of the offset range the learner has been pinned against
        # ("max" / "min") and since when, plus whether this episode has
        # already been notified so a dismissed notice stays dismissed.
        self._curve_limit_side: str | None = None
        self._curve_limit_since: datetime | None = None
        self._curve_limit_notified = False
        self._curve_limit_last_check: datetime | None = None
        # Whether this integration switched the OhmOnWifi device's relay to
        # bypass because the outdoor sensor it spoofs from went unavailable —
        # see `_async_ohmonwifi_relay_failsafe`. Tracked so recovery only
        # re-engages a bypass WE caused, never one set from the device's own
        # web UI.
        self._ohmonwifi_forced_bypass: bool = False
        # When the outdoor sensor first went bad in the current outage; the
        # relay failsafe waits out OHMONWIFI_FAILSAFE_GRACE from here.
        self._ohmonwifi_sensor_bad_since: datetime | None = None
        # Recent relay-failsafe events for the diagnostics dump. In memory
        # only, so it starts empty after a restart.
        self.ohmonwifi_events: deque[dict[str, str]] = deque(maxlen=50)

        # --- Live control surface (restored by the entities) -----------------
        # All in-memory rather than config options: an options change reloads
        # the entry, and these get nudged often by hand, schedules and
        # automations. Each entity restores its own value via RestoreEntity;
        # the values here are only the pre-restore defaults.
        #
        # Compensation ships OFF: the occupant opts in once they trust the
        # recommendation, rather than the integration silently steering the
        # heat pump from the moment it's installed.
        self.is_active: bool = False
        # True until setup has added the entities, which restore `is_active`
        # (and the target) from before the restart. Until then the output
        # push is skipped: the first refresh runs on the "off" default above
        # and would otherwise write a neutral value (0 offset, raw outdoor)
        # to the pump for a cycle on every restart. Released by
        # `async_setup_entry`.
        self.output_held: bool = True
        self.indoor_target_c: float = _entry_value(
            entry, CONF_INDOOR_TARGET_TEMPERATURE, DEFAULT_INDOOR_TARGET_TEMPERATURE
        )
        self.price_comfort_tier: str = PRICE_TIER_MID
        self.cold_caution: str = COLD_CAUTION_MID

        # Vacation mode master switch: same "live, restorable, never a config
        # option" category as the fields above — a hand-flipped kill switch,
        # restored by switch.py's own RestoreEntity, independent of each
        # plan's own `enabled` flag. The plan list itself is a config option
        # (see `vacation_plans` below, edited via the options-flow CRUD in
        # config_flow.py) since it is authored once and edited rarely, not
        # nudged per trip the way the old single holiday scenario's dates
        # were. `vacation_result`/`active_plan_id`/`_effective_target_c` are
        # recomputed every cycle in `_async_update_data`, not restored.
        # Defaults on (unlike the old HolidayModeSwitch, which defaulted
        # off) — per §Phase 4 of docs/plan_vacation_plans.md: with no plans
        # configured yet, an armed-but-empty switch is a no-op, so there is
        # no cost to starting armed and no need for a first-run flip.
        self.vacation_armed: bool = True
        self.vacation_result: HolidayResult | None = None
        self.active_plan_id: str | None = None
        # An in-progress ramp back to `indoor_target_c`, started when
        # `vacation_armed` is switched off while a plan is actively sagging
        # the house — see `_async_update_data`'s call site and
        # `vacation.VacationReturnRamp`'s docstring for why this can't just
        # live inside `resolve_vacation_with_return_ramp()`'s own arguments.
        # Not restored across a restart: resuming mid-ramp is a nicety, not
        # a correctness requirement, and losing it just means one extra
        # restart degrades to the old instant-snap behaviour for that one
        # disarm.
        self._vacation_return_ramp: VacationReturnRamp | None = None
        # Post-setpoint catch-up window: rooms still cold after the target is
        # already back at `indoor_target_c`. Same "not restored across
        # restart" trade as `_vacation_return_ramp` above — a restart drops
        # into occupied control early rather than inventing a half-spent
        # deadline.
        self._vacation_recovery: VacationRecovery | None = None
        # What `indoor_target_c` currently feeds actually feeds THIS instead,
        # everywhere learning/price/output need "the target right now" — see
        # the three call sites this replaces, below. Equal to
        # `indoor_target_c` whenever no vacation plan is sagging the house,
        # so this is a no-op when the feature is unused.
        self._effective_target_c: float = self.indoor_target_c
        self._target_recovery = TargetRecovery(self.indoor_target_c)
        self._manual_target_adjustment_c = 0.0
        self._manual_recovery_since_learning = False
        self._price_recovery = PriceRecovery()
        self._price_recovery_adjustment_c = 0.0
        self._price_recovery_since_learning = False
        self.excess_heat_state = ExcessHeatState()
        self.heating_pause = HeatingPause()
        self._pause_adjustment_c = 0.0
        self._pause_since_learning = False
        self._pause_timer_unsub: Callable[[], None] | None = None
        entry.async_on_unload(self._cancel_pause_timer)
        # Transient indoor-sensor dropout grace: holds the last valid reading
        # for continuity during brief `unavailable`/`unknown` blips, timed from
        # the start of the outage, while keeping held sensors out of learning,
        # lag, and pause/excess-heat readiness.
        self._indoor_last_valid: dict[str, tuple[float, datetime]] = {}
        self._indoor_outage_since: dict[str, float] = {}
        self._indoor_held_sensors: frozenset[str] = frozenset()
        self._indoor_grace_timer_unsub: Callable[[], None] | None = None
        entry.async_on_unload(self._cancel_indoor_grace_timer)
        # Bounded cache of recent hourly forecast knots keyed by
        # `(weather_entity_id, field)` -> `{local_dt: converted_value}`.
        self._forecast_knot_cache: dict[tuple[str, str], dict[datetime, float]] = {}

        # The exact price forecast this cycle's decision used, stashed for the
        # data logger — forecasts get revised, so realised prices are not a
        # substitute for what was known at decision time.
        self._last_price_forecast: tuple[tuple[float, float], ...] | None = None
        self._last_outdoor_forecast: tuple[tuple[float, float], ...] | None = None
        self._last_wind_forecast: tuple[tuple[float, float], ...] | None = None
        self._last_solar_forecast: tuple[tuple[float, float], ...] | None = None
        # Sun pre-cool hold (sun_hold.py). Not persisted: a restart just
        # drops the hold, which is the safe direction.
        self._sun_hold = SunHoldState()
        self._forecast_cloud_now_pct: float | None = None

        # Hourly forecast of the published outdoor offset (shift_forecast.py),
        # for external planners. (hour start in UTC, offset) pairs.
        self.offset_forecast: tuple[tuple[datetime, float], ...] = ()
        self.offset_forecast_price_until: datetime | None = None
        self.offset_forecast_updated_at: datetime | None = None
        self._offset_forecast_key: tuple | None = None

    # --- Configuration views -------------------------------------------------

    def watched_entity_ids(self) -> list[str]:
        """Source entities whose state changes should trigger an immediate
        refresh instead of waiting for the poll.

        HA's DataUpdateCoordinator skips notifying entities on consecutive
        identical failures, so there is no external visibility into whether its
        background timer is still quietly retrying. A real incident had this
        integration stuck unavailable for six minutes after its (cloud-polled,
        slow to reconnect) source had already recovered. Reacting to the
        sources' own state changes fixes that.

        Note this only republishes: learning still advances on its own clock.
        """
        keys: list[str] = [
            CONF_OUTDOOR_TEMP_SENSOR,
            CONF_INDOOR_TEMP_SENSOR,
        ]
        if self.price_enabled:
            keys.append(CONF_NORDPOOL_PRICE_ENTITY)
        single_ids = (
            entity_id
            for entity_id in (_entry_value(self.entry, key, None) for key in keys)
            if entity_id
        )
        extra_ids = _entry_value(self.entry, CONF_INDOOR_TEMP_SENSORS_EXTRA, [])
        return [*single_ids, *extra_ids]

    def heat_pump_entity_ids(self) -> list[str]:
        """The configured heat pump signal entities, watched for the event log."""
        keys = (CONF_HEAT_PUMP_POWER_ENTITY, CONF_BACKUP_HEAT_ENTITY, CONF_PUMP_MODE_ENTITY)
        ids = (_entry_value(self.entry, key, None) for key in keys)
        return list(dict.fromkeys(entity_id for entity_id in ids if entity_id))

    def read_heat_pump(self) -> HeatPumpReading:
        """Normalise the configured heat pump entities into one reading.

        An energy counter is sampled on every call, changed or not, so its
        derived rate falls to 0 while the pump rests (see EnergyRate).
        """
        now = dt_util.utcnow()
        power = None
        backup_active = backup_kw = None
        mode = None
        power_id = _entry_value(self.entry, CONF_HEAT_PUMP_POWER_ENTITY, None)
        if power_id and (state := self.hass.states.get(power_id)) is not None:
            attributes = dict(state.attributes)
            if is_energy_counter(attributes):
                self._heat_pump_energy.add(now, energy_kwh(state.state, attributes))
                power = self._heat_pump_energy.rate_kw()
            else:
                power = power_kw(state.state, attributes)
        backup_id = _entry_value(self.entry, CONF_BACKUP_HEAT_ENTITY, None)
        if backup_id and (state := self.hass.states.get(backup_id)) is not None:
            backup_active, backup_kw = backup_reading(
                state.domain, state.state, dict(state.attributes)
            )
        mode_id = _entry_value(self.entry, CONF_PUMP_MODE_ENTITY, None)
        if mode_id and (state := self.hass.states.get(mode_id)) is not None:
            mode = mode_reading(
                state.state,
                _entry_value(self.entry, CONF_HOT_WATER_STATES, []) or [],
                _entry_value(self.entry, CONF_DEFROST_STATES, []) or [],
                _entry_value(self.entry, CONF_HEATING_STATES, []) or [],
            )
        self.heat_pump_reading = HeatPumpReading(power, backup_active, backup_kw, mode)
        return self.heat_pump_reading

    async def async_heat_pump_changed(self) -> None:
        """A heat pump entity changed: refresh the reading and log the edge.

        Written to its own `<entry_id>_heat_pump.jsonl` between the 15 minute
        cycles, because a backup heater stepping in or a hot water run is
        shorter than a cycle and would otherwise be missed or blurred.
        """
        reading = self.read_heat_pump()
        if not self.data_logging_enabled:
            return
        now = dt_util.utcnow()
        if not self._heat_pump_log_throttle.due(now, reading):
            return
        try:
            await async_log_record(
                self.hass,
                f"{self.entry.entry_id}_heat_pump",
                {"ts": now.isoformat(), "entry_id": self.entry.entry_id,
                 **reading.as_record()},
            )
        except Exception as err:  # noqa: BLE001 - logging never breaks output
            _LOGGER.warning("Could not log heat pump reading (ignored): %s", err)

    @property
    def price_configured(self) -> bool:
        return bool(_entry_value(self.entry, CONF_NORDPOOL_PRICE_ENTITY, None))

    @property
    def price_enabled(self) -> bool:
        return bool(
            _entry_value(
                self.entry,
                CONF_ENABLE_PRICE_COMPENSATION,
                DEFAULT_ENABLE_PRICE_COMPENSATION,
            )
        )

    @property
    def output_mode(self) -> str:
        return _entry_value(self.entry, CONF_OUTPUT_MODE, DEFAULT_OUTPUT_MODE)

    @property
    def max_authority_c(self) -> float:
        """Maximum learned offset magnitude (°C).

        Only `outdoor_temp_spoof` honours a widened override; other output
        modes always stay at `DEFAULT_MAX_AUTHORITY_C` (5.0 °C).
        """
        if self.output_mode != OUTPUT_MODE_OUTDOOR_SPOOF:
            return DEFAULT_MAX_AUTHORITY_C
        raw = _entry_value(self.entry, CONF_MAX_AUTHORITY_C, DEFAULT_MAX_AUTHORITY_C)
        try:
            value = float(raw)
        except (TypeError, ValueError):
            return DEFAULT_MAX_AUTHORITY_C
        if not math.isfinite(value):
            return DEFAULT_MAX_AUTHORITY_C
        return max(MIN_CONFIGURABLE_AUTHORITY_C, min(MAX_CONFIGURABLE_AUTHORITY_C, value))

    @property
    def output_number_entity_id(self) -> str | None:
        return _entry_value(self.entry, CONF_OUTPUT_NUMBER_ENTITY, None) or None

    @property
    def ohmonwifi_host(self) -> str | None:
        return _entry_value(self.entry, CONF_OHMONWIFI_HOST, None) or None

    @property
    def heat_curve_offset_entity_id(self) -> str | None:
        return _entry_value(self.entry, CONF_HEAT_CURVE_OFFSET_ENTITY, None) or None

    @property
    def indoor_climate_entity_id(self) -> str | None:
        return _entry_value(self.entry, CONF_INDOOR_CLIMATE_ENTITY, None) or None

    @property
    def heat_curve_offset_invert(self) -> bool:
        return bool(
            _entry_value(
                self.entry,
                CONF_HEAT_CURVE_OFFSET_INVERT,
                DEFAULT_HEAT_CURVE_OFFSET_INVERT,
            )
        )

    @property
    def data_logging_enabled(self) -> bool:
        return bool(
            _entry_value(
                self.entry, CONF_ENABLE_DATA_LOGGING, DEFAULT_ENABLE_DATA_LOGGING
            )
        )

    @property
    def data_log_path(self) -> str | None:
        if not self.data_logging_enabled:
            return None
        return str(log_file_path(self.hass, self.entry.entry_id))

    @property
    def solar_input_enabled(self) -> bool:
        return bool(
            _entry_value(
                self.entry, CONF_ENABLE_SOLAR_INPUT, DEFAULT_ENABLE_SOLAR_INPUT
            )
        )

    @property
    def wind_input_enabled(self) -> bool:
        return bool(
            _entry_value(self.entry, CONF_ENABLE_WIND_INPUT, DEFAULT_ENABLE_WIND_INPUT)
        )

    @property
    def indoor_aggregation_mode(self) -> str:
        return _entry_value(self.entry, CONF_INDOOR_AGGREGATION, DEFAULT_INDOOR_AGGREGATION)

    @property
    def indoor_sensor_total_configured(self) -> int:
        """1-5: the primary plus however many extras are configured, purely
        from config — independent of which are usable this cycle."""
        primary_id = _entry_value(self.entry, CONF_INDOOR_TEMP_SENSOR, None)
        extra_ids = _entry_value(self.entry, CONF_INDOOR_TEMP_SENSORS_EXTRA, [])
        return (1 if primary_id else 0) + len(extra_ids)

    @property
    def source_entity_ids(self) -> dict[str, str]:
        """The user's own configured input entities, for the card's click-through
        to their history. `indoor` is only present for a single sensor; with
        several, the card picks the sensor lowest/highest mode currently uses
        from `indoor_sensor_readings` (average has no single source)."""
        ids: dict[str, str] = {}
        outdoor = _entry_value(self.entry, CONF_OUTDOOR_TEMP_SENSOR, None)
        if outdoor:
            ids["outdoor"] = outdoor
        if self.indoor_sensor_total_configured == 1:
            indoor = _entry_value(self.entry, CONF_INDOOR_TEMP_SENSOR, None)
            if indoor:
                ids["indoor"] = indoor
        price = _entry_value(self.entry, CONF_NORDPOOL_PRICE_ENTITY, None)
        if price:
            ids["price"] = price
        return ids

    @property
    def lookahead_enabled(self) -> bool:
        return bool(
            _entry_value(
                self.entry,
                CONF_ENABLE_WEATHER_LOOKAHEAD,
                DEFAULT_ENABLE_WEATHER_LOOKAHEAD,
            )
        )

    @property
    def heating_type(self) -> str:
        return _entry_value(self.entry, CONF_HEATING_TYPE, DEFAULT_HEATING_TYPE)

    @property
    def price_significance_floor_c(self) -> float:
        """The absolute-money backstop for `heuristic.price_significance()`,
        in the price sensor's own native units — see CONF_PRICE_SIGNIFICANCE_FLOOR's
        docstring in const.py."""
        return float(
            _entry_value(
                self.entry,
                CONF_PRICE_SIGNIFICANCE_FLOOR,
                DEFAULT_PRICE_SIGNIFICANCE_FLOOR,
            )
        )

    @property
    def weather_needed(self) -> bool:
        """Whether the optional weather entity is worth reading at all. Its
        consumers are the wind and solar terms and the forecast lookahead, so
        with all three off the per-cycle forecast service calls are skipped
        entirely. The lookahead is a separate disjunct because its outdoor
        pre-ramp needs the weather entity even with both steady-state weather
        terms switched off — a real config combination."""
        return (
            self.solar_input_enabled
            or self.wind_input_enabled
            or self.lookahead_enabled
        )

    @property
    def comfort_min_c(self) -> float:
        """The absolute indoor floor — see CONF_COMFORT_MIN_C's docstring in
        const.py. Public (unlike most `_entry_value` reads, which stay
        inlined in `_params()`) because `number.py`'s holiday-target entity
        binds its `native_min_value` to this same live value."""
        return float(_entry_value(self.entry, CONF_COMFORT_MIN_C, DEFAULT_COMFORT_MIN_C))

    @property
    def vacation_plans(self) -> list[VacationPlan]:
        """The user-authored plan list, read fresh from `entry.options` every
        cycle — same live-config-option pattern as `output_mode`/
        `comfort_min_c` above, not cached, since an options-flow save reloads
        the config entry anyway. `deserialize_plans` never raises and drops
        any individually corrupt plan rather than the whole list."""
        return deserialize_plans(_entry_value(self.entry, CONF_VACATION_PLANS, []))

    def _params(self) -> HeuristicParams:
        """This cycle's occupant preferences. No control gains live here."""
        vacation_phase = self.vacation_result.phase if self.vacation_result else None
        return HeuristicParams(
            indoor_target_c=self._effective_target_c,
            user_indoor_target_c=self.indoor_target_c,
            comfort_min_c=self.comfort_min_c,
            enable_price_compensation=self.price_enabled,
            price_comfort_tier=self.price_comfort_tier,
            cold_caution=self.cold_caution,
            enable_solar_input=self.solar_input_enabled,
            enable_wind_input=self.wind_input_enabled,
            enable_weather_lookahead=self.lookahead_enabled,
            spoof_per_indoor_c=SPOOF_PER_INDOOR_C,
            enable_vacation_catchup=vacation_phase in VACATION_ACTIVE_PHASES,
            manual_target_adjustment_c=(
                self._manual_target_adjustment_c or self._pause_adjustment_c
            ),
            price_recovery_adjustment_c=self._price_recovery_adjustment_c,
            pause_outdoor_offset_c=float(
                _entry_value(
                    self.entry,
                    CONF_EXCESS_HEAT_PAUSE_OFFSET_C,
                    DEFAULT_EXCESS_HEAT_PAUSE_OFFSET_C,
                )
            ),
        )

    # --- Source health as Repairs ---------------------------------------------
    # HA's own notification bell surfaces active Repairs issues, so this is the
    # "default trigger" for posting a real error/warning without a bespoke
    # automation. One issue per source, keyed by entry so multiple zones don't
    # collide; created while the source is down, deleted the moment it is not
    # (or the moment setup is still within its startup grace period — sources
    # loaded by other integrations routinely read unavailable for the first
    # minute or so after a restart, which is not a real outage).

    _SOURCE_ISSUE_KEYS = (
        "outdoor_sensor_unavailable",
        "outdoor_sensor_jumping",
        "indoor_sensor_unavailable",
        "indoor_sensor_partial",
        "indoor_sensor_missing",
        "wind_forecast_unavailable",
        "cloud_sun_forecast_unavailable",
        "price_unavailable",
        "heat_curve_offset_missing",
        "heat_curve_offset_unavailable",
    )

    def in_startup_grace_period(self) -> bool:
        elapsed = dt_util.utcnow() - self._setup_at
        return elapsed < timedelta(minutes=STARTUP_GRACE_PERIOD_MINUTES)

    def _sync_source_issue(
        self,
        key: str,
        ok: bool,
        severity: ir.IssueSeverity,
        entity_id: str | frozenset[str] | None,
        *,
        count: int | None = None,
        total: int | None = None,
    ) -> None:
        """`entity_id` may be a single id (most sources) or a set of ids (the
        multi-sensor indoor issues) — joined here so the three translation
        files stay in charge of the wording rather than composing sentences
        in Python. `count`/`total` are optional extra placeholders for issues
        whose wording needs "N of M sensors" phrasing."""
        issue_id = f"{key}_{self.entry.entry_id}"
        if ok or self.in_startup_grace_period():
            ir.async_delete_issue(self.hass, DOMAIN, issue_id)
            return
        joined = (
            ", ".join(sorted(entity_id))
            if isinstance(entity_id, frozenset)
            else (entity_id or "")
        )
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            issue_id,
            is_fixable=False,
            severity=severity,
            translation_key=key,
            translation_placeholders={
                "name": self.entry.title,
                "entity_id": joined,
                "count": "" if count is None else str(count),
                "total": "" if total is None else str(total),
            },
        )

    def _sync_optional_source_issue(
        self, key: str, enabled: bool, ok: bool, entity_id: str | None
    ) -> None:
        """Same as `_sync_source_issue`, but for a source that can be switched
        off entirely — in which case it is never a problem."""
        self._sync_source_issue(
            key, ok=not enabled or ok, severity=ir.IssueSeverity.WARNING, entity_id=entity_id
        )

    def clear_source_issues(self) -> None:
        """Drop every issue this entry could own, e.g. on unload — otherwise a
        Repair raised while broken outlives the integration that raised it."""
        for key in self._SOURCE_ISSUE_KEYS:
            ir.async_delete_issue(self.hass, DOMAIN, f"{key}_{self.entry.entry_id}")
        persistent_notification.async_dismiss(
            self.hass, self._curve_limit_notification_id
        )

    @property
    def _curve_limit_notification_id(self) -> str:
        return f"{DOMAIN}_curve_limit_{self.entry.entry_id}"

    def _sync_curve_limit_notification(
        self,
        learner: LearnerResult | None,
        indoor_temp_c: float | None,
        indoor_ok: bool,
    ) -> None:
        """Tell the user to review the heat pump's own curve once the learner
        has been pinned at its full offset range for a long time while the
        house still misses the target — more offset cannot fix that.

        Heating is the negative direction, so a floor-pinned offset with a
        cold house is the "maximum" case and a ceiling-pinned one with a warm
        house the "minimum" case. Shown once per episode; leaving the limit
        (or the house reaching target) clears it and re-arms it."""
        now = dt_util.utcnow()
        # A cycle that never reached this point (a source failure) breaks the
        # episode: the hours must be continuous observed hours at the limit.
        last_check = self._curve_limit_last_check
        self._curve_limit_last_check = now
        gap_too_long = last_check is not None and now - last_check > timedelta(
            minutes=UPDATE_INTERVAL_MINUTES * 2.5
        )
        if gap_too_long:
            self._curve_limit_since = None

        side: str | None = None
        if (
            self.is_active
            and not self.excess_heat_state.learning_frozen(time.monotonic())
            and not self.heating_pause.learning_frozen(time.monotonic())
            and learner is not None
            and indoor_ok
            and indoor_temp_c is not None
        ):
            max_auth = self.max_authority_c
            at_full_range = learner.authority_c >= max_auth - 1e-9
            error_c = self._effective_target_c - indoor_temp_c
            if at_full_range and learner.offset_c <= -max_auth + CURVE_LIMIT_MARGIN_C:
                side = "max" if error_c > CURVE_LIMIT_ERROR_C else None
            elif at_full_range and learner.offset_c >= max_auth - CURVE_LIMIT_MARGIN_C:
                side = "min" if error_c < -CURVE_LIMIT_ERROR_C else None

        if side is None:
            if self._curve_limit_side is not None:
                persistent_notification.async_dismiss(
                    self.hass, self._curve_limit_notification_id
                )
            self._curve_limit_side = None
            self._curve_limit_since = None
            self._curve_limit_notified = False
            return

        if side != self._curve_limit_side or self._curve_limit_since is None:
            self._curve_limit_side = side
            self._curve_limit_since = now
            self._curve_limit_notified = False
            return
        if self._curve_limit_notified or now - self._curve_limit_since < timedelta(
            hours=CURVE_LIMIT_NOTIFY_HOURS
        ):
            return

        assert learner is not None and indoor_temp_c is not None
        persistent_notification.async_create(
            self.hass,
            (CURVE_LIMIT_MESSAGE_MAX if side == "max" else CURVE_LIMIT_MESSAGE_MIN).format(
                offset=-abs(learner.offset_c) if side == "min" else abs(learner.offset_c),
                hours=CURVE_LIMIT_NOTIFY_HOURS,
                current=indoor_temp_c,
                target=self._effective_target_c,
            ),
            title=CURVE_LIMIT_TITLE,
            notification_id=self._curve_limit_notification_id,
        )
        self._curve_limit_notified = True

    # --- Source reads --------------------------------------------------------

    def _cancel_indoor_grace_timer(self) -> None:
        if self._indoor_grace_timer_unsub is not None:
            self._indoor_grace_timer_unsub()
            self._indoor_grace_timer_unsub = None

    def _schedule_indoor_grace_timer(self, delay_s: float) -> None:
        self._cancel_indoor_grace_timer()
        self._indoor_grace_timer_unsub = async_call_later(
            self.hass, max(1.0, delay_s + 0.1), self._async_indoor_grace_expired
        )

    async def _async_indoor_grace_expired(self, _now: datetime) -> None:
        self._indoor_grace_timer_unsub = None
        await self.async_request_refresh()

    def record_indoor_state_change(
        self, entity_id: str, old_state: State | None, new_state: State | None
    ) -> None:
        """Capture the prior valid reading and outage start on a watched indoor
        sensor transition so grace is timed from the outage itself rather than
        from the previous coordinator refresh."""
        primary_id = _entry_value(self.entry, CONF_INDOOR_TEMP_SENSOR, None)
        extra_ids = _entry_value(self.entry, CONF_INDOOR_TEMP_SENSORS_EXTRA, [])
        if not primary_id or entity_id not in (primary_id, *extra_ids):
            return
        if new_state is None:
            self._indoor_outage_since.pop(entity_id, None)
            self._indoor_last_valid.pop(entity_id, None)
            return
        if not _state_is_usable(new_state):
            if old_state is not None and _state_is_usable(old_state):
                old_val = _as_float(old_state)
                if old_val is not None and math.isfinite(old_val):
                    unit = old_state.attributes.get(
                        "unit_of_measurement", UnitOfTemperature.CELSIUS
                    )
                    old_c = TemperatureConverter.convert(
                        old_val, unit, UnitOfTemperature.CELSIUS
                    )
                    if math.isfinite(old_c):
                        old_seen = (
                            getattr(old_state, "last_reported", None)
                            or old_state.last_updated
                        )
                        existing = self._indoor_last_valid.get(entity_id)
                        if existing is None or old_seen >= existing[1]:
                            self._indoor_last_valid[entity_id] = (old_c, old_seen)
            # Start grace on the first invalid transition only; do not renew on
            # `unknown` -> `unavailable` or repeated invalid events.
            self._indoor_outage_since.setdefault(entity_id, time.monotonic())
            return

        # Recovery transition: clear the outage clock immediately so a rapid
        # `unavailable -> valid -> unavailable` sequence during coalesced
        # refreshes starts a fresh grace window on the second outage.
        new_val = _as_float(new_state)
        if new_val is not None and math.isfinite(new_val):
            unit = new_state.attributes.get(
                "unit_of_measurement", UnitOfTemperature.CELSIUS
            )
            new_c = TemperatureConverter.convert(
                new_val, unit, UnitOfTemperature.CELSIUS
            )
            if math.isfinite(new_c):
                new_seen = (
                    getattr(new_state, "last_reported", None)
                    or new_state.last_updated
                )
                max_age_hours = float(
                    _entry_value(
                        self.entry,
                        CONF_INDOOR_SENSOR_MAX_AGE_HOURS,
                        DEFAULT_INDOOR_SENSOR_MAX_AGE_HOURS,
                    )
                    or 0
                )
                if max_age_hours <= 0 or (
                    dt_util.utcnow() - new_seen <= timedelta(hours=max_age_hours)
                ):
                    self._indoor_last_valid[entity_id] = (new_c, new_seen)
                    self._indoor_outage_since.pop(entity_id, None)

    def _read_indoor_temp_c(
        self,
    ) -> tuple[
        float | None, bool, frozenset[str], frozenset[str], frozenset[str], dict[str, float]
    ]:
        """Return (indoor_temp_c, available, contributing, missing, unavailable,
        readings_by_id).

        `contributing` is the set of configured entity ids that had a usable
        reading this cycle — 0-3 members (including any sensor held within its
        transient-dropout grace window for display/output continuity; held ids
        are also tracked in `self._indoor_held_sensors` so learning, lag, and
        pause/excess-heat readiness never treat held data as fresh evidence).
        `missing` is configured entity ids with no state object at all
        (renamed, or its integration removed — never self-heals). `unavailable`
        is configured entity ids that have a state object but it is not usable
        (unavailable/unknown/non-numeric — typically self-heals). The two are
        disjoint and `contributing | missing | unavailable` is every configured
        entity id. `readings_by_id` holds the per-sensor converted degC value
        for every entity id in `contributing`, so the spread between rooms is
        visible downstream (§2.6) without a second read of the state machine.
        Soft-degrades: without any usable reading the learner freezes and holds
        its last offset, which is a safe hold rather than a failure. See
        docs/plan_multi_indoor_sensor.md.
        """
        primary_id = _entry_value(self.entry, CONF_INDOOR_TEMP_SENSOR, None)
        if not primary_id:
            self._indoor_held_sensors = frozenset()
            self._cancel_indoor_grace_timer()
            self._problems.problem(
                "indoor_config", "No indoor temperature sensor configured"
            )
            return None, False, frozenset(), frozenset(), frozenset(), {}
        extra_ids = _entry_value(self.entry, CONF_INDOOR_TEMP_SENSORS_EXTRA, [])
        configured_ids = (primary_id, *extra_ids)
        configured_set = set(configured_ids)
        for stale_id in [k for k in self._indoor_last_valid if k not in configured_set]:
            del self._indoor_last_valid[stale_id]
        for stale_id in [k for k in self._indoor_outage_since if k not in configured_set]:
            del self._indoor_outage_since[stale_id]
        mode = _entry_value(self.entry, CONF_INDOOR_AGGREGATION, DEFAULT_INDOOR_AGGREGATION)

        max_age_hours = float(
            _entry_value(
                self.entry,
                CONF_INDOOR_SENSOR_MAX_AGE_HOURS,
                DEFAULT_INDOOR_SENSOR_MAX_AGE_HOURS,
            )
            or 0
        )
        readings_by_id: dict[str, float] = {}
        contributing: set[str] = set()
        missing: set[str] = set()
        unavailable: set[str] = set()
        held: set[str] = set()
        earliest_grace_remaining: float | None = None
        now_mono = time.monotonic()
        now_utc = dt_util.utcnow()
        quiet = self._starting_up
        for entity_id in configured_ids:
            key = f"indoor:{entity_id}"
            state = self.hass.states.get(entity_id)
            if state is None:
                self._indoor_outage_since.pop(entity_id, None)
                self._indoor_last_valid.pop(entity_id, None)
                self._problems.problem(
                    key,
                    "Indoor temperature sensor %s does not exist",
                    entity_id,
                    quiet=quiet,
                    level=logging.ERROR,
                )
                missing.add(entity_id)
                continue
            if not _state_is_usable(state):
                outage_start = self._indoor_outage_since.setdefault(entity_id, now_mono)
                grace_remaining = INDOOR_SENSOR_UNAVAILABLE_GRACE_SECONDS - (
                    now_mono - outage_start
                )
                cached = self._indoor_last_valid.get(entity_id)
                if (
                    cached is not None
                    and grace_remaining > 0.0
                    and math.isfinite(cached[0])
                ):
                    age_remaining = (
                        max_age_hours * 3600.0 - (now_utc - cached[1]).total_seconds()
                        if max_age_hours > 0
                        else grace_remaining
                    )
                    remaining = min(grace_remaining, age_remaining)
                    if remaining > 0.0:
                        readings_by_id[entity_id] = cached[0]
                        contributing.add(entity_id)
                        held.add(entity_id)
                        earliest_grace_remaining = (
                            remaining
                            if earliest_grace_remaining is None
                            else min(earliest_grace_remaining, remaining)
                        )
                        continue
                self._problems.problem(
                    key, "Indoor temperature sensor %s is unavailable", entity_id, quiet=quiet
                )
                unavailable.add(entity_id)
                continue
            last_seen = getattr(state, "last_reported", None) or state.last_updated
            if max_age_hours > 0:
                # `last_reported`, as for the outdoor sensor: a steady but
                # alive sensor passes, one that stopped reporting does not.
                age = now_utc - last_seen
                if age > timedelta(hours=max_age_hours):
                    self._indoor_outage_since.pop(entity_id, None)
                    self._problems.problem(
                        key,
                        "Indoor temperature sensor %s has not reported for %.1f h "
                        "(limit %g h); treating it as unavailable",
                        entity_id,
                        age.total_seconds() / 3600,
                        max_age_hours,
                        quiet=quiet,
                    )
                    unavailable.add(entity_id)
                    continue
            value = _as_float(state)
            if value is None or not math.isfinite(value):
                self._indoor_outage_since.pop(entity_id, None)
                self._problems.problem(
                    key,
                    "Indoor temperature sensor %s has no numeric state",
                    entity_id,
                    quiet=quiet,
                )
                unavailable.add(entity_id)
                continue
            unit = state.attributes.get("unit_of_measurement", UnitOfTemperature.CELSIUS)
            value_c = TemperatureConverter.convert(
                value, unit, UnitOfTemperature.CELSIUS
            )
            if not math.isfinite(value_c):
                self._indoor_outage_since.pop(entity_id, None)
                self._problems.problem(
                    key,
                    "Indoor temperature sensor %s has no numeric state",
                    entity_id,
                    quiet=quiet,
                )
                unavailable.add(entity_id)
                continue
            self._indoor_last_valid[entity_id] = (value_c, last_seen)
            self._indoor_outage_since.pop(entity_id, None)
            readings_by_id[entity_id] = value_c
            contributing.add(entity_id)
            self._problems.resolved(
                key, "Indoor temperature sensor %s is available again", entity_id
            )

        self._indoor_held_sensors = frozenset(held)
        if earliest_grace_remaining is not None:
            self._schedule_indoor_grace_timer(earliest_grace_remaining)
        else:
            self._cancel_indoor_grace_timer()

        if not readings_by_id:
            self._problems.problem(
                "indoor_none",
                "No indoor temperature sensor is usable; holding the learned "
                "offset and pausing learning until one is",
                quiet=quiet,
            )
            return None, False, frozenset(), frozenset(missing), frozenset(unavailable), {}
        self._problems.resolved(
            "indoor_none", "An indoor temperature sensor is usable again; learning resumes"
        )
        return (
            _aggregate_indoor_temps_c(list(readings_by_id.values()), mode),
            True,
            frozenset(contributing),
            frozenset(missing),
            frozenset(unavailable),
            readings_by_id,
        )

    def _read_raw_outdoor_temp_c(self) -> float:
        """The one hard-required source: without it there is nothing to publish
        at all, so this is the single read that still fails the update."""
        entity_id = _entry_value(self.entry, CONF_OUTDOOR_TEMP_SENSOR, None)
        if not entity_id:
            raise UpdateFailed("No outdoor temperature sensor configured")
        state = self.hass.states.get(entity_id)
        # A weather entity's state is a condition ("sunny"); its temperature
        # and unit live in attributes. "unknown" is a legitimate condition
        # there, so only a missing/unavailable entity fails before the
        # attribute check.
        is_weather = entity_id.split(".", 1)[0] == "weather"
        if state is None or state.state == STATE_UNAVAILABLE or (
            not is_weather and state.state == STATE_UNKNOWN
        ):
            raise UpdateFailed(f"Outdoor temperature sensor {entity_id} is unavailable")
        max_age_hours = float(
            _entry_value(
                self.entry,
                CONF_OUTDOOR_SENSOR_MAX_AGE_HOURS,
                DEFAULT_OUTDOOR_SENSOR_MAX_AGE_HOURS,
            )
            or 0
        )
        if max_age_hours > 0:
            # `last_reported` moves on every report even when the value is
            # unchanged, so a steady-but-alive sensor passes; `last_changed`
            # would wrongly fail it.
            last_seen = getattr(state, "last_reported", None) or state.last_updated
            age = dt_util.utcnow() - last_seen
            if age > timedelta(hours=max_age_hours):
                raise UpdateFailed(
                    f"Outdoor temperature sensor {entity_id} has not reported "
                    f"for {age.total_seconds() / 3600:.1f} h "
                    f"(limit {max_age_hours:g} h)"
                )
        value = _as_float(state, "temperature" if is_weather else None)
        if value is None or not math.isfinite(value):
            raise UpdateFailed(
                f"Outdoor temperature sensor {entity_id} has no numeric "
                f"{'temperature' if is_weather else 'state'}"
            )
        unit = state.attributes.get(
            "temperature_unit" if is_weather else "unit_of_measurement",
            UnitOfTemperature.CELSIUS,
        )
        value_c = TemperatureConverter.convert(value, unit, UnitOfTemperature.CELSIUS)
        if not math.isfinite(value_c):
            raise UpdateFailed(
                f"Outdoor temperature sensor {entity_id} has no numeric "
                f"{'temperature' if is_weather else 'state'}"
            )
        if not (OUTDOOR_TEMP_MIN_C <= value_c <= OUTDOOR_TEMP_MAX_C):
            raise UpdateFailed(
                f"Outdoor temperature sensor {entity_id} reading {value_c:.1f} °C "
                f"is outside plausible bounds "
                f"({OUTDOOR_TEMP_MIN_C:g}..{OUTDOOR_TEMP_MAX_C:g} °C)"
            )
        return value_c

    async def _read_forecast(self) -> ForecastRead:
        """Read the optional weather entity: scalars now, series for lookahead.

        Wind and cloud are tracked independently: not every weather integration
        provides both, and a missing wind value must not discard a perfectly
        good cloud reading. Tries hourly then daily, filling in whichever field
        is still missing. Any failure soft-degrades — the weather entity is
        enrichment only, since raw outdoor temperature comes from a dedicated
        sensor.
        """
        empty = ForecastRead(0.0, False, None, False)
        if not self.weather_needed:
            return empty

        weather_entity_id = _entry_value(self.entry, CONF_WEATHER_ENTITY, None)
        if not weather_entity_id:
            _LOGGER.debug("No weather entity configured; wind/solar terms contribute 0")
            return empty
        weather_state = self.hass.states.get(weather_entity_id)
        if not _state_is_usable(weather_state):
            self._problems.problem(
                "weather",
                "Weather entity %s is unavailable; continuing without wind/solar data",
                weather_entity_id,
                quiet=self._starting_up,
            )
            # No forecast is fetched meanwhile, so a missing wind/cloud
            # forecast is reported afresh if it is still missing afterwards.
            self._problems.forget("wind_forecast")
            self._problems.forget("cloud_forecast")
            return empty
        self._problems.resolved(
            "weather", "Weather entity %s is available again", weather_entity_id
        )

        wind_speed_ms: float | None = None
        cloud_coverage_pct: float | None = None
        hourly: list = []
        # With both steady-state terms off, the only reason to be here is the
        # lookahead — and that reads the hourly series alone, so the daily
        # fallback (which exists purely to backfill a missing scalar) is a
        # service call with nothing to do.
        scalars_needed = self.wind_input_enabled or self.solar_input_enabled

        for forecast_type in ("hourly", "daily"):
            if wind_speed_ms is not None and cloud_coverage_pct is not None:
                break
            if forecast_type == "daily" and not scalars_needed:
                break
            try:
                response = await self.hass.services.async_call(
                    "weather",
                    "get_forecasts",
                    {"entity_id": weather_entity_id, "type": forecast_type},
                    blocking=True,
                    return_response=True,
                )
                forecast = response[weather_entity_id]["forecast"]
                if not forecast:
                    continue
                if forecast_type == "hourly":
                    hourly = list(forecast)
                first = forecast[0]
                if wind_speed_ms is None:
                    raw_wind = first.get("wind_speed")
                    if raw_wind is not None:
                        wind_unit = weather_state.attributes.get(
                            "wind_speed_unit", UnitOfSpeed.METERS_PER_SECOND
                        )
                        wind_speed_ms = SpeedConverter.convert(
                            float(raw_wind), wind_unit, UnitOfSpeed.METERS_PER_SECOND
                        )
                if cloud_coverage_pct is None:
                    raw_cloud = first.get("cloud_coverage")
                    if raw_cloud is not None:
                        cloud_coverage_pct = float(raw_cloud)
            except Exception as err:  # noqa: BLE001 - soft-degrade on any failure
                _LOGGER.debug(
                    "Forecast type %s unavailable for %s: %s",
                    forecast_type,
                    weather_entity_id,
                    err,
                )

        wind_ok = wind_speed_ms is not None
        cloud_ok = cloud_coverage_pct is not None
        if not wind_ok and self.wind_input_enabled:
            self._problems.problem(
                "wind_forecast",
                "Could not retrieve a wind forecast for %s; wind term contributes 0",
                weather_entity_id,
                quiet=self._starting_up,
            )
        elif wind_ok:
            self._problems.resolved(
                "wind_forecast", "Wind forecast for %s is available again", weather_entity_id
            )
        if not cloud_ok and self.solar_input_enabled:
            self._problems.problem(
                "cloud_forecast",
                "Could not retrieve a cloud/sun forecast for %s; assuming clear sky",
                weather_entity_id,
                quiet=self._starting_up,
            )
        elif cloud_ok:
            self._problems.resolved(
                "cloud_forecast",
                "Cloud/sun forecast for %s is available again",
                weather_entity_id,
            )
        outdoor_series, wind_series, solar_series = self._lookahead_series(
            hourly, weather_state
        )
        return ForecastRead(
            wind_speed_ms=wind_speed_ms if wind_ok else 0.0,
            wind_ok=wind_ok,
            cloud_coverage_pct=cloud_coverage_pct,
            cloud_ok=cloud_ok,
            outdoor_series=outdoor_series,
            wind_series=wind_series,
            solar_series=solar_series,
        )

    def _lookahead_series(
        self, hourly: list, weather_state: State
    ) -> tuple[
        tuple[tuple[float, float], ...] | None,
        tuple[tuple[float, float], ...] | None,
        tuple[tuple[float, float], ...] | None,
    ]:
        """The three `(hours_from_now, value)` series `compute()`'s pre-ramp
        reads, or all-None when the lookahead is off or there is no hourly
        forecast.

        `get_forecasts` reports each field in the weather entity's OWN unit,
        so temperature and wind get the same conversion the scalar reads
        above already get. The solar series is the 0..1 output of
        `solar_effect_of` evaluated at each future hour, computed here rather
        than in `heuristic.py` so that module never has to know what a
        datetime or a sun position is.
        """
        self._forecast_cloud_now_pct = None
        if not self.lookahead_enabled or not hourly:
            return None, None, None
        outdoor_series, wind_series, cloud_series, solar_series = self._weather_series(
            hourly, weather_state, dt_util.now(), WEATHER_LOOKAHEAD_HORIZON_HOURS
        )
        # The forecast's cloud for the current hour (its entry at or before
        # now), for the sun pre-cool hold's "forecast sun not showing up" check.
        if cloud_series and cloud_series[0][0] <= 0.0:
            self._forecast_cloud_now_pct = cloud_series[0][1]
        return outdoor_series, wind_series, solar_series

    def _weather_series(
        self, hourly: list, weather_state: State, now: datetime, horizon_h: float
    ) -> tuple[
        tuple[tuple[float, float], ...] | None,
        tuple[tuple[float, float], ...] | None,
        tuple[tuple[float, float], ...] | None,
        tuple[tuple[float, float], ...] | None,
    ]:
        """Outdoor, wind, cloud and solar `(hours_from_now, value)` series
        from an hourly forecast, in °C, m/s, % and 0..1 solar effect."""
        temp_unit = weather_state.attributes.get(
            "temperature_unit", UnitOfTemperature.CELSIUS
        )
        wind_unit = weather_state.attributes.get(
            "wind_speed_unit", UnitOfSpeed.METERS_PER_SECOND
        )
        def convert_temp(v):
            return TemperatureConverter.convert(
                v, temp_unit, UnitOfTemperature.CELSIUS
            )

        def convert_wind(v):
            return SpeedConverter.convert(
                v, wind_unit, UnitOfSpeed.METERS_PER_SECOND
            )
        entity_id = getattr(weather_state, "entity_id", "") or ""
        outdoor_series = _record_and_anchor_forecast_series(
            self._forecast_knot_cache,
            entity_id,
            "temperature",
            hourly,
            _forecast_offsets(hourly, now, "temperature", convert_temp, horizon_h),
            now,
            convert_temp,
        )
        wind_series = _record_and_anchor_forecast_series(
            self._forecast_knot_cache,
            entity_id,
            "wind_speed",
            hourly,
            _forecast_offsets(hourly, now, "wind_speed", convert_wind, horizon_h),
            now,
            convert_wind,
        )
        cloud_series = _record_and_anchor_forecast_series(
            self._forecast_knot_cache,
            entity_id,
            "cloud_coverage",
            hourly,
            _forecast_offsets(hourly, now, "cloud_coverage", float, horizon_h),
            now,
            float,
        )
        solar_series: tuple[tuple[float, float], ...] | None = None
        if cloud_series:
            try:
                observer = get_astral_observer(self.hass)
                solar_series = tuple(
                    (
                        t_h,
                        solar_effect_of(
                            astral_elevation(
                                observer, now + timedelta(hours=t_h)
                            ),
                            astral_azimuth(
                                observer, now + timedelta(hours=t_h)
                            ),
                            cloud,
                        ),
                    )
                    for t_h, cloud in cloud_series
                )
            except Exception as err:  # noqa: BLE001 - soft-degrade on any failure
                _LOGGER.debug("Could not project future sun elevation: %s", err)
        return outdoor_series, wind_series, cloud_series, solar_series

    def _read_sun_elevation(self) -> float:
        sun_state = self.hass.states.get("sun.sun")
        if sun_state is None:
            return 0.0
        try:
            return float(sun_state.attributes.get("elevation", 0.0))
        except (TypeError, ValueError):
            return 0.0

    def _read_sun_azimuth(self) -> float:
        # Falls back to 180 (due south) rather than 0, so a missing/unparsable
        # reading degrades to the old always-south assumption instead of
        # wrongly zeroing out a real, in-range solar reading.
        sun_state = self.hass.states.get("sun.sun")
        if sun_state is None:
            return 180.0
        try:
            return float(sun_state.attributes.get("azimuth", 180.0))
        except (TypeError, ValueError):
            return 180.0

    @property
    def _starting_up(self) -> bool:
        """True until Home Assistant has finished starting.

        Other integrations' entities are often briefly unavailable before
        then, so input problems are only debug-logged until it has.
        """
        return self.hass.state is not CoreState.running

    def _read_price(self) -> tuple[float | None, bool]:
        entity_id = _entry_value(self.entry, CONF_NORDPOOL_PRICE_ENTITY, None)
        if not entity_id:
            return None, False
        state = self.hass.states.get(entity_id)
        if not _state_is_usable(state):
            self._problems.problem(
                "price",
                "Price entity %s is unavailable; price compensation contributes 0",
                entity_id,
                quiet=self._starting_up,
            )
            return None, False
        value = _as_float(state)
        if value is None:
            self._problems.problem(
                "price",
                "Price entity %s has no numeric state; price compensation contributes 0",
                entity_id,
                quiet=self._starting_up,
            )
            return None, False
        self._problems.resolved("price", "Price entity %s is available again", entity_id)
        return value, True

    def _read_price_unit(self) -> str | None:
        """Unit of measurement of the configured price sensor, or None."""
        entity_id = _entry_value(self.entry, CONF_NORDPOOL_PRICE_ENTITY, None)
        if not entity_id:
            return None
        state = self.hass.states.get(entity_id)
        if not _state_is_usable(state):
            return None
        unit = state.attributes.get("unit_of_measurement")
        if not isinstance(unit, str):
            return None
        return unit.strip() or None

    def _read_price_entries(self) -> list[tuple[datetime, float]]:
        """Parse the price sensor's `raw_today`/`raw_tomorrow` attributes (the
        well-known Nordpool shape: lists of {start, end, value}) into
        (local start datetime, price) pairs."""
        entity_id = _entry_value(self.entry, CONF_NORDPOOL_PRICE_ENTITY, None)
        if not entity_id:
            return []
        state = self.hass.states.get(entity_id)
        if not _state_is_usable(state):
            return []
        entries: list[tuple[datetime, float]] = []
        for attr in ("raw_today", "raw_tomorrow"):
            raw = state.attributes.get(attr)
            if not isinstance(raw, (list, tuple)):
                continue
            for item in raw:
                if not isinstance(item, dict):
                    continue
                start = item.get("start")
                value = item.get("value")
                if isinstance(start, str):
                    start = dt_util.parse_datetime(start)
                if start is None or value is None:
                    continue
                try:
                    entries.append((dt_util.as_local(start), float(value)))
                except (TypeError, ValueError):
                    continue
        return entries

    def price_forecast_series(self) -> list[dict[str, object]]:
        """Today/tomorrow's price curve as the card's graph reads it: one
        {start, price} dict per slot, in chronological order. Public (unlike
        `_read_price_entries`) because sensor.py publishes this verbatim as an
        attribute for truetemp-card.js to plot — the heuristic engine itself
        only wants the hours-from-now shape `_price_forecast_offsets` builds.
        """
        return [
            {"start": start.isoformat(), "price": price}
            for start, price in sorted(self._read_price_entries(), key=lambda e: e[0])
        ]

    def _price_forecast_offsets(self) -> tuple[tuple[float, float], ...] | None:
        """Day-ahead price as (hours_from_now, price) pairs, or None.

        None means the price logic does nothing at all this cycle — without a
        day-distribution there is no principled way to know whether the current
        price is high (see `heuristic._price_band_info`).
        """
        entries = self._read_price_entries()
        if not entries:
            return None
        now = dt_util.now()
        return tuple(
            ((start - now).total_seconds() / 3600.0, price)
            for start, price in sorted(entries, key=lambda e: e[0])
        )

    # --- Learning ------------------------------------------------------------

    def _lag_result(self) -> LagResult:
        """The current lag estimate, recomputed lazily and cached per step."""
        if self.lag_result is None:
            self.lag_result = lag_estimate(
                self.lag_state, self.heating_type, dt_util.utcnow().timestamp()
            )
        return self.lag_result

    @staticmethod
    def _recoverable_sag_for(
        learner: LearnerResult | None,
        raw_outdoor_temp_c: float,
        recovery_window_h: float,
    ) -> float:
        """Recoverable sag for the current outdoor bin, ignoring stale-bin cache."""
        if learner is None:
            return 0.0
        if bin_index_for(raw_outdoor_temp_c, learner.bin_index) != learner.bin_index:
            return 0.0
        return recoverable_sag_c(learner.close_rate_c_per_h, recovery_window_h)

    def _due_for_learner_step(self) -> bool:
        """Whether enough real time has elapsed to advance learning.

        This is the guard that keeps event-driven refreshes out of the learned
        state — see the module docstring.
        """
        now = time.monotonic()
        last = self._learner_last_step_s
        if last is None:
            return True
        return (now - last) >= LEARNER_STEP_SECONDS * LEARNER_STEP_TOLERANCE

    def _advance_learning(
        self,
        indoor_temp_c: float | None,
        indoor_ok: bool,
        indoor_contributing: frozenset[str],
        raw_outdoor_temp_c: float,
        sun_elevation_deg: float,
        sun_azimuth_deg: float,
        cloud_coverage_pct: float | None,
    ) -> bool:
        """Step the lag estimator and the offset learner exactly one cycle.

        Returns whether the learner actually advanced, which the data logger
        records so an offline replay can tell decision cycles apart from bare
        republishes.

        Wrapped so a bug in either can never break the published output: on
        failure the previous result stands, which is a held offset.

        The heating-hard-limit, price-braking, weather-preramp, sun-precool and
        vacation-feedforward flags the learner needs come from
        `heuristic.compute`, which needs the learner's offset — so the hard
        limit is recomputed directly here via
        `resolve_heating_hard_limit_engaged` (reading this same PREVIOUS
        cycle's engaged flag for its hysteresis) and the deliberate-excursion
        flags are read from the PREVIOUS cycle too. One cycle of staleness on
        a 15-minute clock is immaterial against lags measured in hours, and
        it avoids an ordering cycle between the two. `compute()` below
        recomputes the identical hard-limit value off the identical previous
        cycle, so the two never disagree.
        """
        now = time.monotonic()
        last = self._learner_last_step_s
        dt_hours = (now - last) / 3600.0 if last is not None else 0.0
        self._learner_last_step_s = now

        # `None` means "no prior learner-step cycle yet" — never a change, so
        # the very first step is unaffected. See docs/plan_multi_indoor_sensor.md
        # §2.4.
        indoor_sensor_set_changed = (
            self._last_indoor_sensor_set is not None
            and indoor_contributing != self._last_indoor_sensor_set
        )
        self._last_indoor_sensor_set = indoor_contributing

        # Same formula and same SOLAR_GAIN_C the feedforward term in
        # heuristic.compute() uses, threaded across the module boundary as a
        # plain float — see learner.py's module docstring and
        # HeuristicParams.spoof_per_indoor_c for why neither pure module
        # imports the other. Gated on solar_input_enabled, NOT on whether the
        # weather-derived solar_effect happens to be nonzero: a disabled
        # input means the occupant has told us the indoor sensor gets no real
        # solar gain (e.g. a basement), so the correction must be exactly 0.0
        # regardless of what the sun/cloud formula alone would say — mirrors
        # heuristic.compute()'s own `enable_solar_input` gate on
        # sun_adjustment_c.
        # `_read_sun_elevation` already falls back to 0.0 (below horizon) when
        # `sun.sun` is missing or unparsable, which makes solar_effect_of
        # return 0.0 too — a degenerate reading degrades to "no solar gain",
        # never a wild correction, so no extra guard is needed here.
        estimated_solar_gain_c = 0.0
        if self.solar_input_enabled:
            solar_effect = solar_effect_of(
                sun_elevation_deg, sun_azimuth_deg, cloud_coverage_pct
            )
            estimated_solar_gain_c = SOLAR_GAIN_C * solar_effect

        try:
            # A composition change makes the aggregate take a step that is not
            # a real temperature change — drop the lag buffer exactly like an
            # unavailable reading does, via the same `indoor_c=None` path.
            pause_frozen = self.heating_pause.learning_frozen(now) or self._pause_since_learning
            lag_indoor_c = (
                None if indoor_sensor_set_changed
                or self.excess_heat_state.learning_frozen(now)
                or pause_frozen else indoor_temp_c
            )
            self.lag_state = lag_push(
                self.lag_state,
                self.learner_state.prev_offset_c,
                lag_indoor_c,
                self._effective_target_c,
            )
            # Readings live in `lag_state` and survive a buffer wipe (pause,
            # unavailable sensor, sensor-set change), so no separate retention
            # is needed: a wipe only delays new readings.
            now_ts = dt_util.utcnow().timestamp()
            self.lag_state = lag_harvest(self.lag_state, self.heating_type, now_ts)
            self.lag_result = lag_estimate(self.lag_state, self.heating_type, now_ts)

            previous = self.data
            self.learner_state, self.learner_result = learner_step(
                self.learner_state,
                LearnerInputs(
                    now_s=now,
                    dt_hours=dt_hours,
                    indoor_temp_c=indoor_temp_c,
                    indoor_data_available=indoor_ok,
                    target_c=self._effective_target_c,
                    outdoor_temp_c=raw_outdoor_temp_c,
                    heating_hard_limit_engaged=resolve_heating_hard_limit_engaged(
                        raw_outdoor_temp_c,
                        bool(previous and previous.heating_hard_limit_engaged),
                    ),
                    is_active=self.is_active,
                    price_braking=bool(previous and previous.price_braking),
                    weather_preramp=bool(previous and previous.weather_preramp_active),
                    weather_preramp_c=previous.weather_preramp_c if previous else 0.0,
                    sun_precool=bool(previous and previous.sun_precool_active),
                    vacation_feedforward=bool(
                        previous
                        and (
                            previous.vacation_feedforward_active
                            or previous.vacation_catchup_active
                        )
                    ),
                    manual_target_recovery=bool(
                        self._manual_recovery_since_learning
                        or (last is not None and previous and previous.manual_target_adjustment_c)
                    ),
                    price_recovery=bool(
                        self._price_recovery_since_learning
                        or (previous and previous.price_recovery_adjustment_c)
                    ),
                    rise_hours=self.lag_result.rise_hours,
                    excess_heat=self.excess_heat_state.learning_frozen(now),
                    heating_pause=(
                        self.heating_pause.learning_frozen(now) or self._pause_since_learning
                    ),
                    estimated_solar_gain_c=estimated_solar_gain_c,
                    indoor_sensor_set_changed=indoor_sensor_set_changed,
                    indoor_climate_output=(
                        self.output_mode == OUTPUT_MODE_INDOOR_CLIMATE
                    ),
                    max_authority_c=self.max_authority_c,
                ),
            )
            self.learner_step_active = self.is_active
            self._learner_result_target_c = self._effective_target_c
            self._learner_proportional_pending = False
            _LOGGER.debug(
                "Learner: %s | Lag: %s",
                self.learner_result.reason,
                self.lag_result.reason,
            )
            self._manual_recovery_since_learning = False
            self._price_recovery_since_learning = False
            self._pause_since_learning = False
            self._advance_daily_pattern(raw_outdoor_temp_c)
            self._schedule_state_save()
            return True
        except Exception as err:  # noqa: BLE001 - never break output over learning
            _LOGGER.warning("Learner step failed (holding previous offset): %s", err)
            return False

    def _advance_daily_pattern(self, outdoor_c: float | None) -> None:
        """Learn the daily pattern from this step and work out its offset.

        Learns only from steps the learner itself learned from while
        compensation was on, so pauses, price braking, pre-ramps, sun and the
        open-loop preview are left out: with compensation off the pattern
        would chase errors its own offset never acted on. It also waits until
        the outdoor bands the offset is blended from are learned, so a band
        still settling is not mistaken for a time-of-day rhythm. Never raises:
        a failure costs the pattern, not the learner its step.
        """
        try:
            now = dt_util.utcnow()
            local = dt_util.as_local(now)
            self.daily_pattern_state = daily_pattern_roll_over(
                self.daily_pattern_state,
                local.date().isoformat(),
                local.weekday() >= 5,
                SPOOF_PER_INDOOR_C,
            )
            learner = self.learner_result
            if (
                self.learner_step_active
                and learner is not None
                and not learner.frozen
                and not learner.saturated
                and abs(learner.offset_c) < learner.authority_c - 1e-6
                and (
                    -min(learner.authority_c, learner.ceiling_c) + 1e-6
                    < learner.hold_offset_c
                    < learner.authority_c - 1e-6
                )
                and learner.error_c is not None
                and outdoor_c is not None
                and bands_learned_at(self.learner_state.bins, outdoor_c)
            ):
                self.daily_pattern_state = daily_pattern_update(
                    self.daily_pattern_state,
                    local.date().isoformat(),
                    local.weekday() >= 5,
                    local.hour + local.minute / 60.0,
                    -learner.error_c,
                    SPOOF_PER_INDOOR_C,
                )
            self.daily_pattern_result = self._evaluate_daily_pattern(now)
        except Exception as err:  # noqa: BLE001 - never break learning
            _LOGGER.warning("Daily pattern step failed (ignored): %s", err)

    def _evaluate_daily_pattern(self, now: datetime) -> DailyPatternResult:
        """The pattern's offset for the moment heat sent now arrives.

        The delay is added in UTC before converting, so the arrival hour is
        right across a summer/winter time change.
        """
        arrival = dt_util.as_local(
            now + timedelta(minutes=self._lag_result().rise_minutes)
        )
        return daily_pattern_evaluate(
            self.daily_pattern_state,
            arrival.hour + arrival.minute / 60.0,
            arrival.weekday() >= 5,
        )

    def _daily_pattern_c(self) -> float:
        pattern = self.daily_pattern_result
        return pattern.offset_c if pattern is not None else 0.0

    def _state_payload(
        self,
        learner_state: LearnerState | None = None,
        lag_state: LagState | None = None,
        daily_pattern: DailyPatternState | None = None,
    ) -> dict:
        """Everything learned, as one store payload. Defaults to the live state."""
        payload = learner_serialize(
            learner_state if learner_state is not None else self.learner_state,
            lag_state if lag_state is not None else self.lag_state,
            self.price_spread_history,
            self._outdoor_reference(),
        )
        payload["daily_pattern"] = daily_pattern_to_dict(
            daily_pattern if daily_pattern is not None else self.daily_pattern_state
        )
        excess_heat_payload = excess_heat_to_dict(
            self.excess_heat_state,
            now_s=time.monotonic(),
            wall_s=dt_util.utcnow().timestamp(),
        )
        if excess_heat_payload is not None:
            payload["excess_heat"] = excess_heat_payload
        return payload

    def _schedule_state_save(self) -> None:
        try:
            self._store.async_delay_save(
                self._state_payload,
                LEARNER_STATE_SAVE_DELAY_SECONDS,
            )
        except Exception as err:  # noqa: BLE001 - persistence is best-effort
            _LOGGER.warning("Could not schedule learned-state save (ignored): %s", err)

    async def async_load_state(self) -> None:
        """Restore learned state before the first refresh.

        Strictly additive and self-guarded: an empty, corrupt or
        version-mismatched store is silently discarded in favour of a clean
        cold start, and any storage error is logged and swallowed.
        """
        try:
            stored = await self._store.async_load()
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("Could not load learned state (cold starting): %s", err)
            return
        if stored is None:
            return
        # Kept apart from the learner payload, like the outdoor reference: a
        # learner model change does not make the house's daily pattern wrong.
        pattern = daily_pattern_from_dict(
            stored.get("daily_pattern") if isinstance(stored, dict) else None
        )
        if pattern is not None:
            self.daily_pattern_state = pattern
        excess_heat = excess_heat_from_dict(
            stored.get("excess_heat") if isinstance(stored, dict) else None,
            now_s=time.monotonic(),
            wall_s=dt_util.utcnow().timestamp(),
        )
        if excess_heat is not None:
            self.excess_heat_state = excess_heat
        reference = outdoor_reference_from(stored)
        if (
            reference is not None
            and math.isfinite(reference[0])
            and OUTDOOR_TEMP_MIN_C <= reference[0] <= OUTDOOR_TEMP_MAX_C
        ):
            self.outdoor_guard_state = OutdoorGuardState(
                accepted_c=reference[0], accepted_at_s=reference[1]
            )
        restored = learner_deserialize(stored)
        if restored is None:
            _LOGGER.info("Stored learned state was not usable; starting fresh")
            return
        self.learner_state, self.lag_state, self.price_spread_history = restored
        _LOGGER.debug(
            "Restored learned state: %d samples, %d lag samples",
            self.learner_state.total_samples,
            len(self.lag_state.indoors_c),
        )

    async def async_save_state_now(self) -> None:
        """Flush any pending debounced write before teardown. HA only
        auto-flushes `async_delay_save` on full shutdown, not on an entry
        reload, so without this the most recent learning is lost on every
        options change."""
        try:
            await self._store.async_save(self._state_payload())
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("Could not save learned state (ignored): %s", err)

    def _outdoor_reference(self) -> tuple[float, float] | None:
        """The guard's last good outdoor reading and when it was taken."""
        state = self.outdoor_guard_state
        if state.accepted_c is None or state.accepted_at_s is None:
            return None
        return state.accepted_c, state.accepted_at_s

    def _cancel_outdoor_confirm(self) -> None:
        if self._outdoor_confirm_unsub is not None:
            self._outdoor_confirm_unsub()
            self._outdoor_confirm_unsub = None

    async def _async_outdoor_confirm_due(self, _now: datetime) -> None:
        self._outdoor_confirm_unsub = None
        await self.async_request_refresh()

    def _guard_outdoor_reading(self, reading_c: float) -> float:
        """Pass the outdoor reading through the jump guard (outdoor_guard.py).

        Warns once a jump has been held long enough to be more than a glitch,
        and raises `UpdateFailed` once the guard gives up, so a reading that
        never settles is handled exactly like an unavailable sensor.
        """
        entity_id = _entry_value(self.entry, CONF_OUTDOOR_TEMP_SENSOR, None)
        was_held = self.outdoor_guard_result is not None and self.outdoor_guard_result.held
        now_s = dt_util.utcnow().timestamp()
        self.outdoor_guard_state, result = outdoor_guard_check(
            self.outdoor_guard_state, reading_c, now_s
        )
        self.outdoor_guard_result = result
        self._cancel_outdoor_confirm()
        due_s = outdoor_guard_confirm_due_s(self.outdoor_guard_state)
        if result.held and due_s is not None:
            self._outdoor_confirm_unsub = async_call_later(
                self.hass, max(1.0, due_s - now_s + 1.0), self._async_outdoor_confirm_due
            )
        if result.held and not was_held:
            _LOGGER.info(
                "Outdoor sensor %s jumped to %.1f °C; using %.1f °C until it settles",
                entity_id,
                reading_c,
                self.outdoor_guard_state.accepted_c,
            )
        elif was_held and not result.held:
            _LOGGER.info("Outdoor sensor %s settled at %.1f °C", entity_id, reading_c)
        self._sync_source_issue(
            "outdoor_sensor_jumping",
            ok=not result.warn,
            severity=ir.IssueSeverity.WARNING,
            entity_id=entity_id,
        )
        if result.value_c is None:
            raise UpdateFailed(
                f"Outdoor temperature sensor {entity_id} has kept jumping for "
                f"{result.held_minutes:.0f} min; treating it as unavailable"
            )
        return result.value_c

    async def async_reset_learning(self) -> None:
        """Forget the offset table, the lag buffer and the daily pattern; start cold.

        For after a sensor swap, when the table is calibrated to readings that
        no longer exist. The price-spread history is kept: it comes from the
        market, not from any sensor. Written straight to disk, before anything
        in memory changes, and a write failure is raised to the caller: unlike
        the best-effort saves, a reset that quietly failed to persist would
        bring the old table back on the next restart.
        """
        fresh_learner = learner_initial_state(self.max_authority_c)
        fresh_lag = lag_initial_state(UPDATE_INTERVAL_MINUTES)
        fresh_pattern = daily_pattern_initial_state()
        await self._store.async_save(
            self._state_payload(fresh_learner, fresh_lag, fresh_pattern)
        )
        self.learner_state = fresh_learner
        self.lag_state = fresh_lag
        self.daily_pattern_state = fresh_pattern
        self.learner_result = None
        self.lag_result = None
        self.daily_pattern_result = None
        self._learner_last_step_s = None
        self._learner_result_target_c = None
        self._learner_proportional_pending = False
        self._target_recovery = TargetRecovery(
            self.indoor_target_c, was_enabled=self._target_recovery.was_enabled
        )
        self._manual_target_adjustment_c = 0.0
        self._manual_recovery_since_learning = False
        await self.async_request_refresh()

    async def async_reset_response_time(self) -> None:
        """Forget the measured response-time readings and the sample buffer.

        The learned offsets are untouched: only the house's response time goes
        back to the heating-type default. Written to disk first, like
        `async_reset_learning`, so a failed write is raised and nothing in
        memory changes.
        """
        fresh_lag = lag_clear_readings(self.lag_state)
        await self._store.async_save(self._state_payload(lag_state=fresh_lag))
        self.lag_state = fresh_lag
        self.lag_result = None
        await self.async_request_refresh()

    async def async_reset_current_band(self) -> int:
        """Reset the current band's combined learned offset to zero at its centre.

        Returns the band index that was reset. The band's open-loop baseline
        goes with its learned part. The other bands, the shared part, the lag
        estimate and the price history are kept. Persisted first, like
        `async_reset_learning`, so a failed write is raised and the old band
        does not come back on restart.
        """
        index = self.learner_state.prev_bin_index
        if index is None:
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="service_no_current_band"
            )
        fresh_learner = learner_reset_bin(
            self.learner_state, index, self.max_authority_c
        )
        await self._store.async_save(self._state_payload(learner_state=fresh_learner))
        self.learner_state = fresh_learner
        self.learner_result = None
        self._learner_result_target_c = None
        self._learner_proportional_pending = False
        # Step on the refresh below rather than waiting out the learner clock:
        # with no result the shared part would drop out of the output until then.
        self._learner_last_step_s = None
        await self.async_request_refresh()
        return index

    async def async_set_advanced_options(
        self,
        *,
        max_authority_c: float | None = None,
        reset_to_defaults: bool = False,
    ) -> None:
        """Apply expert overrides from the `set_advanced_options` action.

        Updates persisted bin ceilings first so a failed store write leaves
        both options and learned state untouched, then writes `entry.options`
        with `DATA_LIVE_OPTIONS_SKIP_RELOAD` to avoid a full reload flicker.
        """
        old_max = self.max_authority_c
        new_options = dict(self.entry.options)

        if reset_to_defaults:
            new_options.pop(CONF_MAX_AUTHORITY_C, None)
            new_max = DEFAULT_MAX_AUTHORITY_C
        else:
            if max_authority_c is not None:
                new_max = max(
                    MIN_CONFIGURABLE_AUTHORITY_C,
                    min(MAX_CONFIGURABLE_AUTHORITY_C, float(max_authority_c)),
                )
                if new_max == DEFAULT_MAX_AUTHORITY_C:
                    new_options.pop(CONF_MAX_AUTHORITY_C, None)
                else:
                    new_options[CONF_MAX_AUTHORITY_C] = new_max
            else:
                new_max = old_max

        updated_learner = learner_widen_unlearned_ceilings(
            self.learner_state, old_max, new_max
        )
        if updated_learner != self.learner_state:
            await self._store.async_save(self._state_payload(learner_state=updated_learner))
            self.learner_state = updated_learner

        changed = self.hass.config_entries.async_update_entry(
            self.entry, options=new_options
        )
        if changed:
            self.hass.data.setdefault(DATA_LIVE_OPTIONS_SKIP_RELOAD, set()).add(
                self.entry.entry_id
            )
        await self.async_request_refresh()

    # --- The cycle -----------------------------------------------------------

    async def _async_update_data(self) -> HeuristicResult:
        """Keep failure evidence even after the next successful refresh."""
        try:
            result = await self._async_update_cycle()
        except Exception as err:
            if self.last_error_at is None:
                self.last_error_at = dt_util.utcnow()
            await self._async_record_update_event(
                "error", error_type=type(err).__name__, error=str(err)
            )
            raise
        if self.last_error_at is not None:
            await self._async_record_update_event("recovered")
        self.last_error_at = None
        return result

    async def _async_record_update_event(self, event: str, **details: str) -> None:
        record = {
            "ts": dt_util.utcnow().isoformat(),
            "event": event,
            **details,
        }
        self.update_events.append(record)
        if self.data_logging_enabled:
            await async_log_record(self.hass, f"{self.entry.entry_id}_errors", record)

    async def _async_update_cycle(self) -> HeuristicResult:
        try:
            try:
                reading_c = self._read_raw_outdoor_temp_c()
            except UpdateFailed:
                self.outdoor_guard_state = outdoor_guard_source_lost(self.outdoor_guard_state)
                raise
            raw_outdoor_temp_c = self._guard_outdoor_reading(reading_c)
        except UpdateFailed:
            self._sync_source_issue(
                "outdoor_sensor_unavailable",
                ok=False,
                severity=ir.IssueSeverity.ERROR,
                entity_id=_entry_value(self.entry, CONF_OUTDOOR_TEMP_SENSOR, None),
            )
            self.excess_heat_state = excess_heat_source_lost(
                self.excess_heat_state, time.monotonic(), self._lag_result().rise_hours,
            )
            self.heating_pause = release_heating_pause(
                self.heating_pause, time.monotonic(), self._lag_result().rise_hours,
                "outdoor sensor unavailable",
            )
            self._cancel_pause_timer()
            self._pause_adjustment_c = 0.0
            if self.data is not None and self.data.heating_paused:
                await self._async_push_output(replace(
                    self.data, heating_paused=False, heating_hard_limit_engaged=False,
                    compensated_outdoor_temp_c=self.data.raw_outdoor_temp_c,
                ))
            await self._async_ohmonwifi_relay_failsafe(sensor_ok=False)
            raise
        self._sync_source_issue(
            "outdoor_sensor_unavailable", ok=True, severity=ir.IssueSeverity.ERROR, entity_id=None
        )
        await self._async_ohmonwifi_relay_failsafe(sensor_ok=True)
        (
            indoor_temp_c,
            indoor_ok,
            indoor_contributing,
            indoor_missing,
            indoor_unavailable,
            indoor_readings_by_id,
        ) = self._read_indoor_temp_c()
        self.indoor_sensor_readings = indoor_readings_by_id
        # Also flushes a power-only change the event log throttle held back.
        await self.async_heat_pump_changed()
        forecast_read = await self._read_forecast()
        wind_speed_ms = forecast_read.wind_speed_ms
        wind_ok = forecast_read.wind_ok
        cloud_coverage_pct = forecast_read.cloud_coverage_pct
        cloud_ok = forecast_read.cloud_ok
        sun_elevation_deg = self._read_sun_elevation()
        sun_azimuth_deg = self._read_sun_azimuth()
        current_price, price_ok = self._read_price()
        # Three independent issues, not mutually exclusive except that
        # `unavailable` (zero usable) and `partial` (some usable, some not)
        # can never both be active — see docs/plan_multi_indoor_sensor.md
        # §2.5. `missing` is orthogonal: a zone can be missing one sensor
        # while also partial or unavailable on the rest.
        indoor_not_reporting = indoor_missing | indoor_unavailable
        indoor_total_configured = len(indoor_contributing) + len(indoor_not_reporting)
        self._sync_source_issue(
            "indoor_sensor_unavailable",
            ok=indoor_ok,
            severity=ir.IssueSeverity.WARNING,
            entity_id=indoor_not_reporting,
            count=len(indoor_contributing),
            total=indoor_total_configured,
        )
        self._sync_source_issue(
            "indoor_sensor_partial",
            ok=not (indoor_ok and indoor_not_reporting),
            severity=ir.IssueSeverity.WARNING,
            entity_id=indoor_not_reporting,
            count=len(indoor_contributing),
            total=indoor_total_configured,
        )
        self._sync_source_issue(
            "indoor_sensor_missing",
            ok=not indoor_missing,
            severity=ir.IssueSeverity.ERROR,
            entity_id=indoor_missing,
            count=len(indoor_missing),
            total=indoor_total_configured,
        )
        self._sync_optional_source_issue(
            "wind_forecast_unavailable",
            self.wind_input_enabled,
            wind_ok,
            _entry_value(self.entry, CONF_WEATHER_ENTITY, None),
        )
        self._sync_optional_source_issue(
            "cloud_sun_forecast_unavailable",
            self.solar_input_enabled,
            cloud_ok,
            _entry_value(self.entry, CONF_WEATHER_ENTITY, None),
        )
        self._sync_optional_source_issue(
            "price_unavailable",
            self.price_configured,
            price_ok,
            _entry_value(self.entry, CONF_NORDPOOL_PRICE_ENTITY, None),
        )
        price_forecast = self._price_forecast_offsets()
        self._last_price_forecast = price_forecast
        self._last_outdoor_forecast = forecast_read.outdoor_series
        self._last_wind_forecast = forecast_read.wind_series
        self._last_solar_forecast = forecast_read.solar_series

        # Price significance: a taper on braking/pre-charge authority for days
        # whose price swing is economically trivial — see
        # `heuristic.price_significance()` for the full design and the field
        # data that justified it. The seasonal history only ever records a
        # REAL observation: with no usable forecast this cycle, `today_band`
        # is None and the persisted history — and hence the seasonal
        # reference and the auto floor other days compare against — is left
        # untouched rather than folding in a bogus zero.
        today_band = today_price_spread_and_median_c(price_forecast)
        today_spread: float | None = None
        price_significance_factor = 1.0
        seasonal_reference_spread_c: float | None = None
        seasonal_ref_price_c: float | None = None
        if today_band is not None:
            today_spread, today_median = today_band
            prev_unit = self.price_spread_history.unit
            price_unit = self._read_price_unit()
            updated_history = update_price_spread_history(
                self.price_spread_history,
                dt_util.now().date().isoformat(),
                today_spread,
                today_median,
                unit=price_unit,
            )
            # `update_price_spread_history` returns the SAME object (not an
            # equal one) when neither today's spread nor its median moved, so
            # this identity check is what keeps a quiet day from scheduling a
            # write every single cycle.
            if updated_history is not self.price_spread_history:
                if (
                    prev_unit is not None
                    and price_unit is not None
                    and prev_unit != price_unit
                ):
                    if self.price_significance_floor_c > 0.0:
                        _LOGGER.warning(
                            "Price unit changed (%s -> %s); reset 30-day price spread "
                            "history, but manual price_significance_floor (%s) was left "
                            "unchanged — review it in options",
                            prev_unit,
                            price_unit,
                            self.price_significance_floor_c,
                        )
                    else:
                        _LOGGER.info(
                            "Price unit changed (%s -> %s); reset 30-day price spread history",
                            prev_unit,
                            price_unit,
                        )
                self.price_spread_history = updated_history
                self._schedule_state_save()
            price_significance_factor, seasonal_reference_spread_c = price_significance(
                today_spread,
                today_median,
                self.price_spread_history,
                self.price_significance_floor_c,
            )
            seasonal_ref_price_c = seasonal_reference_price_c(self.price_spread_history)

        # Vacation setback: resolve this cycle's phase/target before anything
        # below reads `_effective_target_c`. `rise_hours` comes from the
        # PREVIOUS cycle's lag estimate (via `_lag_result()`, cached until
        # `_advance_learning` below recomputes it) — same one-cycle-stale
        # convention `_advance_learning`'s own docstring uses for the hard
        # limit and price braking, and immaterial against lags measured in
        # hours. Each plan's own `min_temp_c` is clamped to
        # `HOLIDAY_TARGET_MIN_C` inside `resolve_plan()`, NOT `comfort_min_c`
        # — nobody is home during a vacation, so the setback is allowed to
        # sag past the occupied-house comfort floor. See
        # `HOLIDAY_TARGET_MIN_C`'s docstring in holiday.py.
        #
        # No per-plan "done" auto-disarm here: unlike the old single scenario,
        # `vacation_armed` is a persistent master kill switch shared by every
        # plan (§3 of docs/plan_vacation_plans.md) — one `once` plan finishing
        # must not silently disable plans still scheduled. A finished `once`
        # plan simply stops matching (`occurrence_window` keeps returning its
        # same past window, so `resolve_plan` reports `done` for it forever);
        # `weekly`/`yearly` plans roll over to their next occurrence on their
        # own, never reaching `done`.
        #
        # holiday.py/vacation.py are stdlib-only and build their own
        # start/ramp/return datetimes as naive local time
        # (`datetime.combine(date, time)`) — see those modules' docstrings.
        # `dt_util.now()` is timezone-aware, which raises `TypeError` when
        # compared against a naive datetime, so the tzinfo is stripped here
        # to hand them the naive local wall-clock time they actually expect.
        vacation_now = dt_util.now().replace(tzinfo=None)

        # Disarm mid-trip needs its own ramp back to normal, the same as a
        # plan's scheduled return — otherwise `resolve_vacation_with_return_
        # ramp()` has nothing to ramp FROM once `vacation_armed` is False,
        # since it (like `resolve_vacation()`) only ever computes from the
        # plan list. `self.vacation_result` here is still LAST cycle's
        # value, from while the switch was still armed, which is exactly
        # the target the house was actually sagged to at the moment of
        # disarm. Only fires once per disarm: after the first cycle,
        # `_vacation_return_ramp` is no longer `None`.
        prev_vacation_phase = (
            self.vacation_result.phase if self.vacation_result is not None else None
        )
        if (
            not self.vacation_armed
            and self._vacation_return_ramp is None
            and self.vacation_result is not None
            and self.vacation_result.phase in VACATION_ACTIVE_PHASES
        ):
            self._vacation_return_ramp = start_return_ramp(
                now=vacation_now,
                from_target_c=self.vacation_result.target_c,
                normal_target_c=self.indoor_target_c,
                rise_hours=self._lag_result().rise_hours,
            )

        self.vacation_result, self.active_plan_id, self._vacation_return_ramp = (
            resolve_vacation_with_return_ramp(
                now=vacation_now,
                master_armed=self.vacation_armed,
                plans=self.vacation_plans,
                normal_target_c=self.indoor_target_c,
                rise_hours=self._lag_result().rise_hours,
                return_ramp=self._vacation_return_ramp,
            )
        )

        # Don't leave vacation (catch-up) until rooms are warm — or the
        # recovery deadline fires. A fresh setback/ramping plan always wins
        # and clears any in-flight recovery.
        if self.vacation_result.phase in (
            HOLIDAY_PHASE_SETBACK,
            HOLIDAY_PHASE_RAMPING,
        ):
            self._vacation_recovery = None
        else:
            if self._vacation_recovery is None and should_start_recovery(
                prev_phase=prev_vacation_phase,
                result_phase=self.vacation_result.phase,
                normal_target_c=self.indoor_target_c,
                indoor_temp_c=indoor_temp_c,
                indoor_ok=indoor_ok,
            ):
                self._vacation_recovery = start_recovery(vacation_now)
            if self._vacation_recovery is not None:
                overlay, self._vacation_recovery = resolve_recovery(
                    now=vacation_now,
                    recovery=self._vacation_recovery,
                    normal_target_c=self.indoor_target_c,
                    indoor_temp_c=indoor_temp_c,
                    indoor_ok=indoor_ok,
                )
                if overlay is not None:
                    self.vacation_result = overlay

        self._effective_target_c = self.vacation_result.target_c

        result_target_c = (
            self._learner_result_target_c
            if self._learner_result_target_c is not None
            else self.learner_state.prev_target_c
        )
        target_changed = (
            result_target_c is not None
            and abs(self._effective_target_c - result_target_c) >= 1e-6
        )
        if self.learner_result is not None and (
            target_changed
            or (
                self._learner_proportional_pending
                and indoor_ok
                and indoor_temp_c is not None
            )
        ):
            self.learner_result = learner_refresh_proportional(
                self.learner_result,
                target_c=self._effective_target_c,
                indoor_temp_c=indoor_temp_c,
                indoor_data_available=indoor_ok,
            )
            self._learner_result_target_c = self._effective_target_c
            self._learner_proportional_pending = not (
                indoor_ok and indoor_temp_c is not None
            )

        self._target_recovery, manual_adjustment_c = resolve_target_recovery(
            self._target_recovery,
            now_s=time.monotonic(),
            target_c=self.indoor_target_c,
            indoor_temp_c=indoor_temp_c,
            indoor_available=indoor_ok,
            enabled=(
                self.is_active
                and self.vacation_result.phase not in VACATION_ACTIVE_PHASES
                and not resolve_heating_hard_limit_engaged(
                    raw_outdoor_temp_c,
                    bool(self.data and self.data.heating_hard_limit_engaged),
                )
            ),
            rise_hours=self._lag_result().rise_hours,
        )
        self._manual_target_adjustment_c = manual_adjustment_c * SPOOF_PER_INDOOR_C
        self._manual_recovery_since_learning |= self._manual_target_adjustment_c != 0.0
        self._advance_heating_pause(
            indoor_temp_c, indoor_ok, indoor_contributing, raw_outdoor_temp_c,
        )

        lag = self._lag_result()
        learner = self.learner_result
        offset_c = learner.offset_c if learner else 0.0
        # How much sag the current bin has been observed to buy back within one
        # integrator time constant — the window the loop targets anyway. Ignore
        # a cached learner rate from a different outdoor bin between steps.
        recovery_window_h = lag.rise_hours * TAU_I_LAG_MULTIPLE
        recoverable = self._recoverable_sag_for(
            learner, raw_outdoor_temp_c, recovery_window_h
        )

        sun_hold_c = self._next_sun_hold_c(
            sun_elevation_deg,
            sun_azimuth_deg,
            solar_effect_of(sun_elevation_deg, sun_azimuth_deg, cloud_coverage_pct),
            forecast_read.solar_series,
            indoor_temp_c,
            indoor_ok,
        )

        inputs = HeuristicInputs(
            indoor_temp_c=indoor_temp_c,
            indoor_data_available=indoor_ok,
            raw_outdoor_temp_c=raw_outdoor_temp_c,
            wind_speed_ms=wind_speed_ms,
            wind_data_available=wind_ok,
            sun_elevation_deg=sun_elevation_deg,
            sun_azimuth_deg=sun_azimuth_deg,
            cloud_coverage_pct=cloud_coverage_pct,
            cloud_data_available=cloud_ok,
            current_price=current_price,
            price_data_available=price_ok,
            price_forecast=price_forecast,
            outdoor_forecast=forecast_read.outdoor_series,
            wind_forecast_ms=forecast_read.wind_series,
            solar_forecast=forecast_read.solar_series,
            sun_precool_hold_c=sun_hold_c,
            learned_offset_c=offset_c,
            daily_pattern_c=self._daily_pattern_c(),
            fall_minutes=lag.fall_minutes,
            rise_minutes=lag.rise_minutes,
            recoverable_sag_c=recoverable,
            price_significance_factor=price_significance_factor,
            today_price_spread_c=today_spread,
            seasonal_reference_spread_c=seasonal_reference_spread_c,
            seasonal_reference_price_c=seasonal_ref_price_c,
            prev_heating_hard_limit_engaged=bool(
                self.data and self.data.heating_hard_limit_engaged
            ),
        )
        preview = compute(inputs, self._params())
        self._advance_price_recovery(preview, indoor_temp_c, indoor_ok)
        self._advance_excess_heat(preview, indoor_contributing)

        # Learning advances on its own clock; republishing happens every time.
        # Defer stepping while any indoor sensor is transiently held in grace so
        # held readings never enter learning or lag; either recovery or grace
        # expiry triggers a fresh refresh within the grace window.
        self._learner_stepped = (
            not self._indoor_held_sensors
            and self._due_for_learner_step()
            and self._advance_learning(
                indoor_temp_c,
                indoor_ok,
                indoor_contributing,
                raw_outdoor_temp_c,
                sun_elevation_deg,
                sun_azimuth_deg,
                cloud_coverage_pct,
            )
        )

        self._sync_curve_limit_notification(
            self.learner_result, indoor_temp_c, indoor_ok
        )

        learner = self.learner_result
        lag = self._lag_result()
        offset_c = learner.offset_c if learner else 0.0
        final_inputs = replace(
            inputs, learned_offset_c=offset_c,
            daily_pattern_c=self._daily_pattern_c(),
            fall_minutes=lag.fall_minutes, rise_minutes=lag.rise_minutes,
            recoverable_sag_c=self._recoverable_sag_for(
                learner, raw_outdoor_temp_c, lag.rise_hours * TAU_I_LAG_MULTIPLE,
            ),
            excess_heat_source=self.excess_heat_state.source,
        )
        result = compute(final_inputs, self._params())

        result = self._apply_heating_pause(result)

        # A real side effect when configured, but it never affects `result`.
        await self._async_push_output(result)
        await self._async_refresh_offset_forecast(final_inputs)

        if self.data_logging_enabled:
            await self._log_data_point(result)

        return result

    async def _async_refresh_offset_forecast(self, base_inputs: HeuristicInputs) -> None:
        """Recompute the 48 h offset forecast once per clock hour, or sooner
        when something it depends on changes (prices, target, settings,
        vacation plans, compensation toggled). A result computed without the
        weather forecast is published but not cached, so it is retried next
        cycle. Never fails the update cycle."""
        if self.output_mode == OUTPUT_MODE_INDOOR_CLIMATE:
            # No forecast there: how far a room-thermostat setpoint moves the
            # pump depends on its room-sensor influence, which is unknown, so
            # an outdoor-equivalent forecast would not describe the pump.
            return
        now = dt_util.now()
        hour_start = now.replace(minute=0, second=0, microsecond=0)
        price_entries = self._read_price_entries()
        # Settings that shape the forecast; the per-cycle parts (vacation-
        # effective target, catch-up, manual recovery) are replaced by the
        # forecast itself, so they are left out to keep the key stable.
        settings = replace(
            self._params(),
            indoor_target_c=0.0,
            enable_vacation_catchup=False,
            manual_target_adjustment_c=0.0,
            price_recovery_adjustment_c=0.0,
        )
        key = (
            hour_start,
            tuple(price_entries),
            self.is_active,
            repr(settings),
            self.price_significance_floor_c,
            self.vacation_armed,
            repr(self.vacation_plans),
            repr(self._vacation_return_ramp),
            repr(self.daily_pattern_state),
        )
        if key == self._offset_forecast_key:
            return
        try:
            offsets, price_until_h, complete = await self._async_compute_offset_forecast(
                base_inputs, now, hour_start, price_entries
            )
        except Exception as err:  # noqa: BLE001 - the forecast is informational
            _LOGGER.warning("Could not compute the offset forecast: %s", err)
            return
        hour_start_utc = dt_util.as_utc(hour_start)
        self.offset_forecast = tuple(
            (hour_start_utc + timedelta(hours=k), offset)
            for k, offset in enumerate(offsets)
        )
        self.offset_forecast_price_until = (
            None
            if price_until_h is None
            else dt_util.as_utc(now) + timedelta(hours=price_until_h)
        )
        self.offset_forecast_updated_at = now
        self._offset_forecast_key = key if complete else None

    async def _async_compute_offset_forecast(
        self,
        base_inputs: HeuristicInputs,
        now: datetime,
        hour_start: datetime,
        price_entries: list[tuple[datetime, float]],
    ) -> tuple[tuple[float, ...], float | None, bool]:
        """(hourly offsets, price end in hours from now, whether the weather
        forecast was available when one is configured)."""
        # Hour arithmetic in UTC: subtracting or adding to two datetimes in
        # the same local zone uses wall-clock time, which is an hour off
        # across a DST change inside the 48 h window.
        now_utc = dt_util.as_utc(now)
        first_hour_h = (dt_util.as_utc(hour_start) - now_utc).total_seconds() / 3600.0
        slots = tuple(
            PriceSlot(
                (dt_util.as_utc(start) - now_utc).total_seconds() / 3600.0,
                price,
                start.date().isoformat(),
            )
            for start, price in price_entries
        )
        if not self.is_active:
            # The pump sees raw outdoor while compensation is off.
            return (0.0,) * SHIFT_FORECAST_HOURS, shift_forecast_price_until_h(slots), True

        outdoor = wind = cloud = solar = None
        weather_entity_id = _entry_value(self.entry, CONF_WEATHER_ENTITY, None)
        weather_state = (
            self.hass.states.get(weather_entity_id) if weather_entity_id else None
        )
        complete = not weather_entity_id
        if _state_is_usable(weather_state):
            try:
                response = await self.hass.services.async_call(
                    "weather",
                    "get_forecasts",
                    {"entity_id": weather_entity_id, "type": "hourly"},
                    blocking=True,
                    return_response=True,
                )
                hourly = list(response[weather_entity_id]["forecast"] or [])
            except Exception as err:  # noqa: BLE001 - soft-degrade
                _LOGGER.debug("No hourly forecast for the offset forecast: %s", err)
                hourly = []
            if hourly:
                outdoor, wind, cloud, solar = self._weather_series(
                    hourly, weather_state, now_utc, SHIFT_FORECAST_WEATHER_HORIZON_HOURS
                )
                complete = True

        try:
            observer = get_astral_observer(self.hass)
        except Exception as err:  # noqa: BLE001 - soft-degrade
            _LOGGER.debug("No sun position for the offset forecast: %s", err)
            observer = None

        def sun_at(t_h: float) -> tuple[float, float]:
            if observer is None:
                return 0.0, 180.0
            when = now_utc + timedelta(hours=t_h)
            return astral_elevation(observer, when), astral_azimuth(observer, when)

        learner_state = self.learner_state
        vacation_armed = self.vacation_armed
        plans = self.vacation_plans
        normal_target_c = self.indoor_target_c
        rise_hours = self._lag_result().rise_hours
        return_ramp = self._vacation_return_ramp
        daily_state = self.daily_pattern_state
        rise_minutes = self._lag_result().rise_minutes

        def daily_pattern_at(t_h: float) -> float:
            # Same lead as the live value: the offset for when heat sent then
            # arrives, with the delay added in UTC (see _evaluate_daily_pattern).
            arrival = dt_util.as_local(
                now_utc + timedelta(hours=t_h, minutes=rise_minutes)
            )
            return daily_pattern_evaluate(
                daily_state,
                arrival.hour + arrival.minute / 60.0,
                arrival.weekday() >= 5,
            ).offset_c

        def target_at(t_h: float) -> float:
            result, _plan_id, _ramp = resolve_vacation_with_return_ramp(
                # Plans are naive local times.
                now=dt_util.as_local(now_utc + timedelta(hours=t_h)).replace(tzinfo=None),
                master_armed=vacation_armed,
                plans=plans,
                normal_target_c=normal_target_c,
                rise_hours=rise_hours,
                return_ramp=return_ramp,
            )
            return result.target_c

        forecast = await self.hass.async_add_executor_job(
            partial(
                forecast_offsets,
                base_inputs=base_inputs,
                params=self._params(),
                first_hour_h=first_hour_h,
                outdoor_forecast=outdoor,
                wind_forecast_ms=wind,
                cloud_forecast_pct=cloud,
                solar_forecast=solar,
                price_slots=slots,
                price_history=self.price_spread_history,
                price_significance_floor_c=self.price_significance_floor_c,
                sun_at=sun_at,
                learned_offset_at=lambda outdoor_c: forecast_hold_offset(
                    learner_state, outdoor_c, self.max_authority_c
                ),
                target_at=target_at,
                daily_pattern_at=daily_pattern_at,
                recoverable_sag_at=lambda outdoor_c: recoverable_sag_c(
                    learner_state.bins[bin_index_for(outdoor_c)].close_rate_c_per_h,
                    rise_hours * TAU_I_LAG_MULTIPLE,
                ),
            )
        )
        return forecast.offsets_c, forecast.price_until_h, complete

    def _advance_price_recovery(
        self, preview: HeuristicResult, indoor_c: float | None, indoor_ok: bool,
    ) -> None:
        """Push back to target after a price brake or precharge ends.

        Reads this cycle's price shift from the preview, so the end of a shift
        is seen on the cycle that publishes it, and a shift is only remembered
        on cycles where it actually reaches the pump (`enabled`). Yields to
        every other deliberate excursion; a new price shift cancels it.
        Learning stays frozen while it is pending or pushing.
        """
        now = time.monotonic()
        self._price_recovery, adjustment_c = resolve_price_recovery(
            self._price_recovery,
            now_s=now,
            shift_c=preview.price_shift_applied_c,
            target_c=self._effective_target_c,
            indoor_temp_c=indoor_c,
            indoor_available=indoor_ok,
            enabled=bool(
                self.is_active
                and self.price_enabled
                and self.vacation_result.phase not in VACATION_ACTIVE_PHASES
                and not self._manual_target_adjustment_c
                and not self._pause_adjustment_c
                and not self.heating_pause.learning_frozen(now)
                and not self.excess_heat_state.source
                and not preview.heating_hard_limit_engaged
            ),
            rise_hours=self._lag_result().rise_hours,
        )
        self._price_recovery_adjustment_c = adjustment_c * SPOOF_PER_INDOOR_C
        self._price_recovery_since_learning |= price_recovery_holding(self._price_recovery)

    def _apply_heating_pause(self, result: HeuristicResult) -> HeuristicResult:
        result = replace(
            result, heating_paused=self.heating_pause.active,
            pause_recovery_adjustment_c=self._pause_adjustment_c,
            manual_target_adjustment_c=self._manual_target_adjustment_c,
        )
        if self.heating_pause.active:
            stop_requested = self.output_mode == OUTPUT_MODE_OUTDOOR_SPOOF
            pause_temp_c = resolve_pause_outdoor_temp_c(
                float(
                    _entry_value(
                        self.entry,
                        CONF_EXCESS_HEAT_PAUSE_OFFSET_C,
                        DEFAULT_EXCESS_HEAT_PAUSE_OFFSET_C,
                    )
                ),
                result.raw_outdoor_temp_c,
            )
            result = replace(
                result, compensated_outdoor_temp_c=pause_temp_c,
                price_braking=False, precharge_active=False, daily_pattern_c=0.0,
                reason=("Heating stop requested by external pause" if stop_requested else
                        "Heating reduced by external pause; a full stop is not guaranteed"),
            )
        elif (
            result.excess_heat_source
            and self.output_mode != OUTPUT_MODE_OUTDOOR_SPOOF
        ):
            result = replace(
                result,
                reason=(
                    f"Excess heat pause ({result.excess_heat_source}); requesting "
                    "minimum heating (a full stop is not guaranteed)"
                ),
            )
        elif self._pause_adjustment_c:
            explanation = result.reason.replace("manual target recovery", "post-pause recovery")
            result = replace(result, reason="Recovering after heating pause; " + explanation)

        return result

    def _pause_indoor_ready(self, contributing: frozenset[str]) -> bool:
        if not contributing or len(contributing) != self.indoor_sensor_total_configured:
            return False
        if self._indoor_held_sensors & contributing:
            return False
        if not all(math.isfinite(value) for value in self.indoor_sensor_readings.values()):
            return False
        max_age = float(_entry_value(
            self.entry, CONF_INDOOR_SENSOR_MAX_AGE_HOURS, DEFAULT_INDOOR_SENSOR_MAX_AGE_HOURS
        ) or DEFAULT_INDOOR_SENSOR_MAX_AGE_HOURS)
        for entity_id in contributing:
            sensor = self.hass.states.get(entity_id)
            last_seen = (
                getattr(sensor, "last_reported", None) or sensor.last_updated
            ) if sensor is not None else None
            if last_seen is None or dt_util.utcnow() - last_seen > timedelta(hours=max_age):
                return False
        return True

    def _pause_outdoor_ready(self) -> bool:
        entity_id = _entry_value(self.entry, CONF_OUTDOOR_TEMP_SENSOR, None)
        sensor = self.hass.states.get(entity_id) if entity_id else None
        last_seen = (
            getattr(sensor, "last_reported", None) or sensor.last_updated
        ) if sensor is not None else None
        max_age = float(_entry_value(
            self.entry, CONF_OUTDOOR_SENSOR_MAX_AGE_HOURS, DEFAULT_OUTDOOR_SENSOR_MAX_AGE_HOURS
        ) or DEFAULT_OUTDOOR_SENSOR_MAX_AGE_HOURS)
        return last_seen is not None and dt_util.utcnow() - last_seen <= timedelta(hours=max_age)

    def _cancel_pause_timer(self) -> None:
        if self._pause_timer_unsub is not None:
            self._pause_timer_unsub()
            self._pause_timer_unsub = None

    async def _async_pause_due(self, _now: datetime) -> None:
        self._pause_timer_unsub = None
        if self.excess_heat_enabled:
            await self.async_request_refresh()
        else:
            await self.async_resume_heating()

    async def async_pause_heating(self, duration_s: float | None = None) -> None:
        if duration_s is None:
            duration_s = (
                DEFAULT_EXCESS_HEAT_DURATION_S
                if self.excess_heat_enabled
                else DEFAULT_DURATION_S
            )
        if not self.is_active:
            raise ServiceValidationError("Enable TrueTemp compensation before pausing heating")
        if (
            not self.last_update_success or not self._pause_outdoor_ready()
            or not self._pause_indoor_ready(frozenset(self.indoor_sensor_readings))
        ):
            raise ServiceValidationError("Fresh indoor and outdoor readings are required")
        coldest = min(self.indoor_sensor_readings.values())
        if not math.isfinite(coldest) or coldest <= self.comfort_min_c:
            raise ServiceValidationError("The coldest room is at or below the comfort minimum")
        now = time.monotonic()
        try:
            requested = request_heating_pause(self.heating_pause, now, duration_s)
        except ValueError as err:
            raise ServiceValidationError(str(err)) from err
        self._cancel_pause_timer()
        self.heating_pause = requested
        self._pause_since_learning = True
        self._pause_adjustment_c = 0.0

        async def expire_if_current(_now: datetime) -> None:
            if self.heating_pause is requested:
                await self._async_pause_due(_now)

        self._pause_timer_unsub = async_call_later(
            self.hass, max(0.0, requested.deadline_s - now), expire_if_current,
        )
        await self.async_request_refresh()

    async def async_resume_heating(self) -> None:
        self._cancel_pause_timer()
        self.heating_pause = release_heating_pause(
            self.heating_pause, time.monotonic(), self._lag_result().rise_hours,
            "released by action or timer",
        )
        await self.async_request_refresh()

    def _advance_heating_pause(
        self, indoor_c: float | None, indoor_ok: bool,
        contributing: frozenset[str], outdoor_c: float,
    ) -> None:
        now = time.monotonic()
        outdoor_ready = (
            not self.heating_pause.learning_frozen(now) or self._pause_outdoor_ready()
        )
        if self.heating_pause.active and not outdoor_ready:
            self.heating_pause = release_heating_pause(
                self.heating_pause, now, self._lag_result().rise_hours,
                "outdoor sensor stale or unavailable",
            )
        recovery_allowed = not (
            self.vacation_result.phase in VACATION_ACTIVE_PHASES
            or self._manual_target_adjustment_c
            or self.excess_heat_state.source
            or resolve_heating_hard_limit_engaged(
                outdoor_c, bool(self.data and self.data.heating_hard_limit_engaged),
            )
        )
        hold_above_target_c = (
            max(
                0.0,
                float(_entry_value(
                    self.entry, CONF_EXCESS_HEAT_MARGIN_C, DEFAULT_EXCESS_HEAT_MARGIN_C,
                )) - HOLD_HYSTERESIS_C,
            )
            if self.excess_heat_enabled
            else None
        )
        self.heating_pause, self._pause_adjustment_c = advance_heating_pause(
            self.heating_pause, now_s=now, enabled=self.is_active,
            available=indoor_ok and outdoor_ready and self._pause_indoor_ready(contributing),
            indoor_c=indoor_c, coldest_c=min(self.indoor_sensor_readings.values(), default=None),
            target_c=self._effective_target_c, minimum_c=self.comfort_min_c,
            rise_hours=self._lag_result().rise_hours, recovery_allowed=recovery_allowed,
            hold_above_target_c=hold_above_target_c,
        )
        self._pause_adjustment_c *= SPOOF_PER_INDOOR_C
        self._pause_since_learning |= self.heating_pause.learning_frozen(now)
        if not self.heating_pause.active:
            self._cancel_pause_timer()

    def _advance_excess_heat(
        self, preview: HeuristicResult, contributing: frozenset[str],
    ) -> None:
        """Detect before learning, using this cycle's deliberate-heat decisions."""
        now = time.monotonic()
        max_age = float(_entry_value(
            self.entry, CONF_INDOOR_SENSOR_MAX_AGE_HOURS, DEFAULT_INDOOR_SENSOR_MAX_AGE_HOURS
        ) or DEFAULT_INDOOR_SENSOR_MAX_AGE_HOURS)
        ready = (
            len(contributing) == self.indoor_sensor_total_configured
            and not (self._indoor_held_sensors & contributing)
        )
        for entity_id in contributing:
            sensor = self.hass.states.get(entity_id)
            last_seen = (
                getattr(sensor, "last_reported", None) or sensor.last_updated
            ) if sensor is not None else None
            if last_seen is None or dt_util.utcnow() - last_seen > timedelta(hours=max_age):
                ready = False
        solar_gain = SOLAR_GAIN_C * preview.solar_effect if preview.cloud_data_available else 0.0
        ahead = [v * SOLAR_GAIN_C for t, v in self._last_solar_forecast or () if 0 < t <= 1]
        # A falling live solar signal is also useful without an hourly forecast.
        reference_s, previous_gain = getattr(self, "_excess_solar_reference", (now, solar_gain))
        falling = solar_gain < previous_gain - 0.01 or bool(ahead and max(ahead) < solar_gain)
        if not hasattr(self, "_excess_solar_reference") or now - reference_s >= 15 * 60:
            self._excess_solar_reference = (now, solar_gain)
        excluded = bool(
            not self.is_active
            or self.heating_pause.learning_frozen(now)
            or preview.heating_hard_limit_engaged
            or self.vacation_result.phase in VACATION_ACTIVE_PHASES
            or self._manual_target_adjustment_c
        )
        # Deliberate pre-heating signals only block starting a new pause; they
        # must not release an already-active excess-heat pause (where the pump
        # is paused rather than pre-heating).
        detect_excluded = bool(
            preview.precharge_active
            or preview.price_catchup_c < 0
            or preview.weather_preramp_active
            or self._price_recovery_adjustment_c < 0
        )
        prev_excess = self.excess_heat_state
        self.excess_heat_state = advance_excess_heat(
            self.excess_heat_state, now_s=now,
            indoor_c=preview.indoor_temp_c,
            target_c=self._effective_target_c, sensors=contributing,
            available=ready and preview.indoor_data_available,
            fireplace_enabled=self.excess_heat_enabled,
            solar_enabled=self.solar_input_enabled and preview.cloud_data_available,
            solar_gain_c=solar_gain, solar_falling=falling, excluded=excluded,
            detect_excluded=detect_excluded,
            rise_hours=self._lag_result().rise_hours,
            margin_c=float(_entry_value(
                self.entry, CONF_EXCESS_HEAT_MARGIN_C, DEFAULT_EXCESS_HEAT_MARGIN_C,
            )),
            coldest_c=min(self.indoor_sensor_readings.values(), default=None),
            minimum_c=self.comfort_min_c,
        )
        if (
            self.excess_heat_state.source != prev_excess.source
            or self.excess_heat_state.holdoff_until_s > prev_excess.holdoff_until_s
        ):
            self._schedule_state_save()
        if self.excess_heat_state.holdoff_until_s > now:
            self.learner_state = replace(
                self.learner_state,
                holdoff_until_s=max(
                    self.learner_state.holdoff_until_s or 0.0,
                    self.excess_heat_state.holdoff_until_s,
                ),
            )

    @property
    def excess_heat_enabled(self) -> bool:
        return bool(_entry_value(self.entry, CONF_ENABLE_EXCESS_HEAT, DEFAULT_ENABLE_EXCESS_HEAT))

    # --- Sun pre-cool hold ---------------------------------------------------

    def _next_sun_hold_c(
        self,
        sun_elevation_deg: float,
        sun_azimuth_deg: float,
        live_effect: float,
        solar_series: tuple[tuple[float, float], ...] | None,
        indoor_temp_c: float | None,
        indoor_ok: bool,
    ) -> float:
        """Level to hold the sun pre-cool at this cycle (0 = no hold)."""
        forecast_now = (
            solar_effect_of(sun_elevation_deg, sun_azimuth_deg, self._forecast_cloud_now_pct)
            if self._forecast_cloud_now_pct is not None
            else None
        )
        ahead = [
            v for t_h, v in solar_series or () if 0.0 < t_h <= SUN_HOLD_AHEAD_HOURS
        ]
        self._sun_hold, hold_c = next_sun_hold(
            self._sun_hold,
            now=dt_util.utcnow(),
            enabled=self.solar_input_enabled and self.lookahead_enabled,
            prev_precool_c=self.data.sun_precool_c if self.data else 0.0,
            live_effect=live_effect,
            forecast_now=forecast_now,
            forecast_ahead_max=max(ahead) if ahead else None,
            indoor_c=indoor_temp_c if indoor_ok else None,
            target_c=self._effective_target_c,
        )
        return hold_c

    # --- Output push ---------------------------------------------------------

    async def _async_push_output(self, result: HeuristicResult) -> None:
        """Push the published value to whichever target the selected output
        mode uses.

        The two outdoor-spoofing channels are independent, not alternatives —
        set one, both or neither. The heat-curve-offset and indoor-climate
        channels are each a genuine alternative to outdoor spoofing and to
        one another (one writes a delta to a different pump parameter, the
        other a target temperature to a different entity type, neither a
        faked outdoor reading), so both are gated by `output_mode` rather
        than by whether their own entity is configured: leaving stale values
        in another section's fields must never cause a double push to the
        same pump.
        """
        if self.output_held:
            return
        if self.output_mode == OUTPUT_MODE_HEAT_CURVE_OFFSET:
            await self._async_push_heat_curve_offset(result)
            return
        if self.output_mode == OUTPUT_MODE_INDOOR_CLIMATE:
            await self._async_push_indoor_climate(result)
            return

        host = self.ohmonwifi_host
        entity_id = self.output_number_entity_id
        if not host and not entity_id:
            return
        value = (
            result.raw_outdoor_temp_c
            if not self.is_active
            else result.compensated_outdoor_temp_c
        )
        if host:
            await self._async_push_ohmonwifi(host, value)
        if entity_id:
            await self._async_push_number_entity(entity_id, value)

    def _output_stale(self, pushed_at: datetime | None) -> bool:
        """Whether a channel's last successful write is old enough that it
        should be reasserted even though the computed value looks unchanged
        from our local cache — see OUTPUT_REASSERT_AFTER_CYCLES."""
        if pushed_at is None:
            return True
        return dt_util.utcnow() - pushed_at >= timedelta(
            minutes=UPDATE_INTERVAL_MINUTES * OUTPUT_REASSERT_AFTER_CYCLES
        )

    def _target_number_entity_value(self, entity_id: str) -> float | None:
        """Read a `number`/`input_number` target's own current state, so a
        push can be compared against reality instead of a local cache that
        cannot see a reset made by something else. Returns None when the
        entity is missing, unavailable, or not numeric, so the caller can
        fall back to the cache."""
        state = self.hass.states.get(entity_id)
        if state is None or state.state in (None, "unknown", "unavailable"):
            return None
        try:
            if entity_id.startswith("climate."):
                # A climate entity's state is its hvac mode; the dial value
                # is its target temperature attribute.
                return TemperatureConverter.convert(
                    float(state.attributes.get(ATTR_TEMPERATURE)),
                    self.hass.config.units.temperature_unit,
                    UnitOfTemperature.CELSIUS,
                )
            return float(state.state)
        except (TypeError, ValueError):
            return None

    def _clamp_to_entity_range(
        self,
        entity_id: str,
        value: float,
        min_attr: str,
        max_attr: str,
        fallback_min: float,
        fallback_max: float,
        bounds_unit: str | None = None,
    ) -> float:
        """Clamp `value` to `entity_id`'s own `min_attr`/`max_attr` state
        attributes, so a legitimately-computed value is never rejected
        outright by the target's own service-call validation (`number` and
        `climate` both raise rather than truncate). Falls back to
        `fallback_min`/`fallback_max` when the entity or its bounds cannot be
        read — a clamped-but-useful value beats a swallowed exception and a
        pump left uncompensated indefinitely. `bounds_unit` is the temperature
        unit the entity reports its bounds in (a climate entity uses the HA
        unit system); they are converted so everything stays in degC."""
        minimum, maximum = self._entity_bounds(
            entity_id, min_attr, max_attr, fallback_min, fallback_max, bounds_unit
        )
        return max(minimum, min(maximum, value))

    def _entity_bounds(
        self,
        entity_id: str,
        min_attr: str,
        max_attr: str,
        fallback_min: float,
        fallback_max: float,
        bounds_unit: str | None = None,
    ) -> tuple[float, float]:
        minimum, maximum = fallback_min, fallback_max
        state = self.hass.states.get(entity_id)
        if state is not None:

            def _read(attr: str, default: float) -> float:
                raw = state.attributes.get(attr)
                if not isinstance(raw, (int, float)) or isinstance(raw, bool):
                    return default
                if bounds_unit is None:
                    return raw
                return TemperatureConverter.convert(
                    raw, bounds_unit, UnitOfTemperature.CELSIUS
                )

            minimum = _read(min_attr, minimum)
            maximum = _read(max_attr, maximum)
        return minimum, maximum

    def _sync_heat_curve_offset_issues(self, entity_id: str | None) -> None:
        """Raise a Repair when the pump's offset entity is gone (renamed or its
        integration removed — never self-heals) or merely not reporting."""
        state = self.hass.states.get(entity_id) if entity_id else None
        self._sync_source_issue(
            "heat_curve_offset_missing",
            ok=not entity_id or state is not None,
            severity=ir.IssueSeverity.ERROR,
            entity_id=entity_id,
        )
        self._sync_source_issue(
            "heat_curve_offset_unavailable",
            ok=not entity_id or state is None or state.state not in ("unavailable", "unknown"),
            severity=ir.IssueSeverity.WARNING,
            entity_id=entity_id,
        )

    def heat_curve_offset_value(
        self, result: HeuristicResult, *, active: bool | None = None
    ) -> int:
        """Compute the exact whole-number heat-curve offset pushed to the pump
        (and published by `HeatPumpOffsetSensor`), clamped to the configured
        target entity's bounds (or fallback bounds when no entity is set)."""
        is_active = self.is_active if active is None else active
        if not is_active:
            value = 0
        elif result.heating_hard_limit_engaged:
            # Fixed rather than derived from `compensated - raw`: raw keeps
            # drifting with ordinary weather noise while the hard limit
            # holds, and `compensated_outdoor_temp_c` is pinned to a fixed
            # ceiling during it — see `heating_hard_limit_offset_c`'s
            # docstring for why that combination flaps.
            value = heating_hard_limit_offset_c(self.heat_curve_offset_invert)
        else:
            value = heat_curve_offset_c(
                result.compensated_outdoor_temp_c,
                result.raw_outdoor_temp_c,
                self.heat_curve_offset_invert,
            )
        # A real pump dial is a small integer range (NIBE's is -10..+10) that
        # the computed delta can legitimately exceed - see heat_curve_offset_c's
        # docstring - and number.set_value raises rather than truncating out
        # of range, so clamp to the entity's own bounds before anything else
        # touches `value` (the dedupe/reassert cache and diagnostic sensor
        # included, so a value this can never actually deliver is never chased
        # or echoed back through template sensors).
        entity_id = self.heat_curve_offset_entity_id
        if entity_id:
            is_climate = entity_id.startswith("climate.")
            ha_unit = self.hass.config.units.temperature_unit
            min_attr = "min_temp" if is_climate else "min"
            max_attr = "max_temp" if is_climate else "max"
            lo, hi = self._entity_bounds(
                entity_id,
                min_attr,
                max_attr,
                HEAT_CURVE_OFFSET_FALLBACK_MIN_C,
                HEAT_CURVE_OFFSET_FALLBACK_MAX_C,
                ha_unit if is_climate else None,
            )
        else:
            lo, hi = (
                HEAT_CURVE_OFFSET_FALLBACK_MIN_C,
                HEAT_CURVE_OFFSET_FALLBACK_MAX_C,
            )
        if is_active and (result.heating_paused or result.excess_heat_source):
            pause_offset = max(
                0.0,
                float(
                    _entry_value(
                        self.entry,
                        CONF_EXCESS_HEAT_PAUSE_OFFSET_C,
                        DEFAULT_EXCESS_HEAT_PAUSE_OFFSET_C,
                    )
                ),
            )
            value = pause_offset if self.heat_curve_offset_invert else -pause_offset
        value = round(max(lo, min(hi, value)))
        # Rounding can step past a fractional bound (max 1.5 -> 2), which the
        # service would reject; pull back to the nearest whole value inside.
        if value > hi:
            value = math.floor(hi)
        elif value < lo:
            value = math.ceil(lo)
        return value

    def compensated_outdoor_value(
        self, result: HeuristicResult, *, active: bool | None = None
    ) -> float:
        """Compute the effective compensated outdoor temperature.

        In `outdoor_spoof` mode this is `result.compensated_outdoor_temp_c`
        (or `result.raw_outdoor_temp_c` while inactive).

        In `heat_curve_offset` mode the pump receives a clamped whole-number
        curve offset rather than a spoofed outdoor reading directly. Deriving
        the compensated outdoor temperature from that clamped offset
        (`raw + offset` when inverted, `raw - offset` otherwise) keeps the
        diagnostic sensor and status attributes aligned with what the pump
        actually sees, even when the heuristic targets `OUTPUT_SANITY_MAX_C`
        (e.g., 25 °C during an excess-heat pause) beyond the dial's bounds.
        """
        is_active = self.is_active if active is None else active
        if not is_active:
            return result.raw_outdoor_temp_c
        if self.output_mode == OUTPUT_MODE_HEAT_CURVE_OFFSET:
            offset = self.heat_curve_offset_value(result, active=True)
            delta = offset if self.heat_curve_offset_invert else -offset
            return round(result.raw_outdoor_temp_c + delta, 2)
        return result.compensated_outdoor_temp_c

    async def _async_push_heat_curve_offset(self, result: HeuristicResult) -> None:
        """Push a delta to the pump's own heat-curve-offset parameter instead
        of a faked outdoor reading. Zero while compensation is off — the same
        "preview without touching the pump" semantics the outdoor-spoof path
        gets by publishing the unmodified raw temperature.
        """
        entity_id = self.heat_curve_offset_entity_id
        self._sync_heat_curve_offset_issues(entity_id)
        if not entity_id:
            return
        value = self.heat_curve_offset_value(result)
        is_climate = entity_id.startswith("climate.")
        ha_unit = self.hass.config.units.temperature_unit
        # Prefer the entity's own current state over the local cache — cheaper
        # than a timer and exactly correct, since it catches a reset by
        # anything else immediately instead of waiting out the reassert
        # window. Fall back to the cache (with the timer backstop) only when
        # the entity's state cannot be read.
        reference = self._target_number_entity_value(entity_id)
        stale = self._output_stale(self._last_heat_curve_offset_pushed_at)
        if reference is None:
            reference = self._last_heat_curve_offset_value_c
        else:
            stale = False
        if (
            reference is not None
            and abs(value - reference) < OUTPUT_WRITE_TOLERANCE_C
            and not stale
        ):
            return
        try:
            if is_climate:
                await self.hass.services.async_call(
                    "climate",
                    "set_temperature",
                    {
                        "entity_id": entity_id,
                        # Climate services take the HA unit system, while the
                        # offset is computed in degC.
                        ATTR_TEMPERATURE: round(
                            TemperatureConverter.convert(
                                value, UnitOfTemperature.CELSIUS, ha_unit
                            ),
                            2,
                        ),
                    },
                    blocking=True,
                )
            else:
                await self.hass.services.async_call(
                    # "number" and "input_number" expose an identical
                    # `set_value(entity_id, value)` service, keyed by the
                    # entity's own domain (see the selector in config_flow.py).
                    entity_id.split(".", 1)[0],
                    "set_value",
                    {"entity_id": entity_id, "value": value},
                    blocking=True,
                )
            self._last_heat_curve_offset_value_c = value
            self._last_heat_curve_offset_pushed_at = dt_util.utcnow()
        except Exception as err:  # noqa: BLE001 - best-effort, never break output
            _LOGGER.warning("Could not push to %s (ignored): %s", entity_id, err)

    def _indoor_climate_step(self, entity_id: str, ha_unit: str) -> float:
        """The climate entity's own setpoint step (`target_temp_step`), in the
        HA unit system. An entity that does not report one gets the same
        default the HA frontend dial uses: 0.5 for Celsius, 1 for Fahrenheit.
        """
        state = self.hass.states.get(entity_id)
        raw = state.attributes.get(ATTR_TARGET_TEMP_STEP) if state is not None else None
        if (
            isinstance(raw, (int, float))
            and not isinstance(raw, bool)
            and math.isfinite(raw)
            and raw > 0
        ):
            return float(raw)
        return 1.0 if ha_unit == UnitOfTemperature.FAHRENHEIT else 0.5

    async def _async_push_indoor_climate(self, result: HeuristicResult) -> None:
        """Push a setpoint to a room-sensor climate entity, for pumps, room
        units or TRVs that expose one instead of an outdoor sensor or a
        curve-offset dial.

        The device closes the loop on the room itself, so only planned moves
        are sent: the (vacation-effective) target, lowered during a price
        brake and raised during a pre-charge, in whole steps of the entity's
        own `target_temp_step` (see `heuristic.indoor_setpoint`). The learned
        offset, catch-up and wind/sun terms are left out, and the learner is
        paused in this mode. While compensation is off the entity sits at the
        occupant's own target. Everything is worked out in the HA unit
        system, which is what the climate service takes.
        """
        entity_id = self.indoor_climate_entity_id
        if not entity_id:
            self.indoor_climate_setpoint_c = None
            return
        ha_unit = self.hass.config.units.temperature_unit
        per_c = 1.8 if ha_unit == UnitOfTemperature.FAHRENHEIT else 1.0
        step = self._indoor_climate_step(entity_id, ha_unit)
        target = TemperatureConverter.convert(
            result.indoor_target_c, UnitOfTemperature.CELSIUS, ha_unit
        )
        move = 0.0
        if not self.is_active:
            value, _ = indoor_setpoint(target, 0.0, step)
        elif result.heating_paused or result.excess_heat_source:
            # Clamped to the entity's own min_temp below.
            value = float("-inf")
        elif result.heating_hard_limit_engaged:
            # A fixed drop below target, as whole steps like any other move.
            value, _ = indoor_setpoint(
                target, -heating_hard_limit_offset_c(invert=False) * per_c, step
            )
        else:
            value, move = indoor_setpoint(
                target,
                result.price_shift_applied_c * per_c,
                step,
                self._indoor_setpoint_move,
            )
        self._indoor_setpoint_move = move
        # Clamp to the entity's own min_temp/max_temp (reported in the HA
        # unit) so the service call is never rejected outright.
        minimum, maximum = self._entity_bounds(
            entity_id,
            "min_temp",
            "max_temp",
            TemperatureConverter.convert(
                INDOOR_CLIMATE_FALLBACK_MIN_C, UnitOfTemperature.CELSIUS, ha_unit
            ),
            TemperatureConverter.convert(
                INDOOR_CLIMATE_FALLBACK_MAX_C, UnitOfTemperature.CELSIUS, ha_unit
            ),
        )
        value = round(max(minimum, min(maximum, value)), 2)
        self.indoor_climate_setpoint_c = TemperatureConverter.convert(
            value, ha_unit, UnitOfTemperature.CELSIUS
        )
        # Half a step, so a one-step move on a 0.1-step entity is never
        # mistaken for float noise.
        if (
            self._last_indoor_climate_value is not None
            and abs(value - self._last_indoor_climate_value)
            < min(OUTPUT_WRITE_TOLERANCE_C, step / 2)
            and not self._output_stale(self._last_indoor_climate_pushed_at)
        ):
            return
        try:
            await self.hass.services.async_call(
                "climate",
                "set_temperature",
                {"entity_id": entity_id, ATTR_TEMPERATURE: value},
                blocking=True,
            )
            self._last_indoor_climate_value = value
            self._last_indoor_climate_pushed_at = dt_util.utcnow()
        except Exception as err:  # noqa: BLE001 - best-effort, never break output
            _LOGGER.warning("Could not push to %s (ignored): %s", entity_id, err)

    async def _async_push_ohmonwifi(self, host: str, value: float) -> None:
        """GET `http://<host>/AT/?T=<value>` — OhmOnWifi's own local API, which
        sets its emulated resistance output so the connected heat pump reads
        `value` as the outdoor temperature. Plain HTTP, no authentication, per
        the vendor's published API doc. Best-effort: any failure is logged and
        swallowed."""
        if (
            self._last_ohmonwifi_value_c is not None
            and abs(value - self._last_ohmonwifi_value_c) < OUTPUT_WRITE_TOLERANCE_C
            and not self._output_stale(self._last_ohmonwifi_pushed_at)
        ):
            return
        session = async_get_clientsession(self.hass)
        try:
            async with session.get(
                f"http://{host}/AT/",
                params={"T": f"{value:.1f}"},
                timeout=aiohttp.ClientTimeout(total=OHMONWIFI_REQUEST_TIMEOUT_SECONDS),
            ) as response:
                response.raise_for_status()
            self._last_ohmonwifi_value_c = value
            self._last_ohmonwifi_pushed_at = dt_util.utcnow()
        except Exception as err:  # noqa: BLE001 - best-effort, never break output
            _LOGGER.warning(
                "Could not push to OhmOnWifi device %s (ignored): %s", host, err
            )

    async def _async_ohmonwifi_relay_failsafe(self, sensor_ok: bool) -> None:
        """Keep the OhmOnWifi device off a stale override when its source goes
        bad, and hand control back once it's ours to give.

        `_async_push_ohmonwifi` only fires from a successful cycle, so once
        the outdoor sensor it spoofs from goes unavailable, `_async_update_data`
        raises before ever reaching that push — the device is left holding
        whatever AT value it last received, indefinitely, with no further
        write to even notice the source is down. `/info`'s `relay` field is
        "ON" while the device outputs our override and "OFF" while its relay
        bypasses to the real external sensor; this flips it to "OFF" the
        moment the source sensor goes bad, and back once it recovers.

        Only used while CONF_OUTPUT_MODE is OUTPUT_MODE_OUTDOOR_SPOOF — the
        heat-curve-offset mode never engages the device's relay in the first
        place, see `CONF_OHMONWIFI_HOST` in const.py.

        The bypass only happens once the sensor has been bad for
        OHMONWIFI_FAILSAFE_GRACE, so brief dropouts don't toggle the relay.

        Guarded by `_ohmonwifi_forced_bypass` so recovery only re-engages a
        bypass this integration itself caused, never one set by hand from the
        device's own web UI.
        """
        host = self.ohmonwifi_host
        if not host or self.output_mode != OUTPUT_MODE_OUTDOOR_SPOOF:
            return
        now = dt_util.utcnow()
        if sensor_ok:
            if self._ohmonwifi_sensor_bad_since is not None:
                minutes = (now - self._ohmonwifi_sensor_bad_since).total_seconds() / 60
                self._record_ohmonwifi_event(
                    "outdoor_sensor_recovered", f"after {minutes:.0f} min"
                )
            self._ohmonwifi_sensor_bad_since = None
        elif self._ohmonwifi_sensor_bad_since is None:
            self._ohmonwifi_sensor_bad_since = now
            self._record_ohmonwifi_event("outdoor_sensor_lost", "grace period started")
        try:
            if not sensor_ok:
                if now - self._ohmonwifi_sensor_bad_since < OHMONWIFI_FAILSAFE_GRACE:
                    return
                if await self._async_ohmonwifi_relay_state(host) == "ON":
                    await self._async_ohmonwifi_toggle(host)
                    self._ohmonwifi_forced_bypass = True
                    self._record_ohmonwifi_event(
                        "relay_bypass", "grace period over; relay switched OFF"
                    )
                    _LOGGER.warning(
                        "Outdoor sensor unavailable; switched OhmOnWifi device "
                        "%s to bypass so the heat pump reads its real external "
                        "sensor instead of a stale override",
                        host,
                    )
            elif self._ohmonwifi_forced_bypass:
                if await self._async_ohmonwifi_relay_state(host) == "OFF":
                    await self._async_ohmonwifi_toggle(host)
                    self._record_ohmonwifi_event(
                        "relay_override", "sensor recovered; relay switched ON"
                    )
                    _LOGGER.info(
                        "Outdoor sensor recovered; switched OhmOnWifi device %s "
                        "back to override",
                        host,
                    )
                self._ohmonwifi_forced_bypass = False
        except Exception as err:  # noqa: BLE001 - best-effort, never break output
            # Exception type only: the message can carry the device's address,
            # and diagnostics are shared publicly.
            self._record_ohmonwifi_event("relay_error", type(err).__name__)
            _LOGGER.warning(
                "Could not update OhmOnWifi device %s relay state (ignored): %s",
                host,
                err,
            )

    def _record_ohmonwifi_event(self, event: str, detail: str) -> None:
        self.ohmonwifi_events.append(
            {"ts": dt_util.utcnow().isoformat(), "event": event, "detail": detail}
        )

    async def _async_ohmonwifi_relay_state(self, host: str) -> str | None:
        """GET `/info`'s `relay` field: "ON" (override active) or "OFF"
        (bypassed to the real external sensor)."""
        session = async_get_clientsession(self.hass)
        async with session.get(
            f"http://{host}/info",
            timeout=aiohttp.ClientTimeout(total=OHMONWIFI_REQUEST_TIMEOUT_SECONDS),
        ) as response:
            response.raise_for_status()
            data = await response.json(content_type=None)
        return data.get("relay")

    async def _async_ohmonwifi_toggle(self, host: str) -> None:
        """GET `/toggle` — OhmOnWifi's own local API to flip its relay between
        override and bypass."""
        session = async_get_clientsession(self.hass)
        async with session.get(
            f"http://{host}/toggle",
            timeout=aiohttp.ClientTimeout(total=OHMONWIFI_REQUEST_TIMEOUT_SECONDS),
        ) as response:
            response.raise_for_status()

    async def _async_push_number_entity(self, entity_id: str, value: float) -> None:
        """Push via a HA `number.set_value` call. Best-effort: any failure
        (entity gone, wrong domain) is logged and swallowed."""
        # Clamp to the entity's own bounds first - see
        # _async_push_heat_curve_offset for why. Unlike that dial, this
        # channel carries a genuine outdoor temperature (potentially deep
        # negative in a cold climate), so the fallback when the entity's own
        # bounds cannot be read is the same sanity range compute() itself
        # clamps to, not a small dial range.
        value = self._clamp_to_entity_range(
            entity_id, value, "min", "max", OUTPUT_SANITY_MIN_C, OUTPUT_SANITY_MAX_C
        )
        # See _async_push_heat_curve_offset for why the entity's own state is
        # preferred over the local cache when it can be read.
        reference = self._target_number_entity_value(entity_id)
        stale = self._output_stale(self._last_output_number_pushed_at)
        if reference is None:
            reference = self._last_output_number_value_c
        else:
            stale = False
        if (
            reference is not None
            and abs(value - reference) < OUTPUT_WRITE_TOLERANCE_C
            and not stale
        ):
            return
        try:
            await self.hass.services.async_call(
                "number",
                "set_value",
                {"entity_id": entity_id, "value": value},
                blocking=True,
            )
            self._last_output_number_value_c = value
            self._last_output_number_pushed_at = dt_util.utcnow()
        except Exception as err:  # noqa: BLE001 - best-effort, never break output
            _LOGGER.warning("Could not push to %s (ignored): %s", entity_id, err)

    # --- Opt-in local history logging ---------------------------------------

    def _build_log_record(self, result: HeuristicResult) -> dict:
        """Flatten this cycle into one record for the local history log.

        Raw physical inputs first (what a replay needs to re-drive a candidate
        controller), then what this one actually did. The learner's internal
        state is included because it is not reconstructible from config: the
        offset moves every cycle, and without it an offline replay cannot tell
        what the controller was doing or why.

        `learner_stepped` is the field a replay must filter on. A record is
        written on every coordinator cycle, including the extra refreshes a
        recovering source triggers, but the learner only advances on its fixed
        clock — so consecutive records inside one interval repeat identical
        `learner_*` values while the raw inputs differ. Treating every line as
        a decision is exactly the irregular-cadence mistake that made the
        previous model's data unusable, so the distinction is recorded rather
        than left to be inferred from timestamps.
        """
        learner = self.learner_result
        lag = self.lag_result
        record: dict = {
            "ts": dt_util.utcnow().isoformat(),
            "entry_id": self.entry.entry_id,
            "learner_stepped": self._learner_stepped,
            # --- raw inputs ---
            "indoor_temp_c": result.indoor_temp_c,
            "indoor_ok": result.indoor_data_available,
            "indoor_sensor_readings": self.indoor_sensor_readings,
            "indoor_aggregation_mode": self.indoor_aggregation_mode,
            # Empty when no heat pump entity is configured or none is usable.
            "heat_pump": self.heat_pump_reading.as_record(),
            "raw_outdoor_temp_c": result.raw_outdoor_temp_c,
            # What the sensor actually said, which differs from the value
            # above only while the jump guard is holding it.
            "outdoor_reading_c": (
                self.outdoor_guard_result.reading_c if self.outdoor_guard_result else None
            ),
            "outdoor_reading_held": bool(
                self.outdoor_guard_result and self.outdoor_guard_result.held
            ),
            "wind_speed_ms": result.wind_speed_ms,
            "wind_ok": result.wind_data_available,
            "cloud_coverage_pct": result.cloud_coverage_pct,
            "cloud_ok": result.cloud_data_available,
            "solar_effect": result.solar_effect,
            "current_price": result.current_price,
            "price_ok": result.price_data_available,
            # --- live control surface ---
            "is_active": self.is_active,
            "output_mode": self.output_mode,
            "indoor_target_c": result.indoor_target_c,
            "effective_target_c": result.effective_indoor_target_c,
            "user_indoor_target_c": result.user_indoor_target_c,
            "price_comfort_tier": result.price_comfort_tier,
            "cold_caution": result.cold_caution,
            "vacation_armed": self.vacation_armed,
            "vacation_phase": self.vacation_result.phase if self.vacation_result else None,
            "active_plan_id": self.active_plan_id,
            # --- composed output ---
            "compensated_outdoor_temp_c": result.compensated_outdoor_temp_c,
            "learned_offset_c": result.learned_offset_c,
            "wind_adjustment_c": result.wind_adjustment_c,
            "sun_adjustment_c": result.sun_adjustment_c,
            "price_adjustment_c": result.price_adjustment_c,
            "vacation_feedforward_c": result.vacation_feedforward_c,
            "vacation_feedforward_active": result.vacation_feedforward_active,
            "vacation_catchup_c": result.vacation_catchup_c,
            "vacation_catchup_active": result.vacation_catchup_active,
            "manual_target_adjustment_c": result.manual_target_adjustment_c,
            "price_recovery_adjustment_c": result.price_recovery_adjustment_c,
            "price_response": result.price_response,
            "cold_brake_factor": result.cold_brake_factor,
            "price_significance_factor": result.price_significance_factor,
            "today_price_spread_c": result.today_price_spread_c,
            "seasonal_reference_spread_c": result.seasonal_reference_spread_c,
            "price_braking": result.price_braking,
            "precharge_active": result.precharge_active,
            "outdoor_preramp_c": result.outdoor_preramp_c,
            "wind_preramp_c": result.wind_preramp_c,
            "weather_preramp_c": result.weather_preramp_c,
            "weather_preramp_active": result.weather_preramp_active,
            "weather_lookahead_reason": result.weather_lookahead_reason,
            "weather_lookahead_minutes": result.weather_lookahead_minutes,
            "outdoor_forecast_status": result.outdoor_forecast_status,
            "wind_forecast_status": result.wind_forecast_status,
            "sun_precool_c": result.sun_precool_c,
            "sun_precool_active": result.sun_precool_active,
            "sun_precool_reason": result.sun_precool_reason,
            "solar_forecast_status": result.solar_forecast_status,
            "sun_precool_lookahead_minutes": result.sun_precool_lookahead_minutes,
            "heating_hard_limit_engaged": result.heating_hard_limit_engaged,
            "excess_heat_source": result.excess_heat_source,
            "heating_paused": result.heating_paused,
            "pause_recovery_adjustment_c": result.pause_recovery_adjustment_c,
            "heating_pause_learning_frozen": self.heating_pause.learning_frozen(time.monotonic()),
            "heating_pause_release_reason": self.heating_pause.release_reason,
            "excess_heat_drift_c_per_h": self.excess_heat_state.drift_c_per_h,
            "excess_heat_learning_frozen": self.excess_heat_state.learning_frozen(time.monotonic()),
            "lead_minutes_effective": result.lead_minutes_effective,
        }
        pattern = self.daily_pattern_result
        if pattern is not None:
            record.update(
                {
                    "daily_pattern_c": result.daily_pattern_c,
                    "pattern_target_hour": pattern.target_hour,
                    "pattern_weekend": pattern.weekend,
                    "pattern_days_learned": pattern.days_learned,
                    "pattern_brakes": pattern.brakes,
                }
            )
        if learner is not None:
            record.update(
                {
                    "learner_bin": learner.bin_index,
                    "learner_hold_offset_c": learner.hold_offset_c,
                    "learner_shared_offset_c": learner.shared_offset_c,
                    "learner_shared_weight": learner.shared_weight,
                    "learner_proportional_c": learner.proportional_c,
                    "learner_authority_c": learner.authority_c,
                    "learner_ceiling_c": learner.ceiling_c,
                    "learner_close_rate_c_per_h": learner.close_rate_c_per_h,
                    "learner_tau_i_h": learner.tau_i_h,
                    "learner_error_c": learner.error_c,
                    "learner_saturated": learner.saturated,
                    "learner_frozen": learner.frozen,
                    "learner_total_samples": learner.total_samples,
                    "learner_coverage": learner.coverage,
                    # Open-loop baseline (see learner.py's "Two regimes"
                    # docstring): what the raw curve does with compensation
                    # off, recorded per outdoor band so a replay can reconstruct
                    # the baseline table's evolution the same way it does the
                    # offset table's, from `learner_bin` plus these. None until
                    # the current band has been observed at all.
                    "learner_baseline_indoor_c": learner.baseline_indoor_c,
                    "learner_baseline_deficit_c": learner.baseline_deficit_c,
                    "learner_baseline_samples": learner.baseline_samples,
                    "learner_baseline_coverage": learner.baseline_coverage,
                    "learner_seeded": learner.seeded,
                }
            )
            # Low-cardinality: only present on the cycle a bin was actually
            # seeded (the off->on transition), not on every row.
            if learner.seeded_bins:
                record["learner_seeded_bins"] = learner.seeded_bins
            # Same reasoning as `learner_freeze_reason` below: the reason string
            # is only informative while compensation is off (see
            # `_observe_baseline`), so it would otherwise dominate the file with
            # a value already implied by `is_active`.
            if learner.baseline_reason:
                record["learner_baseline_reason"] = learner.baseline_reason
            # Low-cardinality diagnostic: logged only when learning is actually
            # blocked, since the full reason every cycle would dominate the file
            # for something reconstructible from the numbers.
            if learner.freeze_reason:
                record["learner_freeze_reason"] = learner.freeze_reason
        if lag is not None:
            record.update(
                {
                    "lag_rise_minutes": lag.rise_minutes,
                    "lag_fall_minutes": lag.fall_minutes,
                    "lag_rise_measured": lag.rise_measured,
                    "lag_fall_measured": lag.fall_measured,
                    "lag_rise_events": lag.rise_events,
                    "lag_fall_events": lag.fall_events,
                }
            )
        if self._last_price_forecast is not None:
            record["price_forecast"] = [
                [round(h, 3), p] for h, p in self._last_price_forecast
            ]
        # Keep issued forecasts even when no action was taken: diagnosing a
        # missing pre-ramp requires the inputs that led to that decision too.
        if self._last_outdoor_forecast is not None:
            record["outdoor_forecast"] = [
                [round(h, 3), round(t, 2)] for h, t in self._last_outdoor_forecast
            ]
        if self._last_wind_forecast is not None:
            record["wind_forecast_ms"] = [
                [round(h, 3), round(v, 3)] for h, v in self._last_wind_forecast
            ]
        if self._last_solar_forecast is not None:
            record["solar_forecast"] = [
                [round(h, 3), round(v, 3)] for h, v in self._last_solar_forecast
            ]
        return _sanitize_non_finite(record)

    async def _log_data_point(self, result: HeuristicResult) -> None:
        try:
            await async_log_record(
                self.hass, self.entry.entry_id, self._build_log_record(result)
            )
        except Exception as err:  # noqa: BLE001 - logging never breaks output
            _LOGGER.warning("Could not log data point (ignored): %s", err)

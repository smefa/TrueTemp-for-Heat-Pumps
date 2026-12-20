"""Exercise the real coordinator log builder without importing Home Assistant."""
from __future__ import annotations

import ast
import time
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from .test_heuristic import compute, lookahead_params, make_inputs


@pytest.fixture
def build_record():
    path = Path(__file__).parents[1] / "custom_components/truetemp/coordinator.py"
    tree = ast.parse(path.read_text())
    cls = next(n for n in tree.body if isinstance(n, ast.ClassDef)
               and n.name == "TrueTempCoordinator")
    method = next(n for n in cls.body if getattr(n, "name", None) == "_build_log_record")
    namespace = {
        "dt_util": SimpleNamespace(utcnow=lambda: datetime.now(timezone.utc)),
        "time": time,
        "_sanitize_non_finite": lambda record: record,
    }
    body = ast.parse("from __future__ import annotations").body + [method]
    exec(compile(ast.Module(body=body, type_ignores=[]), str(path), "exec"), namespace)
    instance = SimpleNamespace(
        learner_result=None, lag_result=None, daily_pattern_result=None,
        entry=SimpleNamespace(entry_id="zone"),
        _learner_stepped=False, indoor_sensor_readings={"sensor.room": 21.0},
        indoor_aggregation_mode="lowest", outdoor_guard_result=None, is_active=True,
        heat_pump_reading=SimpleNamespace(as_record=lambda: {}),
        output_mode="heat_curve_offset", vacation_armed=False, vacation_result=None,
        active_plan_id=None, heating_pause=SimpleNamespace(
            learning_frozen=lambda _: False, release_reason=None,
        ), excess_heat_state=SimpleNamespace(drift_c_per_h=None, learning_frozen=lambda _: False),
        _last_price_forecast=None,
        _last_outdoor_forecast=((0.0, 1.0), (1.0, 1.0)),
        _last_wind_forecast=((0.0, 2.0), (1.0, 2.0)),
        _last_solar_forecast=((0.0, 0.0), (1.0, 0.0)),
    )
    return instance, namespace["_build_log_record"]


def test_inactive_weather_retains_forecasts_and_status_fields(build_record):
    instance, build = build_record
    result = compute(make_inputs(outdoor_forecast=instance._last_outdoor_forecast),
                     lookahead_params())
    assert not result.weather_preramp_active
    record = build(instance, result)
    assert record["outdoor_forecast"] == [[0.0, 1.0], [1.0, 1.0]]
    assert record["wind_forecast_ms"] == [[0.0, 2.0], [1.0, 2.0]]
    assert record["solar_forecast"] == [[0.0, 0.0], [1.0, 0.0]]
    # The status sensor publishes asdict(result); keep log diagnostics identical.
    attributes = asdict(result)
    for key in ("weather_lookahead_reason", "weather_lookahead_minutes",
                "outdoor_forecast_status", "wind_forecast_status", "sun_precool_reason",
                "solar_forecast_status", "sun_precool_lookahead_minutes"):
        assert record[key] == attributes[key]
    assert record["weather_lookahead_reason"] == "no_increasing_heat_demand"


def test_missing_forecasts_do_not_reuse_or_fabricate_log_series(build_record):
    instance, build = build_record
    instance._last_outdoor_forecast = None
    instance._last_wind_forecast = None
    instance._last_solar_forecast = None
    result = compute(make_inputs(), lookahead_params())
    record = build(instance, result)
    for key in ("outdoor_forecast", "wind_forecast_ms", "solar_forecast"):
        assert key not in record
    assert record["weather_lookahead_reason"] == "forecast_unavailable"


@pytest.mark.parametrize("start_minutes", [-30, 30])
def test_coordinator_forecast_offsets_preserve_coverage_for_diagnostics(start_minutes):
    path = Path(__file__).parents[1] / "custom_components/truetemp/coordinator.py"
    tree = ast.parse(path.read_text())
    function = next(n for n in tree.body if getattr(n, "name", None) == "_forecast_offsets")
    now = datetime(2026, 11, 20, 9, 30, tzinfo=timezone.utc)
    namespace = {
        "dt_util": SimpleNamespace(
            parse_datetime=datetime.fromisoformat,
            as_local=lambda t: t,
            as_utc=lambda t: t.astimezone(timezone.utc),
        ),
        "WEATHER_LOOKAHEAD_HORIZON_HOURS": 48,
    }
    body = ast.parse("from __future__ import annotations").body + [function]
    exec(compile(ast.Module(body=body, type_ignores=[]), str(path), "exec"), namespace)
    forecast = [
        {"datetime": (now + timedelta(minutes=m)).isoformat(), "temperature": temp}
        for m, temp in ((start_minutes, 0.0), (90, -4.0))
    ]
    series = namespace["_forecast_offsets"](forecast, now, "temperature", float)
    result = compute(make_inputs(outdoor_forecast=series, rise_minutes=45), lookahead_params())
    if start_minutes > 0:
        assert result.outdoor_forecast_status == "missing_current_reference"
        assert result.weather_lookahead_reason == "forecast_unavailable"
        assert result.weather_preramp_c == 0.0
    else:
        assert result.outdoor_forecast_status == "available"
        assert result.weather_lookahead_reason == "active"
        assert result.weather_preramp_c < 0.0


def test_weather_logging_preserves_daily_pattern_and_response_time_data(build_record):
    instance, build = build_record
    instance.daily_pattern_result = SimpleNamespace(
        target_hour=20.5, weekend=False, days_learned=12, brakes=1,
    )
    instance.lag_result = SimpleNamespace(
        rise_minutes=150.0, fall_minutes=120.0, rise_measured=True,
        fall_measured=True, rise_events=3, fall_events=2,
    )
    result = compute(
        make_inputs(outdoor_forecast=instance._last_outdoor_forecast), lookahead_params(),
    )
    record = build(instance, result)
    assert record["daily_pattern_c"] == result.daily_pattern_c
    assert record["pattern_target_hour"] == 20.5
    assert record["pattern_weekend"] is False
    assert record["pattern_days_learned"] == 12
    assert record["pattern_brakes"] == 1
    assert record["lag_rise_minutes"] == 150.0
    assert record["lag_fall_minutes"] == 120.0
    assert record["lag_rise_measured"] is True
    assert record["lag_fall_measured"] is True
    assert record["lag_rise_events"] == 3
    assert record["lag_fall_events"] == 2
    assert record["weather_lookahead_reason"] == "no_increasing_heat_demand"
    assert record["wind_forecast_ms"] == [[0.0, 2.0], [1.0, 2.0]]


def _load_weather_series_helpers():
    import math
    path = Path(__file__).parents[1] / "custom_components/truetemp/coordinator.py"
    tree = ast.parse(path.read_text())
    coord_cls = next(
        n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "TrueTempCoordinator"
    )
    fn_offsets = next(n for n in tree.body if getattr(n, "name", None) == "_forecast_offsets")
    fn_anchor = next(
        n for n in tree.body if getattr(n, "name", None) == "_record_and_anchor_forecast_series"
    )
    fn_weather = next(
        n for n in coord_cls.body if getattr(n, "name", None) == "_weather_series"
    )
    namespace = {
        "math": math,
        "timedelta": timedelta,
        "dt_util": SimpleNamespace(
            parse_datetime=datetime.fromisoformat,
            as_local=lambda t: t,
            as_utc=lambda t: t.astimezone(timezone.utc),
        ),
        "WEATHER_LOOKAHEAD_HORIZON_HOURS": 36.0,
        "FORECAST_KNOT_CACHE_PAST_HOURS": 1.0,
        "FORECAST_KNOT_CACHE_FUTURE_HOURS": 2.0,
        "UnitOfTemperature": SimpleNamespace(CELSIUS="°C"),
        "UnitOfSpeed": SimpleNamespace(METERS_PER_SECOND="m/s"),
        "TemperatureConverter": SimpleNamespace(convert=lambda v, _u1, _u2: v),
        "SpeedConverter": SimpleNamespace(convert=lambda v, _u1, _u2: v),
        "get_astral_observer": lambda _hass: object(),
        "astral_elevation": lambda _obs, _dt: 30.0,
        "astral_azimuth": lambda _obs, _dt: 180.0,
        "solar_effect_of": lambda _el, _az, cloud: max(0.0, 1.0 - cloud / 100.0),
        "_LOGGER": SimpleNamespace(debug=lambda *_a, **_kw: None),
    }
    body = (
        ast.parse("from __future__ import annotations").body
        + [fn_offsets, fn_anchor, fn_weather]
    )
    exec(compile(ast.Module(body=body, type_ignores=[]), str(path), "exec"), namespace)
    return namespace["_weather_series"]


def test_weather_series_caches_forecast_knot_for_mid_hour_drop_without_using_observation():
    weather_series = _load_weather_series_helpers()
    coord = SimpleNamespace(hass=object(), _forecast_knot_cache={})
    # Live observation intentionally differs by +5 degC from the forecast;
    # the cache must never leak observed attributes into the forecast series.
    state = SimpleNamespace(
        entity_id="weather.smhi_home",
        attributes={"temperature": 12.0, "wind_speed": 9.0, "cloud_coverage": 95.0},
    )

    # Cold start at 09:30 with forecast starting at 10:00 (+0.5 h): stays unanchored.
    t_0930 = datetime(2026, 12, 17, 9, 30, tzinfo=timezone.utc)
    future_only = [
        {
            "datetime": "2026-12-17T10:00:00+00:00",
            "temperature": 6.0,
            "wind_speed": 3.0,
            "cloud_coverage": 20.0,
        },
        {
            "datetime": "2026-12-17T11:00:00+00:00",
            "temperature": 4.0,
            "wind_speed": 4.0,
            "cloud_coverage": 40.0,
        },
    ]
    out, wind, cloud, solar = weather_series(coord, future_only, state, t_0930, 36.0)
    assert out[0] == (0.5, 6.0)
    assert wind[0] == (0.5, 3.0)
    assert cloud[0] == (0.5, 20.0)
    assert solar[0][0] == 0.5

    # At 10:30, SMHI drops 10:00 and starts at 11:00 (+0.5 h). The 10:00 knot
    # cached at 09:30 anchors the series at -0.5 h with its forecast value (6.0),
    # NOT the live observation (12.0).
    t_1030 = datetime(2026, 12, 17, 10, 30, tzinfo=timezone.utc)
    after_drop = [
        {
            "datetime": "2026-12-17T11:00:00+00:00",
            "temperature": 4.0,
            "wind_speed": 4.0,
            "cloud_coverage": 40.0,
        },
        {
            "datetime": "2026-12-17T12:00:00+00:00",
            "temperature": 2.0,
            "wind_speed": 5.0,
            "cloud_coverage": 60.0,
        },
    ]
    out2, wind2, cloud2, solar2 = weather_series(coord, after_drop, state, t_1030, 36.0)
    assert out2[0] == (-0.5, 6.0)
    assert out2[1] == (0.5, 4.0)
    assert wind2[0] == (-0.5, 3.0)
    assert cloud2[0] == (-0.5, 20.0)
    assert solar2[0] == (-0.5, pytest.approx(0.8))

    # Switching weather entity does not reuse knots from the old entity.
    other_state = SimpleNamespace(entity_id="weather.met_no", attributes={})
    out_other, _, _, _ = weather_series(coord, after_drop, other_state, t_1030, 36.0)
    assert out_other[0] == (0.5, 4.0)

    # Expired after 1 hour: at 13:05, the 11:00/12:00 knots cached at 10:30 are
    # >1 h old and must not anchor a 14:00 forecast.
    t_1305 = datetime(2026, 12, 17, 13, 5, tzinfo=timezone.utc)
    later = [
        {
            "datetime": "2026-12-17T14:00:00+00:00",
            "temperature": 2.0,
            "wind_speed": 5.0,
            "cloud_coverage": 60.0,
        },
    ]
    out3, _, _, _ = weather_series(coord, later, other_state, t_1305, 36.0)
    assert out3[0][0] == pytest.approx(55.0 / 60.0)


def test_weather_series_cache_handles_dst_fallback_in_utc():
    weather_series = _load_weather_series_helpers()
    coord = SimpleNamespace(hass=object(), _forecast_knot_cache={})
    state = SimpleNamespace(entity_id="weather.smhi_home", attributes={})

    # Europe/Stockholm DST fall-back on 2026-10-25:
    # 02:00+02:00 (00:00Z) and 02:00+01:00 (01:00Z) are distinct instants.
    t_first_0210 = datetime.fromisoformat("2026-10-25T02:10:00+02:00")
    first_fetch = [
        {"datetime": "2026-10-25T02:00:00+02:00", "temperature": 8.0},
        {"datetime": "2026-10-25T02:00:00+01:00", "temperature": 6.0},
        {"datetime": "2026-10-25T03:00:00+01:00", "temperature": 5.0},
    ]
    out1, _, _, _ = weather_series(coord, first_fetch, state, t_first_0210, 36.0)
    assert out1[0] == (pytest.approx(-10.0 / 60.0), 8.0)

    # At the second 02:30+01:00 (01:30Z), SMHI drops 02:00+01:00 and starts at
    # 03:00+01:00. The cache must anchor with 02:00+01:00 (6.0, -0.5 h), NOT
    # the earlier 02:00+02:00 (8.0, which is 90 min old and expired).
    t_second_0230 = datetime.fromisoformat("2026-10-25T02:30:00+01:00")
    second_fetch = [
        {"datetime": "2026-10-25T03:00:00+01:00", "temperature": 5.0},
    ]
    out2, _, _, _ = weather_series(coord, second_fetch, state, t_second_0230, 36.0)
    assert out2[0] == (pytest.approx(-0.5), 6.0)
    assert out2[1] == (pytest.approx(0.5), 5.0)

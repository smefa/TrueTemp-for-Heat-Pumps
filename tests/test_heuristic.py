"""Unit tests for the term-composition and price logic.

What used to be the whole controller is now composition plus price. The indoor
response lives in `learner.py` and arrives here as a finished number, so these
tests are about how terms combine, when price acts, and — the part with real
teeth — when price refuses to act because it is too cold to buy the sag back.
"""

from __future__ import annotations

import sys
from dataclasses import replace
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))

from loader import load  # noqa: E402

heuristic = load("heuristic")

HeuristicInputs = heuristic.HeuristicInputs
HeuristicParams = heuristic.HeuristicParams
compute = heuristic.compute


@pytest.mark.parametrize("source", ["fireplace", "solar"])
def test_excess_heat_output_is_immediate_and_separate_from_summer_latch(source):
    # make_inputs() has raw_outdoor_temp_c=3.0; default pause offset is +15.0 -> 18.0 C.
    result = compute(make_inputs(excess_heat_source=source, learned_offset_c=-5.0), make_params())
    assert result.compensated_outdoor_temp_c == 18.0
    assert result.learned_offset_c == -5.0
    assert result.excess_heat_source == source
    assert not result.heating_hard_limit_engaged
    resumed = compute(
        make_inputs(prev_heating_hard_limit_engaged=result.heating_hard_limit_engaged),
        make_params(),
    )
    assert resumed.compensated_outdoor_temp_c < 18.0


def test_excess_heat_pause_offset_scales_with_outdoor_and_caps_at_25():
    cold = compute(
        make_inputs(excess_heat_source="fireplace", raw_outdoor_temp_c=-20.0),
        make_params(pause_outdoor_offset_c=15.0),
    )
    assert cold.compensated_outdoor_temp_c == -5.0
    assert "-5.0°C" in cold.reason

    mild = compute(
        make_inputs(excess_heat_source="fireplace", raw_outdoor_temp_c=15.0),
        make_params(pause_outdoor_offset_c=15.0),
    )
    assert mild.compensated_outdoor_temp_c == 25.0

    hard_limit = compute(
        make_inputs(raw_outdoor_temp_c=heuristic.HEATING_HARD_LIMIT_C),
        make_params(pause_outdoor_offset_c=15.0),
    )
    assert hard_limit.heating_hard_limit_engaged
    assert hard_limit.compensated_outdoor_temp_c == 25.0


class TestManualTargetRecovery:
    @pytest.mark.parametrize("adjustment", [-1.0, 1.0])
    def test_manual_adjustment_composes_with_learned_offset(self, adjustment):
        output = compute(
            make_inputs(learned_offset_c=-2.0),
            make_params(manual_target_adjustment_c=adjustment),
        )
        assert output.compensated_outdoor_temp_c == pytest.approx(1.0 + adjustment)
        assert output.manual_target_adjustment_c == adjustment
        assert "manual target recovery" in output.reason

    def test_heating_cutoff_overrides_recovery(self):
        output = compute(
            make_inputs(raw_outdoor_temp_c=30.0),
            make_params(manual_target_adjustment_c=-2.0),
        )
        assert output.compensated_outdoor_temp_c == heuristic.OUTPUT_SANITY_MAX_C
        assert output.manual_target_adjustment_c == 0.0

    @pytest.mark.parametrize("adjustment", [-1.0, 1.0])
    @pytest.mark.parametrize("price, spike_at", [(5.0, 0), (1.0, 1)])
    def test_manual_recovery_takes_precedence_over_price_actions(
        self, adjustment, price, spike_at
    ):
        inputs = make_inputs(
            current_price=price,
            price_data_available=True,
            price_forecast=spiky_forecast(spike_at=spike_at),
        )
        params = make_params(
            enable_price_compensation=True,
            price_comfort_tier="high",
            cold_caution="low",
            manual_target_adjustment_c=adjustment,
        )
        output = compute(inputs, params)
        assert output.price_adjustment_c == 0.0
        assert not output.price_braking
        assert not output.precharge_active
        assert output.current_price == price
        assert output.price_median is not None
        assert output.manual_target_adjustment_c == adjustment
        resumed = compute(inputs, replace(params, manual_target_adjustment_c=0.0))
        assert resumed.price_adjustment_c != 0.0

    @pytest.mark.parametrize("indoor, available", [(None, False), (21.0, False), (None, True)])
    def test_missing_indoor_suppresses_recovery(self, indoor, available):
        output = compute(
            make_inputs(indoor_temp_c=indoor, indoor_data_available=available),
            make_params(manual_target_adjustment_c=-2.0),
        )
        assert output.manual_target_adjustment_c == 0.0


class TestPriceRecovery:
    @pytest.mark.parametrize("adjustment", [-1.0, 1.0])
    def test_adds_to_output_and_reason(self, adjustment):
        output = compute(
            make_inputs(learned_offset_c=-2.0),
            make_params(price_recovery_adjustment_c=adjustment),
        )
        assert output.compensated_outdoor_temp_c == pytest.approx(1.0 + adjustment)
        assert output.price_recovery_adjustment_c == adjustment
        assert "price recovery" in output.reason

    def test_new_brake_takes_over_instead_of_being_blocked(self):
        inputs = make_inputs(
            current_price=5.0,
            price_data_available=True,
            price_forecast=spiky_forecast(spike_at=0),
        )
        params = make_params(
            enable_price_compensation=True,
            price_comfort_tier="high",
            cold_caution="low",
            price_recovery_adjustment_c=-1.5,
        )
        output = compute(inputs, params)
        assert output.price_braking
        assert output.price_recovery_adjustment_c == 0.0
        assert "price recovery" not in output.reason

    def test_missing_indoor_suppresses_recovery(self):
        output = compute(
            make_inputs(indoor_temp_c=None, indoor_data_available=False),
            make_params(price_recovery_adjustment_c=-2.0),
        )
        assert output.price_recovery_adjustment_c == 0.0


def make_params(**overrides) -> HeuristicParams:
    defaults = dict(
        indoor_target_c=21.0,
        comfort_min_c=18.0,
        enable_price_compensation=False,
    )
    defaults.update(overrides)
    return HeuristicParams(**defaults)


def make_inputs(**overrides) -> HeuristicInputs:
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
    return HeuristicInputs(**defaults)


def flat_forecast(price: float = 1.0, hours: int = 24):
    return tuple((float(h), price) for h in range(hours))


def spiky_forecast(base: float = 1.0, peak: float = 5.0, spike_at: int = 4, hours: int = 24):
    """A day with one clear spike, which is what the band logic is tuned for."""
    return tuple(
        (float(h), peak if h == spike_at else base) for h in range(hours)
    )


class TestSolarEffectOf:
    """Direct tests of the extracted formula, since `compute()` now just calls
    it — see `TestComposition.test_compute_still_uses_the_extracted_formula`
    for confirmation the extraction did not change `compute()`'s behaviour."""

    def test_sun_below_horizon_is_zero(self):
        assert heuristic.solar_effect_of(-20.0, 180.0, 0.0) == 0.0

    def test_sun_at_zenith_is_zero(self):
        """A fixed vertical window gets nothing from directly overhead sun —
        the defining difference from the old sin(elevation) shape, which
        peaked here instead."""
        assert heuristic.solar_effect_of(90.0, 180.0, 0.0) == pytest.approx(0.0, abs=1e-9)

    def test_full_cloud_cover_gives_no_solar_effect(self):
        """Full overcast means no sun, so no solar addition."""
        overcast = heuristic.solar_effect_of(45.0, 180.0, 100.0)
        assert overcast == pytest.approx(0.0, abs=1e-9)

    def test_missing_cloud_data_is_treated_as_clear(self):
        """Same "assume clear" behaviour `compute()` documents for a missing
        forecast — None must not collapse the term to zero."""
        assert heuristic.solar_effect_of(30.0, 180.0, None) == pytest.approx(
            heuristic.solar_effect_of(30.0, 180.0, 0.0)
        )

    def test_sun_due_south_is_unaffected_by_azimuth_term(self):
        """Azimuth offset of zero (sun_azimuth_deg=180, HA's convention) must
        reduce to the old always-south formula exactly — the new term is a
        pure extension, not a rescale of the south case."""
        assert heuristic.solar_effect_of(30.0, 180.0, 0.0) == pytest.approx(0.489, abs=5e-3)

    def test_sun_square_off_south_is_zero(self):
        """90° off south (due east/west) is edge-on to a south-facing pane —
        no direct gain, regardless of elevation."""
        assert heuristic.solar_effect_of(30.0, 90.0, 0.0) == pytest.approx(0.0, abs=1e-9)
        assert heuristic.solar_effect_of(30.0, 270.0, 0.0) == pytest.approx(0.0, abs=1e-9)

    def test_sun_behind_the_house_is_zero(self):
        """Beyond 90° off south the sun is behind the wall, not just edge-on —
        must clamp to zero rather than go negative."""
        assert heuristic.solar_effect_of(30.0, 40.0, 0.0) == 0.0
        assert heuristic.solar_effect_of(30.0, 320.0, 0.0) == 0.0

    def test_evening_off_south_sun_scores_less_than_due_south(self):
        """The symptom this term was added to fix: a low evening sun well off
        south must score below the same elevation due south, not the same or
        more."""
        due_south = heuristic.solar_effect_of(10.0, 180.0, 50.0)
        evening_west = heuristic.solar_effect_of(10.0, 250.0, 50.0)
        assert 0.0 < evening_west < due_south


class TestComposition:
    def test_compute_still_uses_the_extracted_formula(self):
        """Confirms the extraction in `solar_effect_of` was a pure refactor:
        `compute()`'s own solar_effect must exactly match calling the
        extracted function directly with the same inputs."""
        result = compute(
            make_inputs(sun_elevation_deg=45.0, cloud_coverage_pct=30.0),
            make_params(),
        )
        assert result.solar_effect == pytest.approx(
            heuristic.solar_effect_of(45.0, 180.0, 30.0)
        )


    def test_learned_offset_passes_straight_through(self):
        result = compute(make_inputs(learned_offset_c=-2.5), make_params())
        assert result.compensated_outdoor_temp_c == pytest.approx(0.5)
        assert result.learned_offset_c == pytest.approx(-2.5)

    def test_user_indoor_target_c_echoes_the_true_target_even_during_setback(self):
        """`indoor_target_c` is vacation-effective (see coordinator._params());
        `user_indoor_target_c` must keep reporting the occupant's literal
        configured number — what `climate.target_temperature` shows — so the
        two stay distinguishable in the sensor/JSONL output."""
        result = compute(
            make_inputs(),
            make_params(indoor_target_c=15.0, user_indoor_target_c=21.0),
        )
        assert result.indoor_target_c == pytest.approx(15.0)
        assert result.user_indoor_target_c == pytest.approx(21.0)

    def test_vacation_feedforward_matches_setback_depth(self):
        result = compute(
            make_inputs(learned_offset_c=0.0, raw_outdoor_temp_c=0.0),
            make_params(
                indoor_target_c=18.0,
                user_indoor_target_c=20.5,
                spoof_per_indoor_c=1.0,
            ),
        )
        assert result.vacation_feedforward_c == pytest.approx(2.5)
        assert result.vacation_feedforward_active is True
        assert result.compensated_outdoor_temp_c == pytest.approx(2.5)

    def test_vacation_feedforward_scales_by_spoof_per_indoor(self):
        result = compute(
            make_inputs(learned_offset_c=0.0, raw_outdoor_temp_c=0.0),
            make_params(
                indoor_target_c=18.0,
                user_indoor_target_c=20.0,
                spoof_per_indoor_c=2.0,
            ),
        )
        assert result.vacation_feedforward_c == pytest.approx(4.0)

    def test_vacation_feedforward_is_zero_when_targets_match(self):
        result = compute(
            make_inputs(),
            make_params(indoor_target_c=21.0, user_indoor_target_c=21.0),
        )
        assert result.vacation_feedforward_c == 0.0
        assert result.vacation_feedforward_active is False

    def test_vacation_feedforward_never_asks_for_more_heat(self):
        """A malformed caller that passes user_target below indoor_target
        must not produce a negative (more-heat) feedforward."""
        result = compute(
            make_inputs(),
            make_params(indoor_target_c=21.0, user_indoor_target_c=18.0),
        )
        assert result.vacation_feedforward_c == 0.0
        assert result.vacation_feedforward_active is False

    def test_vacation_feedforward_stacks_on_top_of_learned_offset(self):
        result = compute(
            make_inputs(learned_offset_c=5.0, raw_outdoor_temp_c=10.0),
            make_params(indoor_target_c=18.0, user_indoor_target_c=20.5),
        )
        assert result.compensated_outdoor_temp_c == pytest.approx(10.0 + 5.0 + 2.5)

    def test_vacation_feedforward_appears_in_the_reason(self):
        result = compute(
            make_inputs(),
            make_params(indoor_target_c=18.0, user_indoor_target_c=20.5),
        )
        assert "vacation setback" in result.reason
        assert "20.5→18.0°C" in result.reason

    def test_vacation_catchup_pushes_more_heat_when_rooms_lag_target(self):
        """Replay of the Sep 2026 trip failure mode: ramp target already at
        ~20.5 while indoor is still ~17.7. Catch-up must ask for colder
        outdoor spoof (more heat), gated on enable_vacation_catchup."""
        result = compute(
            make_inputs(
                indoor_temp_c=17.7,
                learned_offset_c=0.0,
                raw_outdoor_temp_c=14.0,
            ),
            make_params(
                indoor_target_c=20.5,
                user_indoor_target_c=20.5,
                spoof_per_indoor_c=1.0,
                enable_vacation_catchup=True,
            ),
        )
        deficit = 20.5 - 17.7
        expected = -min(
            heuristic.VACATION_CATCHUP_MAX_C,
            heuristic.VACATION_CATCHUP_GAIN * deficit,
        )
        assert result.vacation_catchup_c == pytest.approx(expected)
        assert result.vacation_catchup_active is True
        assert result.compensated_outdoor_temp_c == pytest.approx(14.0 + expected)
        assert "vacation catch-up" in result.reason

    def test_vacation_catchup_is_off_when_not_enabled(self):
        result = compute(
            make_inputs(indoor_temp_c=17.7),
            make_params(
                indoor_target_c=20.5,
                user_indoor_target_c=20.5,
                enable_vacation_catchup=False,
            ),
        )
        assert result.vacation_catchup_c == 0.0
        assert result.vacation_catchup_active is False

    def test_vacation_catchup_is_zero_when_rooms_are_at_or_above_target(self):
        for indoor in (18.0, 18.5):
            result = compute(
                make_inputs(indoor_temp_c=indoor),
                make_params(
                    indoor_target_c=18.0,
                    user_indoor_target_c=20.5,
                    enable_vacation_catchup=True,
                ),
            )
            assert result.vacation_catchup_c == 0.0
            assert result.vacation_catchup_active is False

    def test_vacation_catchup_caps_at_max(self):
        result = compute(
            make_inputs(indoor_temp_c=10.0, learned_offset_c=0.0, raw_outdoor_temp_c=0.0),
            make_params(
                indoor_target_c=20.0,
                user_indoor_target_c=20.0,
                enable_vacation_catchup=True,
            ),
        )
        assert result.vacation_catchup_c == pytest.approx(-heuristic.VACATION_CATCHUP_MAX_C)

    def test_vacation_catchup_stacks_with_feedforward(self):
        """During mid-ramp: setpoint still below user target (feedforward)
        AND rooms behind the rising setpoint (catch-up)."""
        result = compute(
            make_inputs(
                indoor_temp_c=17.5,
                learned_offset_c=0.0,
                raw_outdoor_temp_c=8.0,
            ),
            make_params(
                indoor_target_c=19.0,
                user_indoor_target_c=20.5,
                spoof_per_indoor_c=1.0,
                enable_vacation_catchup=True,
            ),
        )
        assert result.vacation_feedforward_c == pytest.approx(1.5)
        expected_catchup = -(heuristic.VACATION_CATCHUP_GAIN * (19.0 - 17.5))
        assert result.vacation_catchup_c == pytest.approx(expected_catchup)
        assert result.compensated_outdoor_temp_c == pytest.approx(
            8.0 + 1.5 + expected_catchup
        )

    def test_terms_sum_onto_the_raw_reading(self):
        result = compute(
            make_inputs(
                raw_outdoor_temp_c=0.0,
                learned_offset_c=-1.0,
                wind_speed_ms=10.0,
                sun_elevation_deg=90.0,
                cloud_coverage_pct=0.0,
            ),
            make_params(),
        )
        expected = (
            0.0
            + result.learned_offset_c
            + result.wind_adjustment_c
            + result.sun_adjustment_c
            + result.price_adjustment_c
            + result.vacation_feedforward_c
            + result.vacation_catchup_c
        )
        assert result.compensated_outdoor_temp_c == pytest.approx(expected)

    def test_wind_asks_for_more_heat_and_sun_asks_for_less(self):
        result = compute(
            make_inputs(
                wind_speed_ms=8.0, sun_elevation_deg=45.0, cloud_coverage_pct=0.0
            ),
            make_params(),
        )
        assert result.wind_adjustment_c < 0
        assert result.sun_adjustment_c > 0

    def test_wind_below_the_deadband_contributes_nothing(self):
        result = compute(
            make_inputs(wind_speed_ms=heuristic.WIND_DEADBAND_MS - 0.1),
            make_params(),
        )
        assert result.wind_adjustment_c == 0.0

    def test_wind_above_the_deadband_gains_on_the_excess_only(self):
        result = compute(
            make_inputs(wind_speed_ms=heuristic.WIND_DEADBAND_MS + 2.0),
            make_params(),
        )
        assert result.wind_adjustment_c == pytest.approx(
            -heuristic.WIND_GAIN_C_PER_MS * 2.0
        )

    def test_cloud_cover_scales_the_solar_term(self):
        clear = compute(
            make_inputs(sun_elevation_deg=45.0, cloud_coverage_pct=0.0), make_params()
        )
        overcast = compute(
            make_inputs(sun_elevation_deg=45.0, cloud_coverage_pct=100.0), make_params()
        )
        assert clear.sun_adjustment_c > overcast.sun_adjustment_c
        assert overcast.sun_adjustment_c == pytest.approx(0.0, abs=1e-9)

    def test_night_contributes_no_solar(self):
        result = compute(make_inputs(sun_elevation_deg=-20.0), make_params())
        assert result.solar_effect == 0.0
        assert result.sun_adjustment_c == 0.0

    def test_disabled_inputs_contribute_exactly_zero(self):
        result = compute(
            make_inputs(
                wind_speed_ms=10.0, sun_elevation_deg=45.0, cloud_coverage_pct=0.0
            ),
            make_params(enable_wind_input=False, enable_solar_input=False),
        )
        assert result.wind_adjustment_c == 0.0
        assert result.sun_adjustment_c == 0.0
        assert "wind off" in result.reason
        assert "solar off" in result.reason

    def test_solar_effect_is_reported_even_when_the_term_is_off(self):
        """It is a physical fact about the world, and the log wants reality."""
        result = compute(
            make_inputs(sun_elevation_deg=45.0, cloud_coverage_pct=0.0),
            make_params(enable_solar_input=False),
        )
        assert result.solar_effect == pytest.approx(heuristic.solar_effect_of(45.0, 180.0, 0.0))
        assert result.sun_adjustment_c == 0.0

    def test_output_is_clamped_to_sane_bounds(self):
        low = compute(
            make_inputs(raw_outdoor_temp_c=-39.0, learned_offset_c=-50.0), make_params()
        )
        assert low.compensated_outdoor_temp_c == heuristic.OUTPUT_SANITY_MIN_C
        high = compute(
            # Below the hard limit, so this exercises the sanity clamp on the
            # normal compute path rather than the hard-limit override.
            make_inputs(raw_outdoor_temp_c=10.0, learned_offset_c=50.0),
            make_params(),
        )
        assert high.compensated_outdoor_temp_c == heuristic.OUTPUT_SANITY_MAX_C

    def test_missing_indoor_reading_still_publishes(self):
        result = compute(
            make_inputs(
                indoor_temp_c=None, indoor_data_available=False, learned_offset_c=-1.0
            ),
            make_params(),
        )
        assert result.compensated_outdoor_temp_c == pytest.approx(2.0)
        assert "Indoor sensor unavailable" in result.reason


class TestHeatingHardLimit:
    def test_at_or_above_the_limit_forces_the_warm_ceiling(self):
        result = compute(
            make_inputs(
                raw_outdoor_temp_c=20.0,
                learned_offset_c=-3.0,
                wind_speed_ms=10.0,
                sun_elevation_deg=45.0,
                current_price=9.0,
                price_data_available=True,
                price_forecast=spiky_forecast(),
            ),
            make_params(enable_price_compensation=True),
        )
        assert result.heating_hard_limit_engaged
        assert result.compensated_outdoor_temp_c == heuristic.OUTPUT_SANITY_MAX_C
        # Echoes the learner's actual held offset rather than zeroing it out —
        # zero would be indistinguishable from the learner having unwound.
        assert result.learned_offset_c == -3.0
        assert result.wind_adjustment_c == 0.0
        assert result.sun_adjustment_c == 0.0
        assert result.price_adjustment_c == 0.0
        assert result.current_price == 9.0

    def test_just_below_the_limit_still_compensates(self):
        result = compute(
            make_inputs(raw_outdoor_temp_c=19.9, learned_offset_c=-1.0),
            make_params(),
        )
        assert not result.heating_hard_limit_engaged
        assert result.compensated_outdoor_temp_c == pytest.approx(18.9)


class TestHeatingHardLimitHysteresis:
    """Same flapping symptom the old heating-cutoff guardrail closed off,
    reproduced against the fixed 20°C hard limit: `test_just_below_the_limit_
    still_compensates` above and `test_at_or_above_the_limit_forces_the_warm_
    ceiling` would both fire, alternately, on every cycle a raw reading
    idling near the threshold crosses back and forth."""

    def test_resolve_engaged_is_a_bare_threshold_when_not_previously_engaged(self):
        engaged = heuristic.resolve_heating_hard_limit_engaged
        assert not engaged(19.9, prev_engaged=False)
        assert engaged(20.0, prev_engaged=False)

    def test_resolve_engaged_requires_the_margin_to_release(self):
        engaged = heuristic.resolve_heating_hard_limit_engaged
        margin = heuristic.HEATING_HARD_LIMIT_HYSTERESIS_C
        # Still within the margin below the limit: stays engaged.
        assert engaged(20.0 - margin + 0.1, prev_engaged=True)
        # Past the margin: releases.
        assert not engaged(20.0 - margin - 0.1, prev_engaged=True)

    def test_previously_engaged_stays_forced_just_below_the_limit(self):
        """Same 19.9°C reading as `test_just_below_the_limit_still_compensates`,
        but arriving with last cycle's hard limit already engaged — the case
        that formula-only comparison got wrong."""
        result = compute(
            replace(
                make_inputs(raw_outdoor_temp_c=19.9, learned_offset_c=-1.0),
                prev_heating_hard_limit_engaged=True,
            ),
            make_params(),
        )
        assert result.heating_hard_limit_engaged
        assert result.compensated_outdoor_temp_c == heuristic.OUTPUT_SANITY_MAX_C
        assert result.learned_offset_c == -1.0

    def test_releases_once_past_the_hysteresis_margin(self):
        margin = heuristic.HEATING_HARD_LIMIT_HYSTERESIS_C
        result = compute(
            replace(
                make_inputs(
                    raw_outdoor_temp_c=20.0 - margin - 0.1, learned_offset_c=-1.0
                ),
                prev_heating_hard_limit_engaged=True,
            ),
            make_params(),
        )
        assert not result.heating_hard_limit_engaged
        assert result.compensated_outdoor_temp_c == pytest.approx(
            20.0 - margin - 0.1 - 1.0
        )


class TestPriceGating:
    def test_no_price_entity_means_no_price_action(self):
        result = compute(make_inputs(), make_params(enable_price_compensation=True))
        assert result.price_adjustment_c == 0.0
        assert not result.price_braking

    def test_disabled_price_ignores_a_real_spike(self):
        result = compute(
            make_inputs(
                current_price=5.0,
                price_data_available=True,
                price_forecast=spiky_forecast(spike_at=0),
            ),
            make_params(enable_price_compensation=False),
        )
        assert result.price_adjustment_c == 0.0

    def test_no_forecast_means_no_price_action(self):
        """Deliberate: without a day-distribution there is no principled way to
        know whether the current price is high. Two configured absolute
        thresholds were both a config burden and a way to brake on an ordinary
        day."""
        result = compute(
            make_inputs(current_price=99.0, price_data_available=True, price_forecast=None),
            make_params(enable_price_compensation=True),
        )
        assert result.price_adjustment_c == 0.0
        assert "no day-ahead forecast" in result.reason

    def test_too_few_forecast_points_means_no_price_action(self):
        result = compute(
            make_inputs(
                current_price=99.0,
                price_data_available=True,
                price_forecast=((0.0, 1.0), (1.0, 9.0)),
            ),
            make_params(enable_price_compensation=True),
        )
        assert result.price_adjustment_c == 0.0

    def test_flat_day_is_left_alone(self):
        result = compute(
            make_inputs(
                current_price=1.0,
                price_data_available=True,
                price_forecast=flat_forecast(),
            ),
            make_params(enable_price_compensation=True),
        )
        assert result.price_adjustment_c == 0.0
        assert "flat day" in result.reason

    def test_disabled_compensation_still_reports_the_raw_feed(self):
        """current_price and price_median are informational — a house with
        braking switched off can still ask what power costs right now. Only
        the brake thresholds are supposed to disappear."""
        result = compute(
            make_inputs(
                current_price=5.0,
                price_data_available=True,
                price_forecast=spiky_forecast(spike_at=0),
            ),
            make_params(enable_price_compensation=False),
        )
        assert result.current_price == 5.0
        assert result.price_median is not None
        assert result.price_adjustment_c == 0.0
        assert result.price_band_start is None
        assert result.price_band_full is None


class TestPriceBraking:
    def _braking(self, **overrides):
        params = dict(
            enable_price_compensation=True,
            price_comfort_tier="high",
            cold_caution="low",
        )
        params.update(overrides.pop("params", {}))
        inputs = dict(
            raw_outdoor_temp_c=3.0,
            current_price=5.0,
            price_data_available=True,
            price_forecast=spiky_forecast(spike_at=0),
        )
        inputs.update(overrides)
        return compute(make_inputs(**inputs), make_params(**params))

    def test_an_expensive_hour_raises_the_published_temperature(self):
        """Spoofing warmer is what tells the pump's curve to back off."""
        result = self._braking()
        assert result.price_adjustment_c > 0
        assert result.price_braking
        assert result.effective_indoor_target_c < result.indoor_target_c

    def test_the_comfort_floor_is_a_hard_stop(self):
        result = self._braking(params={"comfort_min_c": 20.5, "price_comfort_tier": "high"})
        assert result.effective_indoor_target_c >= 20.5
        assert result.price_shift_applied_c == pytest.approx(0.5, abs=1e-6)

    def test_an_already_below_floor_target_is_not_dragged_back_up(self):
        """`comfort_min_c` bounds price braking in an OCCUPIED house. A
        holiday-derived `indoor_target_c` can legitimately already sit below
        it (see coordinator.py/holiday.HOLIDAY_TARGET_MIN_C) — braking must
        not silently drag that back up to `comfort_min_c`, only refuse to
        push it any lower still."""
        result = self._braking(
            params={"comfort_min_c": 20.0, "indoor_target_c": 10.0, "price_comfort_tier": "high"}
        )
        assert result.effective_indoor_target_c == pytest.approx(10.0, abs=1e-6)

    def test_reported_shift_reflects_the_floor_not_the_request(self):
        floored = self._braking(params={"comfort_min_c": 20.0})
        assert floored.price_shift_applied_c == pytest.approx(
            floored.indoor_target_c - floored.effective_indoor_target_c
        )

    def test_aggressive_tiers_sag_further(self):
        low = self._braking(params={"price_comfort_tier": "low"})
        high = self._braking(params={"price_comfort_tier": "high"})
        assert high.price_shift_applied_c > low.price_shift_applied_c

    def test_pre_braking_starts_before_the_spike(self):
        """Braking that starts later than half the fall time is still pushing
        heat into the hour it was meant to avoid."""
        result = compute(
            make_inputs(
                current_price=2.0,
                price_data_available=True,
                price_forecast=spiky_forecast(spike_at=2),
                fall_minutes=360.0,
            ),
            make_params(
                enable_price_compensation=True,
                price_comfort_tier="mid",
                cold_caution="low",
            ),
        )
        assert result.upcoming_spike_in_min == pytest.approx(120.0)
        assert result.price_adjustment_c > 0
        assert "pre-braking" in result.reason

    def test_a_spike_beyond_the_fall_time_is_not_acted_on_yet(self):
        result = compute(
            make_inputs(
                current_price=1.0,
                price_data_available=True,
                price_forecast=spiky_forecast(spike_at=10),
                fall_minutes=120.0,
            ),
            make_params(
                enable_price_compensation=True,
                price_comfort_tier="mid",
                cold_caution="low",
            ),
        )
        assert result.price_adjustment_c == 0.0

    def test_lead_time_comes_from_the_measured_fall_time(self):
        slab = compute(
            make_inputs(
                current_price=1.0,
                price_data_available=True,
                price_forecast=spiky_forecast(spike_at=1),
                fall_minutes=360.0,
            ),
            make_params(
                enable_price_compensation=True,
                price_comfort_tier="mid",
                cold_caution="low",
            ),
        )
        assert slab.lead_minutes_effective == 180.0
        assert slab.price_adjustment_c > 0


class TestPriceCatchup:
    """Feedforward-only push added on top of the steady-state price shift so
    the target sag/precharge is actually reached quickly rather than merely
    asked for. See `PRICE_CATCHUP_GAIN`'s docstring in heuristic.py."""

    def _braking(self, **overrides):
        params = dict(
            enable_price_compensation=True,
            price_comfort_tier="high",
            cold_caution="low",
        )
        params.update(overrides.pop("params", {}))
        inputs = dict(
            raw_outdoor_temp_c=3.0,
            current_price=5.0,
            price_data_available=True,
            price_forecast=spiky_forecast(spike_at=0),
        )
        inputs.update(overrides)
        return compute(make_inputs(**inputs), make_params(**params))

    def test_pushes_harder_before_indoor_has_sagged(self):
        """Indoor still sitting at target: the whole gap is still ahead, so
        the sent value exceeds the steady-state shift alone."""
        result = self._braking(indoor_temp_c=21.0)
        assert result.price_catchup_c > 0.0
        assert result.price_adjustment_c > result.price_shift_applied_c

    def test_settles_once_the_target_sag_is_reached(self):
        """Once indoor has actually sagged as far as the target, there is no
        remaining gap to push for — the published value settles back to the
        plain steady-state shift."""
        probe = self._braking(indoor_temp_c=21.0)
        reached = self._braking(indoor_temp_c=21.0 - probe.price_shift_applied_c)
        assert reached.price_catchup_c == pytest.approx(0.0, abs=1e-9)
        assert reached.price_adjustment_c == pytest.approx(reached.price_shift_applied_c)

    def test_never_reverses_once_overshot(self):
        """Indoor already sagged further than the target: catch-up must not
        claw the offset back the other way, only ever stop adding."""
        result = self._braking(indoor_temp_c=10.0)
        assert result.price_catchup_c == pytest.approx(0.0, abs=1e-9)

    def test_requires_indoor_data(self):
        result = self._braking(indoor_temp_c=None, indoor_data_available=False)
        assert result.price_catchup_c == 0.0

    def test_capped(self):
        result = self._braking(indoor_temp_c=21.0)
        assert result.price_catchup_c <= heuristic.PRICE_CATCHUP_MAX_C

    def test_precharge_direction_pushes_more_heat_while_catching_up(self):
        result = compute(
            make_inputs(
                current_price=1.0,
                price_data_available=True,
                price_forecast=spiky_forecast(spike_at=1),
                rise_minutes=120.0,
                indoor_temp_c=21.0,
            ),
            make_params(
                enable_price_compensation=True,
                price_comfort_tier="high",
                cold_caution="low",
            ),
        )
        assert result.precharge_active
        assert result.price_catchup_c < 0.0
        assert result.price_adjustment_c < result.price_shift_applied_c


class TestPreCharge:
    def test_high_tier_banks_heat_while_it_is_cheap(self):
        result = compute(
            make_inputs(
                current_price=1.0,
                price_data_available=True,
                price_forecast=spiky_forecast(spike_at=1),
                rise_minutes=120.0,
            ),
            make_params(
                enable_price_compensation=True,
                price_comfort_tier="high",
                cold_caution="low",
            ),
        )
        assert result.precharge_active
        assert result.effective_indoor_target_c > result.indoor_target_c
        assert result.price_adjustment_c < 0
        assert "pre-charging" in result.reason

    def test_lower_tiers_do_not_pre_charge(self):
        for tier in ("low", "mid"):
            result = compute(
                make_inputs(
                    current_price=1.0,
                    price_data_available=True,
                    price_forecast=spiky_forecast(spike_at=1),
                    rise_minutes=120.0,
                ),
                make_params(
                    enable_price_compensation=True,
                    price_comfort_tier=tier,
                    cold_caution="low",
                ),
            )
            assert not result.precharge_active

    def test_pre_charge_is_timed_off_the_rise_time(self):
        """Banked heat must have ARRIVED before the spike, not be on its way."""
        result = compute(
            make_inputs(
                current_price=1.0,
                price_data_available=True,
                price_forecast=spiky_forecast(spike_at=6),
                rise_minutes=60.0,
            ),
            make_params(
                enable_price_compensation=True,
                price_comfort_tier="high",
                cold_caution="low",
            ),
        )
        assert not result.precharge_active

    def test_no_pre_charging_once_the_price_is_already_high(self):
        result = compute(
            make_inputs(
                current_price=5.0,
                price_data_available=True,
                price_forecast=spiky_forecast(spike_at=1),
                rise_minutes=120.0,
            ),
            make_params(
                enable_price_compensation=True,
                price_comfort_tier="high",
                cold_caution="low",
            ),
        )
        assert not result.precharge_active


class TestColdCaution:
    """The one manual control over deep cold: braking is cheap to enter and
    expensive to exit, and on most installs the exit eventually runs through
    resistive backup heat."""

    def test_below_the_floor_braking_stops_entirely(self):
        result = compute(
            make_inputs(
                raw_outdoor_temp_c=-25.0,
                current_price=5.0,
                price_data_available=True,
                price_forecast=spiky_forecast(spike_at=0),
            ),
            make_params(
                enable_price_compensation=True,
                price_comfort_tier="high",
                cold_caution="low",
            ),
        )
        assert result.cold_brake_factor == 0.0
        assert result.price_adjustment_c == 0.0
        assert "too cold to brake" in result.reason

    def test_higher_caution_stops_braking_sooner(self):
        def factor(caution):
            return compute(
                make_inputs(
                    raw_outdoor_temp_c=-8.0,
                    current_price=5.0,
                    price_data_available=True,
                    price_forecast=spiky_forecast(spike_at=0),
                ),
                make_params(
                    enable_price_compensation=True,
                    price_comfort_tier="high",
                    cold_caution=caution,
                ),
            ).cold_brake_factor

        assert factor("high") == 0.0
        assert factor("mid") < factor("low")

    def test_mild_weather_brakes_at_full_authority(self):
        for caution in heuristic.COLD_CAUTIONS:
            result = compute(
                make_inputs(
                    raw_outdoor_temp_c=10.0,
                    current_price=5.0,
                    price_data_available=True,
                    price_forecast=spiky_forecast(spike_at=0),
                ),
                make_params(
                    enable_price_compensation=True,
                    price_comfort_tier="high",
                    cold_caution=caution,
                ),
            )
            assert result.cold_brake_factor == pytest.approx(1.0)

    def test_measured_recovery_limits_the_sag_further(self):
        """In deep cold (-15 °C and colder), once a band knows how fast it
        recovers, the sag is limited to what can actually be bought back."""
        caution = heuristic.ColdCaution(floor_c=-25.0, exponent=1.0)

        def factor(recoverable):
            return heuristic.cold_brake_factor(
                -15.0,
                caution,
                recoverable_sag_c=recoverable,
                tier_max_sag_c=3.0,
            )

        assert factor(0.0) == pytest.approx(1.0)  # no measurement, no taper
        assert factor(3.0) == pytest.approx(1.0)
        assert factor(1.5) == pytest.approx(0.5)
        assert factor(0.15) == pytest.approx(0.05)

    def test_feasibility_is_neutral_in_mild_weather_and_fades_into_deep_cold(self):
        """Mild-weather close rates reflect modulated operation, not capacity
        limits: feasibility stays 1.0 at -5 °C and warmer, fades linearly from
        -5 °C to -15 °C, and applies in full at -15 °C and colder."""
        mid = heuristic.resolve_cold_caution("mid")
        for mild_c in (10.0, 2.4, -5.0):
            # At -5 °C mid ramp is (-5 - -10) / 8 = 0.625; feasibility itself
            # must contribute 1.0 regardless of low recoverable_sag_c.
            expected_ramp = min(1.0, (mild_c - mid.floor_c) / heuristic.COLD_CAUTION_RAMP_C)
            assert heuristic.cold_brake_factor(
                mild_c, mid, recoverable_sag_c=1.07, tier_max_sag_c=4.0
            ) == pytest.approx(expected_ramp)

        # Isolate feasibility fade from the floor ramp with a deep floor.
        caution = heuristic.ColdCaution(floor_c=-30.0, exponent=1.0)
        assert heuristic.cold_brake_factor(-5.0, caution, 1.5, 3.0) == pytest.approx(1.0)
        assert heuristic.cold_brake_factor(-10.0, caution, 1.5, 3.0) == pytest.approx(0.75)
        assert heuristic.cold_brake_factor(-15.0, caution, 1.5, 3.0) == pytest.approx(0.5)
        assert heuristic.cold_brake_factor(-18.0, caution, 1.5, 3.0) == pytest.approx(0.5)

    def test_caution_exponent_sharpens_the_feasibility_taper(self):
        gentle = heuristic.cold_brake_factor(
            -15.0, heuristic.ColdCaution(floor_c=-25.0, exponent=0.5), 1.5, 3.0
        )
        sharp = heuristic.cold_brake_factor(
            -15.0, heuristic.ColdCaution(floor_c=-25.0, exponent=2.0), 1.5, 3.0
        )
        assert sharp < gentle
        # Mid-fade (-10 °C) also blends after applying the exponent.
        mid_gentle = heuristic.cold_brake_factor(
            -10.0, heuristic.ColdCaution(floor_c=-25.0, exponent=0.5), 1.5, 3.0
        )
        mid_sharp = heuristic.cold_brake_factor(
            -10.0, heuristic.ColdCaution(floor_c=-25.0, exponent=2.0), 1.5, 3.0
        )
        assert mid_sharp < mid_gentle
        assert mid_sharp == pytest.approx(1.0 - 0.5 * (1.0 - 0.5**2.0))

    def test_unknown_names_fall_back_to_balanced(self):
        assert heuristic.resolve_cold_caution("nonsense") is heuristic.COLD_CAUTIONS["mid"]
        assert heuristic.resolve_cold_caution(None) is heuristic.COLD_CAUTIONS["mid"]
        assert heuristic.resolve_price_tier("nonsense") is heuristic.PRICE_TIERS["mid"]


class TestPriceBrakingFlag:
    """The learner freezes on this. If it were wrong in either direction the
    loop would either fight the price excursion or stop learning for no reason."""

    def test_set_while_deliberately_holding_away_from_target(self):
        result = compute(
            make_inputs(
                current_price=5.0,
                price_data_available=True,
                price_forecast=spiky_forecast(spike_at=0),
            ),
            make_params(
                enable_price_compensation=True,
                price_comfort_tier="high",
                cold_caution="low",
            ),
        )
        assert result.price_braking

    def test_set_while_pre_charging_too(self):
        result = compute(
            make_inputs(
                current_price=1.0,
                price_data_available=True,
                price_forecast=spiky_forecast(spike_at=1),
                rise_minutes=120.0,
            ),
            make_params(
                enable_price_compensation=True,
                price_comfort_tier="high",
                cold_caution="low",
            ),
        )
        assert result.precharge_active
        assert result.price_braking

    def test_clear_when_price_is_doing_nothing(self):
        assert not compute(make_inputs(), make_params()).price_braking

    def test_clear_on_a_flat_day(self):
        result = compute(
            make_inputs(
                current_price=1.0,
                price_data_available=True,
                price_forecast=flat_forecast(),
            ),
            make_params(enable_price_compensation=True),
        )
        assert not result.price_braking


class TestExplainability:
    def test_reason_is_always_populated(self):
        for inputs in (
            make_inputs(),
            make_inputs(indoor_temp_c=None, indoor_data_available=False),
            make_inputs(raw_outdoor_temp_c=30.0),
            make_inputs(
                current_price=5.0,
                price_data_available=True,
                price_forecast=spiky_forecast(spike_at=0),
            ),
        ):
            result = compute(inputs, make_params(enable_price_compensation=True))
            assert result.reason
            assert "total" in result.reason or "hard limit" in result.reason

    def test_band_thresholds_are_published_for_troubleshooting(self):
        result = compute(
            make_inputs(
                current_price=5.0,
                price_data_available=True,
                price_forecast=spiky_forecast(spike_at=0),
            ),
            make_params(enable_price_compensation=True),
        )
        assert result.price_band_start is not None
        assert result.price_band_full is not None
        assert result.price_median is not None
        assert result.price_band_start < result.price_band_full


class TestHeatCurveOffset:
    """`heat_curve_offset_c` is the one piece of the native-curve-offset
    output mode that can be unit-tested without Home Assistant — and the sign
    is exactly the kind of thing this project has gotten wrong before (see
    the lag estimator). A house calling for MORE heat means a more negative
    internal spoof (colder outdoor, per learner.py's "Sign convention") but,
    on the common pump convention, a MORE POSITIVE curve offset.
    """

    heat_curve_offset_c = staticmethod(heuristic.heat_curve_offset_c)

    def test_more_heat_wanted_is_positive_by_default(self):
        # Spoofed colder than raw -> more heat wanted.
        value = self.heat_curve_offset_c(
            compensated_outdoor_temp_c=-2.0, raw_outdoor_temp_c=3.0, invert=False
        )
        assert value == pytest.approx(5.0)

    def test_less_heat_wanted_is_negative_by_default(self):
        value = self.heat_curve_offset_c(
            compensated_outdoor_temp_c=6.0, raw_outdoor_temp_c=3.0, invert=False
        )
        assert value == pytest.approx(-3.0)

    def test_invert_flips_the_sign(self):
        assert self.heat_curve_offset_c(
            compensated_outdoor_temp_c=-2.0, raw_outdoor_temp_c=3.0, invert=True
        ) == pytest.approx(-5.0)

    def test_no_compensation_is_zero_regardless_of_invert(self):
        for invert in (False, True):
            assert self.heat_curve_offset_c(
                compensated_outdoor_temp_c=3.0, raw_outdoor_temp_c=3.0, invert=invert
            ) == pytest.approx(0.0)

    def test_rounds_to_a_whole_number(self):
        # Most pumps' native curve-offset parameter is an integer dial — a
        # fractional delta must round rather than be sent as-is.
        value = self.heat_curve_offset_c(
            compensated_outdoor_temp_c=-2.6, raw_outdoor_temp_c=3.0, invert=False
        )
        assert value == 6
        assert isinstance(value, int)


class TestIndoorSetpoint:
    """Indoor-climate output sends only planned moves, in whole steps of the
    climate entity's own setpoint step, rounded toward zero."""

    move = staticmethod(heuristic.indoor_setpoint_move)
    setpoint = staticmethod(heuristic.indoor_setpoint)

    def test_no_shift_sends_the_target(self):
        assert self.setpoint(21.0, 0.0, 0.5) == (21.0, 0.0)

    def test_target_snaps_to_nearest_step(self):
        assert self.setpoint(21.3, 0.0, 0.5)[0] == 21.5
        assert self.setpoint(21.2, 0.0, 1.0)[0] == 21.0
        assert self.setpoint(21.26, 0.0, 0.1)[0] == pytest.approx(21.3)

    def test_brake_lowers_and_rounds_toward_zero(self):
        assert self.setpoint(21.0, 1.7, 0.5) == (19.5, 1.5)
        assert self.setpoint(21.0, 1.7, 1.0) == (20.0, 1.0)
        assert self.setpoint(21.0, 1.7, 0.1)[0] == pytest.approx(19.3)

    def test_small_brake_below_one_step_is_no_brake(self):
        assert self.setpoint(21.0, 0.3, 0.5) == (21.0, 0.0)
        assert self.setpoint(21.0, 0.9, 1.0) == (21.0, 0.0)

    def test_precharge_raises_and_rounds_toward_zero(self):
        assert self.setpoint(21.0, -0.8, 0.5) == (21.5, -0.5)
        assert self.setpoint(21.0, -0.8, 1.0) == (21.0, 0.0)

    def test_float_noise_at_a_boundary_counts_as_reached(self):
        assert self.move(0.3, 0.1) == pytest.approx(0.3)

    def test_hysteresis_holds_previous_step_near_boundary(self):
        # Shift hovering just below 1.0 after a 1.0 move: keep 1.0.
        assert self.move(0.9, 0.5, previous_move=1.0) == 1.0
        # Just above 1.5 after a 1.0 move: keep 1.0 until 1.625.
        assert self.move(1.6, 0.5, previous_move=1.0) == 1.0
        assert self.move(1.65, 0.5, previous_move=1.0) == 1.5
        # Well below the band: drop.
        assert self.move(0.8, 0.5, previous_move=1.0) == 0.5

    def test_hysteresis_delays_starting_a_brake(self):
        assert self.move(0.55, 0.5, previous_move=0.0) == 0.0
        assert self.move(0.65, 0.5, previous_move=0.0) == 0.5

    def test_release_is_never_delayed(self):
        assert self.move(0.0, 0.5, previous_move=1.0) == 0.0

    def test_direction_change_is_not_held(self):
        assert self.move(-0.5, 0.5, previous_move=0.5) == -0.5

    def test_ties_round_up(self):
        assert self.setpoint(21.25, 0.0, 0.5)[0] == 21.5
        assert self.setpoint(21.75, 0.0, 0.5)[0] == 22.0

    def test_move_from_another_step_is_not_held(self):
        assert self.move(0.6, 1.0, previous_move=0.5) == 0.0

    def test_rejects_non_positive_step(self):
        with pytest.raises(ValueError):
            self.move(1.0, 0.0)


class TestHeatingHardLimitOffset:
    """`heating_hard_limit_offset_c` is the fixed value pushed to the native
    curve-offset entity while the hard limit is engaged — deliberately NOT
    `heat_curve_offset_c(compensated, raw, invert)`, because raw keeps
    drifting with ordinary weather noise while the hard limit holds and
    `compensated_outdoor_temp_c` is pinned to a fixed ceiling during it. Using
    the live raw reading there reintroduced the exact flapping (offset
    hopping between +3 and +5 as raw idled a couple of degrees) the hard
    limit's own hysteresis was supposed to prevent.
    """

    def test_stable_regardless_of_raw(self):
        # Same call every time: nothing here depends on the actual outdoor
        # reading, which is the whole point.
        assert heuristic.heating_hard_limit_offset_c(
            invert=False
        ) == heuristic.heating_hard_limit_offset_c(invert=False)

    def test_matches_the_threshold_derived_delta_by_default(self):
        assert heuristic.heating_hard_limit_offset_c(invert=False) == -round(
            heuristic.OUTPUT_SANITY_MAX_C - heuristic.HEATING_HARD_LIMIT_C
        )

    def test_invert_flips_the_sign(self):
        assert heuristic.heating_hard_limit_offset_c(
            invert=True
        ) == -heuristic.heating_hard_limit_offset_c(invert=False)


class TestTodayPriceSpreadAndMedian:
    """`today_price_spread_and_median_c` — the one function both the seasonal
    history and `compute()`'s own braking-band logic read the day's spread
    and median through, so they can never disagree for the same cycle."""

    def test_no_forecast_is_none(self):
        assert heuristic.today_price_spread_and_median_c(None) is None

    def test_too_few_forecast_points_is_none(self):
        assert (
            heuristic.today_price_spread_and_median_c(((0.0, 1.0), (1.0, 9.0)))
            is None
        )

    def test_flat_day_has_zero_spread(self):
        result = heuristic.today_price_spread_and_median_c(flat_forecast(price=2.0))
        assert result == pytest.approx((0.0, 2.0))

    def test_spike_widens_the_spread_around_the_median(self):
        # 23 hours at 1.0, one hour at 5.0: median stays at the ordinary
        # price, peak is the spike, spread is peak minus median.
        result = heuristic.today_price_spread_and_median_c(spiky_forecast())
        assert result == pytest.approx((4.0, 1.0))

    def test_never_negative_even_if_median_exceeded_peak(self):
        # Degenerate/contrived forecast, but the function must not hand back a
        # negative "spread" that would then feed a negative significance ratio.
        result = heuristic.today_price_spread_and_median_c(
            tuple((float(h), 1.0) for h in range(6))
        )
        assert result[0] >= 0.0


class TestPriceSpreadHistoryRollover:
    """`update_price_spread_history` — the pure state-advance step behind the
    seasonal half of `price_significance()`. See `PriceSpreadHistory`'s
    docstring for why spread uses a running MAX per date but median just takes
    the latest reading."""

    def test_cold_start_has_no_history(self):
        history = heuristic.initial_price_spread_history()
        assert history.daily_spreads_c == ()
        assert history.daily_medians_c == ()
        assert history.current_date is None

    def test_first_observation_seeds_the_current_date_without_banking(self):
        history = heuristic.update_price_spread_history(
            heuristic.initial_price_spread_history(), "2026-08-01", 0.2, 0.3
        )
        assert history.current_date == "2026-08-01"
        assert history.current_date_max_spread_c == pytest.approx(0.2)
        assert history.current_date_median_c == pytest.approx(0.3)
        # Nothing completed yet, so nothing banked.
        assert history.daily_spreads_c == ()
        assert history.daily_medians_c == ()

    def test_same_date_spread_only_ever_grows(self):
        history = heuristic.update_price_spread_history(
            heuristic.initial_price_spread_history(), "2026-08-01", 0.2, 0.3
        )
        # A smaller spread later the same day must not erase the earlier max
        # — see the module docstring's "0.249 -> 1.139 SEK/kWh on the same
        # date" field observation for why the running max matters.
        history = heuristic.update_price_spread_history(
            history, "2026-08-01", 0.05, 0.3
        )
        assert history.current_date_max_spread_c == pytest.approx(0.2)

    def test_same_date_median_always_takes_the_latest_reading(self):
        """Unlike the spread, the median is a level estimate, not a range —
        see PriceSpreadHistory's docstring for why "latest wins" is the right
        rule here even though it is the wrong one for spread."""
        history = heuristic.update_price_spread_history(
            heuristic.initial_price_spread_history(), "2026-08-01", 0.2, 0.3
        )
        history = heuristic.update_price_spread_history(
            history, "2026-08-01", 0.05, 0.1
        )
        assert history.current_date_median_c == pytest.approx(0.1)

    def test_no_op_call_returns_the_identical_object(self):
        """A cycle that changes nothing must be a true no-op — same object,
        not just an equal one — so the coordinator can skip a debounced state
        save with a plain identity check rather than a deep comparison."""
        history = heuristic.update_price_spread_history(
            heuristic.initial_price_spread_history(), "2026-08-01", 0.2, 0.3
        )
        same = heuristic.update_price_spread_history(history, "2026-08-01", 0.1, 0.3)
        assert same is history

    def test_date_rollover_banks_the_completed_day(self):
        day_one = heuristic.update_price_spread_history(
            heuristic.initial_price_spread_history(), "2026-08-01", 0.2, 0.3
        )
        day_two = heuristic.update_price_spread_history(
            day_one, "2026-08-02", 0.15, 0.25
        )
        assert day_two.daily_spreads_c == (pytest.approx(0.2),)
        assert day_two.daily_medians_c == (pytest.approx(0.3),)
        assert day_two.current_date == "2026-08-02"
        assert day_two.current_date_max_spread_c == pytest.approx(0.15)
        assert day_two.current_date_median_c == pytest.approx(0.25)

    def test_history_window_trims_to_the_newest_days(self):
        history = heuristic.initial_price_spread_history()
        # The first call only SEEDS the current date rather than banking
        # anything (there is no prior day yet to bank), so getting one more
        # BANKED day than the window holds needs PRICE_SPREAD_HISTORY_DAYS + 2
        # total calls. Plain sequential labels rather than real calendar
        # dates: `update_price_spread_history` only ever compares
        # `local_date` for equality, never parses it (see its docstring).
        for day in range(heuristic.PRICE_SPREAD_HISTORY_DAYS + 2):
            history = heuristic.update_price_spread_history(
                history, f"day-{day:03d}", float(day), 0.3
            )
        assert len(history.daily_spreads_c) == heuristic.PRICE_SPREAD_HISTORY_DAYS
        # Oldest first: day 0's spread (banked first) was pushed out, so the
        # oldest surviving entry is day 1's.
        assert history.daily_spreads_c[0] == pytest.approx(1.0)
        assert history.daily_spreads_c[-1] == pytest.approx(
            float(heuristic.PRICE_SPREAD_HISTORY_DAYS)
        )

    def test_unit_change_resets_history_to_cold_start(self):
        history = heuristic.initial_price_spread_history()
        for day in range(6):
            history = heuristic.update_price_spread_history(
                history, f"2026-08-0{day + 1}", 0.5, 0.8, unit="SEK/kWh"
            )
        assert len(history.daily_spreads_c) == 5
        assert history.unit == "SEK/kWh"

        switched = heuristic.update_price_spread_history(
            history, "2026-08-06", 50.0, 80.0, unit="öre/kWh"
        )
        assert switched.daily_spreads_c == ()
        assert switched.daily_medians_c == ()
        assert switched.current_date == "2026-08-06"
        assert switched.current_date_max_spread_c == pytest.approx(50.0)
        assert switched.current_date_median_c == pytest.approx(80.0)
        assert switched.unit == "öre/kWh"

    def test_missing_or_legacy_unit_does_not_wipe_history(self):
        # Legacy history persisted before `unit` existed adopts the first seen
        # unit without losing its banked days.
        legacy = heuristic.PriceSpreadHistory(
            daily_spreads_c=(0.2, 0.3),
            daily_medians_c=(0.4, 0.5),
            current_date="2026-08-03",
            current_date_max_spread_c=0.25,
            current_date_median_c=0.45,
            unit=None,
        )
        adopted = heuristic.update_price_spread_history(
            legacy, "2026-08-03", 0.2, 0.45, unit="EUR/kWh"
        )
        assert adopted.daily_spreads_c == (0.2, 0.3)
        assert adopted.unit == "EUR/kWh"
        # Subsequent identical observation is a true no-op.
        assert (
            heuristic.update_price_spread_history(
                adopted, "2026-08-03", 0.2, 0.45, unit="EUR/kWh"
            )
            is adopted
        )
        # Temporarily missing or blank unit preserves the stored unit and history.
        assert (
            heuristic.update_price_spread_history(
                adopted, "2026-08-03", 0.2, 0.45, unit=None
            )
            is adopted
        )
        assert (
            heuristic.update_price_spread_history(
                adopted, "2026-08-03", 0.2, 0.45, unit="   "
            )
            is adopted
        )


class TestPriceSignificance:
    """`price_significance` — the combined taper that replaced a
    relative-only spread ratio which ranked days backwards in money terms and
    degenerated near a zero median (see the module docstring's field data)."""

    def test_cold_start_relative_term_contributes_no_damping(self):
        """Fewer than PRICE_SIGNIFICANCE_COLD_START_DAYS stored days: the
        relative term must not block saving while history accumulates, so
        only the absolute floor decides."""
        history = heuristic.initial_price_spread_history()
        significance, reference = heuristic.price_significance(
            today_spread_c=0.05, today_median_c=0.3, history=history, floor_setting_c=1.0
        )
        assert reference is None
        # relative=1.0, absolute=clamp(0.05/1.0)=0.05 -> combined is the min.
        assert significance == pytest.approx(0.05)

    def test_seasonal_reference_is_the_median_of_stored_spreads(self):
        history = heuristic.PriceSpreadHistory(
            daily_spreads_c=(0.1, 0.2, 0.3, 0.4, 0.5),
            daily_medians_c=(0.3,) * 5,
        )
        significance, reference = heuristic.price_significance(
            today_spread_c=0.15,
            today_median_c=0.3,
            history=history,
            # Tiny floor so the absolute term never binds in this test —
            # isolates the relative term's own behaviour.
            floor_setting_c=0.0001,
        )
        assert reference == pytest.approx(0.3)
        assert significance == pytest.approx(0.5)  # 0.15 / 0.3

    def test_median_reference_ignores_one_spike_day(self):
        """Median, not mean — a single outlier day must not drag the
        reference far off what most days actually looked like."""
        normal_days = (0.1, 0.1, 0.1, 0.1, 0.1)
        history_with_spike = heuristic.PriceSpreadHistory(
            daily_spreads_c=normal_days + (50.0,),
            daily_medians_c=(0.3,) * 6,
        )
        _, reference = heuristic.price_significance(
            today_spread_c=0.1,
            today_median_c=0.3,
            history=history_with_spike,
            floor_setting_c=0.0001,
        )
        assert reference == pytest.approx(0.1)

    def test_relative_term_clamps_at_one(self):
        history = heuristic.PriceSpreadHistory(
            daily_spreads_c=(0.1,) * 5, daily_medians_c=(0.3,) * 5
        )
        significance, _ = heuristic.price_significance(
            today_spread_c=10.0,
            today_median_c=0.3,
            history=history,
            floor_setting_c=0.0001,
        )
        assert significance == pytest.approx(1.0)

    def test_explicit_floor_overrides_auto(self):
        history = heuristic.PriceSpreadHistory(
            daily_spreads_c=(0.05,) * 5, daily_medians_c=(0.9,) * 5
        )
        # Auto floor here would be 0.33 * 0.9 = 0.297; an explicit floor of
        # 0.05 must be used verbatim instead, in the price sensor's own units.
        significance, _ = heuristic.price_significance(
            today_spread_c=0.025,
            today_median_c=0.9,
            history=history,
            floor_setting_c=0.05,
        )
        # relative = 0.025 / 0.05 (reference spread) = 0.5
        # absolute = 0.025 / 0.05 (explicit floor) = 0.5
        assert significance == pytest.approx(0.5)

    def test_auto_floor_uses_the_median_of_stored_daily_prices(self):
        history = heuristic.PriceSpreadHistory(
            # Tiny reference spreads so the relative term clamps to 1.0 and
            # only the absolute (auto-floor) term is what this test measures.
            daily_spreads_c=(0.001,) * 5,
            daily_medians_c=(0.2, 0.3, 0.4, 0.5, 0.6),
        )
        # Auto floor = 0.33 * median(0.2..0.6) = 0.33 * 0.4 = 0.132.
        significance, _ = heuristic.price_significance(
            today_spread_c=0.066,  # half the auto floor
            today_median_c=999.0,  # must be ignored: history exists
            history=history,
            floor_setting_c=0.0,
        )
        assert significance == pytest.approx(0.5, rel=1e-3)

    def test_auto_floor_falls_back_to_todays_median_with_no_history(self):
        history = heuristic.initial_price_spread_history()
        # Auto floor = 0.33 * today's own median (0.3) = 0.099.
        significance, _ = heuristic.price_significance(
            today_spread_c=0.0495,  # half the auto floor
            today_median_c=0.3,
            history=history,
            floor_setting_c=0.0,
        )
        assert significance == pytest.approx(0.5, rel=1e-3)

    def test_auto_floor_still_tapers_when_the_median_is_negative(self):
        """Negative Nordpool day-ahead prices are routine in spring/summer.
        A negative reference must not flip the auto floor's sign (which would
        make `today_spread_c / floor` clamp to 1.0 — no backstop at all, the
        opposite of the intended effect)."""
        history = heuristic.PriceSpreadHistory(
            daily_spreads_c=(0.001,) * 5,
            daily_medians_c=(-0.2, -0.3, -0.4, -0.5, -0.6),
        )
        # Auto floor = 0.33 * abs(median(-0.2..-0.6)) = 0.33 * 0.4 = 0.132.
        significance, _ = heuristic.price_significance(
            today_spread_c=0.066,  # half the auto floor
            today_median_c=999.0,  # must be ignored: history exists
            history=history,
            floor_setting_c=0.0,
        )
        assert significance == pytest.approx(0.5, rel=1e-3)

    def test_auto_floor_falls_back_to_todays_negative_median_with_no_history(self):
        history = heuristic.initial_price_spread_history()
        # Auto floor = 0.33 * abs(-0.3) = 0.099.
        significance, _ = heuristic.price_significance(
            today_spread_c=0.0495,  # half the auto floor
            today_median_c=-0.3,
            history=history,
            floor_setting_c=0.0,
        )
        assert significance == pytest.approx(0.5, rel=1e-3)

    def test_absolute_floor_backstops_a_near_zero_median_day(self):
        """The exact degeneracy the module docstring's field data describes:
        a 0.001/0.01 median/peak pair scores a 9.0 RELATIVE ratio (full
        authority), but a tiny absolute spread must still be tapered near 0
        once a real floor backstops it."""
        history = heuristic.PriceSpreadHistory(
            daily_spreads_c=(0.05,) * 5, daily_medians_c=(0.05,) * 5
        )
        significance, _ = heuristic.price_significance(
            today_spread_c=0.009,  # 0.01 peak - 0.001 median
            today_median_c=0.001,
            history=history,
            floor_setting_c=0.10,
        )
        assert significance < 0.1

    def test_either_term_being_low_is_enough_to_damp(self):
        """min(), not a product or an average: a day that is significant on
        ONE axis but not the other must still be damped."""
        history = heuristic.PriceSpreadHistory(
            daily_spreads_c=(0.1,) * 5, daily_medians_c=(0.3,) * 5
        )
        # High relative (spread far exceeds the seasonal reference) but low
        # absolute (still under an explicit high floor).
        significance, _ = heuristic.price_significance(
            today_spread_c=1.0, today_median_c=0.3, history=history, floor_setting_c=50.0
        )
        assert significance == pytest.approx(1.0 / 50.0)


class TestComputeAppliesSignificanceTaper:
    """Integration: `compute()` must apply `price_significance_factor` to
    BOTH the braking and pre-charge branches, as a continuous taper rather
    than a second hard gate — see the module docstring's "Price significance:
    a taper, not a gate" section."""

    def test_default_factor_of_one_changes_nothing(self):
        """Every pre-existing price test in this file constructs inputs
        without a significance factor and relies on it defaulting to 1.0 (no
        damping) — this pins that default down explicitly."""
        baseline = compute(
            make_inputs(
                current_price=5.0,
                price_data_available=True,
                price_forecast=spiky_forecast(spike_at=0),
            ),
            make_params(
                enable_price_compensation=True,
                price_comfort_tier="high",
                cold_caution="low",
            ),
        )
        damped = compute(
            make_inputs(
                current_price=5.0,
                price_data_available=True,
                price_forecast=spiky_forecast(spike_at=0),
                price_significance_factor=1.0,
            ),
            make_params(
                enable_price_compensation=True,
                price_comfort_tier="high",
                cold_caution="low",
            ),
        )
        assert damped.price_adjustment_c == pytest.approx(baseline.price_adjustment_c)

    def test_half_significance_halves_the_braking_shift(self):
        full = compute(
            make_inputs(
                current_price=5.0,
                price_data_available=True,
                price_forecast=spiky_forecast(spike_at=0),
                price_significance_factor=1.0,
            ),
            make_params(
                enable_price_compensation=True,
                price_comfort_tier="high",
                cold_caution="low",
                comfort_min_c=0.0,
            ),
        )
        half = compute(
            make_inputs(
                current_price=5.0,
                price_data_available=True,
                price_forecast=spiky_forecast(spike_at=0),
                price_significance_factor=0.5,
            ),
            make_params(
                enable_price_compensation=True,
                price_comfort_tier="high",
                cold_caution="low",
                comfort_min_c=0.0,
            ),
        )
        assert half.price_shift_applied_c == pytest.approx(
            full.price_shift_applied_c * 0.5
        )

    def test_zero_significance_fully_suppresses_braking(self):
        result = compute(
            make_inputs(
                current_price=5.0,
                price_data_available=True,
                price_forecast=spiky_forecast(spike_at=0),
                price_significance_factor=0.0,
            ),
            make_params(
                enable_price_compensation=True,
                price_comfort_tier="high",
                cold_caution="low",
            ),
        )
        assert result.price_adjustment_c == 0.0
        assert not result.price_braking

    def test_zero_significance_also_suppresses_pre_charge(self):
        result = compute(
            make_inputs(
                current_price=1.0,
                price_data_available=True,
                price_forecast=spiky_forecast(spike_at=1),
                rise_minutes=120.0,
                price_significance_factor=0.0,
            ),
            make_params(
                enable_price_compensation=True,
                price_comfort_tier="high",
                cold_caution="low",
            ),
        )
        # Pre-charge is still the branch that WOULD have run (the price is
        # cheap with a spike coming), it just banks nothing once damped.
        assert result.precharge_active
        assert result.price_adjustment_c == 0.0

    def test_half_significance_halves_pre_charge_too(self):
        full = compute(
            make_inputs(
                current_price=1.0,
                price_data_available=True,
                price_forecast=spiky_forecast(spike_at=1),
                rise_minutes=120.0,
                price_significance_factor=1.0,
            ),
            make_params(
                enable_price_compensation=True,
                price_comfort_tier="high",
                cold_caution="low",
            ),
        )
        half = compute(
            make_inputs(
                current_price=1.0,
                price_data_available=True,
                price_forecast=spiky_forecast(spike_at=1),
                rise_minutes=120.0,
                price_significance_factor=0.5,
            ),
            make_params(
                enable_price_compensation=True,
                price_comfort_tier="high",
                cold_caution="low",
            ),
        )
        assert half.price_shift_applied_c == pytest.approx(
            full.price_shift_applied_c * 0.5
        )

    def test_significance_fields_are_echoed_onto_the_result(self):
        result = compute(
            make_inputs(
                price_significance_factor=0.42,
                today_price_spread_c=1.23,
                seasonal_reference_spread_c=0.87,
            ),
            make_params(),
        )
        assert result.price_significance_factor == pytest.approx(0.42)
        assert result.today_price_spread_c == pytest.approx(1.23)
        assert result.seasonal_reference_spread_c == pytest.approx(0.87)


class TestSplitPriceModel:
    """Split model: within-day `min(median, mean)` baseline decides *when*
    to brake (escaping long >=12h plateaus without braking on cheap nights),
    while the 30-day rolling price level boosts *how hard* to brake during
    today's expensive hours when prices are historically extreme."""

    @staticmethod
    def _plateau_forecast():
        # 8h cheap night (2.0), 13h expensive daytime plateau (4.5..4.9), 3h evening (2.5).
        # Median sits on the plateau (~4.5), so (peak - median)/median < 20%,
        # while mean (~3.55) sits well below the plateau.
        prices = [2.0] * 8 + [4.5] * 12 + [4.9] + [2.5] * 3
        return tuple((float(i), p) for i, p in enumerate(prices))

    def test_long_plateau_engages_via_min_median_mean(self):
        forecast = self._plateau_forecast()
        spread, median = heuristic.today_price_spread_and_median_c(forecast)
        assert median == pytest.approx(4.5)
        assert spread > 1.0  # peak (4.9) - mean (~3.58), not peak - median (0.4)

        result = compute(
            make_inputs(
                current_price=4.5,
                price_data_available=True,
                price_forecast=forecast,
            ),
            make_params(enable_price_compensation=True, cold_caution="low"),
        )
        assert "flat day" not in result.reason
        assert result.price_braking is True
        assert result.price_response > 0.0

    def test_seasonal_reference_price_respects_cold_start(self):
        short = heuristic.PriceSpreadHistory(
            daily_spreads_c=(0.5,) * 4,
            daily_medians_c=(0.3,) * 4,
        )
        assert heuristic.seasonal_reference_price_c(short) is None

        ready = heuristic.PriceSpreadHistory(
            daily_spreads_c=(0.5,) * 5,
            daily_medians_c=(0.1, 0.2, 0.3, 0.4, 1.0),
        )
        assert heuristic.seasonal_reference_price_c(ready) == pytest.approx(0.3)

    def test_historical_boost_strengthens_plateau_without_braking_cheap_night(self):
        forecast = self._plateau_forecast()
        # Mid-plateau (4.5 SEK) vs 30d rolling median 0.30 SEK (> 4x):
        without_boost = compute(
            make_inputs(
                current_price=4.5,
                price_data_available=True,
                price_forecast=forecast,
                seasonal_reference_price_c=None,
                seasonal_reference_spread_c=0.8,
            ),
            make_params(enable_price_compensation=True, cold_caution="low"),
        )
        with_boost = compute(
            make_inputs(
                current_price=4.5,
                price_data_available=True,
                price_forecast=forecast,
                seasonal_reference_price_c=0.30,
                seasonal_reference_spread_c=0.8,
            ),
            make_params(enable_price_compensation=True, cold_caution="low"),
        )
        assert with_boost.price_response > without_boost.price_response
        assert with_boost.price_response == pytest.approx(1.0)

        # Cheap night hour (2.0 SEK): STILL > 4x the 0.30 SEK 30d median,
        # yet must NOT brake (and must not pre-brake when spike is far away).
        night_forecast = tuple((float(i - 2), p) for i, (_, p) in enumerate(forecast))
        night_result = compute(
            make_inputs(
                current_price=2.0,
                price_data_available=True,
                price_forecast=night_forecast,
                fall_minutes=60.0,
                seasonal_reference_price_c=0.30,
                seasonal_reference_spread_c=0.8,
            ),
            make_params(enable_price_compensation=True, cold_caution="low"),
        )
        assert night_result.price_braking is False
        assert night_result.price_response == 0.0

    def test_historical_boost_is_currency_invariant(self):
        forecast_sek = self._plateau_forecast()
        forecast_ore = tuple((t, p * 100.0) for t, p in forecast_sek)
        res_sek = compute(
            make_inputs(
                current_price=4.2,
                price_data_available=True,
                price_forecast=forecast_sek,
                seasonal_reference_price_c=0.8,
                seasonal_reference_spread_c=1.0,
            ),
            make_params(enable_price_compensation=True, cold_caution="low"),
        )
        res_ore = compute(
            make_inputs(
                current_price=420.0,
                price_data_available=True,
                price_forecast=forecast_ore,
                seasonal_reference_price_c=80.0,
                seasonal_reference_spread_c=100.0,
            ),
            make_params(enable_price_compensation=True, cold_caution="low"),
        )
        assert res_ore.price_response == pytest.approx(res_sek.price_response)
        assert res_ore.price_adjustment_c == pytest.approx(res_sek.price_adjustment_c)

    def test_historical_boost_guards_zero_and_negative_history(self):
        forecast = self._plateau_forecast()
        # Both reference price and spread are zero: no ZeroDivisionError, no boost.
        zero_ref = compute(
            make_inputs(
                current_price=4.5,
                price_data_available=True,
                price_forecast=forecast,
                seasonal_reference_price_c=0.0,
                seasonal_reference_spread_c=0.0,
            ),
            make_params(enable_price_compensation=True, cold_caution="low"),
        )
        no_ref = compute(
            make_inputs(
                current_price=4.5,
                price_data_available=True,
                price_forecast=forecast,
                seasonal_reference_price_c=None,
                seasonal_reference_spread_c=0.0,
            ),
            make_params(enable_price_compensation=True, cold_caution="low"),
        )
        assert zero_ref.price_response == pytest.approx(no_ref.price_response)


# --- Weather lookahead ------------------------------------------------------

_lookahead_weighted_peak = heuristic._lookahead_weighted_peak
WEATHER_PRERAMP_MAX_C = heuristic.WEATHER_PRERAMP_MAX_C
WEATHER_PRERAMP_EPS_C = heuristic.WEATHER_PRERAMP_EPS_C
SOLAR_PRECOOL_MAX_C = heuristic.SOLAR_PRECOOL_MAX_C
SOLAR_GAIN_C = heuristic.SOLAR_GAIN_C
WIND_GAIN_C_PER_MS = heuristic.WIND_GAIN_C_PER_MS
WIND_DEADBAND_MS = heuristic.WIND_DEADBAND_MS


def temp_forecast(*temps: float, step_h: float = 1.0):
    """`(hours_from_now, temperature)` starting at t=0, one entry per step."""
    return tuple((i * step_h, t) for i, t in enumerate(temps))


def lookahead_params(**overrides) -> HeuristicParams:
    defaults = dict(enable_weather_lookahead=True)
    defaults.update(overrides)
    return make_params(**defaults)


class TestLookaheadWeightedPeak:
    def test_weights_by_proximity(self):
        # Same score at 1 h and 3 h inside a 4 h window: the nearer one wins.
        near, near_h = _lookahead_weighted_peak(((1.0, 1.0),), 240.0, lambda v: v)
        far, far_h = _lookahead_weighted_peak(((3.0, 1.0),), 240.0, lambda v: v)
        assert near == pytest.approx(0.75)
        assert far == pytest.approx(0.25)
        assert near_h == 1.0 and far_h == 3.0

    def test_entries_beyond_the_window_are_ignored(self):
        peak, when = _lookahead_weighted_peak(((5.0, 10.0),), 240.0, lambda v: v)
        assert peak == 0.0
        assert when is None

    def test_entries_at_or_before_now_are_ignored(self):
        peak, when = _lookahead_weighted_peak(
            ((-1.0, 10.0), (0.0, 10.0)), 240.0, lambda v: v
        )
        assert peak == 0.0
        assert when is None

    def test_empty_and_none_series_do_nothing(self):
        assert _lookahead_weighted_peak(None, 240.0, lambda v: v) == (0.0, None)
        assert _lookahead_weighted_peak((), 240.0, lambda v: v) == (0.0, None)

    def test_non_positive_lead_does_nothing(self):
        assert _lookahead_weighted_peak(((1.0, 5.0),), 0.0, lambda v: v) == (0.0, None)
        assert _lookahead_weighted_peak(((1.0, 5.0),), -60.0, lambda v: v) == (0.0, None)

    def test_reports_the_peak_not_the_last_entry(self):
        peak, when = _lookahead_weighted_peak(
            ((1.0, 4.0), (2.0, 1.0)), 240.0, lambda v: v
        )
        assert peak == pytest.approx(3.0)
        assert when == 1.0


class TestWeatherPreRamp:
    def test_a_drop_inside_the_window_ramps(self):
        result = compute(
            make_inputs(
                outdoor_forecast=temp_forecast(0.0, -4.0),
                rise_minutes=120.0,
            ),
            lookahead_params(),
        )
        # 4 degC colder at t=1 h inside a 2 h lead: 4 * (1 - 0.5).
        assert result.outdoor_preramp_c == pytest.approx(-2.0)
        assert result.weather_preramp_c == pytest.approx(-2.0)
        assert result.weather_preramp_in_min == pytest.approx(60.0)

    def test_the_same_drop_beyond_the_rise_time_does_nothing(self):
        result = compute(
            make_inputs(
                outdoor_forecast=temp_forecast(0.0, 0.0, 0.0, 0.0, -4.0),
                rise_minutes=120.0,
            ),
            lookahead_params(),
        )
        assert result.weather_preramp_c == 0.0
        assert not result.weather_preramp_active

    def test_a_forecast_rise_produces_exactly_zero(self):
        result = compute(
            make_inputs(
                outdoor_forecast=temp_forecast(0.0, 6.0),
                rise_minutes=120.0,
            ),
            lookahead_params(),
        )
        assert result.outdoor_preramp_c == 0.0
        assert result.weather_preramp_c == 0.0

    def test_the_ramp_decays_as_the_event_arrives(self):
        far = compute(
            make_inputs(outdoor_forecast=((0.0, 0.0), (1.5, -4.0)), rise_minutes=120.0),
            lookahead_params(),
        )
        near = compute(
            make_inputs(outdoor_forecast=((0.0, 0.0), (0.5, -4.0)), rise_minutes=120.0),
            lookahead_params(),
        )
        arrived = compute(
            make_inputs(outdoor_forecast=((0.0, -4.0), (1.0, -4.0)), rise_minutes=120.0),
            lookahead_params(),
        )
        assert near.weather_preramp_c < far.weather_preramp_c < 0.0
        # Once the drop IS the current forecast value it is the steady-state
        # raw reading's problem, not the lookahead's.
        assert arrived.weather_preramp_c == 0.0

    def test_a_constant_forecast_bias_produces_exactly_zero(self):
        """The regression that matters most: a forecast running a constant
        offset below the wall sensor must not produce a permanent ramp."""
        for bias in (-5.0, 0.0, 5.0):
            result = compute(
                make_inputs(
                    raw_outdoor_temp_c=3.0,
                    outdoor_forecast=temp_forecast(*(bias for _ in range(4))),
                    rise_minutes=180.0,
                ),
                lookahead_params(),
            )
            assert result.weather_preramp_c == 0.0

    def test_the_ordinary_evening_cool_down_does_not_ramp(self):
        """Tomorrow's forecast drops the same 4 degC over the same hours, so
        today's drop is the daily cycle, not a weather change."""
        day = [8.0, 4.0] + [6.0] * 22
        result = compute(
            make_inputs(outdoor_forecast=temp_forecast(*day, 8.0, 4.0, 6.0), rise_minutes=120.0),
            lookahead_params(),
        )
        assert result.outdoor_preramp_c == 0.0
        assert not result.weather_preramp_active

    def test_a_front_on_top_of_the_daily_cycle_ramps_the_excess(self):
        # Today drops 4 degC, tomorrow's same hours only 2: 2 degC is weather.
        day = [8.0, 4.0] + [6.0] * 22
        result = compute(
            make_inputs(outdoor_forecast=temp_forecast(*day, 8.0, 6.0, 6.0), rise_minutes=120.0),
            lookahead_params(),
        )
        assert result.outdoor_preramp_c == pytest.approx(-1.0)

    def test_tomorrow_warming_over_the_same_hours_does_not_add_to_the_drop(self):
        day = [8.0, 4.0] + [6.0] * 22
        result = compute(
            make_inputs(outdoor_forecast=temp_forecast(*day, 8.0, 12.0, 6.0), rise_minutes=120.0),
            lookahead_params(),
        )
        assert result.outdoor_preramp_c == pytest.approx(-2.0)

    def test_wind_is_not_discounted_by_tomorrow(self):
        wind = [0.0, 10.0] + [0.0] * 22 + [0.0, 10.0, 0.0]
        result = compute(
            make_inputs(wind_forecast_ms=temp_forecast(*wind), rise_minutes=120.0),
            lookahead_params(),
        )
        assert result.wind_preramp_c < 0.0

    def test_rising_wind_ramps_at_the_existing_gain(self):
        result = compute(
            make_inputs(
                wind_forecast_ms=((0.0, 0.0), (1.0, 10.0)),
                rise_minutes=120.0,
            ),
            lookahead_params(enable_wind_input=True),
        )
        assert result.wind_preramp_c == pytest.approx(
            -WIND_GAIN_C_PER_MS * (10.0 - WIND_DEADBAND_MS) * 0.5
        )

    def test_the_sun_going_in_does_not_pre_ramp(self):
        # Losing sun is handled reactively (sun_adjustment_c recomputes every
        # cycle) — it no longer feeds this bucket at all.
        result = compute(
            make_inputs(
                solar_forecast=((0.0, 1.0), (1.0, 0.0)),
                rise_minutes=120.0,
            ),
            lookahead_params(enable_solar_input=True),
        )
        assert result.weather_preramp_c == 0.0

    def test_the_ramp_reaches_the_published_value(self):
        without = compute(make_inputs(), make_params())
        with_ramp = compute(
            make_inputs(outdoor_forecast=temp_forecast(0.0, -4.0), rise_minutes=120.0),
            lookahead_params(),
        )
        assert with_ramp.compensated_outdoor_temp_c == pytest.approx(
            without.compensated_outdoor_temp_c - 2.0
        )


class TestPreRampBudget:
    def _both(self, **params):
        return compute(
            make_inputs(
                outdoor_forecast=((0.0, 0.0), (0.1, -8.0)),
                wind_forecast_ms=((0.0, 0.0), (0.1, 20.0)),
                rise_minutes=120.0,
            ),
            lookahead_params(enable_wind_input=True, **params),
        )

    def test_two_simultaneous_ramps_clamp_to_the_shared_budget(self):
        result = self._both()
        assert result.weather_preramp_c == pytest.approx(-WEATHER_PRERAMP_MAX_C)

    def test_components_are_still_reported_unclamped(self):
        result = self._both()
        raw_sum = result.outdoor_preramp_c + result.wind_preramp_c
        assert raw_sum < -WEATHER_PRERAMP_MAX_C
        assert result.outdoor_preramp_c < 0.0
        assert result.wind_preramp_c < 0.0


class TestPreRampGating:
    def _inputs(self, **overrides):
        defaults = dict(
            outdoor_forecast=temp_forecast(0.0, -4.0),
            wind_forecast_ms=((0.0, 0.0), (1.0, 10.0)),
            solar_forecast=((0.0, 0.0), (1.0, 1.0)),
            rise_minutes=120.0,
            fall_minutes=120.0,
        )
        defaults.update(overrides)
        return make_inputs(**defaults)

    def test_lookahead_off_is_bit_identical_to_no_forecast_at_all(self):
        off = compute(self._inputs(), make_params())
        bare = compute(make_inputs(rise_minutes=120.0, fall_minutes=120.0), make_params())
        assert off.weather_preramp_c == 0.0
        assert off.outdoor_preramp_c == 0.0
        assert off.wind_preramp_c == 0.0
        assert off.weather_preramp_in_min is None
        assert off.sun_precool_c == 0.0
        assert off.sun_precool_in_min is None
        assert off.compensated_outdoor_temp_c == pytest.approx(
            bare.compensated_outdoor_temp_c
        )

    def test_wind_off_contributes_exactly_zero(self):
        result = compute(
            self._inputs(outdoor_forecast=None, solar_forecast=None),
            lookahead_params(enable_wind_input=False),
        )
        assert result.wind_preramp_c == 0.0
        assert result.weather_preramp_c == 0.0

    def test_solar_off_contributes_exactly_zero(self):
        result = compute(
            self._inputs(outdoor_forecast=None, wind_forecast_ms=None),
            lookahead_params(enable_solar_input=False),
        )
        assert result.sun_precool_c == 0.0

    def test_missing_series_ramps_nothing(self):
        result = compute(
            make_inputs(rise_minutes=120.0, fall_minutes=120.0),
            lookahead_params(enable_wind_input=True, enable_solar_input=True),
        )
        assert result.weather_preramp_c == 0.0
        assert result.sun_precool_c == 0.0

    def test_hard_limit_short_circuits_on_raw_and_zeroes_the_ramp(self):
        result = compute(
            self._inputs(raw_outdoor_temp_c=22.0),
            lookahead_params(),
        )
        assert result.heating_hard_limit_engaged
        assert result.weather_preramp_c == 0.0
        assert result.outdoor_preramp_c == 0.0
        assert result.sun_precool_c == 0.0


class TestPreRampFreezesLearner:
    def test_flag_set_above_eps(self):
        result = compute(
            make_inputs(outdoor_forecast=temp_forecast(0.0, -4.0), rise_minutes=120.0),
            lookahead_params(),
        )
        assert abs(result.weather_preramp_c) > WEATHER_PRERAMP_EPS_C
        assert result.weather_preramp_active
        assert "pre-ramp" in result.reason

    def test_flag_clear_below_eps(self):
        result = compute(
            make_inputs(
                outdoor_forecast=temp_forecast(0.0, -0.2),
                rise_minutes=120.0,
            ),
            lookahead_params(),
        )
        assert 0.0 < abs(result.weather_preramp_c) <= WEATHER_PRERAMP_EPS_C
        assert not result.weather_preramp_active
        assert "pre-ramp" not in result.reason


# --- Sun pre-cool -------------------------------------------------------


class TestSunPreCool:
    def test_a_rise_inside_the_window_precools(self):
        result = compute(
            make_inputs(
                solar_forecast=((0.0, 0.0), (1.0, 0.5)),
                fall_minutes=120.0,
            ),
            lookahead_params(enable_solar_input=True),
        )
        # Half sun-equivalent at t=1 h inside a 2 h fall window:
        # SOLAR_GAIN_C * 0.5 * (1 - 0.5).
        assert result.sun_precool_c == pytest.approx(SOLAR_GAIN_C * 0.25)
        assert result.sun_precool_in_min == pytest.approx(60.0)

    def test_the_same_rise_beyond_the_fall_time_does_nothing(self):
        result = compute(
            make_inputs(
                solar_forecast=temp_forecast(0.0, 0.0, 0.0, 0.0, 1.0),
                fall_minutes=120.0,
            ),
            lookahead_params(enable_solar_input=True),
        )
        assert result.sun_precool_c == 0.0
        assert not result.sun_precool_active

    def test_a_forecast_drop_produces_exactly_zero(self):
        # Losing sun is the reactive term's job now, not this one's.
        result = compute(
            make_inputs(
                solar_forecast=((0.0, 1.0), (1.0, 0.0)),
                fall_minutes=120.0,
            ),
            lookahead_params(enable_solar_input=True),
        )
        assert result.sun_precool_c == 0.0

    def test_the_precool_decays_as_the_event_arrives(self):
        far = compute(
            make_inputs(solar_forecast=((0.0, 0.0), (1.5, 1.0)), fall_minutes=120.0),
            lookahead_params(enable_solar_input=True),
        )
        near = compute(
            make_inputs(solar_forecast=((0.0, 0.0), (0.5, 1.0)), fall_minutes=120.0),
            lookahead_params(enable_solar_input=True),
        )
        arrived = compute(
            make_inputs(solar_forecast=((0.0, 1.0), (1.0, 1.0)), fall_minutes=120.0),
            lookahead_params(enable_solar_input=True),
        )
        assert near.sun_precool_c > far.sun_precool_c > 0.0
        # Once the rise IS the current forecast value it is the reactive
        # term's problem, not the lookahead's.
        assert arrived.sun_precool_c == 0.0

    def test_a_constant_forecast_bias_produces_exactly_zero(self):
        for bias in (0.0, 0.5, 1.0):
            result = compute(
                make_inputs(
                    solar_forecast=temp_forecast(*(bias for _ in range(4))),
                    fall_minutes=180.0,
                ),
                lookahead_params(enable_solar_input=True),
            )
            assert result.sun_precool_c == 0.0

    def test_the_precool_reaches_the_published_value(self):
        without = compute(make_inputs(), make_params())
        with_precool = compute(
            make_inputs(solar_forecast=((0.0, 0.0), (1.0, 0.5)), fall_minutes=120.0),
            lookahead_params(enable_solar_input=True),
        )
        assert with_precool.compensated_outdoor_temp_c == pytest.approx(
            without.compensated_outdoor_temp_c + SOLAR_GAIN_C * 0.25
        )

    def test_precool_clamps_to_its_own_budget(self):
        result = compute(
            make_inputs(
                solar_forecast=((0.0, 0.0), (0.01, 10.0)),
                fall_minutes=120.0,
            ),
            lookahead_params(enable_solar_input=True),
        )
        assert result.sun_precool_c == pytest.approx(SOLAR_PRECOOL_MAX_C)

    def test_lookahead_off_contributes_exactly_zero(self):
        result = compute(
            make_inputs(solar_forecast=((0.0, 0.0), (1.0, 1.0)), fall_minutes=120.0),
            make_params(enable_solar_input=True),
        )
        assert result.sun_precool_c == 0.0
        assert result.sun_precool_in_min is None

    def test_indoor_deficit_is_netted_off_the_precool(self):
        # Unnetted pre-cool is SOLAR_GAIN_C * 0.25 = 1.75; 1 degC of room
        # at spoof_per_indoor_c=1.0 absorbs 1.0 of it.
        result = compute(
            make_inputs(
                indoor_temp_c=20.0,
                solar_forecast=((0.0, 0.0), (1.0, 0.5)),
                fall_minutes=120.0,
            ),
            lookahead_params(enable_solar_input=True),
        )
        assert result.sun_precool_c == pytest.approx(SOLAR_GAIN_C * 0.25 - 1.0)

    def test_a_large_deficit_cancels_the_precool_and_unfreezes(self):
        result = compute(
            make_inputs(
                indoor_temp_c=17.0,
                solar_forecast=((0.0, 0.0), (1.0, 0.5)),
                fall_minutes=120.0,
            ),
            lookahead_params(enable_solar_input=True),
        )
        assert result.sun_precool_c == 0.0
        assert not result.sun_precool_active

    def test_indoor_above_target_adds_to_the_precool(self):
        result = compute(
            make_inputs(
                indoor_temp_c=23.0,
                solar_forecast=((0.0, 0.0), (1.0, 0.5)),
                fall_minutes=120.0,
            ),
            lookahead_params(enable_solar_input=True),
        )
        # 21.0 target, 23.0 indoor: the 2 degC excess is added on top.
        assert result.sun_precool_c == pytest.approx(SOLAR_GAIN_C * 0.25 + 2.0)

    def test_indoor_above_target_adds_nothing_without_coming_sun(self):
        result = compute(
            make_inputs(
                indoor_temp_c=23.0,
                solar_forecast=((0.0, 0.0), (1.0, 0.0)),
                fall_minutes=120.0,
            ),
            lookahead_params(enable_solar_input=True),
        )
        assert result.sun_precool_c == 0.0


class TestSunPreCoolFreezesLearner:
    def test_flag_set_above_eps(self):
        result = compute(
            make_inputs(solar_forecast=((0.0, 0.0), (1.0, 1.0)), fall_minutes=120.0),
            lookahead_params(enable_solar_input=True),
        )
        assert abs(result.sun_precool_c) > WEATHER_PRERAMP_EPS_C
        assert result.sun_precool_active
        assert "pre-cool" in result.reason

    def test_flag_clear_below_eps(self):
        result = compute(
            make_inputs(solar_forecast=((0.0, 0.0), (1.0, 0.03)), fall_minutes=120.0),
            lookahead_params(enable_solar_input=True),
        )
        assert 0.0 < abs(result.sun_precool_c) <= WEATHER_PRERAMP_EPS_C
        assert not result.sun_precool_active
        assert "pre-cool" not in result.reason


class TestSunPreCoolHold:
    def test_hold_keeps_the_precool_up_when_the_forecast_fades(self):
        held = compute(
            make_inputs(
                solar_forecast=((0.0, 0.4), (1.0, 0.4)),
                fall_minutes=120.0,
                sun_precool_hold_c=1.5,
            ),
            lookahead_params(enable_solar_input=True),
        )
        assert held.sun_precool_c == pytest.approx(1.5)
        assert held.sun_precool_active

    def test_hold_is_capped(self):
        result = compute(
            make_inputs(sun_precool_hold_c=99.0, solar_forecast=((0.0, 0.0),)),
            lookahead_params(enable_solar_input=True),
        )
        assert result.sun_precool_c == SOLAR_PRECOOL_MAX_C

    def test_hold_ignored_without_solar_input(self):
        result = compute(
            make_inputs(sun_precool_hold_c=1.5),
            lookahead_params(enable_solar_input=False),
        )
        assert result.sun_precool_c == 0.0


class TestWeatherForecastInterpolation:
    def test_hourly_cold_front_inside_short_window_is_not_missed(self):
        result = compute(
            make_inputs(outdoor_forecast=((0.0, 0.0), (1.0, -4.0)), rise_minutes=45.0),
            lookahead_params(),
        )
        # A linear 4 C/h drop, weighted by (1-t/0.75), peaks halfway
        # through the response window: 4 * 0.375 * 0.5 = 0.75 C.
        assert result.outdoor_preramp_c == pytest.approx(-0.75)
        assert result.weather_preramp_in_min == pytest.approx(22.5)
        assert result.weather_lookahead_reason == "active"

    def test_reference_is_interpolated_now_not_the_previous_hour(self):
        result = compute(
            make_inputs(
                outdoor_forecast=((-0.5, 0.0), (0.5, -4.0), (1.5, -8.0)),
                rise_minutes=45.0,
            ),
            lookahead_params(),
        )
        # Same slope as the previous case, with now halfway between knots.
        assert result.outdoor_preramp_c == pytest.approx(-0.75)

    def test_forecast_bias_cancels_after_interpolation(self):
        values = []
        for bias in (-5.0, 0.0, 5.0):
            result = compute(
                make_inputs(
                    outdoor_forecast=((-0.5, bias), (0.5, bias - 4), (1.5, bias - 8)),
                    rise_minutes=45.0,
                ),
                lookahead_params(),
            )
            values.append(result.outdoor_preramp_c)
        assert values == pytest.approx([-0.75] * 3)

    def test_daily_cycle_is_compared_from_interpolated_now(self):
        series = ((-0.5, 0.0), (0.5, -4.0), (1.5, -8.0),
                  (23.5, 0.0), (24.5, -4.0), (25.5, -8.0))
        result = compute(
            make_inputs(outdoor_forecast=series, rise_minutes=45.0), lookahead_params(),
        )
        assert result.outdoor_preramp_c == 0.0
        assert result.weather_lookahead_reason == "daily_cycle_suppressed"

    def test_does_not_extrapolate_beyond_forecast_end(self):
        series = heuristic._interpolated_weather_series(((0.0, 0.0), (0.25, -2.0)), 45)
        assert series[0] == (0.0, 0.0)
        assert series[-1] == (0.25, -2.0)

    def test_wind_between_hourly_knots_also_reaches_short_window(self):
        result = compute(
            make_inputs(wind_forecast_ms=((0.0, 0.0), (1.0, 10.0)), rise_minutes=45),
            lookahead_params(enable_wind_input=True),
        )
        assert result.wind_preramp_c < 0.0

    def test_solar_between_hourly_knots_reaches_short_window(self):
        result = compute(
            make_inputs(solar_forecast=((0.0, 0.0), (1.0, 1.0)), fall_minutes=45),
            lookahead_params(enable_solar_input=True),
        )
        assert result.sun_precool_c > 0.0

    def test_price_lookahead_keeps_discrete_tariff_steps(self):
        magnitude, when = heuristic._lookahead_response(
            ((0.0, 1.0), (1.0, 5.0)), 2.0, 5.0, 1.0, 45.0,
        )
        assert magnitude == 0.0
        assert when is None


class TestWeatherLookaheadDiagnostics:
    @pytest.mark.parametrize(("series", "status"), [
        (None, "missing"),
        (((0.25, -2.0), (1.25, -4.0)), "missing_current_reference"),
        (((-1.0, 2.0), (0.0, 0.0)), "missing_future_coverage"),
    ])
    def test_missing_coverage_is_reported_without_extrapolating(self, series, status):
        result = compute(
            make_inputs(outdoor_forecast=series, rise_minutes=45), lookahead_params(),
        )
        assert result.outdoor_forecast_status == status
        assert result.weather_lookahead_reason == "forecast_unavailable"
        assert result.weather_preramp_c == 0.0
        assert result.weather_lookahead_minutes == 45

    def test_small_correction_is_distinguished_from_no_demand(self):
        result = compute(
            make_inputs(outdoor_forecast=((0.0, 0.0), (1.0, -0.4)), rise_minutes=45),
            lookahead_params(),
        )
        assert result.weather_lookahead_reason == "below_activation_threshold"
        assert result.weather_preramp_c < 0.0
        assert not result.weather_preramp_active

    def test_flat_forecast_reports_no_increasing_demand(self):
        result = compute(
            make_inputs(outdoor_forecast=((0.0, 1.0), (1.0, 1.0))), lookahead_params(),
        )
        assert result.weather_lookahead_reason == "no_increasing_heat_demand"
        assert result.outdoor_forecast_status == "available"

    def test_disabled_and_zero_response_window_have_distinct_reasons(self):
        assert compute(make_inputs(), make_params()).weather_lookahead_reason == "disabled"
        result = compute(make_inputs(rise_minutes=0.0), lookahead_params())
        assert result.weather_lookahead_reason == "no_response_window"

    def test_partial_outdoor_failure_does_not_hide_working_wind_forecast(self):
        result = compute(
            make_inputs(wind_forecast_ms=((0.0, 0.0), (1.0, 20.0)), rise_minutes=45),
            lookahead_params(enable_wind_input=True),
        )
        assert result.outdoor_forecast_status == "missing"
        assert result.wind_forecast_status == "available"
        assert result.weather_lookahead_reason == "active"

    def test_output_override_does_not_claim_weather_is_acting(self):
        result = compute(make_inputs(raw_outdoor_temp_c=22.0), lookahead_params())
        assert result.weather_lookahead_reason == "output_override"
        assert result.outdoor_forecast_status == "not_evaluated"


class TestSolarLookaheadDiagnostics:
    def test_disabled_inputs_are_not_reported_as_missing(self):
        result = compute(make_inputs(), make_params())
        assert result.outdoor_forecast_status == "disabled"
        assert result.wind_forecast_status == "disabled"
        assert result.solar_forecast_status == "disabled"
        assert result.sun_precool_reason == "disabled"

    @pytest.mark.parametrize("field", ["wind_forecast_ms", "solar_forecast"])
    def test_future_only_forecasts_are_reported(self, field):
        result = compute(
            make_inputs(**{field: ((0.25, 0.0), (1.25, 10.0))}),
            lookahead_params(enable_wind_input=True, enable_solar_input=True),
        )
        status = (result.wind_forecast_status if field == "wind_forecast_ms"
                  else result.solar_forecast_status)
        assert status == "missing_current_reference"
        assert result.wind_preramp_c == 0.0
        assert result.sun_precool_c == 0.0

    @pytest.mark.parametrize(("forecast", "reason"), [
        (None, "forecast_unavailable"),
        (((0.0, 0.0), (1.0, 0.0)), "no_increasing_solar_gain"),
        (((0.0, 0.0), (1.0, 0.01)), "below_activation_threshold"),
        (((0.0, 0.0), (1.0, 1.0)), "active"),
    ])
    def test_solar_reasons(self, forecast, reason):
        result = compute(
            make_inputs(solar_forecast=forecast, fall_minutes=45),
            lookahead_params(enable_solar_input=True),
        )
        assert result.sun_precool_reason == reason
        assert result.sun_precool_lookahead_minutes == 45

    def test_indoor_deficit_explains_cancelled_precool(self):
        result = compute(
            make_inputs(indoor_temp_c=15.0, solar_forecast=((0.0, 0.0), (1.0, 1.0))),
            lookahead_params(enable_solar_input=True),
        )
        assert result.sun_precool_c == 0.0
        assert result.sun_precool_reason == "indoor_deficit"

    def test_hold_is_reported_even_without_a_forecast(self):
        result = compute(
            make_inputs(sun_precool_hold_c=1.0), lookahead_params(enable_solar_input=True),
        )
        assert result.sun_precool_c == 1.0
        assert result.sun_precool_reason == "held"
        assert result.solar_forecast_status == "missing"


def test_partial_tomorrow_coverage_does_not_extrapolate_daily_cycle():
    result = compute(
        make_inputs(
            outdoor_forecast=((0.0, 0.0), (1.0, -4.0), (24.0, 0.0), (24.5, -2.0)),
            rise_minutes=45,
        ),
        lookahead_params(),
    )
    # Tomorrow covers only the first half-hour. That part cancels; the
    # uncovered part retains the existing full-drop fallback, without inventing
    # tomorrow's temperatures or exceeding the unfiltered correction.
    assert -0.75 <= result.weather_preramp_c < 0.0

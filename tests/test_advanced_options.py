"""Tests for configurable max_authority_c and the set_advanced_options action."""

from __future__ import annotations

import ast
import asyncio
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import json
import math
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

sys.path.insert(0, str(Path(__file__).parent))
from loader import load  # noqa: E402

const = load("const")
learner = load("learner")


class ValidationError(Exception):
    def __init__(self, *args, translation_key: str | None = None, **kwargs):
        super().__init__(translation_key or "validation error")
        self.translation_key = translation_key


# ---------------------------------------------------------------------------
# Pure learner tests
# ---------------------------------------------------------------------------


def test_authority_ramp_keeps_constant_rate_when_widened():
    # Day 1..3 rate must be identical whether max_authority_c is 5 or 12.
    for samples in (0, 96, 144, 288):
        assert learner.authority_for(samples, 12.0) == pytest.approx(
            learner.authority_for(samples, 5.0)
        )
    # Past 288 samples, default stays at 5.0 while widened keeps climbing.
    assert learner.authority_for(500, 5.0) == pytest.approx(5.0)
    assert 5.0 < learner.authority_for(500, 12.0) < 12.0
    # Eventually reaches the configured cap.
    assert learner.authority_for(1000, 12.0) == pytest.approx(12.0)


def test_widen_unlearned_ceilings_preserves_learned_limits():
    state = learner.initial_state()
    # Pretend bin 2 learned a genuine pump capacity ceiling of 3.2 °C.
    bins = list(state.bins)
    bins[2] = replace(bins[2], ceiling_c=3.2, useful_offset_c=2.7)
    state = replace(state, bins=tuple(bins))

    widened = learner.widen_unlearned_ceilings(state, 5.0, 10.0)
    assert widened.bins[2].ceiling_c == pytest.approx(3.2)
    assert widened.bins[0].ceiling_c == pytest.approx(10.0)
    assert widened.bins[5].ceiling_c == pytest.approx(10.0)

    # Narrowing clamps every bin back to the new cap.
    narrowed = learner.widen_unlearned_ceilings(widened, 10.0, 5.0)
    assert narrowed.bins[2].ceiling_c == pytest.approx(3.2)
    assert narrowed.bins[0].ceiling_c == pytest.approx(5.0)


def test_step_and_forecast_reach_beyond_5c_when_widened():
    state = replace(learner.initial_state(12.0), total_samples=1000)
    now_s = 1000.0
    for _ in range(120):
        now_s += 900.0
        state, res = learner.step(
            state,
            learner.LearnerInputs(
                now_s=now_s,
                dt_hours=0.25,
                indoor_temp_c=19.0,
                indoor_data_available=True,
                target_c=21.0,
                outdoor_temp_c=0.0,
                heating_hard_limit_engaged=False,
                is_active=True,
                price_braking=False,
                rise_hours=2.0,
                max_authority_c=12.0,
            ),
        )
    assert res.authority_c == pytest.approx(12.0)
    assert res.hold_offset_c < -5.5
    assert res.offset_c < -5.5
    assert learner.forecast_hold_offset(state, 0.0, 12.0) < -5.5
    # With default 5.0 cap, forecast clamps back to -5.0.
    assert learner.forecast_hold_offset(state, 0.0, 5.0) == pytest.approx(-5.0)


def test_reset_bin_uses_configured_max_authority():
    state = learner.initial_state(10.0)
    reset = learner.reset_bin(state, 3, 10.0)
    assert reset.bins[3].ceiling_c == pytest.approx(10.0)


# ---------------------------------------------------------------------------
# Coordinator & curve-limit notification tests (AST-extracted)
# ---------------------------------------------------------------------------


@pytest.fixture
def coordinator_harness():
    path = Path(__file__).parent.parent / "custom_components/truetemp/coordinator.py"
    tree = ast.parse(path.read_text(encoding="utf-8"))
    coord_cls = next(
        node
        for node in tree.body
        if isinstance(node, ast.ClassDef) and node.name == "TrueTempCoordinator"
    )
    names = {
        "max_authority_c",
        "async_set_advanced_options",
        "_sync_curve_limit_notification",
        "_curve_limit_notification_id",
    }
    clock = [datetime(2026, 12, 20, 12, 0, tzinfo=timezone.utc)]
    notifications = SimpleNamespace(async_create=Mock(), async_dismiss=Mock())

    def _entry_value(entry, key, default):
        if key in entry.options:
            return entry.options[key]
        return entry.data.get(key, default)

    namespace = dict(
        math=math,
        time=SimpleNamespace(monotonic=lambda: 1000.0),
        dt_util=SimpleNamespace(utcnow=lambda: clock[0]),
        timedelta=timedelta,
        persistent_notification=notifications,
        _entry_value=_entry_value,
        DOMAIN=const.DOMAIN,
        CONF_MAX_AUTHORITY_C=const.CONF_MAX_AUTHORITY_C,
        DEFAULT_MAX_AUTHORITY_C=const.DEFAULT_MAX_AUTHORITY_C,
        MIN_CONFIGURABLE_AUTHORITY_C=const.MIN_CONFIGURABLE_AUTHORITY_C,
        MAX_CONFIGURABLE_AUTHORITY_C=const.MAX_CONFIGURABLE_AUTHORITY_C,
        DATA_LIVE_OPTIONS_SKIP_RELOAD=const.DATA_LIVE_OPTIONS_SKIP_RELOAD,
        OUTPUT_MODE_OUTDOOR_SPOOF=const.OUTPUT_MODE_OUTDOOR_SPOOF,
        UPDATE_INTERVAL_MINUTES=const.UPDATE_INTERVAL_MINUTES,
        CURVE_LIMIT_MARGIN_C=const.CURVE_LIMIT_MARGIN_C,
        CURVE_LIMIT_ERROR_C=const.CURVE_LIMIT_ERROR_C,
        CURVE_LIMIT_NOTIFY_HOURS=const.CURVE_LIMIT_NOTIFY_HOURS,
        CURVE_LIMIT_TITLE=const.CURVE_LIMIT_TITLE,
        CURVE_LIMIT_MESSAGE_MAX=const.CURVE_LIMIT_MESSAGE_MAX,
        CURVE_LIMIT_MESSAGE_MIN=const.CURVE_LIMIT_MESSAGE_MIN,
        learner_widen_unlearned_ceilings=learner.widen_unlearned_ceilings,
    )
    body = ast.parse("from __future__ import annotations").body + [
        node for node in coord_cls.body if getattr(node, "name", None) in names
    ]
    exec(compile(ast.Module(body=body, type_ignores=[]), str(path), "exec"), namespace)

    entry = SimpleNamespace(entry_id="entry-1", data={}, options={})

    def _update_entry(target_entry, *, options):
        changed = target_entry.options != options
        target_entry.options = dict(options)
        return changed

    class DummyCoord:
        pass

    for name in names:
        setattr(DummyCoord, name, namespace[name])

    coord = DummyCoord()
    coord.entry = entry
    coord.output_mode = const.OUTPUT_MODE_OUTDOOR_SPOOF
    coord.is_active = True
    coord._effective_target_c = 21.0
    coord.learner_state = learner.initial_state()
    coord.excess_heat_state = SimpleNamespace(learning_frozen=lambda _: False)
    coord.heating_pause = SimpleNamespace(learning_frozen=lambda _: False)
    coord._curve_limit_side = None
    coord._curve_limit_since = None
    coord._curve_limit_notified = False
    coord._curve_limit_last_check = None
    coord._store = SimpleNamespace(async_save=AsyncMock())
    coord._state_payload = lambda *, learner_state: {"learner": learner_state}
    coord.async_request_refresh = AsyncMock()
    coord.hass = SimpleNamespace(
        data={},
        config_entries=SimpleNamespace(async_update_entry=Mock(side_effect=_update_entry)),
    )
    return coord, clock, notifications


def test_max_authority_property_respects_output_mode(coordinator_harness):
    coord, _, _ = coordinator_harness
    assert coord.max_authority_c == pytest.approx(5.0)
    coord.entry.options[const.CONF_MAX_AUTHORITY_C] = 10.0
    assert coord.max_authority_c == pytest.approx(10.0)

    # Non-spoof output modes always stay capped at 5.0 °C.
    coord.output_mode = const.OUTPUT_MODE_HEAT_CURVE_OFFSET
    assert coord.max_authority_c == pytest.approx(5.0)
    coord.output_mode = const.OUTPUT_MODE_INDOOR_CLIMATE
    assert coord.max_authority_c == pytest.approx(5.0)

    # Clamps extreme or malformed values.
    coord.output_mode = const.OUTPUT_MODE_OUTDOOR_SPOOF
    coord.entry.options[const.CONF_MAX_AUTHORITY_C] = 99.0
    assert coord.max_authority_c == pytest.approx(12.0)
    coord.entry.options[const.CONF_MAX_AUTHORITY_C] = "bad"
    assert coord.max_authority_c == pytest.approx(5.0)


def test_async_set_advanced_options_persists_widens_and_resets(coordinator_harness):
    coord, _, _ = coordinator_harness
    # Give bin 1 a genuinely learned 3.0 °C capacity ceiling.
    bins = list(coord.learner_state.bins)
    bins[1] = replace(bins[1], ceiling_c=3.0)
    coord.learner_state = replace(coord.learner_state, bins=tuple(bins))

    asyncio.run(coord.async_set_advanced_options(max_authority_c=10.0))

    assert coord.entry.options[const.CONF_MAX_AUTHORITY_C] == pytest.approx(10.0)
    assert coord.learner_state.bins[0].ceiling_c == pytest.approx(10.0)
    assert coord.learner_state.bins[1].ceiling_c == pytest.approx(3.0)
    assert coord._store.async_save.await_count == 1
    assert "entry-1" in coord.hass.data[const.DATA_LIVE_OPTIONS_SKIP_RELOAD]
    assert coord.async_request_refresh.await_count == 1

    asyncio.run(coord.async_set_advanced_options(reset_to_defaults=True))
    assert const.CONF_MAX_AUTHORITY_C not in coord.entry.options
    assert coord.learner_state.bins[0].ceiling_c == pytest.approx(5.0)
    assert coord.learner_state.bins[1].ceiling_c == pytest.approx(3.0)


def test_curve_limit_notification_uses_configured_max_authority(coordinator_harness):
    coord, clock, notifications = coordinator_harness
    coord.entry.options[const.CONF_MAX_AUTHORITY_C] = 10.0

    # At -5.0 °C with cap=10.0, we are NOT at full range -> no notification.
    res_mid = SimpleNamespace(authority_c=10.0, offset_c=-5.0)
    coord._sync_curve_limit_notification(res_mid, 20.0, True)
    assert coord._curve_limit_side is None

    # Pinned at -10.0 °C for CURVE_LIMIT_NOTIFY_HOURS -> notifies.
    res_full = SimpleNamespace(authority_c=10.0, offset_c=-10.0)
    coord._sync_curve_limit_notification(res_full, 20.0, True)
    assert coord._curve_limit_side == "max"
    for _ in range(const.CURVE_LIMIT_NOTIFY_HOURS * 4):
        clock[0] += timedelta(minutes=const.UPDATE_INTERVAL_MINUTES)
        coord._sync_curve_limit_notification(res_full, 20.0, True)
    assert notifications.async_create.call_count == 1


# ---------------------------------------------------------------------------
# Service handler & translations tests
# ---------------------------------------------------------------------------


def _load_service_handler():
    path = Path(__file__).parent.parent / "custom_components/truetemp/services.py"
    tree = ast.parse(path.read_text(encoding="utf-8"))
    fn = next(
        node
        for node in tree.body
        if isinstance(node, ast.AsyncFunctionDef)
        and node.name == "_async_handle_set_advanced_options"
    )
    loaded_state = object()
    namespace = dict(
        ConfigEntryState=SimpleNamespace(LOADED=loaded_state),
        ServiceValidationError=ValidationError,
        DOMAIN=const.DOMAIN,
        DEFAULT_MAX_AUTHORITY_C=const.DEFAULT_MAX_AUTHORITY_C,
        OUTPUT_MODE_OUTDOOR_SPOOF=const.OUTPUT_MODE_OUTDOOR_SPOOF,
        _resolve_entry=lambda hass, cid: hass.entries[cid],
    )
    body = ast.parse("from __future__ import annotations").body + [fn]
    exec(compile(ast.Module(body=body, type_ignores=[]), str(path), "exec"), namespace)
    return namespace["_async_handle_set_advanced_options"], loaded_state


def test_set_advanced_options_service_validation():
    handler, loaded = _load_service_handler()
    runtime = SimpleNamespace(
        output_mode=const.OUTPUT_MODE_OUTDOOR_SPOOF,
        async_set_advanced_options=AsyncMock(),
    )
    entry = SimpleNamespace(state=loaded, runtime_data=runtime)
    hass = SimpleNamespace(entries={"e1": entry})

    # Empty call rejected.
    with pytest.raises(ValidationError) as err:
        asyncio.run(handler(SimpleNamespace(hass=hass, data={"config_entry_id": "e1"})))
    assert err.value.translation_key == "service_advanced_options_empty"

    # Non-spoof output mode rejects >5.0 °C.
    runtime.output_mode = const.OUTPUT_MODE_INDOOR_CLIMATE
    with pytest.raises(ValidationError) as err:
        asyncio.run(
            handler(
                SimpleNamespace(
                    hass=hass, data={"config_entry_id": "e1", "max_authority_c": 8.0}
                )
            )
        )
    assert err.value.translation_key == "service_max_authority_spoof_only"

    # reset_to_defaults works regardless of output mode.
    asyncio.run(
        handler(
            SimpleNamespace(
                hass=hass, data={"config_entry_id": "e1", "reset_to_defaults": True}
            )
        )
    )
    runtime.async_set_advanced_options.assert_awaited_once_with(
        max_authority_c=None, reset_to_defaults=True
    )

    # Spoof mode accepts widened value.
    runtime.output_mode = const.OUTPUT_MODE_OUTDOOR_SPOOF
    asyncio.run(
        handler(
            SimpleNamespace(
                hass=hass, data={"config_entry_id": "e1", "max_authority_c": 10.0}
            )
        )
    )
    runtime.async_set_advanced_options.assert_awaited_with(
        max_authority_c=10.0, reset_to_defaults=False
    )


@pytest.mark.parametrize("lang", ("en", "sv", "de"))
def test_translations_and_services_yaml_have_advanced_options(lang: str):
    root = Path(__file__).parent.parent / "custom_components/truetemp"
    data = json.loads((root / "translations" / f"{lang}.json").read_text(encoding="utf-8"))
    assert "set_advanced_options" in data["services"]
    assert "max_authority_c" in data["services"]["set_advanced_options"]["fields"]
    assert "reset_to_defaults" in data["services"]["set_advanced_options"]["fields"]
    assert "service_advanced_options_empty" in data["exceptions"]
    assert "service_max_authority_spoof_only" in data["exceptions"]

    yaml_text = (root / "services.yaml").read_text(encoding="utf-8")
    assert "set_advanced_options:" in yaml_text
    assert "max_authority_c:" in yaml_text
    assert "reset_to_defaults:" in yaml_text

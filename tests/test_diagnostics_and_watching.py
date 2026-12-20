"""Tests for watched_entity_ids price gating and diagnostics redaction."""

from __future__ import annotations

import ast
import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).parent))

from loader import load  # noqa: E402

const = load("const")


def _build_watched_coordinator(entry: dict) -> SimpleNamespace:
    path = Path(__file__).parent.parent / "custom_components/truetemp/coordinator.py"
    tree = ast.parse(path.read_text(encoding="utf-8"))
    control = next(
        node for node in tree.body
        if isinstance(node, ast.ClassDef) and node.name == "TrueTempCoordinator"
    )
    wanted = ("watched_entity_ids", "price_enabled")
    methods = [node for node in control.body if getattr(node, "name", None) in wanted]
    namespace = dict(
        _entry_value=lambda e, key, default: e.get(key, default),
        CONF_OUTDOOR_TEMP_SENSOR=const.CONF_OUTDOOR_TEMP_SENSOR,
        CONF_INDOOR_TEMP_SENSOR=const.CONF_INDOOR_TEMP_SENSOR,
        CONF_INDOOR_TEMP_SENSORS_EXTRA=const.CONF_INDOOR_TEMP_SENSORS_EXTRA,
        CONF_NORDPOOL_PRICE_ENTITY=const.CONF_NORDPOOL_PRICE_ENTITY,
        CONF_ENABLE_PRICE_COMPENSATION=const.CONF_ENABLE_PRICE_COMPENSATION,
        DEFAULT_ENABLE_PRICE_COMPENSATION=const.DEFAULT_ENABLE_PRICE_COMPENSATION,
    )
    module = ast.Module(
        body=[ast.ImportFrom(module="__future__", names=[ast.alias(name="annotations")], level=0)]
        + methods,
        type_ignores=[],
    )
    exec(compile(ast.fix_missing_locations(module), str(path), "exec"), namespace)
    price_enabled_prop = namespace["price_enabled"]
    cls = type(
        "_Stub",
        (),
        {
            "price_enabled": price_enabled_prop,
            "watched_entity_ids": namespace["watched_entity_ids"],
        },
    )
    instance = cls()
    instance.entry = entry
    return instance


def test_watched_entity_ids_skips_price_entity_when_price_compensation_disabled():
    coord = _build_watched_coordinator(
        {
            const.CONF_OUTDOOR_TEMP_SENSOR: "sensor.outdoor",
            const.CONF_INDOOR_TEMP_SENSOR: "sensor.indoor",
            const.CONF_INDOOR_TEMP_SENSORS_EXTRA: ["sensor.indoor_2"],
            const.CONF_NORDPOOL_PRICE_ENTITY: "sensor.nordpool",
            const.CONF_ENABLE_PRICE_COMPENSATION: False,
        }
    )
    assert coord.watched_entity_ids() == [
        "sensor.outdoor",
        "sensor.indoor",
        "sensor.indoor_2",
    ]


def test_watched_entity_ids_includes_price_entity_when_price_compensation_enabled():
    coord = _build_watched_coordinator(
        {
            const.CONF_OUTDOOR_TEMP_SENSOR: "sensor.outdoor",
            const.CONF_INDOOR_TEMP_SENSOR: "sensor.indoor",
            const.CONF_NORDPOOL_PRICE_ENTITY: "sensor.nordpool",
            const.CONF_ENABLE_PRICE_COMPENSATION: True,
        }
    )
    assert coord.watched_entity_ids() == [
        "sensor.outdoor",
        "sensor.indoor",
        "sensor.nordpool",
    ]


def test_diagnostics_redact_configured_preserves_none_and_empty():
    path = Path(__file__).parent.parent / "custom_components/truetemp/diagnostics.py"
    tree = ast.parse(path.read_text(encoding="utf-8"))
    to_redact_assign = next(
        node for node in tree.body
        if isinstance(node, ast.Assign)
        and any(isinstance(t, ast.Name) and t.id == "TO_REDACT" for t in node.targets)
    )
    redact_fn = next(
        node for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name == "_redact_configured"
    )

    def fake_async_redact_data(data, to_redact):
        return {
            k: ("**REDACTED**" if k in to_redact else v)
            for k, v in data.items()
        }

    namespace = dict(
        Any=object,
        CONF_OHMONWIFI_HOST=const.CONF_OHMONWIFI_HOST,
        CONF_OUTPUT_NUMBER_ENTITY=const.CONF_OUTPUT_NUMBER_ENTITY,
        CONF_HEAT_CURVE_OFFSET_ENTITY=const.CONF_HEAT_CURVE_OFFSET_ENTITY,
        CONF_INDOOR_CLIMATE_ENTITY=const.CONF_INDOOR_CLIMATE_ENTITY,
        async_redact_data=fake_async_redact_data,
    )
    module = ast.Module(
        body=[
            ast.ImportFrom(module="__future__", names=[ast.alias(name="annotations")], level=0),
            to_redact_assign,
            redact_fn,
        ],
        type_ignores=[],
    )
    exec(compile(ast.fix_missing_locations(module), str(path), "exec"), namespace)
    redact = namespace["_redact_configured"]

    result = redact(
        {
            const.CONF_OHMONWIFI_HOST: "192.168.1.42",
            const.CONF_OUTPUT_NUMBER_ENTITY: None,
            const.CONF_HEAT_CURVE_OFFSET_ENTITY: "",
            const.CONF_INDOOR_CLIMATE_ENTITY: "climate.living_room",
            const.CONF_OUTDOOR_TEMP_SENSOR: "sensor.outdoor",
        }
    )
    assert result == {
        const.CONF_OHMONWIFI_HOST: "**REDACTED**",
        const.CONF_OUTPUT_NUMBER_ENTITY: None,
        const.CONF_HEAT_CURVE_OFFSET_ENTITY: "",
        const.CONF_INDOOR_CLIMATE_ENTITY: "**REDACTED**",
        const.CONF_OUTDOOR_TEMP_SENSOR: "sensor.outdoor",
    }

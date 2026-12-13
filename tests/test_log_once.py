"""Input problems are warned about once per outage, not every cycle."""
from __future__ import annotations

import ast
import logging
from pathlib import Path
from types import SimpleNamespace

import pytest

from .loader import load

ProblemLog = load("log_once").ProblemLog
LOGGER = "truetemp_test_log_once"


@pytest.fixture
def problems():
    return ProblemLog(logging.getLogger(LOGGER))


def _records(caplog, level):
    return [r.getMessage() for r in caplog.records if r.levelno == level]


def test_repeats_go_to_debug_and_recovery_is_logged_once(problems, caplog):
    caplog.set_level(logging.DEBUG, logger=LOGGER)
    for _ in range(3):
        problems.problem("price", "Price entity %s is unavailable", "sensor.p")
    assert _records(caplog, logging.WARNING) == ["Price entity sensor.p is unavailable"]
    assert len(_records(caplog, logging.DEBUG)) == 2

    problems.resolved("price", "Price entity %s is available again", "sensor.p")
    problems.resolved("price", "Price entity %s is available again", "sensor.p")
    assert _records(caplog, logging.INFO) == ["Price entity sensor.p is available again"]

    # A new outage is a new warning.
    problems.problem("price", "Price entity %s is unavailable", "sensor.p")
    assert len(_records(caplog, logging.WARNING)) == 2


def test_resolving_an_unreported_problem_logs_nothing(problems, caplog):
    caplog.set_level(logging.DEBUG, logger=LOGGER)
    problems.resolved("weather", "Weather entity is available again")
    assert caplog.records == []


def test_quiet_reports_wait_for_the_first_loud_one(problems, caplog):
    """During startup a blip stays at debug and leaves no recovery line;
    a problem that outlasts startup is still warned about once."""
    caplog.set_level(logging.DEBUG, logger=LOGGER)
    problems.problem("weather", "Weather unavailable", quiet=True)
    problems.resolved("weather", "Weather available again")
    assert _records(caplog, logging.WARNING) == []
    assert _records(caplog, logging.INFO) == []

    problems.problem("weather", "Weather unavailable", quiet=True)
    problems.problem("weather", "Weather unavailable")
    problems.problem("weather", "Weather unavailable")
    assert _records(caplog, logging.WARNING) == ["Weather unavailable"]


def test_keys_are_independent_and_level_is_honoured(problems, caplog):
    caplog.set_level(logging.DEBUG, logger=LOGGER)
    problems.problem("indoor:a", "Sensor %s missing", "a", level=logging.ERROR)
    problems.problem("indoor:b", "Sensor %s unavailable", "b")
    assert _records(caplog, logging.ERROR) == ["Sensor a missing"]
    assert _records(caplog, logging.WARNING) == ["Sensor b unavailable"]
    problems.resolved("indoor:a", "Sensor %s back", "a")
    assert _records(caplog, logging.INFO) == ["Sensor a back"]
    problems.problem("indoor:b", "Sensor %s unavailable", "b")
    assert len(_records(caplog, logging.WARNING)) == 1


def test_forget_rearms_without_logging(problems, caplog):
    caplog.set_level(logging.DEBUG, logger=LOGGER)
    problems.problem("wind_forecast", "No wind forecast")
    problems.forget("wind_forecast")
    problems.resolved("wind_forecast", "Wind forecast back")
    assert _records(caplog, logging.INFO) == []
    problems.problem("wind_forecast", "No wind forecast")
    assert len(_records(caplog, logging.WARNING)) == 2


def _coordinator_method(name: str, namespace: dict):
    path = Path(__file__).parents[1] / "custom_components/truetemp/coordinator.py"
    tree = ast.parse(path.read_text(encoding="utf-8"))
    cls = next(n for n in tree.body if isinstance(n, ast.ClassDef)
               and n.name == "TrueTempCoordinator")
    method = next(n for n in cls.body if getattr(n, "name", None) == name)
    method.decorator_list = []
    module = ast.Module(body=[*ast.parse("from __future__ import annotations").body, method],
                        type_ignores=[])
    exec(compile(module, str(path), "exec"), namespace)
    return namespace[name]


def test_price_read_warns_once_per_outage(caplog):
    """The real `_read_price`, over several cycles of an outage and back."""
    caplog.set_level(logging.DEBUG, logger=LOGGER)
    states = {"sensor.price": SimpleNamespace(state="unavailable")}

    def usable(state):
        return state is not None and state.state not in ("unavailable", "unknown")

    def as_float(state):
        try:
            return float(state.state)
        except ValueError:
            return None

    read_price = _coordinator_method("_read_price", {
        "_entry_value": lambda entry, key, default: "sensor.price",
        "CONF_NORDPOOL_PRICE_ENTITY": "price_entity",
        "_state_is_usable": usable,
        "_as_float": as_float,
    })
    instance = SimpleNamespace(
        entry=None,
        hass=SimpleNamespace(states=SimpleNamespace(get=states.get)),
        _problems=ProblemLog(logging.getLogger(LOGGER)),
        _starting_up=False,
    )
    for _ in range(5):
        assert read_price(instance) == (None, False)
    states["sensor.price"] = SimpleNamespace(state="1.25")
    assert read_price(instance) == (1.25, True)
    assert read_price(instance) == (1.25, True)
    assert len(_records(caplog, logging.WARNING)) == 1
    assert _records(caplog, logging.INFO) == [
        "Price entity sensor.price is available again"
    ]


def test_starting_up_follows_core_state():
    running = object()
    starting_up = _coordinator_method(
        "_starting_up", {"CoreState": SimpleNamespace(running=running)}
    )
    assert starting_up(SimpleNamespace(hass=SimpleNamespace(state=object())))
    assert not starting_up(SimpleNamespace(hass=SimpleNamespace(state=running)))

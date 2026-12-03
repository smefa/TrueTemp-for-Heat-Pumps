"""Normalise optional heat pump signals into one vendor-neutral reading.

Step 1 of docs/plan_heat_pump_power.md: read and log only. Nothing here feeds
the controller yet.

Pumps report the same facts in very different shapes (Nibe gives backup heat in
kW, IVT via Husdata as a percentage, Daikin as relay on/off, ...), so this asks
for kinds of signal rather than vendor entities:

- power: a W/kW sensor, or a Wh/kWh/MWh counter whose rate is derived.
- backup heat: on/off, or any number where >0 means on (kW and W are also
  converted to kW; %, steps and unitless numbers only say on/off).
- pump mode: any entity whose states the user maps to "heating" (the
  house), "hot water" or "defrost"; every other usable state is "other".
  With "heating" mapped, "other" means the pump is not heating the house
  (off, pool, cooling, ...); without it, "other" may include heating.

Pure, no Home Assistant import: the coordinator passes plain state strings and
attributes in, so this is unit-testable without HA, like learner.py.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from datetime import datetime, timedelta

MODE_HOT_WATER = "hot_water"
MODE_DEFROST = "defrost"
MODE_HEATING = "heating"
MODE_OTHER = "other"

_UNUSABLE = frozenset({"unavailable", "unknown", "none", ""})
_ON = frozenset({"on", "true", "yes", "open", "running", "active"})
# "blocked": Nibe's addition heat state when it is not allowed to run.
_OFF = frozenset(
    {"off", "false", "no", "closed", "stopped", "inactive", "idle", "blocked"}
)

_POWER_TO_KW = {"w": 0.001, "kw": 1.0, "mw": 1000.0}
_ENERGY_TO_KWH = {"wh": 0.001, "kwh": 1.0, "mwh": 1000.0}

# A counter's rate is taken over at least this window. Counters often step in
# 0.01-0.1 kWh increments, so the gap between two consecutive changes alone
# gives a jumpy, misleading rate.
ENERGY_RATE_MIN_WINDOW = timedelta(minutes=5)
# ...and over no more than this, so the rate still follows a backup heater
# switching on rather than averaging it away.
ENERGY_RATE_MAX_WINDOW = timedelta(minutes=15)


@dataclass(frozen=True)
class HeatPumpReading:
    """One cycle's view. Every field is None when not configured or unusable."""

    power_kw: float | None = None
    backup_active: bool | None = None
    backup_kw: float | None = None
    mode: str | None = None

    def as_record(self) -> dict[str, object]:
        """Only the fields that carry a value, rounded for the log."""
        record: dict[str, object] = {}
        if self.power_kw is not None:
            record["power_kw"] = round(self.power_kw, 3)
        if self.backup_active is not None:
            record["backup_active"] = self.backup_active
        if self.backup_kw is not None:
            record["backup_kw"] = round(self.backup_kw, 3)
        if self.mode is not None:
            record["mode"] = self.mode
        return record


def _number(state: str | None) -> float | None:
    if state is None or state.strip().lower() in _UNUSABLE:
        return None
    try:
        value = float(state)
    except (TypeError, ValueError):
        return None
    return value if value == value and abs(value) != float("inf") else None


def _unit(attributes: dict) -> str:
    unit = attributes.get("unit_of_measurement")
    return unit.strip().lower() if isinstance(unit, str) else ""


def is_energy_counter(attributes: dict) -> bool:
    """A cumulative energy sensor rather than an instantaneous power one."""
    return (
        attributes.get("device_class") == "energy"
        or _unit(attributes) in _ENERGY_TO_KWH
    )


def power_kw(state: str | None, attributes: dict) -> float | None:
    """Instantaneous power in kW, or None if the unit is unknown or unusable.

    A missing unit is refused rather than guessed: 1500 means W and 1.5 means
    kW, and getting that wrong by 1000x would poison every later analysis.
    """
    value = _number(state)
    factor = _POWER_TO_KW.get(_unit(attributes))
    if value is None or factor is None:
        return None
    return max(0.0, value * factor)


def energy_kwh(state: str | None, attributes: dict) -> float | None:
    value = _number(state)
    factor = _ENERGY_TO_KWH.get(_unit(attributes))
    if value is None or factor is None:
        return None
    return value * factor


class EnergyRate:
    """Average power from a cumulative energy counter.

    Keeps the samples of the last `ENERGY_RATE_MAX_WINDOW` and reports the
    average rate across them once they span `ENERGY_RATE_MIN_WINDOW`. A counter
    that goes backwards (reset, meter swap) clears the history.
    """

    def __init__(self) -> None:
        self._samples: deque[tuple[datetime, float]] = deque()

    def add(self, at: datetime, kwh: float | None) -> None:
        if kwh is None:
            return
        if self._samples and kwh < self._samples[-1][1]:
            self._samples.clear()
        if self._samples and at <= self._samples[-1][0]:
            return
        self._samples.append((at, kwh))
        self._prune(at)

    def _prune(self, now: datetime) -> None:
        # Keep one sample at or beyond the window edge, so the span stays
        # close to the full window instead of shrinking below the minimum.
        while (
            len(self._samples) > 2
            and now - self._samples[1][0] >= ENERGY_RATE_MAX_WINDOW
        ):
            self._samples.popleft()

    def rate_kw(self) -> float | None:
        """Average kW across the kept samples.

        The caller also adds the counter's current value on every cycle, not
        only when it changes, so a pump at rest produces equal samples and
        reads 0 rather than keeping its last running rate.
        """
        if len(self._samples) < 2:
            return None
        first_at, first_kwh = self._samples[0]
        last_at, last_kwh = self._samples[-1]
        span = last_at - first_at
        if span < ENERGY_RATE_MIN_WINDOW:
            return None
        return max(0.0, (last_kwh - first_kwh) / (span.total_seconds() / 3600))


def backup_reading(
    domain: str, state: str | None, attributes: dict
) -> tuple[bool | None, float | None]:
    """(active, kW). kW only when the entity reports power.

    An energy counter is refused: its total is above 0 forever, so it would
    read as backup heat that never stops.
    """
    if state is None or state.strip().lower() in _UNUSABLE:
        return None, None
    if is_energy_counter(attributes):
        return None, None
    lowered = state.strip().lower()
    if domain in ("binary_sensor", "switch", "input_boolean") or lowered in _ON | _OFF:
        if lowered in _ON:
            return True, None
        if lowered in _OFF:
            return False, None
        return None, None
    kw = power_kw(state, attributes)
    if kw is not None:
        return kw > 0.0, kw
    value = _number(state)
    if value is None:
        return None, None
    return value > 0.0, None


def mode_reading(
    state: str | None,
    hot_water_states: list[str] | tuple[str, ...],
    defrost_states: list[str] | tuple[str, ...],
    heating_states: list[str] | tuple[str, ...] = (),
) -> str | None:
    """Map the mode entity's state using the user's choices. Case-insensitive.

    A state picked in more than one list takes the first match of hot water,
    defrost, heating.
    """
    if state is None or state.strip().lower() in _UNUSABLE:
        return None
    lowered = state.strip().lower()
    if lowered in {s.strip().lower() for s in hot_water_states}:
        return MODE_HOT_WATER
    if lowered in {s.strip().lower() for s in defrost_states}:
        return MODE_DEFROST
    if lowered in {s.strip().lower() for s in heating_states}:
        return MODE_HEATING
    return MODE_OTHER


def mode_state_choices(
    domain: str, state: str | None, attributes: dict
) -> list[str]:
    """States to offer when the user maps the mode entity.

    An enum sensor or select lists its own options; an on/off entity offers on
    and off. Otherwise only the current state can be known, so the field also
    accepts typed values.
    """
    options = attributes.get("options")
    if isinstance(options, (list, tuple)) and options:
        return [str(o) for o in options]
    if domain in ("binary_sensor", "switch", "input_boolean"):
        return ["on", "off"]
    if state is not None and state.strip().lower() not in _UNUSABLE:
        return [state]
    return []


# A power sensor can report every few seconds. Between cycles the event log
# keeps at most one power-only change per this interval; a change of backup
# heat or mode is always written at once, since those edges are the point.
EVENT_LOG_MIN_INTERVAL = timedelta(seconds=60)


class EventLogThrottle:
    """Decides which state-change readings go to the heat pump event log."""

    def __init__(self) -> None:
        self._last: dict[str, object] | None = None
        self._last_at: datetime | None = None

    def due(self, now: datetime, reading: HeatPumpReading) -> bool:
        record = reading.as_record()
        if not record or record == self._last:
            return False
        edge = self._last is None or any(
            record.get(key) != self._last.get(key)
            for key in ("backup_active", "mode")
        )
        if (
            not edge
            and self._last_at is not None
            and now - self._last_at < EVENT_LOG_MIN_INTERVAL
        ):
            return False
        self._last = record
        self._last_at = now
        return True

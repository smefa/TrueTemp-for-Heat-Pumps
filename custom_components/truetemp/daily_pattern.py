"""The house's daily pattern: a learned offset per hour, weekdays and weekends apart.

Pure module: standard library only, no dependency on any other module in this
package, so it is importable and unit-testable without Home Assistant.

## Why this exists

The learner is a feedback controller: it reacts to an error after the room has
already drifted, and with hours of response time it is always late for anything
that happens at the same clock time every day. Cooking, occupancy, appliances,
a tariff the pump follows on its own: these come back every day, so they can be
anticipated rather than chased.

## How it learns: once a day, from the day that just ended

Two tables of 24 hourly slots, one for Monday to Friday and one for Saturday
and Sunday. Each slot holds an offset, positive meaning less heat, filed under
the hour the room *shows* the error, not the hour the heat has to be sent.

Every unfrozen learner step adds the room's warmth (indoor minus target,
positive meaning too warm) to the open day. The caller only feeds steps taken
with compensation on and with the outdoor bands under the learned offset
already learned, so a band still settling is not read as a daily rhythm. When
the first step of a new local date arrives, the finished day is closed:

- **Only a well covered day counts.** At least `MIN_DAY_HOURS` hours need
  `MIN_HOUR_SAMPLES` samples each, so a restart, a pause or a sensor outage
  does not teach the table a half-day.
- **Only the shape counts.** Each hour's mean warmth minus the day's mean
  warmth, so a cold or warm day as a whole teaches nothing; the level is the
  learner's job.
- **Small steps.** The day's table moves `GAIN` of the way: a single odd day
  moves it little, a habit builds up over a week or two.
- **No forgetting.** The table holds what it learned. When the pattern is
  gone, the errors it causes walk it back with the same small steps.
- **Centred, then capped.** The slots always sum to zero, so the pattern adds
  nothing over a whole day and cannot fight the learner's integral; each slot
  is limited to ±`CAP_C`.
- **A first weekend starts from the weekdays.** Until the weekend table has a
  day of its own it is a copy of the weekday table at the moment it is first
  needed.

## How it acts: ahead by the response time

The offset added now is the slot for *now plus the response time* (the "Responds in"
time), interpolated between hour centres, taken from that moment's table. Heat
sent now shows up that much later, so the change is sent early enough to land
on the hour that needs it.

## Safety brake

The size of each day's shape (RMS of hour minus day mean) is averaged over a
week. Once a week of days is in, the best average seen is remembered. If the
average grows past `BRAKE_RATIO` times the best plus `BRAKE_MARGIN_C`, the
pattern is making the day worse: both tables are halved and the reference is
reset, so the brake has to see a fresh worsening before it fires again.

## History

A store written by the older shadow version (24 bins of detrended warmth)
seeds both tables once at `SEED_GAIN` of that shape, so a house that has been
watched for weeks does not start from zero.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, replace

HOURS = 24

# Fraction of a day's error shape added to its table.
GAIN = 0.2
# Largest offset a slot may hold, either way.
CAP_C = 1.0
# A day is used only with this many hours covered...
MIN_DAY_HOURS = 20
# ...each with at least this many samples.
MIN_HOUR_SAMPLES = 2
# Horizon of the daily-swing average behind the brake.
SWING_DAYS = 7.0
# The brake fires when the swing average exceeds ratio * best + margin.
BRAKE_RATIO = 1.5
BRAKE_MARGIN_C = 0.03
# Fraction of an old shadow shape used to seed the tables.
SEED_GAIN = 0.5
# Offsets below this are reported as idle.
ACTIVE_EPS_C = 0.05

_ZERO = tuple(0.0 for _ in range(HOURS))
_NONE = tuple(0 for _ in range(HOURS))


@dataclass(frozen=True)
class DayTable:
    """Learned offset per hour of the day, positive meaning less heat."""

    slots_c: tuple[float, ...] = _ZERO
    days: int = 0
    seeded: bool = False


@dataclass(frozen=True)
class DailyPatternState:
    weekday: DayTable = DayTable()
    weekend: DayTable = DayTable()
    # The day being collected: local ISO date and whether it is a weekend.
    day: str | None = None
    day_weekend: bool = False
    sums_c: tuple[float, ...] = _ZERO
    counts: tuple[int, ...] = _NONE
    # Brake bookkeeping: weekly average of the daily swing and its best value.
    swing_avg_c: float | None = None
    swing_days: int = 0
    swing_best_c: float | None = None
    brakes: int = 0


@dataclass(frozen=True)
class DailyPatternResult:
    """What the pattern adds now."""

    offset_c: float
    # The local hour (fractional) the offset is aimed at.
    target_hour: float
    weekend: bool
    days_learned: int
    weekday_c: tuple[float, ...]
    weekend_c: tuple[float, ...]
    brakes: int
    reason: str


def initial_state() -> DailyPatternState:
    return DailyPatternState()


def _cap(value: float) -> float:
    return max(-CAP_C, min(CAP_C, value))


def _centre_and_cap(slots: list[float]) -> tuple[float, ...]:
    """Centre, then cap, repeated until both hold.

    One pass is not enough: capping a single large slot leaves the rest off
    centre, and a table that does not sum to zero would bias the level.
    """
    values = list(slots)
    for _ in range(50):
        mean = sum(values) / len(values)
        values = [_cap(v - mean) for v in values]
        if abs(sum(values)) < 1e-9:
            break
    return tuple(values)


def _close_day(state: DailyPatternState, offset_per_indoor_c: float) -> DailyPatternState:
    """Learn from the collected day, if it covered enough of the day."""
    means = [
        s / c if c >= MIN_HOUR_SAMPLES else None
        for s, c in zip(state.sums_c, state.counts)
    ]
    covered = [m for m in means if m is not None]
    cleared = replace(state, sums_c=_ZERO, counts=_NONE)
    if len(covered) < MIN_DAY_HOURS:
        return cleared
    day_mean = sum(covered) / len(covered)

    weekday, weekend = state.weekday, state.weekend
    table = weekend if state.day_weekend else weekday
    if state.day_weekend and table.days == 0 and not table.seeded:
        table = replace(table, slots_c=weekday.slots_c)
    slots = list(table.slots_c)
    for i, m in enumerate(means):
        if m is not None:
            slots[i] += GAIN * offset_per_indoor_c * (m - day_mean)
    table = replace(table, slots_c=_centre_and_cap(slots), days=table.days + 1)
    if state.day_weekend:
        weekend = table
    else:
        weekday = table

    swing = math.sqrt(sum((m - day_mean) ** 2 for m in covered) / len(covered))
    days = state.swing_days + 1
    alpha = max(1.0 / days, 1.0 / SWING_DAYS)
    previous = state.swing_avg_c
    avg = swing if previous is None else previous + alpha * (swing - previous)
    best = state.swing_best_c
    brakes = state.brakes
    if days >= SWING_DAYS:
        best = avg if best is None else min(best, avg)
        if avg > BRAKE_RATIO * best + BRAKE_MARGIN_C:
            weekday = replace(weekday, slots_c=tuple(v * 0.5 for v in weekday.slots_c))
            weekend = replace(weekend, slots_c=tuple(v * 0.5 for v in weekend.slots_c))
            best = avg
            brakes += 1
    return replace(
        cleared,
        weekday=weekday,
        weekend=weekend,
        swing_avg_c=avg,
        swing_days=days,
        swing_best_c=best,
        brakes=brakes,
    )


def roll_over(
    state: DailyPatternState, date: str, weekend: bool, offset_per_indoor_c: float
) -> DailyPatternState:
    """Close the open day once the local `date` has moved on.

    Called on every step, not only on ones that teach, so a finished day is
    learned from just after midnight even if the new day starts with nothing
    to learn from.
    """
    if state.day == date:
        return state
    if state.day is not None:
        state = _close_day(state, offset_per_indoor_c)
    return replace(state, day=date, day_weekend=weekend, sums_c=_ZERO, counts=_NONE)


def update(
    state: DailyPatternState,
    date: str,
    weekend: bool,
    hour: float,
    warmth_c: float,
    offset_per_indoor_c: float,
) -> DailyPatternState:
    """Add one unfrozen sample taken at local `date` and `hour`.

    `warmth_c` is indoor minus target. The first sample of a new date closes
    the previous day first.
    """
    if not math.isfinite(warmth_c) or not math.isfinite(hour):
        return state
    state = roll_over(state, date, weekend, offset_per_indoor_c)
    index = int(math.floor(hour % HOURS)) % HOURS
    sums = list(state.sums_c)
    counts = list(state.counts)
    sums[index] += warmth_c
    counts[index] += 1
    return replace(state, sums_c=tuple(sums), counts=tuple(counts))


def _table_for(state: DailyPatternState, weekend: bool) -> DayTable:
    if weekend and state.weekend.days == 0 and not state.weekend.seeded:
        return state.weekday
    return state.weekend if weekend else state.weekday


def _at(slots: tuple[float, ...], hour: float) -> float:
    """The slot value at a fractional hour, linear between hour centres."""
    position = (hour - 0.5) % HOURS
    lower = int(math.floor(position)) % HOURS
    weight = position - math.floor(position)
    return (1.0 - weight) * slots[lower] + weight * slots[(lower + 1) % HOURS]


def evaluate(
    state: DailyPatternState, target_hour: float, target_weekend: bool
) -> DailyPatternResult:
    """The offset to add now, for the local moment the heat will arrive."""
    table = _table_for(state, target_weekend)
    offset = _cap(_at(table.slots_c, target_hour))
    days = state.weekday.days + state.weekend.days
    clock = f"{int(target_hour) % HOURS:02d}:{int((target_hour % 1) * 60):02d}"
    if days == 0 and not (state.weekday.seeded or state.weekend.seeded):
        reason = "Learning: first full day not finished yet"
    elif abs(offset) < ACTIVE_EPS_C:
        reason = f"Nothing to add for {clock}"
    else:
        direction = "less heat" if offset > 0 else "more heat"
        reason = f"{offset:+.2f}°C ({direction}) for {clock}"
    return DailyPatternResult(
        offset_c=offset,
        target_hour=target_hour % HOURS,
        weekend=target_weekend,
        days_learned=days,
        weekday_c=state.weekday.slots_c,
        weekend_c=_table_for(state, True).slots_c,
        brakes=state.brakes,
        reason=reason,
    )


def _table_dict(table: DayTable) -> dict:
    return {"slots_c": list(table.slots_c), "days": table.days, "seeded": table.seeded}


def to_dict(state: DailyPatternState) -> dict:
    """JSON-safe form for the learned-state store."""
    return {
        "version": 2,
        "weekday": _table_dict(state.weekday),
        "weekend": _table_dict(state.weekend),
        "day": state.day,
        "day_weekend": state.day_weekend,
        "sums_c": list(state.sums_c),
        "counts": list(state.counts),
        "swing_avg_c": state.swing_avg_c,
        "swing_days": state.swing_days,
        "swing_best_c": state.swing_best_c,
        "brakes": state.brakes,
    }


def _finite(value: object) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError("not a number")
    number = float(value)
    if not math.isfinite(number):
        raise ValueError("not finite")
    return number


def _count(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError("not a count")
    return value


def _hours(raw: object, read) -> tuple:
    if not isinstance(raw, list) or len(raw) != HOURS:
        raise ValueError("not 24 hours")
    return tuple(read(v) for v in raw)


def _table_from(raw: object) -> DayTable:
    if not isinstance(raw, dict):
        raise TypeError("not a table")
    return DayTable(
        slots_c=tuple(_cap(v) for v in _hours(raw["slots_c"], _finite)),
        days=_count(raw["days"]),
        seeded=_flag(raw.get("seeded", False)),
    )


def _flag(value: object) -> bool:
    if not isinstance(value, bool):
        raise TypeError("not a flag")
    return value


def _optional(value: object) -> float | None:
    return None if value is None else _finite(value)


def _seed_from_shadow(raw: dict) -> DailyPatternState | None:
    """Seed both tables from the older shadow store's hourly warmth bins."""
    bins = raw["bins"]
    if not isinstance(bins, list) or len(bins) != HOURS:
        return None
    means = [
        _finite(b["mean_c"]) if _count(b["samples"]) > 0 else None for b in bins
    ]
    covered = [m for m in means if m is not None]
    if len(covered) < MIN_DAY_HOURS:
        return initial_state()
    centre = sum(covered) / len(covered)
    slots = _centre_and_cap(
        [SEED_GAIN * (m - centre) if m is not None else 0.0 for m in means]
    )
    table = DayTable(slots_c=slots, days=0, seeded=True)
    return DailyPatternState(weekday=table, weekend=table)


def from_dict(raw: object) -> DailyPatternState | None:
    """The stored pattern, or None when absent or unreadable.

    All or nothing: half a table would centre wrongly, and relearning costs a
    few weeks of small corrections, nothing the learner cannot cover.
    """
    if not isinstance(raw, dict):
        return None
    try:
        if "bins" in raw and "version" not in raw:
            return _seed_from_shadow(raw)
        if raw.get("version") != 2:
            return None
        day = raw.get("day")
        if day is not None and not isinstance(day, str):
            return None
        return DailyPatternState(
            weekday=_table_from(raw["weekday"]),
            weekend=_table_from(raw["weekend"]),
            day=day,
            day_weekend=_flag(raw.get("day_weekend", False)),
            sums_c=_hours(raw["sums_c"], _finite),
            counts=_hours(raw["counts"], _count),
            swing_avg_c=_optional(raw.get("swing_avg_c")),
            swing_days=_count(raw.get("swing_days", 0)),
            swing_best_c=_optional(raw.get("swing_best_c")),
            brakes=_count(raw.get("brakes", 0)),
        )
    except (KeyError, TypeError, ValueError):
        return None

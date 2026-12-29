"""Measured excess warmth detection, independent of Home Assistant.

Times use the coordinator's monotonic clock. Active pause and learning holdoff
are persisted across short restarts via wall-clock timestamps; pre-trigger
timers and samples are not persisted.
Flat but reporting sensors are valid; freshness belongs to the input reader.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
import math

RATE_WINDOW_S = 15 * 60
MAX_GAP_S = 20 * 60
MAX_HOLDOFF_S = 24 * 3600
SOLAR_MIN_GAIN_C = 0.3


@dataclass(frozen=True)
class ExcessHeatState:
    source: str | None = None
    slow_since_s: float | None = None
    fast_since_s: float | None = None
    samples: tuple[tuple[float, float], ...] = ()
    target_c: float | None = None
    sensors: frozenset[str] = frozenset()
    candidate_source: str | None = None
    fast_rise: bool = False
    holdoff_until_s: float = 0.0
    drift_c_per_h: float | None = None

    def learning_frozen(self, now_s: float) -> bool:
        return bool(self.source or self.fast_rise or now_s < self.holdoff_until_s)


def source_lost(state: ExcessHeatState, now_s: float, rise_hours: float) -> ExcessHeatState:
    """Drop detection evidence without discarding recovery after a source failure."""
    until = state.holdoff_until_s
    if state.source or state.fast_rise:
        until = max(until, now_s + max(0.0, rise_hours) * 3600)
    return ExcessHeatState(holdoff_until_s=until)


def to_dict(state: ExcessHeatState, *, now_s: float, wall_s: float) -> dict | None:
    """Serialize active pause and/or remaining learning holdoff for restart recovery.

    Returns None when neither a pause nor a learning holdoff is active.
    Pre-trigger timers and samples are not persisted.
    """
    holdoff_remaining_s = max(0.0, state.holdoff_until_s - now_s)
    has_source = (
        state.source in ("fireplace", "solar")
        and state.target_c is not None
        and math.isfinite(state.target_c)
        and bool(state.sensors)
    )
    if not has_source and holdoff_remaining_s <= 0.0:
        return None
    if not math.isfinite(wall_s):
        return None
    payload: dict[str, object] = {
        "saved_at_s": float(wall_s),
        "holdoff_remaining_s": round(min(holdoff_remaining_s, MAX_HOLDOFF_S), 1),
    }
    if has_source:
        payload["source"] = state.source
        payload["target_c"] = float(state.target_c)
        payload["sensors"] = sorted(state.sensors)
    return payload


def from_dict(
    data: object, *, now_s: float, wall_s: float
) -> ExcessHeatState | None:
    """Restore active pause and/or learning holdoff after a restart.

    Active pauses are discarded if the restart gap exceeds MAX_GAP_S (20 min)
    or if the wall clock moved backwards. Remaining learning holdoff is
    adjusted by elapsed wall time and restored while positive.
    """
    if not isinstance(data, dict) or not math.isfinite(wall_s):
        return None
    saved_at = data.get("saved_at_s")
    if not isinstance(saved_at, (int, float)) or isinstance(saved_at, bool):
        return None
    if not math.isfinite(saved_at):
        return None
    elapsed_s = wall_s - float(saved_at)
    if elapsed_s < 0.0 or not math.isfinite(elapsed_s):
        return None

    holdoff_until_s = 0.0
    raw_holdoff = data.get("holdoff_remaining_s", 0.0)
    if (
        isinstance(raw_holdoff, (int, float))
        and not isinstance(raw_holdoff, bool)
        and math.isfinite(raw_holdoff)
        and raw_holdoff > 0.0
    ):
        remaining = min(float(raw_holdoff), MAX_HOLDOFF_S) - elapsed_s
        if remaining > 0.0:
            holdoff_until_s = now_s + remaining

    source = data.get("source")
    target_c = data.get("target_c")
    raw_sensors = data.get("sensors")
    if (
        elapsed_s <= MAX_GAP_S
        and source in ("fireplace", "solar")
        and isinstance(target_c, (int, float))
        and not isinstance(target_c, bool)
        and math.isfinite(target_c)
        and isinstance(raw_sensors, list)
        and raw_sensors
        and all(isinstance(s, str) and s for s in raw_sensors)
    ):
        return ExcessHeatState(
            source=source,
            samples=((now_s - elapsed_s, float(target_c)),),
            target_c=float(target_c),
            sensors=frozenset(raw_sensors),
            candidate_source=source,
            holdoff_until_s=holdoff_until_s,
        )

    if holdoff_until_s > now_s:
        return ExcessHeatState(holdoff_until_s=holdoff_until_s)
    return None


def advance(
    state: ExcessHeatState,
    *,
    now_s: float,
    indoor_c: float | None,
    target_c: float,
    sensors: frozenset[str],
    available: bool,
    fireplace_enabled: bool,
    solar_enabled: bool,
    solar_gain_c: float,
    solar_falling: bool,
    excluded: bool,
    rise_hours: float,
    margin_c: float = 1.5,
    coldest_c: float | None = None,
    minimum_c: float | None = None,
    detect_excluded: bool = False,
) -> ExcessHeatState:
    """Advance timers on every refresh; use a 15-minute observed rise window.

    No evidence is bridged over a gap >20 minutes, sensor/target changes or
    deliberate heating. Every configured room must be available at the caller.
    When `minimum_c` is provided, `coldest_c` must be finite and strictly above
    `minimum_c` to start or keep a pause.
    Solar uses the existing learner's meaningful-gain threshold, rather than
    requiring 2 C of modelled gain (which missed the recorded morning events).
    """
    valid = (
        available
        and indoor_c is not None
        and math.isfinite(indoor_c)
        and (
            minimum_c is None
            or (
                math.isfinite(minimum_c)
                and coldest_c is not None
                and math.isfinite(coldest_c)
            )
        )
    )
    below_minimum = (
        valid
        and minimum_c is not None
        and coldest_c is not None
        and coldest_c <= minimum_c
    )
    discontinuity = (
        state.target_c != target_c or state.sensors != sensors
        or bool(state.samples and (
            now_s < state.samples[-1][0] or now_s - state.samples[-1][0] > MAX_GAP_S
        ))
    )
    solar_present = solar_enabled and solar_gain_c > 0.05
    solar_eligible = solar_enabled and solar_gain_c >= SOLAR_MIN_GAIN_C
    candidate = "solar" if solar_eligible else "fireplace" if fireplace_enabled else None
    release = bool(state.source and (
        not valid or excluded or below_minimum or discontinuity
        or (state.source == "fireplace" and (
            not fireplace_enabled or indoor_c <= target_c + 0.5
        ))
        or (state.source == "solar" and (
            not solar_present or indoor_c <= target_c + 0.5
            or (solar_falling and indoor_c <= target_c + min(1.0, margin_c - 0.1))
        ))
    ))
    holdoff = state.holdoff_until_s
    if release or (state.fast_rise and (not valid or excluded or below_minimum or discontinuity)):
        holdoff = max(holdoff, now_s + max(0.0, rise_hours) * 3600)
    if not valid or excluded or below_minimum or discontinuity or release:
        state = ExcessHeatState(holdoff_until_s=holdoff, target_c=target_c, sensors=sensors)
        # A reset must not start a new timer on the same observation.
        if not valid or excluded or below_minimum or release:
            return state

    if state.source:
        return replace(state, samples=((now_s, indoor_c),))

    if detect_excluded or candidate is None:
        if state.fast_rise:
            holdoff = max(holdoff, now_s + max(0.0, rise_hours) * 3600)
        return ExcessHeatState(holdoff_until_s=holdoff, target_c=target_c, sensors=sensors)

    samples = tuple((t, v) for t, v in state.samples if now_s - t <= 2 * RATE_WINDOW_S)
    older = [(t, v) for t, v in samples if now_s - t >= RATE_WINDOW_S]
    drift = ((indoor_c - older[-1][1]) * 3600 / (now_s - older[-1][0])) if older else None
    fast = drift is not None and drift >= 1.0 - 1e-9
    if state.fast_rise and not fast:
        holdoff = max(holdoff, now_s + max(0.0, rise_hours) * 3600)
    same_source = candidate == state.candidate_source
    slow_since = state.slow_since_s if same_source else None
    fast_since = state.fast_since_s if same_source else None
    slow_since = (now_s if slow_since is None else slow_since) if (
        indoor_c >= target_c + margin_c
    ) else None
    fast_since = (now_s if fast_since is None else fast_since) if (
        fast and indoor_c >= target_c + 1.0
    ) else None
    triggered = (
        slow_since is not None and now_s - slow_since >= 45 * 60
    ) or (fast_since is not None and now_s - fast_since >= 15 * 60)
    # Coalesce same-time refreshes; history remains bounded under event bursts.
    if not samples or now_s - samples[-1][0] >= 60:
        samples = samples + ((now_s, indoor_c),)
    return ExcessHeatState(
        source=candidate if triggered else None,
        slow_since_s=slow_since, fast_since_s=fast_since,
        samples=samples, target_c=target_c, sensors=sensors,
        candidate_source=candidate, fast_rise=fast, holdoff_until_s=holdoff,
        drift_c_per_h=drift,
    )

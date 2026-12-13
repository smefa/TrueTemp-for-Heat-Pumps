"""Bounded, temporary assistance after price braking or precharge ends.

A price brake deliberately lets the house fall below target; a precharge lets
it rise above. When the shift ends, the gap back to target is the result of a
known decision, not a modelling error. Closing it with the same bounded boost
as an occupied target change keeps the main learner and the daily pattern out
of it: both stay frozen while this is `holding`.

Because heat reaches the rooms with a delay, the gap can appear only after the
shift has ended. For one measured rise time after the end, a gap in the
shift's own direction still starts recovery, and learning stays frozen.
"""

from __future__ import annotations

from dataclasses import dataclass

# Same bounds as manual target assistance (`target_recovery.py`).
RECOVERY_GAIN = 2.0
MAX_ADJUSTMENT_C = 2.0
MIN_WINDOW_HOURS = 2.0
MAX_WINDOW_HOURS = 6.0
# Matches the heuristic's PRICE_BRAKING_EPS_C: smaller shifts are not braking.
SHIFT_EPS_C = 0.05
# Gaps at or below this are left to normal control.
START_GAP_C = 0.1
WITHIN_C = 0.1


@dataclass(frozen=True)
class PriceRecovery:
    # +1 while braking (rooms allowed low), -1 while precharging, else 0.
    shift_sign: float = 0.0
    # After a shift ends: the direction a gap is expected in, and until when.
    pending_sign: float = 0.0
    pending_until_s: float = 0.0
    # Recovery in progress: +1 pushes heat up, -1 down.
    direction: float = 0.0
    deadline_s: float = 0.0


def holding(state: PriceRecovery) -> bool:
    """True while learning must stay away from the end of a price shift."""
    return bool(state.pending_sign or state.direction)


def resolve(
    state: PriceRecovery,
    *,
    now_s: float,
    shift_c: float,
    target_c: float,
    indoor_temp_c: float | None,
    indoor_available: bool,
    enabled: bool,
    rise_hours: float,
) -> tuple[PriceRecovery, float]:
    """Return state and signed indoor-equivalent spoof: positive means less heat.

    `shift_c` is this cycle's applied price shift (positive braking, negative
    precharge). A new shift always wins and cancels any recovery in progress.
    """
    if not enabled:
        return PriceRecovery(), 0.0
    if abs(shift_c) > SHIFT_EPS_C:
        return PriceRecovery(shift_sign=1.0 if shift_c > 0.0 else -1.0), 0.0
    if state.shift_sign:
        window_hours = min(MAX_WINDOW_HOURS, max(MIN_WINDOW_HOURS, 2.0 * rise_hours))
        state = PriceRecovery(
            pending_sign=state.shift_sign,
            pending_until_s=now_s + min(window_hours, max(0.0, rise_hours)) * 3600.0,
            deadline_s=now_s + window_hours * 3600.0,
        )
    if not holding(state) or now_s >= state.deadline_s:
        return PriceRecovery(), 0.0
    if not state.direction and now_s >= state.pending_until_s:
        return PriceRecovery(), 0.0
    if not indoor_available or indoor_temp_c is None:
        return state, 0.0
    gap_c = target_c - indoor_temp_c
    if not state.direction:
        if state.pending_sign * gap_c <= START_GAP_C + 1e-9:
            return state, 0.0
        state = PriceRecovery(direction=state.pending_sign, deadline_s=state.deadline_s)
    remaining_c = state.direction * gap_c
    if remaining_c <= WITHIN_C + 1e-9:
        return PriceRecovery(), 0.0
    adjustment_c = -state.direction * min(MAX_ADJUSTMENT_C, RECOVERY_GAIN * remaining_c)
    return state, adjustment_c

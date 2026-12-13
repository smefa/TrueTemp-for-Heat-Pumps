"""Log a recurring input problem once per outage, not on every update cycle.

The coordinator reads its inputs every few minutes. Without this, an entity
that stays unavailable for an hour writes the same warning a dozen times, and
Home Assistant's Integration Health page lists every one of them. Instead:
one warning when a problem starts, one info line when it clears, and debug
lines in between.

While Home Assistant is still starting, other integrations' entities are
routinely unavailable for a minute. The coordinator passes `quiet=True` then,
so those blips only reach the debug log. A problem that outlasts startup is
still warned about on the first cycle after it.

No Home Assistant imports, so tests can load it by path.
"""

from __future__ import annotations

import logging


class ProblemLog:
    """Remembers which input problems have already been reported."""

    def __init__(self, logger: logging.Logger) -> None:
        self._logger = logger
        self._active: set[str] = set()

    def problem(
        self,
        key: str,
        msg: str,
        *args: object,
        quiet: bool = False,
        level: int = logging.WARNING,
    ) -> None:
        """Report `key` once; repeats (and `quiet` reports) go to debug."""
        if key in self._active or quiet:
            self._logger.debug(msg, *args)
            return
        self._active.add(key)
        self._logger.log(level, msg, *args)

    def resolved(self, key: str, msg: str, *args: object) -> None:
        """Log `msg` at info if `key` was reported, and forget it."""
        if key in self._active:
            self._active.discard(key)
            self._logger.info(msg, *args)

    def forget(self, key: str) -> None:
        """Drop `key` without logging, so its next occurrence warns again."""
        self._active.discard(key)

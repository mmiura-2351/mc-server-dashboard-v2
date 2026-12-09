"""Cron next-occurrence Port for the general scheduler (epic #649, issue #1835).

Cron parsing and next-occurrence math need a cron engine, which the stdlib-only
domain must not import (ARCHITECTURE.md Section 2.1); this Port is that seam.
The concrete adapter wraps ``cronsim``
(``servers/adapters/cronsim_next_run_calculator.py``). Interval cadences never
pass through here — their math is pure and lives in :mod:`.schedule`.
"""

from __future__ import annotations

import abc
import datetime as dt


class NextRunCalculator(abc.ABC):
    """Port: validate cron expressions and compute the next occurrence."""

    @abc.abstractmethod
    def validate(self, expr: str, tz: str, after: dt.datetime) -> None:
        """Raise ``InvalidCronExpressionError`` unless ``expr`` is a valid
        5-field cron expression with an occurrence in the IANA zone ``tz``
        after ``after``.

        The write-path gate: the CRUD use case validates before a cron cadence
        is persisted, so ``next_after`` only ever sees expressions that parse.
        An expression that parses can still have no occurrence: ``0 0 */30 2
        1#5`` nowhere, ``* 2 * 3 0L`` in Europe/Berlin, where that hour is
        skipped by the change to summer time (issue #4807). ``tz`` must
        already be a known zone, and ``after`` timezone-aware: the use case
        passes its clock's ``now``.
        """

    @abc.abstractmethod
    def next_after(self, expr: str, tz: str, after: dt.datetime) -> dt.datetime:
        """Return the first occurrence of ``expr`` strictly after ``after``, UTC.

        ``expr`` is evaluated on local wall-clock time in the IANA zone ``tz``
        (already zoneinfo-validated by the ``Schedule`` entity). Across a DST
        change the result depends on the minute and hour fields:

        - Neither starts with ``*`` (``30 2 * * *``, ``30 1-2 * * *``): a
          nonexistent local time (spring forward) fires once, right after the
          gap, and a repeated local time (fall back) fires once, on its first
          pass.
        - Either starts with ``*``: local times are matched as they occur. One
          in the gap does not fire that day (``*/30 2 * * *`` in
          America/New_York skips 2026-03-08), and a repeated one fires on both
          passes (``*/30 1 * * *`` there fires four times on 2026-11-01).

        ``after`` is any timezone-aware instant; the result is timezone-aware
        UTC. Raise ``InvalidCronExpressionError`` when ``expr`` has no
        occurrence after ``after``.
        """

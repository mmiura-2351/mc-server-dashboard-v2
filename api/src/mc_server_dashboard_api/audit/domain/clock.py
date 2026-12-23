"""The audit-context ``Clock`` Port: the source of the event time.

A Port so the writer never reads the wall clock directly, keeping it testable
(TESTING.md Section 4). The audit context owns its own ``Clock`` because its
domain imports no other context (DEVELOPMENT.md Section 5).
"""

from __future__ import annotations

import abc
import datetime as dt


class Clock(abc.ABC):
    """Port: returns the current instant, always timezone-aware (UTC)."""

    @abc.abstractmethod
    def now(self) -> dt.datetime:
        """Return the current time as a timezone-aware UTC datetime."""

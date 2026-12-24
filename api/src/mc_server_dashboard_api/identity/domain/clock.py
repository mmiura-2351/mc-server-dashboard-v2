"""The ``Clock`` Port: the source of the current time for the domain.

Use cases never read the wall clock directly, so tests can fix the time
(TESTING.md Section 4).
"""

from __future__ import annotations

import abc
import datetime as dt


class Clock(abc.ABC):
    """Port: returns the current instant, always timezone-aware (UTC)."""

    @abc.abstractmethod
    def now(self) -> dt.datetime:
        """Return the current time as a timezone-aware UTC datetime."""

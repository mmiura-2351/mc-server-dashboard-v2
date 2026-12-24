"""The versions-context ``Clock`` Port: the source of the current time.

A Port so the JAR-pool GC never reads the wall clock directly, keeping its safety-window
logic deterministic and testable (TESTING.md Section 4). The versions context owns its
own ``Clock`` because its domain and application may not import another context
(DEVELOPMENT.md Section 5).
"""

from __future__ import annotations

import abc
import datetime as dt


class Clock(abc.ABC):
    """Port: returns the current instant, always timezone-aware (UTC)."""

    @abc.abstractmethod
    def now(self) -> dt.datetime:
        """Return the current time as a timezone-aware UTC datetime."""

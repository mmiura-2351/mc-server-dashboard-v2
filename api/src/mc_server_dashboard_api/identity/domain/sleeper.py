"""The ``Sleeper`` Port: a non-blocking pause the artificial delay is built on.

A Port so tests can record the requested duration instead of really sleeping
(TESTING.md Section 4).
"""

from __future__ import annotations

import abc
import datetime as dt


class Sleeper(abc.ABC):
    """Port: asynchronously pause for ``duration`` without blocking the loop."""

    @abc.abstractmethod
    async def sleep(self, duration: dt.timedelta) -> None:
        """Await ``duration`` of wall-clock time."""

"""The ``LoginFailureDelay`` Port: the artificial-delay seam for failed logins.

SECURITY.md Section 2 step 5 requires every refused login to incur the same delay
(``auth.brute_force.delay_ms``), so a caller cannot distinguish "no such user"
from "wrong password" by timing (username-enumeration defence).
"""

from __future__ import annotations

import abc


class LoginFailureDelay(abc.ABC):
    """Port: applied on every failed login to flatten the failure-timing signal."""

    @abc.abstractmethod
    async def apply(self) -> None:
        """Incur the configured artificial failure delay (SECURITY.md 2 step 5)."""

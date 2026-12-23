"""Fixed-delay adapter for the :class:`LoginFailureDelay` Port (FR-AUTH-4)."""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass

from mc_server_dashboard_api.identity.domain.login_failure_delay import (
    LoginFailureDelay,
)
from mc_server_dashboard_api.identity.domain.sleeper import Sleeper


@dataclass(frozen=True)
class FixedLoginFailureDelay(LoginFailureDelay):
    """:class:`LoginFailureDelay` adapter that sleeps a fixed ``delay`` per call."""

    delay: dt.timedelta
    sleeper: Sleeper

    async def apply(self) -> None:
        await self.sleeper.sleep(self.delay)

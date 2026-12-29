"""Registration abuse-control policy (FR-AUTH-1).

Open registration (``POST /users``) is unauthenticated, so it has two operator
controls:

- ``open`` — whether self-registration is accepted once a user exists. A
  deployment whose accounts the admin provisions turns it off.
- a per-IP sliding-window cap so the endpoint cannot be scripted to flood the
  user table. It counts rows of the ``login_attempt`` table, as FR-AUTH-4's
  per-IP login throttle does.

This module holds only the configuration value; the counting and the open/closed
decision live in the :class:`RegisterUser` use case.
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass


@dataclass(frozen=True)
class RegistrationConfig:
    """The registration abuse-control knobs (CONFIGURATION.md Section 7.4)."""

    open: bool
    ip_limit_enabled: bool
    ip_threshold: int
    ip_window: dt.timedelta

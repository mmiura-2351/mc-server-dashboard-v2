"""Pure brute-force / lockout math (SECURITY.md Section 2, FR-AUTH-4).

The :class:`~.login_attempt_store.LoginAttemptStore` Port counts the attempts and
stores the lockouts; this module holds only the deterministic decisions made from
them.
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass

from mc_server_dashboard_api.identity.domain.registration import RegistrationConfig


@dataclass(frozen=True)
class BruteForceConfig:
    """The brute-force knobs (CONFIGURATION.md Section 7.2), as a domain value."""

    enabled: bool
    username_threshold: int
    username_window: dt.timedelta
    ip_threshold: int
    ip_window: dt.timedelta
    lockout_base: dt.timedelta
    lockout_max: dt.timedelta
    delay: dt.timedelta


def is_locked(locked_until: dt.datetime | None, *, now: dt.datetime) -> bool:
    """Return whether an account lockout is still active at ``now``."""

    return locked_until is not None and locked_until > now


def prune_horizon(
    config: BruteForceConfig,
    registration: RegistrationConfig | None = None,
) -> dt.timedelta:
    """Oldest age at which a ``login_attempt`` row can still matter (Section 3).

    A login count looks no further back than the longer login window. The
    registration rows share the table but are counted over their own per-IP
    window, which can outlast both: pruned at the login horizon, they would
    vanish early and shrink the registration cap. So an enabled cap widens the
    bound; a disabled one counts no rows.

    Both prune triggers, the one on a successful login and the periodic loop,
    use this bound.
    """

    horizon = max(config.username_window, config.ip_window)
    if registration is not None and registration.ip_limit_enabled:
        horizon = max(horizon, registration.ip_window)
    return horizon


def backoff_cap_count(*, base: dt.timedelta, maximum: dt.timedelta) -> int:
    """Lockout count at which the back-off saturates at ``maximum``.

    Doubling ``base`` that many times always exceeds ``maximum``, so from this
    count on every lockout lasts exactly ``maximum``. The cap applies to the
    *exponent* because the product would overflow ``timedelta`` at a high count.

    :func:`backoff_duration` and the login use case, which clamps the stored
    ``lockout_count`` to it, share this one bound so they cannot drift apart.
    """

    return (maximum // base).bit_length()


def backoff_duration(
    lockout_count: int, *, base: dt.timedelta, maximum: dt.timedelta
) -> dt.timedelta:
    """Lockout duration after ``lockout_count`` earlier lockouts.

    ``base`` doubled once per earlier lockout, capped at ``maximum``: the first
    lockout (count 0) lasts exactly ``base``.
    """

    if lockout_count >= backoff_cap_count(base=base, maximum=maximum):
        return maximum
    duration = base * (2**lockout_count)
    return duration if duration < maximum else maximum

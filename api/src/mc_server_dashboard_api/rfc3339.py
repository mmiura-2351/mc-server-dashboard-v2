"""RFC 3339 UTC rendering, independent of the HTTP surface.

:func:`serialize_utc` is the one definition of the canonical ``Z``-suffixed UTC
form. :mod:`mc_server_dashboard_api.http_datetime`
wraps it into the pydantic :data:`~mc_server_dashboard_api.http_datetime.UtcDatetime`
annotation for response fields.

It lives here because it is neutral: pure formatting over
:class:`datetime.datetime`, with no HTTP, config or wiring dependency. That is
why `rfc3339` is absent from the "no context's domain or application imports a
root-level module" contract in ``pyproject.toml``, so the inward layers may
import it: the export manifest's ``exported_at`` uses it.
:mod:`mc_server_dashboard_api.archive_member`,
:mod:`mc_server_dashboard_api.gc_pass`,
:mod:`mc_server_dashboard_api.name_characters` and
:mod:`mc_server_dashboard_api.member_name` are the other modules
left out of that contract, for the same reason.
"""

from __future__ import annotations

import datetime as dt


def serialize_utc(value: dt.datetime) -> str:
    """Render ``value`` as RFC 3339 UTC with the ``Z`` suffix."""

    return value.astimezone(dt.timezone.utc).isoformat().replace("+00:00", "Z")

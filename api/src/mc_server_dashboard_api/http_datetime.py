"""Canonical UTC-datetime serialization for the HTTP surface.

:data:`UtcDatetime` is the one canonical type for every UTC-datetime field on
the HTTP surface. It:

* normalizes the value to UTC and serializes with the ``Z`` suffix, where
  ``.isoformat()`` would write ``+00:00``; and
* pins ``format: date-time`` in the OpenAPI schema so the contract is explicit.

Model UTC-datetime response fields as :data:`UtcDatetime` (or
``UtcDatetime | None``) rather than as a ``str`` filled by ``.isoformat()``. For
UTC datetimes built as raw ``dict`` values rather than response-model fields (e.g.
the ``ts`` of an events WebSocket frame), call :func:`serialize_utc` directly so
they share the same canonical ``Z`` form; it is re-exported here for the HTTP
callers, but it is
defined in :mod:`mc_server_dashboard_api.rfc3339` because non-HTTP callers need
it too (the export manifest's ``exported_at`` is a file format).
"""

from __future__ import annotations

import datetime as dt
from typing import Annotated

from pydantic import PlainSerializer, WithJsonSchema

from mc_server_dashboard_api.rfc3339 import serialize_utc

__all__ = ["UtcDatetime", "serialize_utc"]

UtcDatetime = Annotated[
    dt.datetime,
    PlainSerializer(serialize_utc, return_type=str),
    WithJsonSchema({"type": "string", "format": "date-time"}),
]
"""A UTC ``datetime`` field that serializes to RFC 3339 with the ``Z`` suffix."""

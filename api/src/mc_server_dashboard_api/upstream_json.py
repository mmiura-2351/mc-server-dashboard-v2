"""Decode a JSON document that another host sent (issue #4740).

``json.loads`` raises ``RecursionError``, not ``ValueError``, for a document
nested deeper than it goes. :func:`loads` raises ``ValueError`` for that one
too, so the catalog fetchers, which turn a ``ValueError`` into their typed
outage error, treat it as any other body they cannot read. The storage
adapters read their own store's documents with it too (issue #4866).
"""

from __future__ import annotations

import json
from typing import Any


def loads(body: bytes) -> Any:
    """``json.loads`` of ``body``; a ``ValueError`` for any body it cannot read."""

    try:
        return json.loads(body)
    except RecursionError as exc:
        raise ValueError(str(exc)) from exc

"""The ``offset`` query parameter of a paginated list (issue #4521).

PostgreSQL reads a query's ``OFFSET`` as a ``bigint``, so an offset past the
largest one used to reach the query and answer 500. :data:`QueryOffset` refuses
it first, with the 422 ``validation_error`` any other malformed query gets.
"""

from __future__ import annotations

from typing import Annotated

from fastapi import Query

__all__ = ["MAX_OFFSET", "QueryOffset"]

MAX_OFFSET = 2**63 - 1
"""The largest ``bigint``, and so the largest ``OFFSET`` PostgreSQL reads."""

QueryOffset = Annotated[int, Query(ge=0, le=MAX_OFFSET)]
"""A list's ``offset``: how many rows to skip, at most :data:`MAX_OFFSET`."""

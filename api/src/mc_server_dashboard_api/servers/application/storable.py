"""Which values a PostgreSQL text or JSON column can hold."""

from __future__ import annotations

import math


def storable(value: object) -> bool:
    """Whether no string in ``value``, at any depth and keys included, carries a NUL or
    a lone surrogate, and no number in it is a NaN or an infinity.

    PostgreSQL text holds no NUL and UTF-8 encodes no lone surrogate, so a row or
    a JSON column carrying either is refused at the insert. So is a JSON column
    carrying a NaN or an infinity, which JSON does not have but Python's parser
    reads: ``NaN``, ``Infinity``, and a number past the float range (``1e400``).
    The walk keeps its own stack, so a deeply nested entry costs no recursion.
    """

    stack = [value]
    while stack:
        item = stack.pop()
        if isinstance(item, str):
            if "\x00" in item or _has_lone_surrogate(item):
                return False
        elif isinstance(item, float):
            if not math.isfinite(item):
                return False
        elif isinstance(item, dict):
            stack.extend(item.keys())
            stack.extend(item.values())
        elif isinstance(item, list):
            stack.extend(item)
    return True


def _has_lone_surrogate(text: str) -> bool:
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        return True
    return False

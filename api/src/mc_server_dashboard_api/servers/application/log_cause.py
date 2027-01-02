"""The cause of a failure, as a WARNING names it.

A leaf: it imports no other ``servers.application`` module, so any use case can
use it without depending on another.
"""

from __future__ import annotations

import re

# A query string in an error message: a signed download URL carries its signature
# there.
_QUERY = re.compile(r"\?[^\s'\"]*")

# A message can carry text of any length from the request or a source, so the
# cause keeps this many characters of it.
_MAX_CHARS = 500


def log_cause(exc: BaseException) -> str:
    """``exc``'s type and the first line of its message, with any query string cut.

    A database error renders its statement on the lines after the first, which
    stay out.
    """

    message = _QUERY.sub("", str(exc).partition("\n")[0])[:_MAX_CHARS]
    return f"{type(exc).__name__}: {message}" if message else type(exc).__name__

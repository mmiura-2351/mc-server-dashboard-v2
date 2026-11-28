"""A release that a cancellation cannot abandon, and that cannot hang (#3318).

A begun download stream holds what it opened, such as a snapshot's reader lease,
an S3 client or a descriptor, and releases it on the way out of the response.
That way out may be a response being cancelled: a client that disconnects while
a read is pending. Inside an already-cancelled scope every further ``await`` is
cancelled again, so a release that awaits is shielded from the enclosing
cancellation, or it is abandoned halfway (issue #3234).

A shield without a deadline has the opposite fault. A release that never
completes keeps the response task waiting for good, and no outer timeout can
reach through the shield to end it. So the shield here carries a budget of
:data:`CLEANUP_BUDGET_S`. A release that has not finished by then is cancelled
and abandoned, a WARNING names it, and the way out goes on as before: an
exception or cancellation in flight still propagates. What the release still
held is left to the garbage collector, as it was before #3234.

A release is a local operation (closing a body, returning a connection, dropping
a lease), so the budget is far above what one takes, and it bounds only a
release that would otherwise never end.
"""

from __future__ import annotations

import logging
from collections.abc import Iterator
from contextlib import contextmanager

import anyio

_LOG = logging.getLogger(__name__)

# Read when a cleanup starts, so a test can shorten it.
CLEANUP_BUDGET_S = 5.0


@contextmanager
def shielded_cleanup(what: str) -> Iterator[None]:
    """Run the block shielded from cancellation, for at most the cleanup budget.

    ``what`` names the release in the warning logged when the budget runs out.
    """

    budget = CLEANUP_BUDGET_S
    with anyio.move_on_after(budget, shield=True) as scope:
        yield
    if scope.cancelled_caught:
        _LOG.warning(
            "%s did not finish within its %g s cleanup budget; abandoned it, "
            "what it holds is left to the garbage collector",
            what,
            budget,
        )

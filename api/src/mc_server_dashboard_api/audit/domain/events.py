"""Value objects for the audit trail (FR-AUD-1; DATABASE.md Section 9).

Pure, immutable, standard-library only. An :class:`AuditEvent` is what a caller
asks to record once its operation has committed, been refused or failed; the
writer stamps an id and the event time and persists it, and an
:class:`AuditRecord` is the row read back. ``actor_id``, ``community_id``, and
``target_id`` are plain UUID values, not typed ids from other contexts: the row
outlives the entities it describes (no foreign keys).

The HTTP edges that record events import this module, and so do the servers
context's ``application`` and ``adapters``; the import contracts bar the
other contexts' inward layers from it.
"""

from __future__ import annotations

import datetime as dt
import enum
import uuid
from dataclasses import dataclass


class Outcome(enum.Enum):
    """The outcome of an audited operation (DATABASE.md Section 9 CHECK enum)."""

    SUCCESS = "success"
    DENIED = "denied"
    ERROR = "error"


@dataclass(frozen=True)
class AuditEvent:
    """A security- or state-relevant operation to record (FR-AUD-1).

    ``operation`` is one of the codes in :mod:`.operations`. ``actor_id`` is the
    acting user (``None`` when there is none, or none is known: a failed login, a
    scheduled run). ``community_id`` is the scope for member-scoped queries
    (``None`` for platform-level events). ``target_*`` identify the affected
    resource when there is one.
    """

    operation: str
    outcome: Outcome
    actor_id: uuid.UUID | None = None
    community_id: uuid.UUID | None = None
    target_type: str | None = None
    target_id: uuid.UUID | None = None


@dataclass(frozen=True)
class AuditRecord:
    """A persisted audit-log row (DATABASE.md Section 9)."""

    id: uuid.UUID
    operation: str
    outcome: Outcome
    created_at: dt.datetime
    actor_id: uuid.UUID | None = None
    community_id: uuid.UUID | None = None
    target_type: str | None = None
    target_id: uuid.UUID | None = None

"""Pure validation for the per-server memory limit (per-server resources, #705).

Standard-library only, no I/O — kept here so the validation is deterministic and
unit-testable in isolation (TESTING.md Section 4), mirroring the snapshot-cadence
and backup-schedule config-key validators.

This is the data-model + API foundation for epic #704 sub-issue 1: a single knob,
a per-server memory **limit** (the container/process ceiling), stored on the
``Server`` config blob (DATABASE.md Section 7: a per-server resource value is
config, not a dedicated column — the ``resolved_jar_sha256`` precedent). The
control-plane/worker wiring that derives ``-Xmx`` from it and enforces it lives in
later sub-issues (#706+) and does not touch this module.

**Unit: mebibytes (MiB).** The key name carries the unit (``memory_limit_mb``);
MiB is the natural granularity for a container/cgroup memory ceiling.

**Default: unset.** An absent key means "no limit of its own". The server then
runs under the operator's ``memory_limit.max_mb`` when one is set (issue #4772,
:func:`effective_memory_limit_mb`), and with no limit otherwise — the worker driver
then picks a proportionate default via its ``InstanceSpec.MemoryLimitMB == 0``
path. A stored limit above a later-lowered ``max_mb`` runs at ``max_mb`` (issue
#5042). The key is never retro-written.

**Range.** Validation here is only the value's shape/range, not host capacity
(that is the deferred placement sub-issue #710).
"""

from __future__ import annotations

from typing import Any

from mc_server_dashboard_api.servers.domain.errors import (
    InvalidMemoryLimitError,
)

# The key under which a per-server memory limit (in mebibytes) lives on the Server
# config blob (DATABASE.md Section 7: the limit is config, not a dedicated column —
# the ``resolved_jar_sha256`` reserved-key precedent).
MEMORY_LIMIT_CONFIG_KEY = "memory_limit_mb"

# The smallest limit a server may declare, in MiB. A Minecraft server needs real
# heap plus JVM off-heap/native overhead to start at all; 512 MiB is the smallest
# ceiling under which a small vanilla server can run with a modest heap. Below it
# the JVM cannot start usefully, so a sub-floor value is a misconfiguration, not a
# valid request. (The floor is on the *limit*; the derived ``-Xmx`` sits safely
# below it — that derivation is #706, not here.)
MEMORY_LIMIT_FLOOR_MB = 512

# The largest limit a server may declare, in MiB (1 TiB). This is not a capacity
# check (host capacity is the deferred placement sub-issue #710) — it only rejects
# absurd values (a fat-fingered byte/MiB confusion) that are plainly a typo rather
# than an intent.
MEMORY_LIMIT_CEILING_MB = 1024 * 1024


def memory_limit_from_config(
    config: dict[str, Any],
    ceiling_mb: int | None = None,
) -> int | None:
    """Read and validate the per-server memory limit (MiB) from a config blob.

    Returns the limit in MiB when present and valid, ``None`` when absent (no
    per-server limit). A present value must be a positive integer (``bool``
    rejected) within ``[MEMORY_LIMIT_FLOOR_MB, ceiling_mb]``; anything else
    raises :class:`InvalidMemoryLimitError`.

    ``ceiling_mb`` overrides the hardcoded 1 TiB ceiling when set (issue #1069:
    operator-configurable ``MAX_MEMORY_LIMIT_MB``). ``None`` preserves the
    default ceiling.
    """

    effective_ceiling = (
        ceiling_mb if ceiling_mb is not None else MEMORY_LIMIT_CEILING_MB
    )
    if MEMORY_LIMIT_CONFIG_KEY not in config:
        return None
    value = config[MEMORY_LIMIT_CONFIG_KEY]
    if isinstance(value, bool) or not isinstance(value, int):
        raise InvalidMemoryLimitError(MEMORY_LIMIT_CONFIG_KEY)
    if value < MEMORY_LIMIT_FLOOR_MB or value > effective_ceiling:
        raise InvalidMemoryLimitError(str(value))
    return value


def effective_memory_limit_mb(
    config: dict[str, Any],
    max_mb: int | None,
) -> int | None:
    """The memory limit (MiB) a server runs under (issues #4772, #5042).

    The server's own ``memory_limit_mb`` when its config carries one, else the
    operator's ``memory_limit.max_mb``: a blank limit means the ceiling, not "no
    limit". An own limit above ``max_mb`` (stored before the operator lowered it)
    is clamped to it; the stored value is left as it is. ``None`` only when
    neither is set. The ceiling is read here, at each use, rather than stored on
    the row, so a later change of ``max_mb`` reaches every server at its next
    start.
    """

    own = memory_limit_from_config(config)
    if own is None:
        return max_mb
    if max_mb is not None and own > max_mb:
        return max_mb
    return own

"""The ``LiveJarReferences`` seam: which pooled JARs a live server row still needs.

The reference set the JAR-pool GC diffs the pool against. A pooled JAR
(content-addressed by SHA-256) is LIVE iff some server row's config records it as its
resolved JAR (``resolved_jar_sha256``): the hydrate endpoint splices that exact pooled
JAR into the working-set tar at transfer time (dataplane/api/transfers.py). Snapshots
and backups do NOT pin pool JARs: the Worker's snapshot packs ``server.jar`` with the
rest of the working dir, and a start pools the JAR again if it is gone.

The server rows are owned by the *servers* context, which the versions domain must not
import. So this is a versions-owned Port whose adapter reads the servers repository —
keeping the GC use case context-free, the same posture as the versions ``JarPool`` seam
over storage's ``JarStore``.
"""

from __future__ import annotations

import abc


class LiveJarReferences(abc.ABC):
    """Port: the set of pooled-JAR content keys live server rows still reference."""

    @abc.abstractmethod
    async def live(self) -> set[str]:
        """Return every resolved-JAR content key (lowercase-hex SHA-256) in use.

        One key per distinct value; a key shared by many servers appears once.
        Servers with no resolved JAR recorded contribute nothing.
        """

"""The servers-side JAR-provisioning seam (the start path's view of the catalog).

Start ensures the resolved server JAR is in the content-addressed pool before
placement/dispatch: when no JAR can be had (none downloads and passes the check its
source allows, and none is pooled to fall back to), the start fails before any Worker is
touched. The servers domain/application may not import the versions or storage contexts
(import-linter contract), so they depend on this narrow Port; the wiring binds it to a
versions-``EnsureJar``-backed adapter that fetches the JAR, checks it against the digest
its source publishes, if any, and stores it.

The returned content key (the JAR's SHA-256, a plain string) is recorded on the server,
so a later start can skip the download of an unchanged build and the hydrate tar can
inject the right JAR.
"""

from __future__ import annotations

import abc
from dataclasses import dataclass


class JarProvisioningError(Exception):
    """The resolved JAR could not be fetched / verified / stored.

    Wraps any versions-context failure (catalog unavailable, hash mismatch,
    download error) and a store outage while the JAR is pooled, so the lifecycle
    layer surfaces one typed start failure without importing the versions domain.
    The edge maps it to a clean failure before placement.
    """


@dataclass(frozen=True)
class ProvisionedJar:
    """Result of a JAR provisioning: the pool content key and source fingerprint."""

    key: str
    source: str | None


class JarProvisioner(abc.ABC):
    """Port: ensure the resolved JAR is pooled; return its content key (FR-VER-3)."""

    @abc.abstractmethod
    async def ensure(
        self,
        *,
        server_type: str,
        version: str,
        known_key: str | None,
        known_source: str | None = None,
    ) -> ProvisionedJar:
        """Ensure the JAR for ``(server_type, version)`` is pooled; return its key.

        ``known_key`` and ``known_source`` are the content key and the source
        fingerprint the server's last start recorded, if any. While the JAR is still
        pooled under ``known_key``, the download is skipped when they show the same
        build, and a failed resolve or download falls back to it. Raises
        :class:`JarProvisioningError` when there is no such JAR to fall back to, or the
        pool's store fails.
        """

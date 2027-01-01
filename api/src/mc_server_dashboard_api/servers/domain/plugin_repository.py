"""Persistence Port for plugin metadata.

The ``PluginRepository`` the plugin use cases depend on; a concrete
async-SQLAlchemy adapter implements it on the unit-of-work's session. Lookups
return ``None`` when absent rather than raising, so callers decide policy
(mirroring :class:`BackupRepository`).
"""

from __future__ import annotations

import abc
from collections.abc import Iterable
from typing import NamedTuple

from mc_server_dashboard_api.servers.domain.plugin import (
    PluginId,
    PluginSource,
    ServerPlugin,
)
from mc_server_dashboard_api.servers.domain.value_objects import CommunityId, ServerId


class CatalogProvenance(NamedTuple):
    """Structured return for catalog-provenance recovery lookups."""

    source: PluginSource
    project_id: str
    source_version_id: str | None
    version_number: str | None


class PluginRepository(abc.ABC):
    """Port: persistence for :class:`ServerPlugin` metadata rows."""

    @abc.abstractmethod
    async def add(self, plugin: ServerPlugin) -> None:
        """Stage a new plugin row for persistence within the current transaction."""

    @abc.abstractmethod
    async def get_by_id(
        self, server_id: ServerId, plugin_id: PluginId
    ) -> ServerPlugin | None:
        """Return the plugin with ``plugin_id`` scoped to ``server_id``, or ``None``."""

    @abc.abstractmethod
    async def list_for_server(self, server_id: ServerId) -> list[ServerPlugin]:
        """Return a server's plugins ordered by display_name."""

    @abc.abstractmethod
    async def enabled_geyser_server_ids(
        self, server_ids: Iterable[ServerId]
    ) -> set[ServerId]:
        """Return the subset of ``server_ids`` with a Geyser copy the server loads.

        The batched counterpart to ``list_for_server``: a caller that
        must classify many servers' Bedrock-joinable state at once (the servers list
        response gate) uses this instead of one ``list_for_server`` call per server,
        so listing a community's servers stays a fixed number of queries regardless
        of how many servers it has. Applies the same Geyser predicate as the
        single-server callers (``has_enabled_geyser``).
        """

    @abc.abstractmethod
    async def delete(self, plugin_id: PluginId) -> None:
        """Delete the plugin row."""

    @abc.abstractmethod
    async def get_by_rel_path(
        self, server_id: ServerId, rel_path: str
    ) -> ServerPlugin | None:
        """Return the plugin occupying ``rel_path`` scoped to ``server_id``.

        Returns ``None`` when the slot is empty. A trailing ``.disabled`` suffix, in
        any case, is normalized on both the query and the stored path,
        so a clean path and its disabled variant share one
        per-server slot: a disabled plugin still blocks a same-named install.
        """

    @abc.abstractmethod
    async def update(self, plugin: ServerPlugin) -> None:
        """Full entity update of the plugin row; the UPDATE runs inside this call.

        Not a staged write: ``uq_server_plugin_server_rel`` is enforced here
        rather than at the unit of work's commit, so a racer that took the
        target ``rel_path`` between the caller's collision pre-check and this
        write raises :class:`PluginAlreadyExistsError`.
        """

    @abc.abstractmethod
    async def list_catalog_plugins(self, server_id: ServerId) -> list[ServerPlugin]:
        """Return catalog-sourced plugins with a non-null source_project_id.

        Catalog-sourced means MODRINTH or GEYSER (see ``CATALOG_SOURCES``): both
        resolve their latest version through the catalog seam, so both are
        update-checkable. LOCAL uploads are excluded.
        """

    @abc.abstractmethod
    async def get_by_source_project_id(
        self, server_id: ServerId, source_project_id: str
    ) -> ServerPlugin | None:
        """Return the plugin with ``source_project_id`` scoped to ``server_id``.

        Returns ``None`` when no plugin on the server originates from the given
        catalog project. Used to prevent installing two versions of the same catalog
        project on one server.
        """

    @abc.abstractmethod
    async def all_sha256s(self) -> set[str]:
        """Return every distinct non-null ``sha256`` across all servers.

        The plugin-cache GC's reference set: a cached blob
        whose sha256 is in this set is still referenced by at least one
        installed plugin and must not be reclaimed. The jar of a row before an owed
        change (``previous``) is referenced too, as the change can be taken back.
        """

    @abc.abstractmethod
    async def servers_with_owed_changes(self) -> set[ServerId]:
        """Return the servers with a plugin whose change owes its file step.

        Those are the plugins whose ``previous`` is set.
        """

    @abc.abstractmethod
    async def servers_with_facts_not_by(self, parser: str) -> set[ServerId]:
        """Return the servers with a plugin whose ``manifest_parser`` is not ``parser``.

        A ``None`` one is not.
        """

    @abc.abstractmethod
    async def update_manifest_facts(self, plugin: ServerPlugin) -> None:
        """Write the fields a parse of the jar gives, ``side`` left out.

        Those are ``mod_identifier``, ``provides``, ``aliases``, ``provided_versions``,
        ``dependencies``, ``mc_versions``, ``mod_sides`` and ``manifest_parser``.
        Nothing is written to a row that by now has another jar, or owes a change
        (``previous``), or is gone: the caller holds no lock.
        """

    @abc.abstractmethod
    async def find_catalog_provenance_by_sha512(
        self, checksum_sha512: str, *, community_id: CommunityId
    ) -> CatalogProvenance | None:
        """Return catalog provenance for a known SHA-512.

        Returns a :class:`CatalogProvenance` when a catalog-sourced plugin with
        a matching checksum exists on a server of ``community_id``, or ``None`` when
        no match is found.

        The provenance-recovery lookup behind ghost re-ingestion:
        a jar re-ingested after a backup restore carries no DB row of its own, so
        its origin is matched against the checksum of a catalog-sourced plugin
        (``source`` in ``CATALOG_SOURCES``, non-null ``source_project_id``)
        on the community's own servers, using the ``ix_server_plugin_checksum_sha512``
        index. Another community's rows are never read: they can name any project for
        a jar, and what that community installed is not this one's to see.
        ``source_version_id`` and ``version_number`` are recovered alongside
        so that the update check does not report a spurious update. On ``None`` the
        caller marks the row provenance-unknown instead of asserting ``local``.
        """

    @abc.abstractmethod
    async def find_catalog_version_by_sha512(
        self,
        checksum_sha512: str,
        *,
        community_id: CommunityId,
        source: PluginSource,
        project_id: str,
    ) -> tuple[str, str | None] | None:
        """Return ``(source_version_id, version_number)`` of a jar with this SHA-512.

        The version a plugin of ``source`` and ``project_id``, on a server of
        ``community_id``, records for the jar with ``checksum_sha512``; a row that
        records no version is not a match. ``None`` when there is none. A backup restore
        reads it for a row whose jar came back with other bytes. Another community's
        rows are never read, as for :meth:`find_catalog_provenance_by_sha512`.
        """

    @abc.abstractmethod
    async def find_sha256_by_sha512(self, checksum_sha512: str) -> str | None:
        """Return a cached SHA-256 content address for a known SHA-512, or ``None``.

        The download-cache lookup: a Modrinth version's published
        SHA-512 maps to the SHA-256 of an already-cached jar, so the same version
        is served from the cache instead of being re-downloaded per server.
        """

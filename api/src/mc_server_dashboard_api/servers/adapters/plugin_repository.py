"""Async-SQLAlchemy implementation of the ``PluginRepository`` Port.

Works on an ``AsyncSession`` owned by the enclosing ``UnitOfWork``; it stages
rows and runs reads but never commits -- commit is the unit of work's job.
Rows are translated to/from the framework-free domain entity here.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable
from typing import cast

from sqlalchemy import delete, distinct, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from mc_server_dashboard_api.servers.adapters.integrity import (
    translate_integrity_error,
)
from mc_server_dashboard_api.servers.adapters.models import ServerModel
from mc_server_dashboard_api.servers.adapters.plugin_models import ServerPluginModel
from mc_server_dashboard_api.servers.domain.plugin import (
    CATALOG_SOURCES,
    LoaderType,
    PluginId,
    PluginSide,
    PluginSource,
    ServerPlugin,
    has_enabled_geyser,
    strip_disabled_suffix,
)
from mc_server_dashboard_api.servers.domain.plugin_repository import (
    CatalogProvenance,
    PluginRepository,
)
from mc_server_dashboard_api.servers.domain.value_objects import CommunityId, ServerId


def _to_plugin(row: ServerPluginModel) -> ServerPlugin:
    return ServerPlugin(
        id=PluginId(row.id),
        server_id=ServerId(row.server_id),
        rel_path=row.rel_path,
        filename=row.filename,
        display_name=row.display_name,
        description=row.description,
        loader_type=LoaderType(row.loader_type),
        source=PluginSource(row.source),
        source_project_id=row.source_project_id,
        source_version_id=row.source_version_id,
        version_number=row.version_number,
        checksum_sha512=row.checksum_sha512,
        sha256=row.sha256,
        size_bytes=row.size_bytes,
        enabled=row.enabled,
        installed_by=row.installed_by,
        created_at=row.created_at,
        updated_at=row.updated_at,
        mod_identifier=row.mod_identifier,
        provides=row.provides or [],
        aliases=row.aliases,
        provided_versions=row.provided_versions or {},
        dependencies=row.dependencies or [],
        mc_versions=row.mc_versions or [],
        side=cast(PluginSide, row.side),
        mod_sides=cast(dict[str, PluginSide] | None, row.mod_sides),
        catalog_dependencies=row.catalog_dependencies or [],
        manifest_parser=row.manifest_parser,
        previous=row.previous,
    )


class SqlAlchemyPluginRepository(PluginRepository):
    """:class:`PluginRepository` adapter over an ``AsyncSession``."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def add(self, plugin: ServerPlugin) -> None:
        self._session.add(
            ServerPluginModel(
                id=plugin.id.value,
                server_id=plugin.server_id.value,
                rel_path=plugin.rel_path,
                filename=plugin.filename,
                display_name=plugin.display_name,
                description=plugin.description,
                loader_type=plugin.loader_type.value,
                source=plugin.source.value,
                source_project_id=plugin.source_project_id,
                source_version_id=plugin.source_version_id,
                version_number=plugin.version_number,
                checksum_sha512=plugin.checksum_sha512,
                sha256=plugin.sha256,
                size_bytes=plugin.size_bytes,
                enabled=plugin.enabled,
                installed_by=plugin.installed_by,
                created_at=plugin.created_at,
                updated_at=plugin.updated_at,
                mod_identifier=plugin.mod_identifier,
                provides=plugin.provides,
                aliases=plugin.aliases,
                provided_versions=plugin.provided_versions,
                dependencies=plugin.dependencies,
                mc_versions=plugin.mc_versions,
                side=plugin.side,
                mod_sides=plugin.mod_sides,
                catalog_dependencies=plugin.catalog_dependencies,
                manifest_parser=plugin.manifest_parser,
                previous=plugin.previous,
            )
        )

    async def get_by_id(
        self, server_id: ServerId, plugin_id: PluginId
    ) -> ServerPlugin | None:
        stmt = select(ServerPluginModel).where(
            ServerPluginModel.id == plugin_id.value,
            ServerPluginModel.server_id == server_id.value,
        )
        row = (await self._session.execute(stmt)).scalar_one_or_none()
        return _to_plugin(row) if row is not None else None

    async def list_for_server(self, server_id: ServerId) -> list[ServerPlugin]:
        stmt = (
            select(ServerPluginModel)
            .where(ServerPluginModel.server_id == server_id.value)
            .order_by(ServerPluginModel.display_name, ServerPluginModel.id)
        )
        rows = (await self._session.execute(stmt)).scalars().all()
        return [_to_plugin(row) for row in rows]

    async def enabled_geyser_server_ids(
        self, server_ids: Iterable[ServerId]
    ) -> set[ServerId]:
        ids = [server_id.value for server_id in server_ids]
        if not ids:
            return set()
        # One query for every server in ``ids``, rather than a list_for_server() per
        # server, so the servers list response gate does not add a per-row query. Rows
        # are grouped by server_id and classified with the same has_enabled_geyser()
        # predicate list_for_server() callers use.
        stmt = select(ServerPluginModel).where(ServerPluginModel.server_id.in_(ids))
        rows = (await self._session.execute(stmt)).scalars().all()
        grouped: dict[uuid.UUID, list[ServerPlugin]] = {}
        for row in rows:
            grouped.setdefault(row.server_id, []).append(_to_plugin(row))
        return {
            ServerId(server_id)
            for server_id, plugins in grouped.items()
            if has_enabled_geyser(plugins)
        }

    async def delete(self, plugin_id: PluginId) -> None:
        stmt = delete(ServerPluginModel).where(ServerPluginModel.id == plugin_id.value)
        await self._session.execute(stmt)

    async def get_by_rel_path(
        self, server_id: ServerId, rel_path: str
    ) -> ServerPlugin | None:
        # Normalize the .disabled suffix so a clean path and its disabled variant share
        # the same per-server slot: a disabled plugin still occupies its base filename
        # and must block a same-named install. Prefer an exact-path match so the
        # collision guards see the row actually at the queried path rather than its
        # (self-excluded) suffix sibling. The suffix is read in any case, so the rows
        # that start with the clean path are matched to the slot here rather than in
        # SQL.
        clean = strip_disabled_suffix(rel_path)
        stmt = select(ServerPluginModel).where(
            ServerPluginModel.server_id == server_id.value,
            ServerPluginModel.rel_path.startswith(clean, autoescape=True),
        )
        rows = [
            r
            for r in (await self._session.execute(stmt)).scalars().all()
            if strip_disabled_suffix(r.rel_path) == clean
        ]
        row = next((r for r in rows if r.rel_path == rel_path), None)
        if row is None:
            row = next(iter(rows), None)
        return _to_plugin(row) if row is not None else None

    async def update(self, plugin: ServerPlugin) -> None:
        stmt = (
            update(ServerPluginModel)
            .where(ServerPluginModel.id == plugin.id.value)
            .values(
                rel_path=plugin.rel_path,
                filename=plugin.filename,
                display_name=plugin.display_name,
                description=plugin.description,
                loader_type=plugin.loader_type.value,
                source=plugin.source.value,
                source_project_id=plugin.source_project_id,
                source_version_id=plugin.source_version_id,
                version_number=plugin.version_number,
                checksum_sha512=plugin.checksum_sha512,
                sha256=plugin.sha256,
                size_bytes=plugin.size_bytes,
                enabled=plugin.enabled,
                installed_by=plugin.installed_by,
                updated_at=plugin.updated_at,
                mod_identifier=plugin.mod_identifier,
                provides=plugin.provides,
                aliases=plugin.aliases,
                provided_versions=plugin.provided_versions,
                dependencies=plugin.dependencies,
                mc_versions=plugin.mc_versions,
                side=plugin.side,
                mod_sides=plugin.mod_sides,
                catalog_dependencies=plugin.catalog_dependencies,
                manifest_parser=plugin.manifest_parser,
                previous=plugin.previous,
            )
        )
        # The UPDATE executes -- and violates uq_server_plugin_server_rel --
        # immediately, so a racer that took the target rel_path between the use case's
        # collision pre-check and this write surfaces here rather than at the
        # translating commit.
        try:
            await self._session.execute(stmt)
        except IntegrityError as exc:
            translate_integrity_error(exc)
            raise

    async def list_catalog_plugins(self, server_id: ServerId) -> list[ServerPlugin]:
        stmt = (
            select(ServerPluginModel)
            .where(
                ServerPluginModel.server_id == server_id.value,
                ServerPluginModel.source.in_(
                    sorted(source.value for source in CATALOG_SOURCES)
                ),
                ServerPluginModel.source_project_id.is_not(None),
            )
            .order_by(ServerPluginModel.display_name, ServerPluginModel.id)
        )
        rows = (await self._session.execute(stmt)).scalars().all()
        return [_to_plugin(row) for row in rows]

    async def get_by_source_project_id(
        self, server_id: ServerId, source_project_id: str
    ) -> ServerPlugin | None:
        stmt = select(ServerPluginModel).where(
            ServerPluginModel.server_id == server_id.value,
            ServerPluginModel.source_project_id == source_project_id,
        )
        row = (await self._session.execute(stmt)).scalars().first()
        return _to_plugin(row) if row is not None else None

    async def all_sha256s(self) -> set[str]:
        stmt = select(distinct(ServerPluginModel.sha256)).where(
            ServerPluginModel.sha256.is_not(None)
        )
        rows = (await self._session.execute(stmt)).scalars().all()
        # A change that is taken back needs the jar of the row before it.
        before = ServerPluginModel.previous["row"]["sha256"].astext
        owed = await self._session.execute(select(before).where(before.is_not(None)))
        # The WHERE clauses guarantee no None values; the filter satisfies mypy.
        return {r for r in (*rows, *owed.scalars()) if r is not None}

    async def servers_with_owed_changes(self) -> set[ServerId]:
        owed = ServerPluginModel.previous.is_not(None)
        stmt = select(ServerPluginModel.server_id).where(owed).distinct()
        return {ServerId(r) for r in (await self._session.execute(stmt)).scalars()}

    async def servers_with_facts_not_by(self, parser: str) -> set[ServerId]:
        stale = ServerPluginModel.manifest_parser.is_distinct_from(parser)
        stmt = select(ServerPluginModel.server_id).where(stale).distinct()
        return {ServerId(r) for r in (await self._session.execute(stmt)).scalars()}

    async def update_manifest_facts(self, plugin: ServerPlugin) -> None:
        model = ServerPluginModel
        await self._session.execute(
            update(model)
            .where(
                model.id == plugin.id.value,
                model.sha256.is_not_distinct_from(plugin.sha256),
                model.checksum_sha512.is_not_distinct_from(plugin.checksum_sha512),
                model.previous.is_(None),
            )
            .values(
                mod_identifier=plugin.mod_identifier,
                provides=plugin.provides,
                aliases=plugin.aliases,
                provided_versions=plugin.provided_versions,
                dependencies=plugin.dependencies,
                mc_versions=plugin.mc_versions,
                mod_sides=plugin.mod_sides,
                manifest_parser=plugin.manifest_parser,
            )
        )

    async def find_catalog_provenance_by_sha512(
        self, checksum_sha512: str, *, community_id: CommunityId
    ) -> CatalogProvenance | None:
        stmt = (
            select(
                ServerPluginModel.source,
                ServerPluginModel.source_project_id,
                ServerPluginModel.source_version_id,
                ServerPluginModel.version_number,
            )
            .join(ServerModel, ServerModel.id == ServerPluginModel.server_id)
            .where(
                ServerModel.community_id == community_id.value,
                ServerPluginModel.checksum_sha512 == checksum_sha512,
                ServerPluginModel.source.in_(
                    sorted(source.value for source in CATALOG_SOURCES)
                ),
                ServerPluginModel.source_project_id.is_not(None),
            )
            .order_by(ServerPluginModel.id)
            .limit(1)
        )
        row = (await self._session.execute(stmt)).first()
        if row is None:
            return None
        source, project_id, version_id, version_num = row
        assert project_id is not None
        return CatalogProvenance(
            PluginSource(source), project_id, version_id, version_num
        )

    async def find_catalog_version_by_sha512(
        self,
        checksum_sha512: str,
        *,
        community_id: CommunityId,
        source: PluginSource,
        project_id: str,
    ) -> tuple[str, str | None] | None:
        stmt = (
            select(
                ServerPluginModel.source_version_id,
                ServerPluginModel.version_number,
            )
            .join(ServerModel, ServerModel.id == ServerPluginModel.server_id)
            .where(
                ServerModel.community_id == community_id.value,
                ServerPluginModel.checksum_sha512 == checksum_sha512,
                ServerPluginModel.source == source.value,
                ServerPluginModel.source_project_id == project_id,
                ServerPluginModel.source_version_id.is_not(None),
            )
            .order_by(ServerPluginModel.id)
            .limit(1)
        )
        row = (await self._session.execute(stmt)).first()
        if row is None:
            return None
        version_id, version_number = row
        assert version_id is not None
        return version_id, version_number

    async def find_sha256_by_sha512(self, checksum_sha512: str) -> str | None:
        stmt = (
            select(ServerPluginModel.sha256)
            .where(
                ServerPluginModel.checksum_sha512 == checksum_sha512,
                ServerPluginModel.sha256.is_not(None),
            )
            .limit(1)
        )
        return (await self._session.execute(stmt)).scalar_one_or_none()

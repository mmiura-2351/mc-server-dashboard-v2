"""Unit tests for plugin dependency auto-resolution.

A required dependency is ``already_satisfied`` by the server's installed set, needs a
disabled plugin enabled (``needs_enable``), is a ``needs_import`` from Modrinth, or
is left unresolved (``unresolvable``, ``depth_exceeded``). Tests cover the pure
classifier, the Modrinth catalog enrichment, the transitive closure walk with conflict
blocking, and the plan/apply use cases.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import hashlib
import io
import json
import threading
import uuid
import zipfile
from collections import Counter
from dataclasses import replace
from typing import Any

import pytest

from mc_server_dashboard_api.servers.application import (
    plugin_resolution,
    plugin_validation,
)
from mc_server_dashboard_api.servers.application.catalog import InstallFromCatalog
from mc_server_dashboard_api.servers.application.plugin_manifest import parse_manifest
from mc_server_dashboard_api.servers.application.plugin_resolution import (
    ApplyPluginResolution,
    ResolvePluginDependencies,
    resolve_closure,
    resolve_dependencies,
    resolve_imports_from_catalog,
)
from mc_server_dashboard_api.servers.application.plugin_validation import (
    validate_plugin_set,
)
from mc_server_dashboard_api.servers.application.plugins import ValidatePluginSet
from mc_server_dashboard_api.servers.application.version_range import MAX_RANGE_CHARS
from mc_server_dashboard_api.servers.domain.catalog_provider import (
    CatalogDependency,
    CatalogFile,
    CatalogProject,
    CatalogSearchResponse,
    CatalogVersion,
)
from mc_server_dashboard_api.servers.domain.entities import Server
from mc_server_dashboard_api.servers.domain.errors import (
    ServerAssignedError,
    ServerFilesUnsettledError,
    ServerNotFoundError,
)
from mc_server_dashboard_api.servers.domain.plugin import (
    LoaderType,
    PluginId,
    PluginSide,
    PluginSource,
    ServerPlugin,
)
from mc_server_dashboard_api.servers.domain.value_objects import (
    CommunityId,
    DesiredState,
    ObservedState,
    ServerId,
    ServerName,
    ServerType,
    WorkerId,
)
from tests.servers.fakes import (
    FakeCatalogProvider,
    FakeClock,
    FakeFileStore,
    FakePluginCacheStore,
    FakeUnitOfWork,
)

_NOW = dt.datetime(2026, 6, 20, 12, 0, 0, tzinfo=dt.timezone.utc)
_COMMUNITY = CommunityId(uuid.uuid4())


def _server(
    *,
    server_type: ServerType = ServerType.FABRIC,
    mc_version: str = "1.20.4",
    running: bool = False,
) -> Server:
    state = ObservedState.RUNNING if running else ObservedState.STOPPED
    desired = DesiredState.RUNNING if running else DesiredState.STOPPED
    return Server(
        id=ServerId.new(),
        community_id=_COMMUNITY,
        name=ServerName("test-server"),
        mc_edition="java",
        mc_version=mc_version,
        server_type=server_type,
        config={},
        desired_state=desired,
        observed_state=state,
        observed_at=None,
        assigned_worker_id=None,
        created_at=_NOW,
        updated_at=_NOW,
    )


def _dep(
    mod_identifier: str,
    *,
    required: bool = True,
    version_range: str = "",
    conflict: bool = False,
    project_id: str | None = None,
) -> dict[str, object]:
    dep: dict[str, object] = {
        "mod_identifier": mod_identifier,
        "version_range": version_range,
        "required": required,
        "conflict": conflict,
    }
    if project_id is not None:
        dep["project_id"] = project_id
    return dep


def _plugin(
    *,
    server_id: ServerId,
    mod_identifier: str | None = "mod-a",
    provides: list[str] | None = None,
    version: str = "1.0.0",
    dependencies: list[dict[str, object]] | None = None,
    mc_versions: list[str] | None = None,
    source: PluginSource = PluginSource.LOCAL,
    source_project_id: str | None = None,
    catalog_dependencies: list[dict[str, object]] | None = None,
    enabled: bool = True,
    display_name: str | None = None,
) -> ServerPlugin:
    return ServerPlugin(
        id=PluginId.new(),
        server_id=server_id,
        rel_path=f"mods/{mod_identifier or 'plugin'}.jar",
        filename=f"{mod_identifier or 'plugin'}.jar",
        display_name=display_name or mod_identifier or "plugin",
        description=None,
        loader_type=LoaderType.MOD,
        source=source,
        source_project_id=source_project_id,
        source_version_id=None,
        version_number=None,
        checksum_sha512=None,
        sha256=None,
        size_bytes=10,
        enabled=enabled,
        installed_by=None,
        created_at=_NOW,
        updated_at=_NOW,
        mod_identifier=mod_identifier,
        provides=provides or [],
        # The jar's declared version, for its own id and each alias.
        provided_versions=(
            {pid: [version] for pid in [mod_identifier, *(provides or [])]}
            if mod_identifier
            else {}
        ),
        dependencies=dependencies or [],
        mc_versions=mc_versions if mc_versions is not None else ["1.20.4"],
        catalog_dependencies=catalog_dependencies or [],
    )


def _catalog_dep(
    project_id: str,
    *,
    required: bool = True,
    slug: str | None = None,
    title: str | None = None,
) -> dict[str, object]:
    return {
        "project_id": project_id,
        "required": required,
        "slug": slug,
        "title": title,
    }


def _incompatible_catalog_dep(
    project_id: str,
    *,
    slug: str | None = None,
    title: str | None = None,
) -> dict[str, object]:
    return {
        "project_id": project_id,
        "incompatible": True,
        "slug": slug,
        "title": title,
    }


def _fabric_jar(
    *,
    mod_id: str,
    version: str = "0.92.0",
    depends: dict[str, str] | None = None,
    provides: list[str] | None = None,
    environment: str = "*",
) -> bytes:
    """A jar whose ``fabric.mod.json`` declares ``mod_id`` (and optional depends).

    The apply path installs the jar and re-parses its manifest, so the re-plan
    only recognizes the imported dep as ``already_satisfied`` when the jar's
    declared id matches the dep identifier.
    """

    manifest: dict[str, object] = {
        "id": mod_id,
        "version": version,
        "environment": environment,
    }
    if depends:
        manifest["depends"] = depends
    if provides:
        manifest["provides"] = provides
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("fabric.mod.json", json.dumps(manifest))
    return buf.getvalue()


def _project(
    *,
    project_id: str = "FABRICAPI",
    slug: str = "fabric-api",
    title: str = "Fabric API",
) -> CatalogProject:
    return CatalogProject(
        project_id=project_id,
        slug=slug,
        title=title,
        description="A core library",
        body="",
        author="FabricMC",
        icon_url=None,
        downloads=1_000_000,
        categories=["library"],
        game_versions=["1.20.4"],
        loaders=["fabric"],
    )


def _version(
    *,
    version_id: str = "VER1",
    version_number: str = "0.92.0",
    filename: str = "fabric-api-0.92.0.jar",
    file_content: bytes = b"fabric-api-jar",
    game_versions: list[str] | None = None,
    dependencies: list[CatalogDependency] | None = None,
    date_published: str = "2024-01-15T12:00:00Z",
) -> CatalogVersion:
    return CatalogVersion(
        version_id=version_id,
        version_number=version_number,
        name=f"Fabric API {version_number}",
        game_versions=game_versions or ["1.20.4"],
        loaders=["fabric"],
        files=[
            CatalogFile(
                url=f"https://cdn.modrinth.com/data/{filename}",
                filename=filename,
                size=len(file_content),
                sha512=hashlib.sha512(file_content).hexdigest(),
                primary=True,
            )
        ],
        date_published=date_published,
        dependencies=dependencies or [],
    )


class TestResolveDependencies:
    def test_no_plugins_yields_empty_plan(self) -> None:
        plan = resolve_dependencies(
            server_type="fabric", mc_version="1.20.4", plugins=[]
        )
        assert plan.entries == []

    def test_already_satisfied_when_present_in_set_in_range(self) -> None:
        sid = ServerId.new()
        a = _plugin(
            server_id=sid,
            mod_identifier="mod-a",
            dependencies=[_dep("fabric-api", version_range=">=0.90.0")],
        )
        fabric = _plugin(server_id=sid, mod_identifier="fabric-api", version="0.92.0")
        plan = resolve_dependencies(
            server_type="fabric", mc_version="1.20.4", plugins=[a, fabric]
        )
        entry = next(e for e in plan.entries if e.dep_identifier == "fabric-api")
        assert entry.status == "already_satisfied"

    def test_already_satisfied_via_provides_alias(self) -> None:
        sid = ServerId.new()
        a = _plugin(
            server_id=sid,
            mod_identifier="mod-a",
            dependencies=[_dep("fabric-api")],
        )
        host = _plugin(server_id=sid, mod_identifier="qsl", provides=["fabric-api"])
        plan = resolve_dependencies(
            server_type="fabric", mc_version="1.20.4", plugins=[a, host]
        )
        entry = next(e for e in plan.entries if e.dep_identifier == "fabric-api")
        assert entry.status == "already_satisfied"

    def test_missing_dep_needs_import(self) -> None:
        sid = ServerId.new()
        a = _plugin(
            server_id=sid,
            mod_identifier="mod-a",
            dependencies=[_dep("fabric-api")],
        )
        plan = resolve_dependencies(
            server_type="fabric", mc_version="1.20.4", plugins=[a]
        )
        entry = next(e for e in plan.entries if e.dep_identifier == "fabric-api")
        assert entry.status == "needs_import"

    def test_present_out_of_range_needs_import(self) -> None:
        sid = ServerId.new()
        a = _plugin(
            server_id=sid,
            mod_identifier="mod-a",
            dependencies=[_dep("fabric-api", version_range=">=0.95.0")],
        )
        fabric = _plugin(server_id=sid, mod_identifier="fabric-api", version="0.92.0")
        plan = resolve_dependencies(
            server_type="fabric", mc_version="1.20.4", plugins=[a, fabric]
        )
        entry = next(e for e in plan.entries if e.dep_identifier == "fabric-api")
        assert entry.status == "needs_import"

    def test_optional_dep_is_not_resolved(self) -> None:
        sid = ServerId.new()
        a = _plugin(
            server_id=sid,
            mod_identifier="mod-a",
            dependencies=[_dep("optional-lib", required=False)],
        )
        plan = resolve_dependencies(
            server_type="fabric", mc_version="1.20.4", plugins=[a]
        )
        assert plan.entries == []

    def test_conflict_edge_is_not_a_required_dep(self) -> None:
        sid = ServerId.new()
        a = _plugin(
            server_id=sid,
            mod_identifier="mod-a",
            dependencies=[_dep("rival", required=True, conflict=True)],
        )
        plan = resolve_dependencies(
            server_type="fabric", mc_version="1.20.4", plugins=[a]
        )
        assert all(e.dep_identifier != "rival" for e in plan.entries)

    def test_validation_block_echoed(self) -> None:
        sid = ServerId.new()
        a = _plugin(
            server_id=sid,
            mod_identifier="mod-a",
            dependencies=[_dep("fabric-api")],
        )
        plan = resolve_dependencies(
            server_type="fabric", mc_version="1.20.4", plugins=[a]
        )
        assert any(m.depends_on == "fabric-api" for m in plan.validation.missing_deps)


class TestResolveImportsFromCatalog:
    async def test_resolves_needs_import_via_search_fallback(self) -> None:
        sid = ServerId.new()
        a = _plugin(
            server_id=sid,
            mod_identifier="mod-a",
            dependencies=[_dep("fabric-api")],
        )
        plan = resolve_dependencies(
            server_type="fabric", mc_version="1.20.4", plugins=[a]
        )
        catalog = FakeCatalogProvider()
        catalog.seed_project(_project(), versions=[_version()])

        enriched = await resolve_imports_from_catalog(
            plan,
            catalog=catalog,
            server_type="fabric",
            mc_version="1.20.4",
            plugins=[a],
        )
        entry = next(e for e in enriched.entries if e.dep_identifier == "fabric-api")
        assert entry.status == "needs_import"
        assert entry.will_import is not None
        assert entry.will_import.project_id == "FABRICAPI"
        assert entry.will_import.version_id == "VER1"

    async def test_resolves_via_captured_project_id(self) -> None:
        sid = ServerId.new()
        a = _plugin(
            server_id=sid,
            mod_identifier="mod-a",
            dependencies=[_dep("fabric-api", project_id="FABRICAPI")],
        )
        plan = resolve_dependencies(
            server_type="fabric", mc_version="1.20.4", plugins=[a]
        )
        catalog = FakeCatalogProvider()
        # Seed only by project id -- a search would not match (no slug seeded for
        # search), so resolution must use the captured project_id directly.
        catalog.seed_project(_project(slug="different-slug"), versions=[_version()])

        enriched = await resolve_imports_from_catalog(
            plan,
            catalog=catalog,
            server_type="fabric",
            mc_version="1.20.4",
            plugins=[a],
        )
        entry = next(e for e in enriched.entries if e.dep_identifier == "fabric-api")
        assert entry.status == "needs_import"
        assert entry.will_import is not None
        assert entry.will_import.project_id == "FABRICAPI"

    @pytest.mark.parametrize(
        "version_range",
        [
            pytest.param("", id="any"),
            # It parses and excludes both, but is longer than the cap, so it is not
            # compared, as an unparseable range is not.
            pytest.param(
                ">=1.0.0" + " >=0.0.0" * (MAX_RANGE_CHARS // 8), id="over-the-cap"
            ),
        ],
    )
    async def test_picks_newest_satisfying_version(self, version_range: str) -> None:
        sid = ServerId.new()
        a = _plugin(
            server_id=sid,
            mod_identifier="mod-a",
            dependencies=[
                _dep("fabric-api", version_range=version_range, project_id="FABRICAPI")
            ],
        )
        plan = resolve_dependencies(
            server_type="fabric", mc_version="1.20.4", plugins=[a]
        )
        catalog = FakeCatalogProvider()
        catalog.seed_project(
            _project(),
            versions=[
                _version(version_id="OLD", version_number="0.90.0"),
                _version(version_id="NEW", version_number="0.92.0"),
            ],
        )

        enriched = await resolve_imports_from_catalog(
            plan,
            catalog=catalog,
            server_type="fabric",
            mc_version="1.20.4",
            plugins=[a],
        )
        entry = next(e for e in enriched.entries if e.dep_identifier == "fabric-api")
        assert entry.will_import is not None
        assert entry.will_import.version_id == "NEW"

    async def test_of_labels_that_tie_picks_the_latest_published(self) -> None:
        # The labels differ only in semver build metadata, so they compare equal.
        # The older build has the larger version_id.
        sid = ServerId.new()
        a = _plugin(
            server_id=sid,
            mod_identifier="mod-a",
            dependencies=[_dep("fabric-api", project_id="FABRICAPI")],
        )
        plan = resolve_dependencies(
            server_type="fabric", mc_version="1.20.4", plugins=[a]
        )
        catalog = FakeCatalogProvider()
        catalog.seed_project(
            _project(),
            versions=[
                _version(
                    version_id="NEWER",
                    version_number="5.13.3-SNAPSHOT+1192",
                    date_published="2026-12-31T09:23:31.058408Z",
                ),
                _version(
                    version_id="OLDER",
                    version_number="5.13.3-SNAPSHOT+1177",
                    date_published="2026-12-23T12:16:34.320591Z",
                ),
            ],
        )

        enriched = await resolve_imports_from_catalog(
            plan,
            catalog=catalog,
            server_type="fabric",
            mc_version="1.20.4",
            plugins=[a],
        )
        entry = next(e for e in enriched.entries if e.dep_identifier == "fabric-api")
        assert entry.will_import is not None
        assert entry.will_import.version_id == "NEWER"

    async def test_stays_unresolvable_when_only_out_of_range(self) -> None:
        sid = ServerId.new()
        a = _plugin(
            server_id=sid,
            mod_identifier="mod-a",
            dependencies=[
                _dep("fabric-api", version_range=">=0.95.0", project_id="FABRICAPI")
            ],
        )
        plan = resolve_dependencies(
            server_type="fabric", mc_version="1.20.4", plugins=[a]
        )
        catalog = FakeCatalogProvider()
        catalog.seed_project(_project(), versions=[_version(version_number="0.92.0")])

        enriched = await resolve_imports_from_catalog(
            plan,
            catalog=catalog,
            server_type="fabric",
            mc_version="1.20.4",
            plugins=[a],
        )
        entry = next(e for e in enriched.entries if e.dep_identifier == "fabric-api")
        assert entry.status == "unresolvable"
        assert entry.will_import is None

    async def test_a_slug_that_differs_only_in_case_is_the_dependency(self) -> None:
        server = _server()
        app = _plugin(
            server_id=server.id, mod_identifier="App", dependencies=[_dep("WorldEdit")]
        )
        catalog = FakeCatalogProvider()
        catalog.seed_project(
            _project(project_id="WE", slug="worldedit"), versions=[_version()]
        )

        plan = await resolve_closure(
            server_type="paper", mc_version="1.20.4", plugins=[app], catalog=catalog
        )

        assert [
            (e.status, e.will_import and e.will_import.slug) for e in plan.entries
        ] == [("needs_import", "worldedit")]

    async def test_no_exact_slug_match_stays_unresolvable(self) -> None:
        sid = ServerId.new()
        a = _plugin(
            server_id=sid,
            mod_identifier="mod-a",
            dependencies=[_dep("fabric-api")],
        )
        plan = resolve_dependencies(
            server_type="fabric", mc_version="1.20.4", plugins=[a]
        )
        catalog = FakeCatalogProvider()
        # Only an unrelated-slug project is in the catalog -- no exact slug match.
        catalog.seed_project(
            _project(project_id="OTHER", slug="some-other-mod"),
            versions=[_version()],
        )

        enriched = await resolve_imports_from_catalog(
            plan,
            catalog=catalog,
            server_type="fabric",
            mc_version="1.20.4",
            plugins=[a],
        )
        entry = next(e for e in enriched.entries if e.dep_identifier == "fabric-api")
        assert entry.status == "unresolvable"

    async def test_per_dep_catalog_failure_is_isolated(self) -> None:
        sid = ServerId.new()
        a = _plugin(
            server_id=sid,
            mod_identifier="mod-a",
            dependencies=[_dep("fabric-api", project_id="FABRICAPI")],
        )
        plan = resolve_dependencies(
            server_type="fabric", mc_version="1.20.4", plugins=[a]
        )
        catalog = FakeCatalogProvider(unavailable=True)

        enriched = await resolve_imports_from_catalog(
            plan,
            catalog=catalog,
            server_type="fabric",
            mc_version="1.20.4",
            plugins=[a],
        )
        entry = next(e for e in enriched.entries if e.dep_identifier == "fabric-api")
        assert entry.status == "unresolvable"


def _seed(uow: FakeUnitOfWork, server: Server, *plugins: ServerPlugin) -> None:
    uow.servers.seed(server)
    for plugin in plugins:
        uow.plugins.seed(plugin)


async def test_a_plugin_set_is_not_checked_on_the_event_loop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    threads: list[threading.Thread] = []

    def recorded(plugins: list[ServerPlugin]) -> list[ServerPlugin]:
        threads.append(threading.current_thread())
        return plugins

    monkeypatch.setattr(plugin_resolution, "bounded_ranges", recorded)
    monkeypatch.setattr(plugin_validation, "bounded_ranges", recorded)
    server = _server()
    uow = FakeUnitOfWork()
    _seed(uow, server, _plugin(server_id=server.id, mod_identifier="mod-a"))

    await ValidatePluginSet(uow)(community_id=server.community_id, server_id=server.id)
    await ResolvePluginDependencies(uow, FakeCatalogProvider())(
        community_id=server.community_id, server_id=server.id
    )

    assert len(threads) == 3
    # Nor on the default executor, which every storage call shares.
    assert all(thread.name.startswith("plugin-check") for thread in threads)


class TestResolvePluginDependencies:
    async def test_plan_server_not_found(self) -> None:
        uow = FakeUnitOfWork()
        uc = ResolvePluginDependencies(uow, FakeCatalogProvider())
        with pytest.raises(ServerNotFoundError):
            await uc(community_id=_COMMUNITY, server_id=ServerId.new())

    async def test_plan_classifies_direct_dep(self) -> None:
        server = _server()
        uow = FakeUnitOfWork()
        a = _plugin(
            server_id=server.id,
            mod_identifier="mod-a",
            dependencies=[_dep("fabric-api", project_id="FABRICAPI")],
        )
        _seed(uow, server, a)
        catalog = FakeCatalogProvider()
        catalog.seed_project(_project(), versions=[_version()])

        plan = await ResolvePluginDependencies(uow, catalog)(
            community_id=_COMMUNITY, server_id=server.id
        )
        by_id = {e.dep_identifier: e for e in plan.entries}
        assert by_id["fabric-api"].status == "needs_import"
        assert by_id["fabric-api"].depth == 0

    async def test_already_satisfied_yields_no_import(self) -> None:
        server = _server()
        uow = FakeUnitOfWork()
        a = _plugin(
            server_id=server.id,
            mod_identifier="mod-a",
            dependencies=[_dep("fabric-api")],
        )
        fabric = _plugin(
            server_id=server.id,
            mod_identifier="fabric-api",
            version="0.92.0",
        )
        _seed(uow, server, a, fabric)
        catalog = FakeCatalogProvider()

        plan = await ResolvePluginDependencies(uow, catalog)(
            community_id=_COMMUNITY, server_id=server.id
        )
        by_id = {e.dep_identifier: e for e in plan.entries}
        assert by_id["fabric-api"].status == "already_satisfied"
        assert by_id["fabric-api"].will_import is None

    async def test_transitive_modrinth_chain(self) -> None:
        # mod-a -> fabric-api (Modrinth); the selected fabric-api version carries a
        # required catalog dep on DEEPLIB, which must surface at depth 1.
        server = _server()
        uow = FakeUnitOfWork()
        a = _plugin(
            server_id=server.id,
            mod_identifier="mod-a",
            dependencies=[_dep("fabric-api", project_id="FABRICAPI")],
        )
        _seed(uow, server, a)
        catalog = FakeCatalogProvider()
        fa_version = _version(
            dependencies=[
                CatalogDependency(
                    version_id=None,
                    project_id="DEEPLIB",
                    dependency_type="required",
                )
            ]
        )
        catalog.seed_project(_project(), versions=[fa_version])
        catalog.seed_project(
            _project(project_id="DEEPLIB", slug="deeplib", title="Deep Lib"),
            versions=[
                _version(
                    version_id="DEEPVER",
                    version_number="1.0.0",
                    filename="deeplib-1.0.0.jar",
                )
            ],
        )

        plan = await ResolvePluginDependencies(uow, catalog)(
            community_id=_COMMUNITY, server_id=server.id
        )
        by_id = {e.dep_identifier: e for e in plan.entries}
        assert by_id["fabric-api"].status == "needs_import"
        assert by_id["fabric-api"].depth == 0
        deep = by_id["DEEPLIB"]
        assert deep.status == "needs_import"
        assert deep.depth == 1
        assert deep.required_by == "fabric-api"
        assert deep.will_import is not None
        assert deep.will_import.project_id == "DEEPLIB"

    async def test_cycle_terminates(self) -> None:
        # mod-a -> mod-b and mod-b -> mod-a, both installed: a cycle that must
        # terminate (both already satisfied, nothing to import).
        server = _server()
        uow = FakeUnitOfWork()
        a = _plugin(
            server_id=server.id,
            mod_identifier="mod-a",
            dependencies=[_dep("mod-b")],
        )
        b = _plugin(
            server_id=server.id,
            mod_identifier="mod-b",
            dependencies=[_dep("mod-a")],
        )
        _seed(uow, server, a, b)

        plan = await ResolvePluginDependencies(uow, FakeCatalogProvider())(
            community_id=_COMMUNITY, server_id=server.id
        )
        statuses = {e.dep_identifier: e.status for e in plan.entries}
        assert statuses["mod-a"] == "already_satisfied"
        assert statuses["mod-b"] == "already_satisfied"

    @pytest.mark.parametrize(
        ("break_range", "conflicts"), [("<2.0.0", False), ("<4.0.0", True)]
    )
    async def test_a_ranged_break_blocks_only_an_import_in_its_range(
        self, break_range: str, conflicts: bool
    ) -> None:
        # mod-a needs libx, of which the catalog has 3.0.0, and breaks a range of
        # it. The plan judges the import as the checklist judges the same version
        # once it is installed.
        server = _server()
        mod_a = _plugin(
            server_id=server.id,
            dependencies=[
                _dep("libx", version_range=">=2.0.0"),
                _dep("libx", required=False, conflict=True, version_range=break_range),
            ],
        )
        uow = FakeUnitOfWork()
        _seed(uow, server, mod_a)
        catalog = FakeCatalogProvider()
        catalog.seed_project(
            _project(project_id="LIBX", slug="libx", title="LibX"),
            versions=[_version(version_number="3.0.0")],
        )
        installed = _plugin(server_id=server.id, mod_identifier="libx", version="3.0.0")

        plan = await ResolvePluginDependencies(uow, catalog)(
            community_id=_COMMUNITY, server_id=server.id
        )
        checklist = validate_plugin_set(
            server_type="fabric", mc_version="1.20.4", plugins=[mod_a, installed]
        )

        [entry] = plan.entries
        assert entry.status == "needs_import"
        assert (entry.blocked, entry.conflicting) == (conflicts, conflicts)
        assert bool(checklist.conflicts) is conflicts

    @pytest.mark.parametrize(
        "label",
        [
            "1.20.4-0.5.0",
            "1.20.4+0.5.0",
            "mc1.20.4-0.5.0",
            "v0.5.0",
            "0.5.0-fabric",
            "0.5.0+" + "x" * 128,
        ],
    )
    async def test_a_label_that_may_not_be_the_version_keeps_the_import_blocked(
        self, label: str
    ) -> None:
        # The jar's version may be in the range, 0.5.0 here, and only apply reads it.
        server = _server()
        mod_a = _plugin(
            server_id=server.id,
            dependencies=[
                _dep("libx"),
                _dep("libx", required=False, conflict=True, version_range="0.5.0"),
                _dep("libx", required=False, conflict=True, version_range=">=9.0.0"),
            ],
        )
        uow = FakeUnitOfWork()
        _seed(uow, server, mod_a)
        catalog = FakeCatalogProvider()
        catalog.seed_project(
            _project(project_id="LIBX", slug="libx", title="LibX"),
            versions=[_version(version_number=label)],
        )

        plan = await ResolvePluginDependencies(uow, catalog)(
            community_id=_COMMUNITY, server_id=server.id
        )

        [entry] = plan.entries
        assert (entry.blocked, entry.conflicting) == (True, True)

    async def test_transitive_conflict_blocks_the_import(self) -> None:
        # mod-a -> fabric-api (Modrinth); installed "rival" declares a conflict
        # with fabric-api, so importing fabric-api would conflict: blocked.
        server = _server()
        uow = FakeUnitOfWork()
        a = _plugin(
            server_id=server.id,
            mod_identifier="mod-a",
            dependencies=[_dep("fabric-api", project_id="FABRICAPI")],
        )
        rival = _plugin(
            server_id=server.id,
            mod_identifier="rival",
            dependencies=[_dep("fabric-api", conflict=True)],
        )
        _seed(uow, server, a, rival)
        catalog = FakeCatalogProvider()
        catalog.seed_project(_project(), versions=[_version()])

        plan = await ResolvePluginDependencies(uow, catalog)(
            community_id=_COMMUNITY, server_id=server.id
        )
        entry = next(e for e in plan.entries if e.dep_identifier == "fabric-api")
        assert entry.blocked is True

    async def test_blocked_chain_is_pruned(self) -> None:
        # mod-a -> fabric-api (blocked by rival); fabric-api -> DEEPLIB. DEEPLIB
        # only exists because blocked fabric-api needs it, so it is pruned.
        server = _server()
        uow = FakeUnitOfWork()
        a = _plugin(
            server_id=server.id,
            mod_identifier="mod-a",
            dependencies=[_dep("fabric-api", project_id="FABRICAPI")],
        )
        rival = _plugin(
            server_id=server.id,
            mod_identifier="rival",
            dependencies=[_dep("fabric-api", conflict=True)],
        )
        _seed(uow, server, a, rival)
        catalog = FakeCatalogProvider()
        fa_version = _version(
            dependencies=[
                CatalogDependency(
                    version_id=None,
                    project_id="DEEPLIB",
                    dependency_type="required",
                )
            ]
        )
        catalog.seed_project(_project(), versions=[fa_version])
        catalog.seed_project(
            _project(project_id="DEEPLIB", slug="deeplib", title="Deep Lib"),
            versions=[
                _version(
                    version_id="DEEPVER",
                    version_number="1.0.0",
                    filename="deeplib.jar",
                )
            ],
        )

        plan = await ResolvePluginDependencies(uow, catalog)(
            community_id=_COMMUNITY, server_id=server.id
        )
        by_id = {e.dep_identifier: e for e in plan.entries}
        assert by_id["fabric-api"].blocked is True
        assert by_id["DEEPLIB"].blocked is True

    async def test_surviving_import_keeps_transitive_dep_when_slug_differs(
        self,
    ) -> None:
        # mod-a -> fabric-api (captured project_id, so the Modrinth slug differs
        # from the requested dep id); the selected version -> DEEPLIB. No conflict,
        # so fabric-api survives and DEEPLIB must NOT be pruned. The transitive
        # child carries required_by = parent.slug, so orphan-pruning must key the
        # surviving import's added id off its slug, not the requested dep id --
        # otherwise DEEPLIB is wrongly marked blocked and dropped on apply.
        server = _server()
        uow = FakeUnitOfWork()
        a = _plugin(
            server_id=server.id,
            mod_identifier="mod-a",
            dependencies=[_dep("fabric-api", project_id="FABRICAPI")],
        )
        _seed(uow, server, a)
        catalog = FakeCatalogProvider()
        fa_version = _version(
            dependencies=[
                CatalogDependency(
                    version_id=None,
                    project_id="DEEPLIB",
                    dependency_type="required",
                )
            ]
        )
        # The Modrinth project's slug ("fabric-api-modrinth") differs from the
        # requested dep id ("fabric-api"): the project_id-captured path.
        catalog.seed_project(
            _project(slug="fabric-api-modrinth"), versions=[fa_version]
        )
        catalog.seed_project(
            _project(project_id="DEEPLIB", slug="deeplib", title="Deep Lib"),
            versions=[
                _version(
                    version_id="DEEPVER",
                    version_number="1.0.0",
                    filename="deeplib.jar",
                )
            ],
        )

        plan = await ResolvePluginDependencies(uow, catalog)(
            community_id=_COMMUNITY, server_id=server.id
        )
        by_id = {e.dep_identifier: e for e in plan.entries}
        assert by_id["fabric-api"].blocked is False
        assert by_id["DEEPLIB"].status == "needs_import"
        assert by_id["DEEPLIB"].blocked is False

    async def test_apply_installs_full_closure_when_slug_differs(self) -> None:
        # Apply counterpart of the test above: with the parent's slug != dep id, the
        # surviving import AND its transitive child must both install.
        server = _server()
        uow = FakeUnitOfWork()
        a = _plugin(
            server_id=server.id,
            mod_identifier="mod-a",
            dependencies=[_dep("fabric-api", project_id="FABRICAPI")],
        )
        _seed(uow, server, a)
        catalog = FakeCatalogProvider()
        fa_jar = _fabric_jar(mod_id="fabric-api")
        fa_version = _version(
            file_content=fa_jar,
            dependencies=[
                CatalogDependency(
                    version_id=None,
                    project_id="DEEPLIB",
                    dependency_type="required",
                )
            ],
        )
        catalog.seed_project(
            _project(slug="fabric-api-modrinth"), versions=[fa_version]
        )
        _seed_downloadable(catalog, fa_version, fa_jar)
        deep_jar = _fabric_jar(mod_id="deeplib")
        deep_version = _version(
            version_id="DEEPVER",
            version_number="1.0.0",
            filename="deeplib.jar",
            file_content=deep_jar,
        )
        catalog.seed_project(
            _project(project_id="DEEPLIB", slug="deeplib", title="Deep Lib"),
            versions=[deep_version],
        )
        _seed_downloadable(catalog, deep_version, deep_jar)
        file_store = FakeFileStore()
        cache = FakePluginCacheStore()
        install = _install_uc(uow, catalog, file_store, cache)

        _new_plan, installed, failed = await ApplyPluginResolution(
            uow, catalog, install
        )(
            community_id=_COMMUNITY,
            server_id=server.id,
            applied_by=uuid.uuid4(),
        )
        assert failed == []
        assert {p.source_project_id for p in installed} == {"FABRICAPI", "DEEPLIB"}

    async def test_unresolvable_when_modrinth_has_nothing(self) -> None:
        server = _server()
        uow = FakeUnitOfWork()
        a = _plugin(
            server_id=server.id,
            mod_identifier="mod-a",
            dependencies=[_dep("missing-lib")],
        )
        _seed(uow, server, a)

        plan = await ResolvePluginDependencies(uow, FakeCatalogProvider())(
            community_id=_COMMUNITY, server_id=server.id
        )
        entry = next(e for e in plan.entries if e.dep_identifier == "missing-lib")
        assert entry.status == "unresolvable"


class TestResolveCatalogDeps:
    # A Modrinth-sourced plugin whose manifest declares no deps but whose Modrinth
    # catalog declares required deps (keyed by project_id). The closure must seed
    # those by project_id, import them, and walk their transitive deps. The
    # canonical case is Roughly Enough Items requiring Architectury.

    async def test_catalog_dep_seeds_needs_import(self) -> None:
        rei = _plugin(
            server_id=ServerId.new(),
            mod_identifier="roughlyenoughitems",
            source=PluginSource.MODRINTH,
            source_project_id="REI",
            dependencies=[],
            catalog_dependencies=[
                _catalog_dep("ARCH", slug="architectury-api", title="Architectury")
            ],
        )
        server = _server()
        rei.server_id = server.id
        uow = FakeUnitOfWork()
        _seed(uow, server, rei)
        catalog = FakeCatalogProvider()
        catalog.seed_project(
            _project(project_id="ARCH", slug="architectury-api", title="Architectury"),
            versions=[_version(version_id="ARCHVER")],
        )

        plan = await ResolvePluginDependencies(uow, catalog)(
            community_id=_COMMUNITY, server_id=server.id
        )
        by_id = {e.dep_identifier: e for e in plan.entries}
        assert by_id["ARCH"].status == "needs_import"
        assert by_id["ARCH"].depth == 0
        assert by_id["ARCH"].will_import is not None
        assert by_id["ARCH"].will_import.project_id == "ARCH"

    async def test_catalog_dep_satisfied_by_installed_project_id(self) -> None:
        rei = _plugin(
            server_id=ServerId.new(),
            mod_identifier="roughlyenoughitems",
            source=PluginSource.MODRINTH,
            source_project_id="REI",
            catalog_dependencies=[_catalog_dep("ARCH")],
        )
        arch = _plugin(
            server_id=rei.server_id,
            mod_identifier="architectury",
            source=PluginSource.MODRINTH,
            source_project_id="ARCH",
        )
        server = _server()
        rei.server_id = server.id
        arch.server_id = server.id
        uow = FakeUnitOfWork()
        _seed(uow, server, rei, arch)

        plan = await ResolvePluginDependencies(uow, FakeCatalogProvider())(
            community_id=_COMMUNITY, server_id=server.id
        )
        # ARCH is already installed (by source_project_id), so the catalog dep is
        # not seeded as a needs_import entry at all.
        assert all(e.dep_identifier != "ARCH" for e in plan.entries)

    async def test_manifest_and_catalog_dep_for_same_project_dedup(self) -> None:
        # A manifest dep (mod_identifier "architectury", carrying project_id ARCH)
        # AND a catalog dep on the same project ARCH. The project must be planned
        # once, not twice.
        rei = _plugin(
            server_id=ServerId.new(),
            mod_identifier="roughlyenoughitems",
            source=PluginSource.MODRINTH,
            source_project_id="REI",
            dependencies=[_dep("architectury", project_id="ARCH")],
            catalog_dependencies=[_catalog_dep("ARCH")],
        )
        server = _server()
        rei.server_id = server.id
        uow = FakeUnitOfWork()
        _seed(uow, server, rei)
        catalog = FakeCatalogProvider()
        catalog.seed_project(
            _project(project_id="ARCH", slug="architectury", title="Architectury"),
            versions=[_version(version_id="ARCHVER")],
        )

        plan = await ResolvePluginDependencies(uow, catalog)(
            community_id=_COMMUNITY, server_id=server.id
        )
        importing = [
            e
            for e in plan.entries
            if e.will_import is not None and e.will_import.project_id == "ARCH"
        ]
        assert len(importing) == 1

    async def test_apply_imports_catalog_dep(self) -> None:
        rei = _plugin(
            server_id=ServerId.new(),
            mod_identifier="roughlyenoughitems",
            source=PluginSource.MODRINTH,
            source_project_id="REI",
            catalog_dependencies=[_catalog_dep("ARCH")],
        )
        server = _server()
        rei.server_id = server.id
        uow = FakeUnitOfWork()
        _seed(uow, server, rei)
        catalog = FakeCatalogProvider()
        arch_jar = _fabric_jar(mod_id="architectury")
        arch_version = _version(
            version_id="ARCHVER", filename="architectury.jar", file_content=arch_jar
        )
        catalog.seed_project(
            _project(project_id="ARCH", slug="architectury", title="Architectury"),
            versions=[arch_version],
        )
        _seed_downloadable(catalog, arch_version, arch_jar)
        file_store = FakeFileStore()
        cache = FakePluginCacheStore()
        install = _install_uc(uow, catalog, file_store, cache)

        _new_plan, installed, failed = await ApplyPluginResolution(
            uow, catalog, install
        )(
            community_id=_COMMUNITY,
            server_id=server.id,
            applied_by=uuid.uuid4(),
        )
        assert failed == []
        assert [p.source_project_id for p in installed] == ["ARCH"]

    async def test_transitive_dep_satisfied_by_installed_project_id(self) -> None:
        # REI -> Architectury (catalog dep), and Architectury -> Fabric API (P7dR8mSH)
        # transitively. Fabric API is ALREADY installed (by source_project_id), so the
        # depth-1 transitive dep must classify already_satisfied, not needs_import.
        rei = _plugin(
            server_id=ServerId.new(),
            mod_identifier="roughlyenoughitems",
            source=PluginSource.MODRINTH,
            source_project_id="REI",
            catalog_dependencies=[_catalog_dep("ARCH")],
        )
        fabric = _plugin(
            server_id=rei.server_id,
            mod_identifier="fabric-api",
            source=PluginSource.MODRINTH,
            source_project_id="P7dR8mSH",
        )
        server = _server()
        rei.server_id = server.id
        fabric.server_id = server.id
        uow = FakeUnitOfWork()
        _seed(uow, server, rei, fabric)
        catalog = FakeCatalogProvider()
        arch_version = _version(
            version_id="ARCHVER",
            dependencies=[
                CatalogDependency(
                    version_id=None,
                    project_id="P7dR8mSH",
                    dependency_type="required",
                )
            ],
        )
        catalog.seed_project(
            _project(project_id="ARCH", slug="architectury", title="Architectury"),
            versions=[arch_version],
        )

        plan = await ResolvePluginDependencies(uow, catalog)(
            community_id=_COMMUNITY, server_id=server.id
        )
        by_id = {e.dep_identifier: e for e in plan.entries}
        assert by_id["ARCH"].status == "needs_import"
        fabric_entry = by_id["P7dR8mSH"]
        assert fabric_entry.status == "already_satisfied"
        assert fabric_entry.depth == 1
        assert fabric_entry.required_by == "architectury"

    async def test_apply_skips_installed_transitive_dep(self) -> None:
        # Apply counterpart: with Fabric API already installed, apply imports
        # Architectury and Cloth Config (REI's catalog deps) but does NOT re-install
        # Fabric API.
        rei = _plugin(
            server_id=ServerId.new(),
            mod_identifier="roughlyenoughitems",
            source=PluginSource.MODRINTH,
            source_project_id="REI",
            catalog_dependencies=[_catalog_dep("ARCH"), _catalog_dep("CLOTH")],
        )
        fabric = _plugin(
            server_id=rei.server_id,
            mod_identifier="fabric-api",
            source=PluginSource.MODRINTH,
            source_project_id="P7dR8mSH",
        )
        server = _server()
        rei.server_id = server.id
        fabric.server_id = server.id
        uow = FakeUnitOfWork()
        _seed(uow, server, rei, fabric)
        catalog = FakeCatalogProvider()
        arch_jar = _fabric_jar(mod_id="architectury")
        arch_version = _version(
            version_id="ARCHVER",
            filename="architectury.jar",
            file_content=arch_jar,
            dependencies=[
                CatalogDependency(
                    version_id=None,
                    project_id="P7dR8mSH",
                    dependency_type="required",
                )
            ],
        )
        catalog.seed_project(
            _project(project_id="ARCH", slug="architectury", title="Architectury"),
            versions=[arch_version],
        )
        _seed_downloadable(catalog, arch_version, arch_jar)
        cloth_jar = _fabric_jar(mod_id="cloth-config")
        cloth_version = _version(
            version_id="CLOTHVER",
            filename="cloth-config.jar",
            file_content=cloth_jar,
        )
        catalog.seed_project(
            _project(project_id="CLOTH", slug="cloth-config", title="Cloth Config"),
            versions=[cloth_version],
        )
        _seed_downloadable(catalog, cloth_version, cloth_jar)
        file_store = FakeFileStore()
        cache = FakePluginCacheStore()
        install = _install_uc(uow, catalog, file_store, cache)

        _new_plan, installed, failed = await ApplyPluginResolution(
            uow, catalog, install
        )(
            community_id=_COMMUNITY,
            server_id=server.id,
            applied_by=uuid.uuid4(),
        )
        assert failed == []
        assert {p.source_project_id for p in installed} == {"ARCH", "CLOTH"}

    async def test_apply_keeps_a_local_jar_whose_id_is_the_dep_slug(self) -> None:
        # Chunky requires Fabric API by project id; a Fabric API jar uploaded by hand
        # under another file name declares the slug as its mod id. It satisfies the
        # dependency, so Apply adds no second copy.
        server = _server()
        chunky = _plugin(
            server_id=server.id,
            mod_identifier="chunky",
            source=PluginSource.MODRINTH,
            source_project_id="CHUNKY",
            catalog_dependencies=[
                _catalog_dep("P7dR8mSH", slug="fabric-api", title="Fabric API")
            ],
        )
        local = _plugin(server_id=server.id, mod_identifier="fabric-api")
        uow = FakeUnitOfWork()
        _seed(uow, server, chunky, local)
        catalog = FakeCatalogProvider()
        jar = _fabric_jar(mod_id="fabric-api")
        version = _version(file_content=jar)
        catalog.seed_project(_project(project_id="P7dR8mSH"), versions=[version])
        _seed_downloadable(catalog, version, jar)
        install = _install_uc(uow, catalog, FakeFileStore(), FakePluginCacheStore())

        new_plan, installed, failed = await ApplyPluginResolution(
            uow, catalog, install
        )(
            community_id=_COMMUNITY,
            server_id=server.id,
            applied_by=uuid.uuid4(),
        )
        assert installed == []
        assert failed == []
        rows = await uow.plugins.list_for_server(server.id)
        assert [p.mod_identifier for p in rows].count("fabric-api") == 1
        assert [e for e in new_plan.entries if e.status == "needs_import"] == []

    async def test_apply_fails_a_dep_whose_mod_id_a_local_jar_has(self) -> None:
        # The slug (ferrite-core) differs from the mod id (ferritecore), so the plan
        # still imports the project; its jar declares the mod id the local jar has, so
        # Apply refuses it rather than add a second copy.
        server = _server()
        dependant = _plugin(
            server_id=server.id,
            mod_identifier="dependant",
            source=PluginSource.MODRINTH,
            source_project_id="DEPENDANT",
            catalog_dependencies=[_catalog_dep("FERRITE", slug="ferrite-core")],
        )
        local = _plugin(server_id=server.id, mod_identifier="ferritecore")
        uow = FakeUnitOfWork()
        _seed(uow, server, dependant, local)
        catalog = FakeCatalogProvider()
        jar = _fabric_jar(mod_id="ferritecore", version="6.0.1")
        version = _version(
            version_id="FERRITEVER",
            version_number="6.0.1",
            filename="ferritecore-6.0.1-fabric.jar",
            file_content=jar,
        )
        catalog.seed_project(
            _project(project_id="FERRITE", slug="ferrite-core", title="FerriteCore"),
            versions=[version],
        )
        _seed_downloadable(catalog, version, jar)
        install = _install_uc(uow, catalog, FakeFileStore(), FakePluginCacheStore())

        _new_plan, installed, failed = await ApplyPluginResolution(
            uow, catalog, install
        )(
            community_id=_COMMUNITY,
            server_id=server.id,
            applied_by=uuid.uuid4(),
        )
        assert installed == []
        assert failed == ["FERRITE"]
        rows = await uow.plugins.list_for_server(server.id)
        assert [p.mod_identifier for p in rows].count("ferritecore") == 1

    # The plugins are listed by display name: Appleskin comes before Chunky,
    # Zoomify after it.
    @pytest.mark.parametrize("unslugged", ["Appleskin", "Zoomify"])
    async def test_a_dependency_only_a_disabled_plugin_provides_needs_enable(
        self, unslugged: str
    ) -> None:
        # The only Fabric API jar is a disabled one, uploaded by hand. mod-a requires it
        # by mod id and by a mod id it provides; Chunky and another mod by catalog
        # project, which only Chunky stored with its slug, the jar's mod id. All need
        # the jar enabled, not imported, whichever of the two mods is listed first, and
        # without Modrinth: the plan names the jar. Apply installs nothing, and fails
        # nothing.
        server = _server()
        mod_a = _plugin(
            server_id=server.id,
            mod_identifier="mod-a",
            dependencies=[_dep("fabric-api"), _dep("fabric-networking-api-v1")],
        )
        chunky = _plugin(
            server_id=server.id,
            mod_identifier="chunky",
            display_name="Chunky",
            source=PluginSource.MODRINTH,
            source_project_id="CHUNKY",
            catalog_dependencies=[
                _catalog_dep("P7dR8mSH", slug="fabric-api", title="Fabric API")
            ],
        )
        other = _plugin(
            server_id=server.id,
            mod_identifier="other",
            display_name=unslugged,
            source=PluginSource.MODRINTH,
            source_project_id="OTHER",
            catalog_dependencies=[_catalog_dep("P7dR8mSH")],
        )
        local = _plugin(
            server_id=server.id,
            mod_identifier="fabric-api",
            provides=["fabric-networking-api-v1"],
            display_name="Fabric API",
            enabled=False,
        )
        uow = FakeUnitOfWork()
        _seed(uow, server, mod_a, chunky, other, local)
        catalog = FakeCatalogProvider()
        jar = _fabric_jar(mod_id="fabric-api")
        version = _version(file_content=jar)
        catalog.seed_project(_project(project_id="P7dR8mSH"), versions=[version])
        _seed_downloadable(catalog, version, jar)
        install = _install_uc(uow, catalog, FakeFileStore(), FakePluginCacheStore())

        plan = await ResolvePluginDependencies(
            uow, FakeCatalogProvider(unavailable=True)
        )(community_id=_COMMUNITY, server_id=server.id)
        new_plan, installed, failed = await ApplyPluginResolution(
            uow, catalog, install
        )(
            community_id=_COMMUNITY,
            server_id=server.id,
            applied_by=uuid.uuid4(),
        )

        expected = {
            (dep, "needs_enable", ("Fabric API",))
            for dep in ("fabric-api", "fabric-networking-api-v1", "P7dR8mSH")
        }
        assert {
            (e.dep_identifier, e.status, e.disabled_providers) for e in plan.entries
        } == expected
        assert all(e.will_import is None for e in plan.entries)
        assert installed == []
        assert failed == []
        assert {
            (e.dep_identifier, e.status, e.disabled_providers) for e in new_plan.entries
        } == expected

    @pytest.mark.parametrize("project_id", ["P7dR8mSH", None], ids=["catalog", "local"])
    @pytest.mark.parametrize("version", ["0.92.0", "0.10.0"], ids=["in", "out"])
    async def test_a_dependency_only_a_client_plugin_provides_needs_server_side(
        self, project_id: str | None, version: str
    ) -> None:
        # The only Fabric API copy is a client-side one, in the range mod-a requires or
        # below it. Apply would refuse a second copy beside it, so the plan imports
        # none and names the one to put on the server, each time.
        server = _server()
        mod_a = _plugin(
            server_id=server.id,
            mod_identifier="mod-a",
            dependencies=[_dep("fabric-api", version_range=">=0.90.0")],
        )
        chunky = _plugin(
            server_id=server.id,
            mod_identifier="chunky",
            source=PluginSource.MODRINTH,
            source_project_id="CHUNKY",
            catalog_dependencies=[_catalog_dep("P7dR8mSH")],
        )
        client = replace(
            _plugin(
                server_id=server.id,
                mod_identifier="fabric-api",
                version=version,
                display_name="Fabric API",
                source=PluginSource.MODRINTH if project_id else PluginSource.LOCAL,
                source_project_id=project_id,
            ),
            side="client",
        )
        uow = FakeUnitOfWork()
        _seed(uow, server, mod_a, chunky, client)
        catalog = FakeCatalogProvider()
        jar = _fabric_jar(mod_id="fabric-api")
        catalog_version = _version(file_content=jar)
        catalog.seed_project(
            _project(project_id="P7dR8mSH"), versions=[catalog_version]
        )
        _seed_downloadable(catalog, catalog_version, jar)
        apply = ApplyPluginResolution(
            uow,
            catalog,
            _install_uc(uow, catalog, FakeFileStore(), FakePluginCacheStore()),
        )

        for _ in range(2):
            plan, installed, failed = await apply(
                community_id=_COMMUNITY, server_id=server.id, applied_by=uuid.uuid4()
            )

            assert (installed, failed) == ([], [])
            assert {
                (e.dep_identifier, e.status, e.client_providers) for e in plan.entries
            } == {
                (dep, "needs_server_side", ("Fabric API",))
                for dep in ("fabric-api", "P7dR8mSH")
            }

    @pytest.mark.parametrize(
        ("enabled_side", "disabled", "breaks", "named"),
        [
            pytest.param(
                "both",
                [("1.5.0", "both"), ("2.0.0", "both")],
                [],
                ["lib 2.0.0"],
                id="on-both",
            ),
            # The server's one disabled copy is not in the range.
            pytest.param(
                "server",
                [("1.5.0", "both"), ("3.0.0", "client")],
                [],
                ["lib 3.0.0"],
                id="for-players-only",
            ),
            pytest.param(
                "both",
                [("2.0.0", "server"), ("3.0.0", "client")],
                [],
                ["lib 2.0.0", "lib 3.0.0"],
                id="one-for-each-place",
            ),
            pytest.param(
                "both",
                [("2.0.0", "server"), ("2.1.0", "client"), ("3.0.0", "both")],
                [_dep("lib", version_range=">=3.0.0", conflict=True)],
                ["lib 2.0.0", "lib 2.1.0"],
                id="the-one-for-both-is-broken",
            ),
        ],
    )
    async def test_a_disabled_copy_in_range_is_enabled_beside_one_that_is_not(
        self,
        enabled_side: PluginSide,
        disabled: list[tuple[str, PluginSide]],
        breaks: list[dict[str, object]],
        named: list[str],
    ) -> None:
        server = _server()
        app = _plugin(
            server_id=server.id,
            mod_identifier="app",
            dependencies=[_dep("lib", version_range=">=2.0.0")],
        )
        picky = replace(
            _plugin(server_id=server.id, mod_identifier="picky", dependencies=breaks),
            side="client",
        )
        libs = [
            replace(
                _plugin(
                    server_id=server.id,
                    mod_identifier="lib",
                    version=version,
                    display_name=f"lib {version}",
                    enabled=version == "1.0.0",
                ),
                side=side,
            )
            for version, side in [("1.0.0", enabled_side), *disabled]
        ]

        plan = await resolve_closure(
            server_type="fabric",
            mc_version="1.20.4",
            plugins=[app, picky, *libs],
            catalog=FakeCatalogProvider(),
        )

        assert [(e.status, e.disabled_providers, e.blocked) for e in plan.entries] == [
            ("needs_enable", tuple(named), False)
        ]

    async def test_only_the_disabled_plugins_that_provide_the_dep_are_tried(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Each try reads the whole set, so trying every disabled plugin for each dep
        # took seconds on a large server, and no other request was served meanwhile.
        tried: list[str] = []
        leaves_break = plugin_resolution._leaves_break

        def counted(
            dep_identifier: str,
            plugins: list[ServerPlugin],
            plugin: ServerPlugin,
            *rest: Any,
        ) -> bool:
            tried.append(plugin.display_name)
            return leaves_break(dep_identifier, plugins, plugin, *rest)

        monkeypatch.setattr(plugin_resolution, "_leaves_break", counted)
        server = _server()
        app = _plugin(
            server_id=server.id, mod_identifier="app", dependencies=[_dep("lib")]
        )
        disabled = [
            _plugin(
                server_id=server.id,
                mod_identifier=mod_id,
                display_name=mod_id,
                enabled=False,
            )
            for mod_id in ("lib", "other-1", "other-2", "other-3")
        ]

        plan = await resolve_closure(
            server_type="fabric",
            mc_version="1.20.4",
            plugins=[app, *disabled],
            catalog=FakeCatalogProvider(),
        )

        assert [e.disabled_providers for e in plan.entries] == [("lib",)]
        assert set(tried) == {"lib"}

    async def test_lookups_run_side_by_side_and_none_twice(self) -> None:
        in_flight, most, calls = 0, 0, Counter[tuple[str, str]]()

        class _Counted(FakeCatalogProvider):
            async def _count(self, method: str, target: str) -> None:
                nonlocal in_flight, most
                calls[method, target] += 1
                in_flight += 1
                most = max(most, in_flight)
                await asyncio.sleep(0)
                in_flight -= 1

            async def search(self, **kwargs: Any) -> CatalogSearchResponse:
                await self._count("search", kwargs["query"])
                return await super().search(**kwargs)

            async def get_project(self, project_id_or_slug: str) -> CatalogProject:
                await self._count("project", project_id_or_slug)
                return await super().get_project(project_id_or_slug)

            async def list_versions(
                self, project_id_or_slug: str, **kwargs: Any
            ) -> list[CatalogVersion]:
                await self._count("versions", project_id_or_slug)
                return await super().list_versions(project_id_or_slug, **kwargs)

        catalog = _Counted()
        names = [f"lib-{i}" for i in range(12)]
        for name in names:
            catalog.seed_project(
                _project(project_id=f"P-{name}", slug=name),
                [_version(version_id=f"v-{name}", version_number="2.0.0")],
            )
        server = _server()
        # The first library is needed by its mod id and by its Modrinth project.
        app = replace(
            _plugin(
                server_id=server.id,
                mod_identifier="app",
                dependencies=[_dep(name) for name in names],
            ),
            catalog_dependencies=[
                {"project_id": "P-lib-0", "required": True, "slug": None, "title": None}
            ],
        )

        plan = await resolve_closure(
            server_type="fabric", mc_version="1.20.4", plugins=[app], catalog=catalog
        )

        assert {e.status for e in plan.entries} == {"needs_import"}
        assert max(n for (method, _), n in calls.items() if method == "versions") == 1
        assert most == 5

    @pytest.mark.parametrize("order", [1, -1], ids=["old-first", "app-first"])
    async def test_a_disabled_requirers_range_does_not_replace_a_copy_to_enable(
        self, order: int
    ) -> None:
        # app needs the disabled lib 2.0.0 enabled. old, disabled, needs an older one,
        # which the catalog has and apply would refuse beside it.
        server = _server()
        old = _plugin(
            server_id=server.id,
            mod_identifier="old",
            dependencies=[_dep("lib", version_range="<2.0.0")],
            enabled=False,
        )
        app = _plugin(
            server_id=server.id, mod_identifier="app", dependencies=[_dep("lib")]
        )
        lib = _plugin(
            server_id=server.id, mod_identifier="lib", version="2.0.0", enabled=False
        )
        catalog = FakeCatalogProvider()
        catalog.seed_project(
            _project(project_id="LIB", slug="lib"),
            versions=[_version(version_number="1.0.0")],
        )

        plan = await resolve_closure(
            server_type="fabric",
            mc_version="1.20.4",
            plugins=[*[old, app][::order], lib],
            catalog=catalog,
        )

        assert [
            (e.dep_identifier, e.status, e.disabled_providers) for e in plan.entries
        ] == [("lib", "needs_enable", ("lib",))]

    @pytest.mark.parametrize(
        ("side", "status"),
        [("server", "already_satisfied"), ("both", "unresolvable")],
    )
    @pytest.mark.parametrize("order", [1, -1], ids=["hud-first", "srv-first"])
    async def test_requirers_that_load_together_need_one_copy(
        self, order: int, side: PluginSide, status: str
    ) -> None:
        # hud, on the client, has the older y it needs, and srv the newer one it does.
        # A player's machine loads both when srv is for clients too.
        server = _server()
        hud = replace(
            _plugin(
                server_id=server.id,
                mod_identifier="hud",
                provides=["y"],
                dependencies=[_dep("y", version_range="<2.0.0")],
            ),
            side="client",
        )
        srv = replace(
            _plugin(
                server_id=server.id,
                mod_identifier="srv",
                version="2.0.0",
                provides=["y"],
                dependencies=[_dep("y", version_range=">=2.0.0")],
            ),
            side=side,
        )

        plan = await resolve_closure(
            server_type="fabric",
            mc_version="1.20.4",
            plugins=[hud, srv][::order],
            catalog=FakeCatalogProvider(),
        )

        assert [(e.status, e.exclusive_ranges) for e in plan.entries] == [
            (status, status == "unresolvable")
        ]

    @pytest.mark.parametrize(
        ("side", "project_id", "mod_id", "status"),
        [
            ("both", "P7dR8mSH", "fabric-api", "needs_other_version"),
            ("both", None, "fabric-api", "needs_other_version"),
            ("client", "P7dR8mSH", "fabric-api", "needs_other_version"),
            ("both", "P7dR8mSH", "other-id", "unresolvable"),
        ],
        ids=["catalog", "local", "client-only", "another-mod-id"],
    )
    async def test_an_installed_copy_out_of_range_is_named_and_not_imported_beside(
        self, side: PluginSide, project_id: str | None, mod_id: str, status: str
    ) -> None:
        # mod-a needs a newer Fabric API than the one installed, on its own side. The
        # catalog has it, and apply would refuse it as a second copy, each time. A jar
        # of the project that declares another mod id would not provide the dep either.
        server = _server()
        mod_a = replace(
            _plugin(
                server_id=server.id,
                mod_identifier="mod-a",
                dependencies=[_dep("fabric-api", version_range=">=0.90.0")],
            ),
            side=side,
        )
        old = replace(
            _plugin(
                server_id=server.id,
                mod_identifier=mod_id,
                version="0.10.0",
                display_name="Fabric API",
                source=PluginSource.MODRINTH if project_id else PluginSource.LOCAL,
                source_project_id=project_id,
            ),
            side=side,
        )
        uow = FakeUnitOfWork()
        _seed(uow, server, mod_a, old)
        catalog = FakeCatalogProvider()
        jar = _fabric_jar(mod_id=mod_id)
        version = _version(file_content=jar)
        catalog.seed_project(_project(project_id="P7dR8mSH"), versions=[version])
        _seed_downloadable(catalog, version, jar)
        apply = ApplyPluginResolution(
            uow,
            catalog,
            _install_uc(uow, catalog, FakeFileStore(), FakePluginCacheStore()),
        )

        for _ in range(2):
            plan, installed, failed = await apply(
                community_id=_COMMUNITY, server_id=server.id, applied_by=uuid.uuid4()
            )

            assert (installed, failed) == ([], [])
            assert [
                (e.dep_identifier, e.status, e.out_of_range_providers)
                for e in plan.entries
            ] == [
                (
                    "fabric-api",
                    status,
                    ("Fabric API",) if status == "needs_other_version" else (),
                )
            ]

    @pytest.mark.parametrize(
        ("version_range", "server_mod_id", "server_version"),
        [(">=2.0.0", "lib", "1.0.0"), ("", "libcore", "2.0.0")],
        ids=["older-copy", "another-mod-id"],
    )
    async def test_a_client_copy_in_range_is_moved_whatever_copy_the_server_has(
        self, version_range: str, server_mod_id: str, server_version: str
    ) -> None:
        # The copy on the server is too old, or declares another id than app needs.
        # The one on the client meets app as soon as it is on the server.
        server = _server()
        app = _plugin(
            server_id=server.id,
            mod_identifier="app",
            dependencies=[_dep("lib", version_range=version_range)],
        )
        on_server = _plugin(
            server_id=server.id,
            mod_identifier=server_mod_id,
            version=server_version,
            display_name="Server lib",
            source=PluginSource.MODRINTH,
            source_project_id="LIB",
        )
        on_client = replace(
            _plugin(
                server_id=server.id,
                mod_identifier="lib",
                version="2.0.0",
                display_name="Client lib",
            ),
            side="client",
        )
        catalog = FakeCatalogProvider()
        catalog.seed_project(
            _project(project_id="LIB", slug="lib"),
            versions=[_version(version_number="2.0.0")],
        )

        plan = await resolve_closure(
            server_type="fabric",
            mc_version="1.20.4",
            plugins=[app, on_server, on_client],
            catalog=catalog,
        )

        assert [
            (e.status, e.client_providers, e.out_of_range_providers)
            for e in plan.entries
        ] == [("needs_server_side", ("Client lib",), ())]

    @pytest.mark.parametrize("version", ["1.0.0", "3.0.0"])
    async def test_a_jar_that_holds_a_dep_is_replaced_by_one_for_all_beside_it(
        self, version: str
    ) -> None:
        # bundle declares lib. No one version of it does for both cli and srv.
        server = _server()
        requirers: list[tuple[str, PluginSide, str]] = [
            ("cli", "client", ">=2.0.0"),
            ("srv", "server", "<2.0.0"),
        ]
        cli, srv = (
            replace(
                _plugin(
                    server_id=server.id,
                    mod_identifier=mod_id,
                    dependencies=[_dep("lib", version_range=version_range)],
                ),
                side=side,
            )
            for mod_id, side, version_range in requirers
        )
        bundle = replace(
            _plugin(
                server_id=server.id,
                mod_identifier="bundle",
                version=version,
                provides=["lib"],
            ),
            aliases={"bundle": ["lib"]},
        )
        catalog = FakeCatalogProvider()
        catalog.seed_project(
            _project(project_id="LIB", slug="lib"),
            versions=[
                _version(version_id=number, version_number=number)
                for number in ("1.0.0", "3.0.0")
            ],
        )

        plan = await resolve_closure(
            server_type="fabric",
            mc_version="1.20.4",
            plugins=[cli, srv, bundle],
            catalog=catalog,
        )

        assert [
            (e.status, e.required_range, e.exclusive_ranges) for e in plan.entries
        ] == [("unresolvable", "<2.0.0 & >=2.0.0", True)]

    @pytest.mark.parametrize("break_range", [">=2.0.0", ">=3.0.0"])
    @pytest.mark.parametrize(
        ("mod_id", "version", "state", "status"),
        [
            # The last plugin holds lib, in its jar or as its own mod.
            ("host", "1.0.0", {}, "needs_import"),
            ("lib", "1.0.0", {}, "needs_other_version"),
            ("lib", "2.0.0", {"enabled": False}, "needs_enable"),
            ("lib", "2.0.0", {"side": "client"}, "needs_server_side"),
            ("lib", "2.0.0", {"side": "server"}, "needs_client_side"),
        ],
    )
    async def test_a_fix_that_leaves_a_break_met_is_not_offered(
        self,
        mod_id: str,
        version: str,
        state: dict[str, Any],
        status: str,
        break_range: str,
    ) -> None:
        # app needs lib 2, which picky breaks or not.
        server = _server()
        plugins = [
            _plugin(
                server_id=server.id,
                mod_identifier="app",
                dependencies=[_dep("lib", version_range=">=2.0.0")],
            ),
            _plugin(
                server_id=server.id,
                mod_identifier="picky",
                dependencies=[_dep("lib", version_range=break_range, conflict=True)],
            ),
            replace(
                _plugin(
                    server_id=server.id,
                    mod_identifier=mod_id,
                    version=version,
                    provides=["lib"],
                ),
                **state,
            ),
        ]
        catalog = FakeCatalogProvider()
        catalog.seed_project(
            _project(project_id="LIB", slug="lib"),
            versions=[_version(version_number="2.0.0")],
        )

        plan = await resolve_closure(
            server_type="fabric",
            mc_version="1.20.4",
            plugins=plugins,
            catalog=catalog,
        )

        blocked = break_range == ">=2.0.0"
        assert [(e.status, e.blocked, e.conflicting) for e in plan.entries] == [
            (status, blocked, blocked)
        ]

    @pytest.mark.parametrize("order", [1, -1], ids=["old-first", "new-first"])
    @pytest.mark.parametrize(
        ("offered", "entries"),
        [
            ("3.0.0", [("needs_other_version", ">=2.0.0 & >=3.0.0")]),
            (
                "2.0.0",
                [("needs_server_side", ">=2.0.0"), ("unresolvable", ">=3.0.0")],
            ),
        ],
        ids=["a-version-meets-both", "none-meets-one"],
    )
    async def test_a_dependency_is_judged_by_the_ranges_of_all_its_requirers(
        self, order: int, offered: str, entries: list[tuple[str, str]]
    ) -> None:
        # The copy on the client meets the first requirer alone. Moving it to the
        # server is no fix where one version meets both, whichever is listed first.
        server = _server()
        requirers = [
            _plugin(
                server_id=server.id,
                mod_identifier=mod_id,
                dependencies=[_dep("lib", version_range=version_range)],
            )
            for mod_id, version_range in (("old", ">=2.0.0"), ("new", ">=3.0.0"))
        ]
        on_server = _plugin(server_id=server.id, mod_identifier="lib")
        on_client = replace(
            _plugin(server_id=server.id, mod_identifier="lib", version="2.0.0"),
            side="client",
        )
        catalog = FakeCatalogProvider()
        catalog.seed_project(
            _project(project_id="LIB", slug="lib"),
            versions=[_version(version_number=offered)],
        )

        plan = await resolve_closure(
            server_type="fabric",
            mc_version="1.20.4",
            plugins=[*requirers[::order], on_server, on_client],
            catalog=catalog,
        )

        assert [(e.status, e.required_range) for e in plan.entries] == entries

    @pytest.mark.parametrize("order", [1, -1], ids=["broken-first", "broken-last"])
    async def test_a_range_no_version_meets_does_not_hold_back_the_other_requirers(
        self, order: int
    ) -> None:
        # No version of Fabric API is below 0.1.0. Another mod needs it in a range the
        # catalog has, and a third by its project.
        server = _server()
        broken = _plugin(
            server_id=server.id,
            mod_identifier="broken",
            dependencies=[_dep("fabric-api", version_range="<0.1.0")],
        )
        mod_a = _plugin(
            server_id=server.id,
            mod_identifier="mod-a",
            dependencies=[_dep("fabric-api", version_range=">=0.90.0")],
        )
        chunky = _plugin(
            server_id=server.id,
            mod_identifier="chunky",
            source=PluginSource.MODRINTH,
            source_project_id="CHUNKY",
            catalog_dependencies=[_catalog_dep("P7dR8mSH")],
        )
        uow = FakeUnitOfWork()
        plugins = [broken, mod_a, chunky][::order]
        _seed(uow, server, *plugins)
        catalog = FakeCatalogProvider()
        jar = _fabric_jar(mod_id="fabric-api")
        version = _version(file_content=jar)
        catalog.seed_project(_project(project_id="P7dR8mSH"), versions=[version])
        _seed_downloadable(catalog, version, jar)

        plan = await resolve_closure(
            server_type="fabric",
            mc_version="1.20.4",
            plugins=plugins,
            catalog=catalog,
        )
        _, installed, failed = await ApplyPluginResolution(
            uow,
            catalog,
            _install_uc(uow, catalog, FakeFileStore(), FakePluginCacheStore()),
        )(community_id=_COMMUNITY, server_id=server.id, applied_by=uuid.uuid4())

        assert [
            (e.dep_identifier, e.status, e.required_range) for e in plan.entries
        ] == [
            ("fabric-api", "needs_import", ">=0.90.0"),
            ("fabric-api", "unresolvable", "<0.1.0"),
            ("P7dR8mSH", "needs_import", ""),
        ]
        assert ([p.mod_identifier for p in installed], failed) == (["fabric-api"], [])

    @pytest.mark.parametrize("on_modrinth", [True, False])
    async def test_a_range_nothing_meets_does_not_hold_back_a_move(
        self, on_modrinth: bool
    ) -> None:
        server = _server()
        srv = _plugin(
            server_id=server.id,
            mod_identifier="srv",
            dependencies=[_dep("lib", version_range=">=3.0.0")],
        )
        cli = replace(
            _plugin(
                server_id=server.id,
                mod_identifier="cli",
                dependencies=[_dep("lib", version_range="<2.0.0")],
            ),
            side="client",
        )
        lib = replace(
            _plugin(server_id=server.id, mod_identifier="lib", version="3.0.0"),
            side="client",
        )
        catalog = FakeCatalogProvider()
        if on_modrinth:
            catalog.seed_project(
                _project(project_id="LIB", slug="lib"),
                versions=[_version(version_number="3.0.0")],
            )

        plan = await resolve_closure(
            server_type="fabric",
            mc_version="1.20.4",
            plugins=[srv, cli, lib],
            catalog=catalog,
        )

        assert [
            (e.status, e.required_range, e.client_providers) for e in plan.entries
        ] == [
            ("needs_server_side", ">=3.0.0", ("lib",)),
            ("unresolvable", "<2.0.0", ()),
        ]

    @pytest.mark.parametrize(
        ("libs", "offered"),
        [
            pytest.param([("bundle", "3.0.0", "client")], ["1.0.0"], id="an-import"),
            pytest.param(
                [("lib", "1.0.0", "client"), ("lib", "3.0.0", "client")],
                [],
                id="another-move",
            ),
            pytest.param([], ["1.0.0", "3.0.0"], id="two-imports"),
        ],
    )
    async def test_ranges_that_no_one_copy_is_in_get_no_fix_that_needs_two(
        self, libs: list[tuple[str, str, PluginSide]], offered: list[str]
    ) -> None:
        server = _server()
        plugins = [
            _plugin(
                server_id=server.id,
                mod_identifier=mod_id,
                dependencies=[_dep("lib", version_range=version_range)],
            )
            for mod_id, version_range in (("old", "<2.0.0"), ("new", ">=3.0.0"))
        ]
        plugins += [
            replace(
                _plugin(
                    server_id=server.id,
                    mod_identifier=mod_id,
                    version=version,
                    provides=[] if mod_id == "lib" else ["lib"],
                ),
                side=side,
            )
            for mod_id, version, side in libs
        ]
        catalog = FakeCatalogProvider()
        if offered:
            catalog.seed_project(
                _project(project_id="LIB", slug="lib"),
                versions=[
                    _version(version_id=number, version_number=number)
                    for number in offered
                ],
            )

        plan = await resolve_closure(
            server_type="fabric",
            mc_version="1.20.4",
            plugins=plugins,
            catalog=catalog,
        )

        assert [
            (e.status, e.required_range, e.exclusive_ranges) for e in plan.entries
        ] == [("unresolvable", "<2.0.0 & >=3.0.0", True)]

    @pytest.mark.parametrize(
        ("libs", "catalog_dep", "offered", "entries"),
        [
            pytest.param(
                [("bundle", "2.0.0", "both")],
                False,
                ["1.0.0", "2.0.0"],
                [("manifest", "unresolvable", True)],
                id="an-import",
            ),
            pytest.param(
                [("lib", "1.0.0", "both"), ("lib", "2.0.0", "client")],
                False,
                [],
                [("manifest", "unresolvable", True)],
                id="a-move",
            ),
            pytest.param(
                [("lib", "1.0.0", "both"), ("lib", "2.0.0", "both")],
                False,
                [],
                [("manifest", "unresolvable", True)],
                id="two-copies",
            ),
            pytest.param(
                [("bundle", "2.0.0", "client")],
                True,
                ["1.0.0"],
                [
                    ("manifest", "unresolvable", True),
                    ("catalog", "unresolvable", True),
                ],
                id="a-move-for-a-catalog-dependency",
            ),
            pytest.param(
                [("lib", "1.0.0", "client"), ("lib", "2.0.0", "client")],
                True,
                [],
                [
                    ("manifest", "unresolvable", True),
                    ("catalog", "unresolvable", True),
                ],
                id="a-catalog-dependency-that-modrinth-does-not-have",
            ),
            pytest.param(
                [("lib", "1.0.0", "both"), ("bundle", "1.5.0", "client")],
                False,
                [],
                [("manifest", "already_satisfied", False)],
                id="one-copy-meets-both",
            ),
        ],
    )
    async def test_one_copy_has_to_meet_every_requirer(
        self,
        libs: list[tuple[str, str, PluginSide]],
        catalog_dep: bool,
        offered: list[str],
        entries: list[tuple[str, str, bool]],
    ) -> None:
        # old needs lib <2.0.0, and new >=2.0.0, or >=1.0.0 in the last case.
        server = _server()
        minimum = ">=1.0.0" if entries[0][1] == "already_satisfied" else ">=2.0.0"
        plugins = [
            _plugin(
                server_id=server.id,
                mod_identifier=mod_id,
                dependencies=[_dep("lib", version_range=version_range)],
            )
            for mod_id, version_range in (("old", "<2.0.0"), ("new", minimum))
        ]
        if catalog_dep:
            plugins.append(
                _plugin(
                    server_id=server.id,
                    mod_identifier="app",
                    source=PluginSource.MODRINTH,
                    source_project_id="APP",
                    catalog_dependencies=[_catalog_dep("LIB")],
                )
            )
        plugins += [
            replace(
                _plugin(
                    server_id=server.id,
                    mod_identifier=mod_id,
                    version=version,
                    provides=[] if mod_id == "lib" else ["lib"],
                    source_project_id="LIB" if mod_id == "lib" else None,
                ),
                side=side,
            )
            for mod_id, version, side in libs
        ]
        catalog = FakeCatalogProvider()
        if offered:
            catalog.seed_project(
                _project(project_id="LIB", slug="lib"),
                versions=[
                    _version(version_id=number, version_number=number)
                    for number in offered
                ],
            )

        plan = await resolve_closure(
            server_type="fabric",
            mc_version="1.20.4",
            plugins=plugins,
            catalog=catalog,
        )

        assert [(e.kind, e.status, e.exclusive_ranges) for e in plan.entries] == entries

    @pytest.mark.parametrize("offered", [True, False], ids=["offered", "not-offered"])
    @pytest.mark.parametrize(
        ("side", "entry"),
        [
            ("client", ("needs_client_side", ("lib",))),
            ("both", ("needs_client_side", ("lib",))),
            ("server", ("already_satisfied", ())),
        ],
    )
    async def test_a_copy_for_the_server_alone_is_named_to_a_plugin_players_load(
        self, side: PluginSide, entry: tuple[str, tuple[str, ...]], offered: bool
    ) -> None:
        server = _server()
        app = _plugin(
            server_id=server.id, mod_identifier="app", dependencies=[_dep("lib")]
        )
        lib = _plugin(server_id=server.id, mod_identifier="lib")
        catalog = FakeCatalogProvider()
        if offered:
            catalog.seed_project(
                _project(project_id="LIB", slug="lib"), versions=[_version()]
            )

        plan = await resolve_closure(
            server_type="fabric",
            mc_version="1.20.4",
            plugins=[replace(app, side=side), replace(lib, side="server")],
            catalog=catalog,
        )

        assert [(e.status, e.server_providers) for e in plan.entries] == [entry]

    async def test_a_copy_that_does_not_provide_the_dependency_does_not_hide_a_move(
        self,
    ) -> None:
        # The copy of Modrinth's lib is in the way of an import, and its jar does not
        # provide lib. A client plugin does.
        server = _server()
        app = _plugin(
            server_id=server.id, mod_identifier="app", dependencies=[_dep("lib")]
        )
        copy = _plugin(
            server_id=server.id,
            mod_identifier="lib_core",
            source=PluginSource.MODRINTH,
            source_project_id="LIB",
        )
        bundle = replace(
            _plugin(server_id=server.id, mod_identifier="bundle", provides=["lib"]),
            side="client",
        )
        catalog = FakeCatalogProvider()
        catalog.seed_project(
            _project(project_id="LIB", slug="lib"), versions=[_version()]
        )

        plan = await resolve_closure(
            server_type="fabric",
            mc_version="1.20.4",
            plugins=[app, copy, bundle],
            catalog=catalog,
        )

        assert [(e.status, e.client_providers) for e in plan.entries] == [
            ("needs_server_side", ("bundle",))
        ]

    async def test_a_disabled_provider_does_not_hide_the_range_a_copy_is_outside(
        self,
    ) -> None:
        server = _server()
        app = _plugin(
            server_id=server.id,
            mod_identifier="app",
            dependencies=[_dep("lib", version_range="<3.0.0")],
        )
        lib = _plugin(server_id=server.id, mod_identifier="lib", version="3.0.0")
        bundle = _plugin(
            server_id=server.id,
            mod_identifier="bundle",
            version="3.5.0",
            provides=["lib"],
            enabled=False,
        )
        catalog = FakeCatalogProvider()
        catalog.seed_project(
            _project(project_id="LIB", slug="lib"),
            versions=[_version(version_number="2.0.0")],
        )

        plan = await resolve_closure(
            server_type="fabric",
            mc_version="1.20.4",
            plugins=[app, lib, bundle],
            catalog=catalog,
        )

        assert [
            (e.status, e.required_range, e.out_of_range_providers) for e in plan.entries
        ] == [("needs_other_version", "<3.0.0", ("lib",))]

    async def test_an_import_meets_a_requirer_that_has_only_an_out_of_range_provider(
        self,
    ) -> None:
        # Only a client plugin provides lib: out of range for cli, absent for srv.
        server = _server()
        bundle = replace(
            _plugin(
                server_id=server.id,
                mod_identifier="bundle",
                version="2.5.0",
                provides=["lib"],
            ),
            side="client",
        )
        cli = replace(
            _plugin(
                server_id=server.id,
                mod_identifier="cli",
                dependencies=[_dep("lib", version_range="<2.0.0")],
            ),
            side="client",
        )
        srv = _plugin(
            server_id=server.id, mod_identifier="srv", dependencies=[_dep("lib")]
        )
        catalog = FakeCatalogProvider()
        catalog.seed_project(
            _project(project_id="LIB", slug="lib"),
            versions=[
                _version(version_id=f"LIB-{number}", version_number=number)
                for number in ("1.0.0", "3.0.0")
            ],
        )

        plan = await resolve_closure(
            server_type="fabric",
            mc_version="1.20.4",
            plugins=[bundle, cli, srv],
            catalog=catalog,
        )

        [entry] = plan.entries
        assert entry.will_import is not None
        assert entry.will_import.version_number == "1.0.0"

    async def test_a_dependency_that_names_its_project_is_judged_by_version_too(
        self,
    ) -> None:
        server = _server()
        app = _plugin(
            server_id=server.id,
            mod_identifier="app",
            dependencies=[_dep("lib", version_range=">=2.0.0", project_id="LIB")],
        )
        lib = _plugin(
            server_id=server.id,
            mod_identifier="lib",
            source=PluginSource.MODRINTH,
            source_project_id="LIB",
        )
        catalog = FakeCatalogProvider()
        catalog.seed_project(
            _project(project_id="LIB", slug="lib"),
            versions=[_version(version_number="2.0.0")],
        )

        plan = await resolve_closure(
            server_type="fabric",
            mc_version="1.20.4",
            plugins=[app, lib],
            catalog=catalog,
        )

        assert [(e.status, e.out_of_range_providers) for e in plan.entries] == [
            ("needs_other_version", ("lib",))
        ]

    async def test_a_client_plugin_that_nests_a_dependency_does_not_stop_its_import(
        self,
    ) -> None:
        server = _server()
        mod_a = _plugin(server_id=server.id, dependencies=[_dep("fabric-api")])
        hud = replace(
            _plugin(server_id=server.id, mod_identifier="hud", provides=["fabric-api"]),
            side="client",
        )
        catalog = FakeCatalogProvider()
        catalog.seed_project(_project(), versions=[_version()])

        plan = await resolve_closure(
            server_type="fabric",
            mc_version="1.20.4",
            plugins=[mod_a, hud],
            catalog=catalog,
        )

        assert [(e.dep_identifier, e.status) for e in plan.entries] == [
            ("fabric-api", "needs_import")
        ]


class TestResolveIncompatibleCatalogEdges:
    # A Modrinth catalog ``incompatible`` edge, keyed by project_id, blocks resolution
    # when both endpoints are present/being-imported.

    async def test_installed_incompatible_blocks_imported_project(self) -> None:
        # Installed "rival" (project RIVAL) declares it is incompatible with ARCH;
        # installed "rei" requires ARCH (catalog dep). Importing ARCH would clash
        # with RIVAL, so the ARCH import is blocked.
        server = _server()
        rei = _plugin(
            server_id=server.id,
            mod_identifier="roughlyenoughitems",
            source=PluginSource.MODRINTH,
            source_project_id="REI",
            catalog_dependencies=[_catalog_dep("ARCH")],
        )
        rival = _plugin(
            server_id=server.id,
            mod_identifier="rival",
            source=PluginSource.MODRINTH,
            source_project_id="RIVAL",
            catalog_dependencies=[_incompatible_catalog_dep("ARCH")],
        )
        uow = FakeUnitOfWork()
        _seed(uow, server, rei, rival)
        catalog = FakeCatalogProvider()
        catalog.seed_project(
            _project(project_id="ARCH", slug="architectury", title="Architectury"),
            versions=[_version(version_id="ARCHVER")],
        )

        plan = await ResolvePluginDependencies(uow, catalog)(
            community_id=_COMMUNITY, server_id=server.id
        )
        entry = next(e for e in plan.entries if e.dep_identifier == "ARCH")
        assert entry.blocked is True

    async def test_imported_project_incompatible_with_installed_is_blocked(
        self,
    ) -> None:
        # Installed "rei" requires ARCH (catalog dep); the ARCH version's own
        # Modrinth metadata declares it incompatible with installed RIVAL. The
        # import is blocked by the import-declared incompatible edge.
        server = _server()
        rei = _plugin(
            server_id=server.id,
            mod_identifier="roughlyenoughitems",
            source=PluginSource.MODRINTH,
            source_project_id="REI",
            catalog_dependencies=[_catalog_dep("ARCH")],
        )
        rival = _plugin(
            server_id=server.id,
            mod_identifier="rival",
            source=PluginSource.MODRINTH,
            source_project_id="RIVAL",
        )
        uow = FakeUnitOfWork()
        _seed(uow, server, rei, rival)
        catalog = FakeCatalogProvider()
        arch_version = _version(
            version_id="ARCHVER",
            dependencies=[
                CatalogDependency(
                    version_id=None,
                    project_id="RIVAL",
                    dependency_type="incompatible",
                )
            ],
        )
        catalog.seed_project(
            _project(project_id="ARCH", slug="architectury", title="Architectury"),
            versions=[arch_version],
        )

        plan = await ResolvePluginDependencies(uow, catalog)(
            community_id=_COMMUNITY, server_id=server.id
        )
        entry = next(e for e in plan.entries if e.dep_identifier == "ARCH")
        assert entry.blocked is True

    @pytest.mark.parametrize("on_modrinth", [False, True])
    async def test_an_import_that_is_ruled_out_blocks_no_other(
        self, on_modrinth: bool
    ) -> None:
        # The import a is incompatible with the import b, and brk rules b out.
        server = _server()
        brk = _plugin(
            server_id=server.id,
            mod_identifier="brk",
            source=PluginSource.MODRINTH,
            source_project_id="BRK",
            dependencies=[] if on_modrinth else [_dep("b", conflict=True)],
        )
        app = _plugin(
            server_id=server.id,
            mod_identifier="app",
            dependencies=[_dep("a"), _dep("b")],
        )
        catalog = FakeCatalogProvider()
        for slug, other in (("a", "B"), ("b", "BRK" if on_modrinth else None)):
            catalog.seed_project(
                _project(project_id=slug.upper(), slug=slug),
                versions=[
                    _version(
                        version_id=slug,
                        dependencies=[
                            CatalogDependency(
                                version_id=None,
                                project_id=other,
                                dependency_type="incompatible",
                            )
                        ]
                        if other
                        else [],
                    )
                ],
            )

        plan = await resolve_closure(
            server_type="fabric",
            mc_version="1.20.4",
            plugins=[brk, app],
            catalog=catalog,
        )

        assert {e.dep_identifier: (e.blocked, e.conflicting) for e in plan.entries} == {
            "a": (False, False),
            "b": (True, True),
        }

    @pytest.mark.parametrize(
        ("side", "other"),
        [
            pytest.param("server", "client", id="on-the-server"),
            pytest.param("client", "server", id="on-players-machines"),
        ],
    )
    @pytest.mark.parametrize(
        "needed",
        [
            # Only x puts q in the place where brk breaks it. x and y rule each other
            # out, so q is not there.
            pytest.param("q", id="needed-elsewhere"),
            # Nothing but x needs q, so q is there with a conflict or not at all: it
            # does not count against z.
            pytest.param("z", id="needed-by-x-alone"),
        ],
    )
    async def test_an_import_in_place_only_for_another_is_judged_with_that_one(
        self, needed: str, side: PluginSide, other: PluginSide
    ) -> None:
        server = _server()
        installed: list[tuple[str, PluginSide, dict[str, object]]] = [
            ("brk", side, _dep("q", conflict=True)),
            ("m0", "both", _dep("x")),
            ("m1", "both", _dep("y")),
            ("m2", other, _dep(needed)),
        ]
        plugins = [
            replace(
                _plugin(server_id=server.id, mod_identifier=mod_id, dependencies=[dep]),
                side=runs_on,
            )
            for mod_id, runs_on, dep in installed
        ]
        catalog = FakeCatalogProvider()
        for slug, target, dependency_type in (
            ("x", "Q", "required"),
            ("y", "X", "incompatible"),
            ("z", "Q", "incompatible"),
            ("q", None, ""),
        ):
            catalog.seed_project(
                replace(
                    _project(project_id=slug.upper(), slug=slug),
                    client_side="unsupported"
                    if (slug, side) == ("q", "client")
                    else "required",
                    server_side="unsupported"
                    if (slug, side) == ("q", "server")
                    else "required",
                ),
                versions=[
                    _version(
                        version_id=slug,
                        dependencies=[
                            CatalogDependency(
                                version_id=None,
                                project_id=target,
                                dependency_type=dependency_type,
                            )
                        ]
                        if target
                        else [],
                    )
                ],
            )

        plan = await resolve_closure(
            server_type="fabric",
            mc_version="1.20.4",
            plugins=plugins,
            catalog=catalog,
        )

        assert [e.dep_identifier for e in plan.entries if not e.blocked] == [needed]

    @pytest.mark.parametrize("on_modrinth", [False, True])
    @pytest.mark.parametrize(
        ("side", "enabled", "client_side", "server_side", "blocked"),
        [
            pytest.param("both", False, "required", "required", False, id="disabled"),
            pytest.param("client", True, "unsupported", "required", False, id="apart"),
            pytest.param("client", True, "required", "required", True, id="on-players"),
            pytest.param(
                "server", True, "required", "unsupported", True, id="installed-as-both"
            ),
        ],
    )
    async def test_an_import_conflicts_only_where_the_other_plugin_loads(
        self,
        side: PluginSide,
        enabled: bool,
        client_side: str,
        server_side: str,
        blocked: bool,
        on_modrinth: bool,
    ) -> None:
        server = _server()
        app = replace(
            _plugin(
                server_id=server.id, mod_identifier="app", dependencies=[_dep("lib")]
            ),
            side="server",
        )
        breaker = replace(
            _plugin(
                server_id=server.id,
                mod_identifier="breaker",
                source=PluginSource.MODRINTH,
                source_project_id="BREAKER",
                dependencies=[] if on_modrinth else [_dep("lib", conflict=True)],
                catalog_dependencies=(
                    [_incompatible_catalog_dep("LIB")] if on_modrinth else []
                ),
            ),
            side=side,
            enabled=enabled,
        )
        catalog = FakeCatalogProvider()
        catalog.seed_project(
            replace(
                _project(project_id="LIB", slug="lib"),
                client_side=client_side,
                server_side=server_side,
            ),
            versions=[_version()],
        )

        plan = await resolve_closure(
            server_type="fabric",
            mc_version="1.20.4",
            plugins=[app, breaker],
            catalog=catalog,
        )

        assert [(e.status, e.blocked, e.conflicting) for e in plan.entries] == [
            ("needs_import", blocked, blocked)
        ]

    @pytest.mark.parametrize(
        ("needed", "breaks", "conflicting", "offered"),
        [
            # A blocked x, or mid for the lack of x, no longer needs a on the server.
            pytest.param(
                ["X"], ["x", "a"], ["X"], ["A"], id="its-requirer-is-blocked-too"
            ),
            pytest.param(
                ["TOP"], ["top", "a"], ["TOP"], ["A"], id="its-requirer-is-an-orphan"
            ),
            pytest.param(["X"], ["a"], ["A"], ["X"], id="still-needed-there"),
        ],
    )
    async def test_an_import_is_judged_where_it_goes_once_others_are_blocked(
        self,
        needed: list[str],
        breaks: list[str],
        conflicting: list[str],
        offered: list[str],
    ) -> None:
        # Modrinth has a for clients only. A client plugin needs it, and so do the
        # imports x and mid, which go to the server. top needs mid.
        server = _server()
        installed: list[tuple[str, PluginSide, list[str], list[str]]] = [
            ("app", "server", needed, []),
            ("cli", "client", ["A"], []),
            ("brk", "server", [], breaks),
        ]
        plugins = [
            replace(
                _plugin(
                    server_id=server.id,
                    mod_identifier=mod_id,
                    source=PluginSource.MODRINTH,
                    source_project_id=mod_id.upper(),
                    catalog_dependencies=[_catalog_dep(dep) for dep in deps],
                    dependencies=[_dep(target, conflict=True) for target in broken],
                ),
                side=side,
            )
            for mod_id, side, deps, broken in installed
        ]
        catalog = FakeCatalogProvider()
        for slug, deps in (("x", ["A"]), ("top", ["MID"]), ("mid", ["A"]), ("a", [])):
            catalog.seed_project(
                replace(
                    _project(project_id=slug.upper(), slug=slug),
                    server_side="unsupported" if slug == "a" else "required",
                ),
                versions=[
                    _version(
                        version_id=slug,
                        dependencies=[
                            CatalogDependency(
                                version_id=None,
                                project_id=dep,
                                dependency_type="required",
                            )
                            for dep in deps
                        ],
                    )
                ],
            )

        plan = await resolve_closure(
            server_type="fabric",
            mc_version="1.20.4",
            plugins=plugins,
            catalog=catalog,
        )

        assert [e.dep_identifier for e in plan.entries if e.conflicting] == conflicting
        assert [e.dep_identifier for e in plan.entries if not e.blocked] == offered

    async def test_incompatible_target_absent_does_not_block(self) -> None:
        # "rei" requires ARCH and declares ARCH incompatible with RIVAL, but RIVAL
        # is not installed, so the incompatible edge is inert: ARCH still imports.
        server = _server()
        rei = _plugin(
            server_id=server.id,
            mod_identifier="roughlyenoughitems",
            source=PluginSource.MODRINTH,
            source_project_id="REI",
            catalog_dependencies=[
                _catalog_dep("ARCH"),
                _incompatible_catalog_dep("RIVAL"),
            ],
        )
        server = _server()
        rei.server_id = server.id
        uow = FakeUnitOfWork()
        _seed(uow, server, rei)
        catalog = FakeCatalogProvider()
        catalog.seed_project(
            _project(project_id="ARCH", slug="architectury", title="Architectury"),
            versions=[_version(version_id="ARCHVER")],
        )

        plan = await ResolvePluginDependencies(uow, catalog)(
            community_id=_COMMUNITY, server_id=server.id
        )
        entry = next(e for e in plan.entries if e.dep_identifier == "ARCH")
        assert entry.status == "needs_import"
        assert entry.blocked is False

    async def test_apply_skips_incompatible_blocked_import(self) -> None:
        # Apply counterpart: the ARCH import blocked by an installed incompatible
        # edge is never installed.
        server = _server()
        rei = _plugin(
            server_id=server.id,
            mod_identifier="roughlyenoughitems",
            source=PluginSource.MODRINTH,
            source_project_id="REI",
            catalog_dependencies=[_catalog_dep("ARCH")],
        )
        rival = _plugin(
            server_id=server.id,
            mod_identifier="rival",
            source=PluginSource.MODRINTH,
            source_project_id="RIVAL",
            catalog_dependencies=[_incompatible_catalog_dep("ARCH")],
        )
        uow = FakeUnitOfWork()
        _seed(uow, server, rei, rival)
        catalog = FakeCatalogProvider()
        arch_jar = _fabric_jar(mod_id="architectury")
        arch_version = _version(
            version_id="ARCHVER", filename="architectury.jar", file_content=arch_jar
        )
        catalog.seed_project(
            _project(project_id="ARCH", slug="architectury", title="Architectury"),
            versions=[arch_version],
        )
        _seed_downloadable(catalog, arch_version, arch_jar)
        install = _install_uc(uow, catalog, FakeFileStore(), FakePluginCacheStore())

        _new_plan, installed, failed = await ApplyPluginResolution(
            uow, catalog, install
        )(
            community_id=_COMMUNITY,
            server_id=server.id,
            applied_by=uuid.uuid4(),
        )
        assert installed == []
        assert failed == []


def _install_uc(
    uow: FakeUnitOfWork,
    catalog: FakeCatalogProvider,
    file_store: FakeFileStore,
    cache: FakePluginCacheStore,
) -> InstallFromCatalog:
    return InstallFromCatalog(
        uow=uow,
        catalog=catalog,
        file_store=file_store,
        cache=cache,
        clock=FakeClock(_NOW),
    )


def _seed_downloadable(
    catalog: FakeCatalogProvider, version: CatalogVersion, content: bytes
) -> None:
    """Seed the version's file bytes; ``content`` must match the file's sha512."""

    for file in version.files:
        assert file.sha512 == hashlib.sha512(content).hexdigest()
        catalog.seed_file(file.url, content)


class TestApplyPluginResolution:
    async def test_apply_installs_needs_import(self) -> None:
        server = _server()
        uow = FakeUnitOfWork()
        a = _plugin(
            server_id=server.id,
            mod_identifier="mod-a",
            dependencies=[_dep("fabric-api", project_id="FABRICAPI")],
        )
        _seed(uow, server, a)
        catalog = FakeCatalogProvider()
        jar = _fabric_jar(mod_id="fabric-api")
        version = _version(file_content=jar)
        catalog.seed_project(_project(), versions=[version])
        _seed_downloadable(catalog, version, jar)
        file_store = FakeFileStore()
        cache = FakePluginCacheStore()
        install = _install_uc(uow, catalog, file_store, cache)

        new_plan, installed, failed = await ApplyPluginResolution(
            uow, catalog, install
        )(
            community_id=_COMMUNITY,
            server_id=server.id,
            applied_by=uuid.uuid4(),
        )
        assert failed == []
        assert len(installed) == 1
        assert installed[0].source_project_id == "FABRICAPI"
        # Re-plan: fabric-api is now installed, so it is already satisfied.
        by_id = {e.dep_identifier: e for e in new_plan.entries}
        assert by_id["fabric-api"].status == "already_satisfied"

    @pytest.mark.parametrize(
        ("requirer_side", "environment", "installs"),
        [
            ("server", "*", {"lib": "both", "deep": "both"}),
            ("server", "client", {"lib": "both", "deep": "both"}),
            ("client", "client", {"lib": "client", "deep": "client"}),
        ],
    )
    async def test_a_dependency_marked_server_unsupported_goes_where_it_is_needed(
        self,
        requirer_side: PluginSide,
        environment: str,
        installs: dict[str, str],
    ) -> None:
        # Modrinth marks lib and deep, which lib needs, as unsupported on servers.
        server = _server()
        app = replace(
            _plugin(
                server_id=server.id, mod_identifier="app", dependencies=[_dep("lib")]
            ),
            side=requirer_side,
        )
        uow = FakeUnitOfWork()
        _seed(uow, server, app)
        catalog = FakeCatalogProvider()
        for slug, deps in (("lib", ["DEEP"]), ("deep", [])):
            jar = _fabric_jar(mod_id=slug, environment=environment)
            version = _version(
                version_id=slug,
                filename=f"{slug}.jar",
                file_content=jar,
                dependencies=[
                    CatalogDependency(
                        version_id=None, project_id=dep, dependency_type="required"
                    )
                    for dep in deps
                ],
            )
            project = replace(
                _project(project_id=slug.upper(), slug=slug),
                client_side="required",
                server_side="unsupported",
            )
            catalog.seed_project(project, versions=[version])
            _seed_downloadable(catalog, version, jar)

        plan, installed, failed = await ApplyPluginResolution(
            uow,
            catalog,
            _install_uc(uow, catalog, FakeFileStore(), FakePluginCacheStore()),
        )(community_id=_COMMUNITY, server_id=server.id, applied_by=uuid.uuid4())

        assert {p.mod_identifier: p.side for p in installed} == installs
        assert failed == []
        assert plan.validation.missing_deps == []

    async def test_a_dependency_on_fabric_installs_fabric_api(self) -> None:
        manifest = parse_manifest(
            _fabric_jar(mod_id="app", depends={"fabric": ">=0.90.0"}),
            server_type="fabric",
        )
        server = _server()
        app = _plugin(
            server_id=server.id,
            mod_identifier="app",
            dependencies=manifest.dependencies,
        )
        uow = FakeUnitOfWork()
        _seed(uow, server, app)
        catalog = FakeCatalogProvider()
        jar = _fabric_jar(mod_id="fabric-api", provides=["fabric"])
        version = _version(file_content=jar)
        catalog.seed_project(_project(), versions=[version])
        _seed_downloadable(catalog, version, jar)

        plan, installed, failed = await ApplyPluginResolution(
            uow,
            catalog,
            _install_uc(uow, catalog, FakeFileStore(), FakePluginCacheStore()),
        )(community_id=_COMMUNITY, server_id=server.id, applied_by=uuid.uuid4())

        assert [p.mod_identifier for p in installed] == ["fabric-api"]
        assert failed == []
        assert [(e.dep_identifier, e.status) for e in plan.entries] == [
            ("fabric", "already_satisfied")
        ]

    @pytest.mark.parametrize(
        ("also_needs", "installs"),
        [
            (None, []),
            ("DEEP", ["deep", "deeper"]),
            ("OTHER", ["other", "deep", "deeper"]),
        ],
    )
    async def test_a_refused_import_brings_no_dependency_of_its_own(
        self, also_needs: str | None, installs: list[str]
    ) -> None:
        # somelib is on the server as a jar uploaded by hand, which the plan knows
        # only by its slug, so apply refuses it. It needs deep, and deep needs deeper.
        # other, which app may need, needs deep too.
        server = _server()
        somelib = _plugin(server_id=server.id, mod_identifier="some_lib")
        app = _plugin(
            server_id=server.id,
            mod_identifier="app",
            source=PluginSource.MODRINTH,
            source_project_id="APP",
            catalog_dependencies=[
                _catalog_dep(dep) for dep in ("SOMELIB", also_needs) if dep
            ],
        )
        uow = FakeUnitOfWork()
        _seed(uow, server, somelib, app)
        catalog = FakeCatalogProvider()
        for slug, mod_id, deps in (
            ("somelib", "some_lib", ["DEEP"]),
            ("other", "other", ["DEEP"]),
            ("deep", "deep", ["DEEPER"]),
            ("deeper", "deeper", []),
        ):
            jar = _fabric_jar(mod_id=mod_id)
            version = _version(
                version_id=slug,
                filename=f"{slug}.jar",
                file_content=jar,
                dependencies=[
                    CatalogDependency(
                        version_id=None, project_id=dep, dependency_type="required"
                    )
                    for dep in deps
                ],
            )
            catalog.seed_project(
                _project(project_id=slug.upper(), slug=slug), versions=[version]
            )
            _seed_downloadable(catalog, version, jar)

        _, installed, failed = await ApplyPluginResolution(
            uow,
            catalog,
            _install_uc(uow, catalog, FakeFileStore(), FakePluginCacheStore()),
        )(community_id=_COMMUNITY, server_id=server.id, applied_by=uuid.uuid4())

        assert failed == ["SOMELIB"]
        assert [p.mod_identifier for p in installed] == installs

    @pytest.mark.parametrize(
        ("side", "installs"),
        [
            ("client", {"lib": "both", "deep": "both"}),
            ("both", {"lib": "both", "deep": "both"}),
            ("server", {"lib": "server", "deep": "server"}),
        ],
    )
    async def test_a_dependency_marked_client_unsupported_goes_where_it_is_needed(
        self, side: PluginSide, installs: dict[str, str]
    ) -> None:
        # Modrinth marks lib and deep, which lib needs, as unsupported on clients.
        server = _server()
        app = replace(
            _plugin(
                server_id=server.id, mod_identifier="app", dependencies=[_dep("lib")]
            ),
            side=side,
        )
        uow = FakeUnitOfWork()
        _seed(uow, server, app)
        catalog = FakeCatalogProvider()
        for slug, deps in (("lib", ["DEEP"]), ("deep", [])):
            jar = _fabric_jar(mod_id=slug)
            version = _version(
                version_id=slug,
                filename=f"{slug}.jar",
                file_content=jar,
                dependencies=[
                    CatalogDependency(
                        version_id=None, project_id=dep, dependency_type="required"
                    )
                    for dep in deps
                ],
            )
            project = replace(
                _project(project_id=slug.upper(), slug=slug),
                client_side="unsupported",
                server_side="required",
            )
            catalog.seed_project(project, versions=[version])
            _seed_downloadable(catalog, version, jar)

        plan, installed, failed = await ApplyPluginResolution(
            uow,
            catalog,
            _install_uc(uow, catalog, FakeFileStore(), FakePluginCacheStore()),
        )(community_id=_COMMUNITY, server_id=server.id, applied_by=uuid.uuid4())

        assert {p.mod_identifier: p.side for p in installed} == installs
        assert failed == []
        assert plan.validation.missing_deps == []
        assert plan.validation.missing_catalog_deps == []

    @pytest.mark.parametrize(
        ("break_range", "installs"), [("<2.0.0", []), (">=2.0.0", ["1.5.0"])]
    )
    async def test_a_project_two_deps_need_is_planned_at_one_version(
        self, break_range: str, installs: list[str]
    ) -> None:
        # mod-a needs libx below 2.0.0 and mod-b its project, at any version: 1.5.0
        # meets both, and 3.0.0 does not.
        server = _server()
        mod_a = _plugin(
            server_id=server.id,
            mod_identifier="mod-a",
            dependencies=[_dep("libx", version_range="<2.0.0")],
        )
        mod_b = _plugin(
            server_id=server.id,
            mod_identifier="mod-b",
            source=PluginSource.MODRINTH,
            source_project_id="MODB",
            catalog_dependencies=[_catalog_dep("LIBX")],
        )
        mod_c = _plugin(
            server_id=server.id,
            mod_identifier="mod-c",
            dependencies=[
                _dep("libx", required=False, conflict=True, version_range=break_range)
            ],
        )
        uow = FakeUnitOfWork()
        _seed(uow, server, mod_a, mod_b, mod_c)
        catalog = FakeCatalogProvider()
        jars = {v: _fabric_jar(mod_id="libx", version=v) for v in ("1.5.0", "3.0.0")}
        versions = [
            _version(
                version_id=v,
                version_number=v,
                filename=f"libx-{v}.jar",
                file_content=jar,
            )
            for v, jar in jars.items()
        ]
        catalog.seed_project(
            _project(project_id="LIBX", slug="libx", title="LibX"), versions=versions
        )
        for version in versions:
            _seed_downloadable(catalog, version, jars[version.version_number])

        plan, installed, failed = await ApplyPluginResolution(
            uow,
            catalog,
            _install_uc(uow, catalog, FakeFileStore(), FakePluginCacheStore()),
        )(community_id=_COMMUNITY, server_id=server.id, applied_by=uuid.uuid4())

        assert failed == []
        assert [p.version_number for p in installed] == installs
        assert plan.validation.conflicts == []

    async def test_apply_is_idempotent_when_already_satisfied(self) -> None:
        server = _server()
        uow = FakeUnitOfWork()
        a = _plugin(
            server_id=server.id,
            mod_identifier="mod-a",
            dependencies=[_dep("fabric-api")],
        )
        fabric = _plugin(
            server_id=server.id,
            mod_identifier="fabric-api",
            version="0.92.0",
        )
        _seed(uow, server, a, fabric)
        catalog = FakeCatalogProvider()
        file_store = FakeFileStore()
        cache = FakePluginCacheStore()
        install = _install_uc(uow, catalog, file_store, cache)

        _new_plan, installed, failed = await ApplyPluginResolution(
            uow, catalog, install
        )(
            community_id=_COMMUNITY,
            server_id=server.id,
            applied_by=uuid.uuid4(),
        )
        assert installed == []
        assert failed == []

    async def test_apply_at_rest_gate_blocks_running_server(self) -> None:
        server = _server(running=True)
        uow = FakeUnitOfWork()
        a = _plugin(
            server_id=server.id,
            mod_identifier="mod-a",
            dependencies=[_dep("fabric-api", project_id="FABRICAPI")],
        )
        _seed(uow, server, a)
        catalog = FakeCatalogProvider()
        jar = _fabric_jar(mod_id="fabric-api")
        version = _version(file_content=jar)
        catalog.seed_project(_project(), versions=[version])
        _seed_downloadable(catalog, version, jar)
        file_store = FakeFileStore()
        cache = FakePluginCacheStore()
        install = _install_uc(uow, catalog, file_store, cache)

        with pytest.raises(ServerFilesUnsettledError):
            await ApplyPluginResolution(uow, catalog, install)(
                community_id=_COMMUNITY,
                server_id=server.id,
                applied_by=uuid.uuid4(),
            )

    @pytest.mark.parametrize(
        "observed",
        [ObservedState.STOPPED, ObservedState.CRASHED, ObservedState.UNKNOWN],
    )
    async def test_apply_refuses_a_server_a_worker_still_holds(
        self, observed: ObservedState
    ) -> None:
        # The install it applies through refuses a server at rest that a stop still
        # holds for its final snapshot; the refusal aborts the whole apply rather than
        # landing in ``failed``.
        server = _server()
        server.observed_state = observed
        server.assigned_worker_id = WorkerId(uuid.uuid4())
        uow = FakeUnitOfWork()
        a = _plugin(
            server_id=server.id,
            mod_identifier="mod-a",
            dependencies=[_dep("fabric-api", project_id="FABRICAPI")],
        )
        _seed(uow, server, a)
        catalog = FakeCatalogProvider()
        jar = _fabric_jar(mod_id="fabric-api")
        version = _version(file_content=jar)
        catalog.seed_project(_project(), versions=[version])
        _seed_downloadable(catalog, version, jar)
        file_store = FakeFileStore()
        install = _install_uc(uow, catalog, file_store, FakePluginCacheStore())

        with pytest.raises(ServerAssignedError):
            await ApplyPluginResolution(uow, catalog, install)(
                community_id=_COMMUNITY,
                server_id=server.id,
                applied_by=uuid.uuid4(),
            )

        assert file_store.writes == []
        assert list(uow.plugins.by_id) == [a.id]

    async def test_apply_per_dep_failure_isolated(self) -> None:
        # Two needs_import deps; one has no downloadable bytes (install fails),
        # the other installs. The failure is isolated and recorded.
        server = _server()
        uow = FakeUnitOfWork()
        a = _plugin(
            server_id=server.id,
            mod_identifier="mod-a",
            dependencies=[
                _dep("fabric-api", project_id="FABRICAPI"),
                _dep("broken-lib", project_id="BROKEN"),
            ],
        )
        _seed(uow, server, a)
        catalog = FakeCatalogProvider()
        jar = _fabric_jar(mod_id="fabric-api")
        good = _version(file_content=jar)
        catalog.seed_project(_project(), versions=[good])
        _seed_downloadable(catalog, good, jar)
        # broken-lib resolves to a version whose file bytes are NOT seeded -> the
        # download raises during install and is isolated.
        broken = _version(
            version_id="BROKENVER",
            version_number="1.0.0",
            filename="broken.jar",
        )
        catalog.seed_project(
            _project(project_id="BROKEN", slug="broken-lib", title="Broken"),
            versions=[broken],
        )
        file_store = FakeFileStore()
        cache = FakePluginCacheStore()
        install = _install_uc(uow, catalog, file_store, cache)

        _new_plan, installed, failed = await ApplyPluginResolution(
            uow, catalog, install
        )(
            community_id=_COMMUNITY,
            server_id=server.id,
            applied_by=uuid.uuid4(),
        )
        assert [p.source_project_id for p in installed] == ["FABRICAPI"]
        assert failed == ["broken-lib"]

    async def test_apply_fails_only_the_dep_whose_jar_name_holds_another_file(
        self,
    ) -> None:
        # A file that is not a dep's jar at the name the jar takes is in the way of that
        # dep alone: it is recorded as failed, the file is kept, and the other dep still
        # installs.
        server = _server()
        uow = FakeUnitOfWork()
        a = _plugin(
            server_id=server.id,
            mod_identifier="mod-a",
            dependencies=[
                _dep("fabric-api", project_id="FABRICAPI"),
                _dep("other-lib", project_id="OTHER"),
            ],
        )
        _seed(uow, server, a)
        catalog = FakeCatalogProvider()
        jar = _fabric_jar(mod_id="fabric-api")
        good = _version(file_content=jar)
        catalog.seed_project(_project(), versions=[good])
        _seed_downloadable(catalog, good, jar)
        other_jar = _fabric_jar(mod_id="other-lib")
        other = _version(
            version_id="OTHERVER",
            version_number="1.0.0",
            filename="other-lib.jar",
            file_content=other_jar,
        )
        catalog.seed_project(
            _project(project_id="OTHER", slug="other-lib", title="Other"),
            versions=[other],
        )
        _seed_downloadable(catalog, other, other_jar)
        file_store = FakeFileStore()
        file_store.files["mods/other-lib.jar"] = b"not the jar"
        cache = FakePluginCacheStore()
        install = _install_uc(uow, catalog, file_store, cache)

        _new_plan, installed, failed = await ApplyPluginResolution(
            uow, catalog, install
        )(
            community_id=_COMMUNITY,
            server_id=server.id,
            applied_by=uuid.uuid4(),
        )
        assert [p.source_project_id for p in installed] == ["FABRICAPI"]
        assert failed == ["other-lib"]
        assert file_store.files["mods/other-lib.jar"] == b"not the jar"

    async def test_apply_does_not_install_blocked(self) -> None:
        server = _server()
        uow = FakeUnitOfWork()
        a = _plugin(
            server_id=server.id,
            mod_identifier="mod-a",
            dependencies=[_dep("fabric-api", project_id="FABRICAPI")],
        )
        rival = _plugin(
            server_id=server.id,
            mod_identifier="rival",
            dependencies=[_dep("fabric-api", conflict=True)],
        )
        _seed(uow, server, a, rival)
        catalog = FakeCatalogProvider()
        jar = _fabric_jar(mod_id="fabric-api")
        version = _version(file_content=jar)
        catalog.seed_project(_project(), versions=[version])
        _seed_downloadable(catalog, version, jar)
        file_store = FakeFileStore()
        cache = FakePluginCacheStore()
        install = _install_uc(uow, catalog, file_store, cache)

        _new_plan, installed, failed = await ApplyPluginResolution(
            uow, catalog, install
        )(
            community_id=_COMMUNITY,
            server_id=server.id,
            applied_by=uuid.uuid4(),
        )
        assert installed == []
        assert failed == []

    async def test_two_deps_no_version_of_their_project_meets_install_nothing(
        self,
    ) -> None:
        # Two deps on one project that need DIFFERENT versions of it. Apply would refuse
        # the second one, and two versions of a mod crash or misbehave at MC runtime.
        server = _server()
        uow = FakeUnitOfWork()
        a = _plugin(
            server_id=server.id,
            mod_identifier="mod-a",
            dependencies=[
                _dep("lib-old", version_range="<=1.0.0", project_id="LIB"),
                _dep("lib-new", version_range=">=2.0.0", project_id="LIB"),
            ],
        )
        _seed(uow, server, a)
        catalog = FakeCatalogProvider()
        jar_v1 = _fabric_jar(mod_id="lib", version="1.0.0")
        jar_v2 = _fabric_jar(mod_id="lib", version="2.0.0")
        v1 = _version(
            version_id="V1",
            version_number="1.0.0",
            filename="lib-1.0.0.jar",
            file_content=jar_v1,
        )
        v2 = _version(
            version_id="V2",
            version_number="2.0.0",
            filename="lib-2.0.0.jar",
            file_content=jar_v2,
        )
        catalog.seed_project(
            _project(project_id="LIB", slug="lib", title="Lib"),
            versions=[v1, v2],
        )
        _seed_downloadable(catalog, v1, jar_v1)
        _seed_downloadable(catalog, v2, jar_v2)
        file_store = FakeFileStore()
        cache = FakePluginCacheStore()
        install = _install_uc(uow, catalog, file_store, cache)

        plan, installed, failed = await ApplyPluginResolution(uow, catalog, install)(
            community_id=_COMMUNITY,
            server_id=server.id,
            applied_by=uuid.uuid4(),
        )
        assert (installed, failed) == ([], [])
        assert [(e.dep_identifier, e.status) for e in plan.entries] == [
            ("lib-old", "unresolvable"),
            ("lib-new", "unresolvable"),
        ]


class TestBlockedModDepNoise:
    """An entry only a blocked mod needs is blocked with it."""

    async def test_unresolvable_dep_of_blocked_mod_is_blocked(self) -> None:
        # mod-a -> fabric-api (blocked by rival); fabric-api -> MISSING_LIB
        # (unresolvable -- no Modrinth match). MISSING_LIB only exists because
        # blocked fabric-api needs it; it must also be blocked.
        server = _server()
        uow = FakeUnitOfWork()
        a = _plugin(
            server_id=server.id,
            mod_identifier="mod-a",
            dependencies=[_dep("fabric-api", project_id="FABRICAPI")],
        )
        rival = _plugin(
            server_id=server.id,
            mod_identifier="rival",
            dependencies=[_dep("fabric-api", conflict=True)],
        )
        _seed(uow, server, a, rival)
        catalog = FakeCatalogProvider()
        fa_version = _version(
            dependencies=[
                CatalogDependency(
                    version_id=None,
                    project_id="MISSING_LIB",
                    dependency_type="required",
                )
            ]
        )
        catalog.seed_project(_project(), versions=[fa_version])
        # MISSING_LIB is NOT seeded in the catalog -> unresolvable.

        plan = await ResolvePluginDependencies(uow, catalog)(
            community_id=_COMMUNITY, server_id=server.id
        )
        by_id = {e.dep_identifier: e for e in plan.entries}
        assert by_id["fabric-api"].blocked is True
        # The unresolvable dep of the blocked mod must also be blocked.
        assert by_id["MISSING_LIB"].status == "unresolvable"
        assert by_id["MISSING_LIB"].blocked is True

    async def test_unresolvable_dep_with_surviving_requirer_not_blocked(self) -> None:
        # mod-a -> fabric-api (blocked by rival); fabric-api -> SHARED_LIB.
        # mod-b (installed, no conflict) also requires SHARED_LIB directly.
        # SHARED_LIB is unresolvable but has a surviving requirer, so it must
        # NOT be blocked.
        server = _server()
        uow = FakeUnitOfWork()
        a = _plugin(
            server_id=server.id,
            mod_identifier="mod-a",
            dependencies=[_dep("fabric-api", project_id="FABRICAPI")],
        )
        b = _plugin(
            server_id=server.id,
            mod_identifier="mod-b",
            dependencies=[_dep("SHARED_LIB", project_id="SHARED_LIB")],
        )
        rival = _plugin(
            server_id=server.id,
            mod_identifier="rival",
            dependencies=[_dep("fabric-api", conflict=True)],
        )
        _seed(uow, server, a, b, rival)
        catalog = FakeCatalogProvider()
        fa_version = _version(
            dependencies=[
                CatalogDependency(
                    version_id=None,
                    project_id="SHARED_LIB",
                    dependency_type="required",
                )
            ]
        )
        catalog.seed_project(_project(), versions=[fa_version])
        # SHARED_LIB not seeded -> unresolvable.

        plan = await ResolvePluginDependencies(uow, catalog)(
            community_id=_COMMUNITY, server_id=server.id
        )
        by_id = {e.dep_identifier: e for e in plan.entries}
        assert by_id["fabric-api"].blocked is True
        # SHARED_LIB has mod-b (installed root) as a surviving requirer.
        assert by_id["SHARED_LIB"].status == "unresolvable"
        assert by_id["SHARED_LIB"].blocked is False

    async def test_already_satisfied_dep_of_blocked_mod_is_blocked(self) -> None:
        # mod-a -> fabric-api (blocked by rival); fabric-api -> DEEPLIB.
        # DEEPLIB is installed (already_satisfied), but its only requirer
        # (fabric-api) is blocked. The already_satisfied entry should be
        # blocked as an orphan -- it was only surfaced because of the blocked
        # mod.
        server = _server()
        uow = FakeUnitOfWork()
        a = _plugin(
            server_id=server.id,
            mod_identifier="mod-a",
            dependencies=[_dep("fabric-api", project_id="FABRICAPI")],
        )
        deeplib_installed = _plugin(
            server_id=server.id,
            mod_identifier="deeplib",
            source=PluginSource.MODRINTH,
            source_project_id="DEEPLIB",
        )
        rival = _plugin(
            server_id=server.id,
            mod_identifier="rival",
            dependencies=[_dep("fabric-api", conflict=True)],
        )
        _seed(uow, server, a, rival, deeplib_installed)
        catalog = FakeCatalogProvider()
        fa_version = _version(
            dependencies=[
                CatalogDependency(
                    version_id=None,
                    project_id="DEEPLIB",
                    dependency_type="required",
                )
            ]
        )
        catalog.seed_project(_project(), versions=[fa_version])

        plan = await ResolvePluginDependencies(uow, catalog)(
            community_id=_COMMUNITY, server_id=server.id
        )
        by_id = {e.dep_identifier: e for e in plan.entries}
        assert by_id["fabric-api"].blocked is True
        assert by_id["DEEPLIB"].status == "already_satisfied"
        assert by_id["DEEPLIB"].blocked is True

    async def test_a_dep_of_a_blocked_import_is_blocked_though_a_jar_nests_the_import(
        self,
    ) -> None:
        # bundle nests fabric-api, in a version that mod-a cannot use. rival blocks the
        # import of a newer one, so nothing needs DEEPLIB.
        server = _server()
        plugins = [
            _plugin(
                server_id=server.id,
                mod_identifier="mod-a",
                dependencies=[_dep("fabric-api", version_range=">=0.90.0")],
            ),
            _plugin(
                server_id=server.id,
                mod_identifier="bundle",
                version="0.1.0",
                provides=["fabric-api"],
            ),
            _plugin(
                server_id=server.id,
                mod_identifier="rival",
                dependencies=[_dep("fabric-api", conflict=True)],
            ),
        ]
        catalog = FakeCatalogProvider()
        version = _version(
            dependencies=[
                CatalogDependency(
                    version_id=None,
                    project_id="DEEPLIB",
                    dependency_type="required",
                )
            ]
        )
        catalog.seed_project(_project(), versions=[version])
        catalog.seed_project(
            _project(project_id="DEEPLIB", slug="deeplib"),
            versions=[_version(version_id="deep")],
        )

        plan = await resolve_closure(
            server_type="fabric",
            mc_version="1.20.4",
            plugins=plugins,
            catalog=catalog,
        )

        assert [
            (e.dep_identifier, e.status, e.blocked, e.conflicting) for e in plan.entries
        ] == [
            ("fabric-api", "needs_import", True, True),
            ("DEEPLIB", "needs_import", True, False),
        ]

    async def test_deps_of_a_blocked_import_that_need_each_other_are_blocked(
        self,
    ) -> None:
        # brk blocks top, which alone brings in c1 and c2.
        server = _server()
        catalog = FakeCatalogProvider()
        for slug, dep in (("top", "C1"), ("c1", "C2"), ("c2", "C1")):
            catalog.seed_project(
                _project(project_id=slug.upper(), slug=slug),
                versions=[
                    _version(
                        version_id=slug,
                        dependencies=[
                            CatalogDependency(
                                version_id=None,
                                project_id=dep,
                                dependency_type="required",
                            )
                        ],
                    )
                ],
            )

        plan = await resolve_closure(
            server_type="fabric",
            mc_version="1.20.4",
            plugins=[
                _plugin(
                    server_id=server.id,
                    mod_identifier="brk",
                    dependencies=[_dep("top", conflict=True)],
                ),
                _plugin(
                    server_id=server.id,
                    mod_identifier="m1",
                    dependencies=[_dep("top")],
                ),
            ],
            catalog=catalog,
        )

        assert [(e.dep_identifier, e.blocked, e.conflicting) for e in plan.entries] == [
            ("top", True, True),
            ("C1", True, False),
            ("C2", True, False),
        ]

    @pytest.mark.parametrize("child_conflicts", [False, True])
    async def test_only_an_entry_with_its_own_conflict_is_conflicting(
        self, child_conflicts: bool
    ) -> None:
        # mod-a -> fabric-api (blocked by rival); fabric-api -> CHILDLIB, which the
        # catalog has. CHILDLIB is blocked either way: as an orphan of fabric-api, and,
        # when rival2 declares a conflict with child-lib, by its own conflict. Only an
        # own conflict makes it conflicting.
        server = _server()
        uow = FakeUnitOfWork()
        a = _plugin(
            server_id=server.id,
            mod_identifier="mod-a",
            dependencies=[_dep("fabric-api", project_id="FABRICAPI")],
        )
        rival = _plugin(
            server_id=server.id,
            mod_identifier="rival",
            dependencies=[_dep("fabric-api", conflict=True)],
        )
        rival2 = _plugin(
            server_id=server.id,
            mod_identifier="rival2",
            dependencies=[_dep("child-lib", conflict=True)],
        )
        _seed(uow, server, a, rival, *([rival2] if child_conflicts else []))
        catalog = FakeCatalogProvider()
        fa_version = _version(
            dependencies=[
                CatalogDependency(
                    version_id=None,
                    project_id="CHILDLIB",
                    dependency_type="required",
                )
            ]
        )
        catalog.seed_project(_project(), versions=[fa_version])
        catalog.seed_project(
            _project(project_id="CHILDLIB", slug="child-lib", title="Child Lib"),
            versions=[
                _version(
                    version_id="CHILDV1",
                    version_number="2.0.0",
                    filename="child-lib-2.0.0.jar",
                    file_content=b"child-lib-jar",
                )
            ],
        )

        plan = await ResolvePluginDependencies(uow, catalog)(
            community_id=_COMMUNITY, server_id=server.id
        )
        by_id = {e.dep_identifier: e for e in plan.entries}
        assert by_id["fabric-api"].conflicting is True
        assert by_id["CHILDLIB"].status == "needs_import"
        assert by_id["CHILDLIB"].blocked is True
        assert by_id["CHILDLIB"].conflicting is child_conflicts

"""Use-case tests for the plugin catalog integration."""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import threading
import uuid
from dataclasses import replace
from types import SimpleNamespace
from typing import Any

import httpx2
import pytest

from mc_server_dashboard_api.dependencies import get_catalog_provider
from mc_server_dashboard_api.servers.application import catalog as catalog_module
from mc_server_dashboard_api.servers.application.catalog import (
    CheckPluginUpdate,
    CheckUpdates,
    GetCatalogProject,
    InstallFromCatalog,
    ListPluginDependencies,
    SearchCatalog,
    UpdatePlugin,
    capture_catalog_dependencies,
    side_from_modrinth,
)
from mc_server_dashboard_api.servers.application.catalog_deps import (
    ProvidedSet,
    provided_set,
)
from mc_server_dashboard_api.servers.application.plugin_java import (
    PluginJavaIncompatibleError,
)
from mc_server_dashboard_api.servers.application.plugin_manifest import ParsedManifest
from mc_server_dashboard_api.servers.application.plugin_validation import (
    validate_plugin_set,
)
from mc_server_dashboard_api.servers.domain.catalog_provider import (
    CatalogDependency,
    CatalogFile,
    CatalogProject,
    CatalogVersion,
)
from mc_server_dashboard_api.servers.domain.display_name import checked_display_name
from mc_server_dashboard_api.servers.domain.entities import Server
from mc_server_dashboard_api.servers.domain.errors import (
    CatalogChecksumMismatchError,
    CatalogProjectNotFoundError,
    CatalogUpstreamFailedError,
    InvalidFilePathError,
    LifecycleLockLostError,
    PluginAlreadyExistsError,
    PluginNotFoundError,
    PortRangeExhaustedError,
    ServerAssignedError,
    ServerFilesUnsettledError,
    ServerNotFoundError,
    UnsupportedPluginServerTypeError,
)
from mc_server_dashboard_api.servers.domain.plugin import (
    LoaderType,
    PluginId,
    PluginSource,
    ServerPlugin,
)
from mc_server_dashboard_api.servers.domain.ports import PortRange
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
    FakeLifecycleLock,
    FakePluginCacheStore,
    FakeUnitOfWork,
)

_NOW = dt.datetime(2026, 6, 15, 12, 0, 0, tzinfo=dt.timezone.utc)
_COMMUNITY = CommunityId(uuid.uuid4())


def _server(
    *,
    community_id: CommunityId = _COMMUNITY,
    server_type: ServerType = ServerType.FABRIC,
    mc_version: str = "1.20.4",
    desired_state: DesiredState = DesiredState.STOPPED,
    observed_state: ObservedState = ObservedState.STOPPED,
) -> Server:
    return Server(
        id=ServerId.new(),
        community_id=community_id,
        name=ServerName("test-server"),
        mc_edition="java",
        mc_version=mc_version,
        server_type=server_type,
        config={},
        desired_state=desired_state,
        observed_state=observed_state,
        observed_at=None,
        assigned_worker_id=None,
        created_at=_NOW,
        updated_at=_NOW,
    )


def _project(
    *,
    project_id: str = "proj-1",
    slug: str = "fabric-api",
    title: str = "Fabric API",
) -> CatalogProject:
    return CatalogProject(
        project_id=project_id,
        slug=slug,
        title=title,
        description="A core mod library",
        body="# Fabric API\nDetailed info",
        author="FabricMC",
        icon_url="https://cdn.modrinth.com/icon.png",
        downloads=1000000,
        categories=["library"],
        game_versions=["1.20.4"],
        loaders=["fabric"],
    )


def _version(
    *,
    version_id: str = "ver-1",
    version_number: str = "0.92.0",
    filename: str = "fabric-api-0.92.0.jar",
    sha512: str | None = None,
    file_content: bytes = b"fake-jar-bytes",
) -> tuple[CatalogVersion, bytes]:
    computed = sha512 or hashlib.sha512(file_content).hexdigest()
    version = CatalogVersion(
        version_id=version_id,
        version_number=version_number,
        name="Fabric API 0.92.0",
        game_versions=["1.20.4"],
        loaders=["fabric"],
        files=[
            CatalogFile(
                url=f"https://cdn.modrinth.com/data/{filename}",
                filename=filename,
                size=len(file_content),
                sha512=computed,
                primary=True,
            ),
        ],
        date_published="2024-01-15T12:00:00Z",
    )
    return version, file_content


class TestSideFromModrinth:
    """Map Modrinth ``client_side`` / ``server_side`` to a :data:`PluginSide`."""

    def test_server_only_when_client_unsupported(self) -> None:
        assert side_from_modrinth("unsupported", "required") == "server"

    def test_client_only_when_server_unsupported(self) -> None:
        assert side_from_modrinth("required", "unsupported") == "client"

    def test_both_when_required_on_both(self) -> None:
        assert side_from_modrinth("required", "required") == "both"

    def test_both_when_optional_on_both(self) -> None:
        assert side_from_modrinth("optional", "optional") == "both"

    def test_both_when_unknown(self) -> None:
        assert side_from_modrinth("unknown", "unknown") == "both"

    def test_server_when_client_optional_but_server_required(self) -> None:
        # Only an explicit ``unsupported`` on one side narrows the side.
        assert side_from_modrinth("optional", "required") == "both"


async def test_search_catalog_auto_facets() -> None:
    """SearchCatalog derives loader + game_versions from the server."""
    uow = FakeUnitOfWork()
    server = _server()
    uow.servers.seed(server)

    catalog = FakeCatalogProvider()
    catalog.seed_project(_project())

    uc = SearchCatalog(uow=uow, catalog=catalog)
    result = await uc(
        community_id=_COMMUNITY,
        server_id=server.id,
        query="fabric",
    )
    assert result.total_hits == 1
    assert result.hits[0].project_id == "proj-1"


async def test_search_catalog_server_not_found() -> None:
    uow = FakeUnitOfWork()
    catalog = FakeCatalogProvider()
    uc = SearchCatalog(uow=uow, catalog=catalog)
    with pytest.raises(ServerNotFoundError):
        await uc(
            community_id=_COMMUNITY,
            server_id=ServerId.new(),
            query="test",
        )


async def test_search_catalog_unsupported_server_type() -> None:
    uow = FakeUnitOfWork()
    server = _server(server_type=ServerType.VANILLA)
    uow.servers.seed(server)
    catalog = FakeCatalogProvider()
    uc = SearchCatalog(uow=uow, catalog=catalog)
    with pytest.raises(UnsupportedPluginServerTypeError):
        await uc(
            community_id=_COMMUNITY,
            server_id=server.id,
            query="test",
        )


async def test_search_catalog_unavailable() -> None:
    uow = FakeUnitOfWork()
    server = _server()
    uow.servers.seed(server)
    catalog = FakeCatalogProvider(unavailable=True)
    uc = SearchCatalog(uow=uow, catalog=catalog)
    with pytest.raises(CatalogUpstreamFailedError):
        await uc(
            community_id=_COMMUNITY,
            server_id=server.id,
            query="test",
        )


async def test_get_catalog_project_returns_project_and_versions() -> None:
    uow = FakeUnitOfWork()
    server = _server()
    uow.servers.seed(server)

    project = _project()
    version, _ = _version()
    catalog = FakeCatalogProvider()
    catalog.seed_project(project, [version])

    uc = GetCatalogProject(uow=uow, catalog=catalog)
    result_project, result_versions = await uc(
        community_id=_COMMUNITY,
        server_id=server.id,
        project_id_or_slug="proj-1",
    )
    assert result_project.project_id == "proj-1"
    assert len(result_versions) == 1
    assert result_versions[0].version_id == "ver-1"


async def test_get_catalog_project_not_found() -> None:
    uow = FakeUnitOfWork()
    server = _server()
    uow.servers.seed(server)
    catalog = FakeCatalogProvider()
    uc = GetCatalogProject(uow=uow, catalog=catalog)
    with pytest.raises(CatalogProjectNotFoundError):
        await uc(
            community_id=_COMMUNITY,
            server_id=server.id,
            project_id_or_slug="nonexistent",
        )


async def test_install_from_catalog_happy_path() -> None:
    uow = FakeUnitOfWork()
    server = _server()
    uow.servers.seed(server)
    fs = FakeFileStore()

    project = _project()
    version, content = _version()
    catalog = FakeCatalogProvider()
    catalog.seed_project(project, [version])
    catalog.seed_file(version.files[0].url, content)

    uc = InstallFromCatalog(
        uow=uow,
        catalog=catalog,
        file_store=fs,
        cache=FakePluginCacheStore(),
        clock=FakeClock(_NOW),
    )
    plugin = await uc(
        community_id=_COMMUNITY,
        server_id=server.id,
        project_id="proj-1",
        version_id="ver-1",
    )
    assert plugin.source is PluginSource.MODRINTH
    assert plugin.source_project_id == "proj-1"
    assert plugin.source_version_id == "ver-1"
    assert plugin.version_number == "0.92.0"
    assert plugin.display_name == "Fabric API"
    assert plugin.description == "A core mod library"
    assert plugin.rel_path == "mods/fabric-api-0.92.0.jar"
    assert plugin.loader_type is LoaderType.MOD
    assert plugin.enabled is True
    assert plugin.size_bytes == len(content)
    assert plugin.checksum_sha512 == hashlib.sha512(content).hexdigest()
    # File was written to the store.
    assert "mods/fabric-api-0.92.0.jar" in fs.files
    assert uow.commits == 2


# The project's title becomes the display name, which the user did not type, so a title
# the display-name rule refuses is made to fit it: each character the rule refuses is
# replaced with ``_``, the result is cut to 200 characters, and a blank one gives way to
# the file's name less its extension.
@pytest.mark.parametrize(
    ("title", "stored"),
    [
        pytest.param("Fabric\nAPI", "Fabric_API", id="c0"),
        pytest.param("Fabric\x85API", "Fabric_API", id="c1"),
        pytest.param("Fabric\ud800API", "Fabric_API", id="lone-surrogate"),
        pytest.param("Fabric\u2028API", "Fabric_API", id="u+2028"),
        pytest.param("Fabric\u2029API", "Fabric_API", id="u+2029"),
        pytest.param("  Fabric API  ", "Fabric API", id="stripped"),
        pytest.param("x" * 250, "x" * 200, id="cut-to-200"),
        pytest.param("x" * 199 + " y", "x" * 199, id="cut-then-stripped"),
        pytest.param("", "fabric-api-0.92.0", id="empty"),
        pytest.param(" \t ", "fabric-api-0.92.0", id="blank"),
        # One that renders as empty gives way the same way.
        pytest.param("\u200b\u3000\u200b", "fabric-api-0.92.0", id="renders-empty"),
    ],
)
async def test_install_from_catalog_fits_the_title_to_the_display_name_rule(
    title: str, stored: str
) -> None:
    uow = FakeUnitOfWork()
    server = _server()
    uow.servers.seed(server)
    version, content = _version()
    catalog = FakeCatalogProvider()
    catalog.seed_project(_project(title=title), [version])
    catalog.seed_file(version.files[0].url, content)

    plugin = await _install_from(catalog, FakeFileStore(), uow)(
        community_id=_COMMUNITY,
        server_id=server.id,
        project_id="proj-1",
        version_id="ver-1",
    )
    assert plugin.display_name == stored
    assert checked_display_name(plugin.display_name) == plugin.display_name


async def test_install_from_catalog_parses_manifest() -> None:
    # The downloaded jar's manifest is parsed at ingest, as a local upload's is.
    import io
    import json
    import zipfile

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(
            "fabric.mod.json",
            json.dumps(
                {
                    "id": "fabric-api",
                    "version": "0.92.0",
                    "depends": {"minecraft": "1.20.4"},
                    "provides": ["fabric-api-base"],
                }
            ),
        )
    jar = buf.getvalue()

    uow = FakeUnitOfWork()
    server = _server()
    uow.servers.seed(server)

    project = _project()
    version, _ = _version(file_content=jar)
    catalog = FakeCatalogProvider()
    catalog.seed_project(project, [version])
    catalog.seed_file(version.files[0].url, jar)

    uc = InstallFromCatalog(
        uow=uow,
        catalog=catalog,
        file_store=FakeFileStore(),
        cache=FakePluginCacheStore(),
        clock=FakeClock(_NOW),
    )
    plugin = await uc(
        community_id=_COMMUNITY,
        server_id=server.id,
        project_id="proj-1",
        version_id="ver-1",
    )
    assert plugin.mod_identifier == "fabric-api"
    assert plugin.provides == ["fabric-api-base"]
    assert plugin.provided_versions == {
        "fabric-api": ["0.92.0"],
        "fabric-api-base": ["0.92.0"],
    }
    assert plugin.mc_versions == ["1.20.4"]


async def test_a_catalog_install_is_compared_by_the_jar_version() -> None:
    # Modrinth labels this LuckPerms version ``v5.4.113-fabric``; its jar
    # declares ``5.4.113``, which is what a dependency range refers to.
    import io
    import json
    import zipfile

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(
            "fabric.mod.json", json.dumps({"id": "luckperms", "version": "5.4.113"})
        )
    jar = buf.getvalue()

    uow = FakeUnitOfWork()
    server = _server()
    uow.servers.seed(server)
    dependant = replace(
        _plugin(
            server_id=server.id,
            source=PluginSource.LOCAL,
            source_project_id=None,
            source_version_id=None,
            version_number=None,
            rel_path="mods/mod-a.jar",
            filename="mod-a.jar",
            display_name="Mod A",
        ),
        mod_identifier="mod-a",
        dependencies=[
            {
                "mod_identifier": "luckperms",
                "version_range": ">=5.4.0",
                "required": True,
                "conflict": False,
            }
        ],
    )
    uow.plugins.seed(dependant)

    project = _project(project_id="Vebnzrzj", slug="luckperms", title="LuckPerms")
    version, _ = _version(
        version_number="v5.4.113-fabric",
        filename="LuckPerms-Fabric-5.4.113.jar",
        file_content=jar,
    )
    catalog = FakeCatalogProvider()
    catalog.seed_project(project, [version])
    catalog.seed_file(version.files[0].url, jar)

    await InstallFromCatalog(
        uow=uow,
        catalog=catalog,
        file_store=FakeFileStore(),
        cache=FakePluginCacheStore(),
        clock=FakeClock(_NOW),
    )(
        community_id=_COMMUNITY,
        server_id=server.id,
        project_id="Vebnzrzj",
        version_id="ver-1",
    )

    result = validate_plugin_set(
        server_type="fabric",
        mc_version="1.20.4",
        plugins=await uow.plugins.list_for_server(server.id),
    )
    assert result.missing_deps == []
    assert result.version_unsatisfied == []


async def test_install_from_catalog_captures_required_catalog_deps() -> None:
    # The selected Modrinth version's REQUIRED catalog deps are captured at ingest,
    # keyed by project_id, with the dep project's slug/title for display. Optional deps
    # are not stored.
    uow = FakeUnitOfWork()
    server = _server()
    uow.servers.seed(server)

    rei_project = _project(project_id="REI", slug="rei", title="Roughly Enough Items")
    rei_version, content = _version()
    rei_version = CatalogVersion(
        version_id=rei_version.version_id,
        version_number=rei_version.version_number,
        name=rei_version.name,
        game_versions=rei_version.game_versions,
        loaders=rei_version.loaders,
        files=rei_version.files,
        date_published=rei_version.date_published,
        dependencies=[
            CatalogDependency(
                version_id=None, project_id="ARCH", dependency_type="required"
            ),
            CatalogDependency(
                version_id=None, project_id="OPT", dependency_type="optional"
            ),
        ],
    )
    catalog = FakeCatalogProvider()
    catalog.seed_project(rei_project, [rei_version])
    catalog.seed_file(rei_version.files[0].url, content)
    catalog.seed_project(
        _project(project_id="ARCH", slug="architectury-api", title="Architectury")
    )

    uc = InstallFromCatalog(
        uow=uow,
        catalog=catalog,
        file_store=FakeFileStore(),
        cache=FakePluginCacheStore(),
        clock=FakeClock(_NOW),
    )
    plugin = await uc(
        community_id=_COMMUNITY,
        server_id=server.id,
        project_id="REI",
        version_id="ver-1",
    )
    assert plugin.catalog_dependencies == [
        {
            "project_id": "ARCH",
            "required": True,
            "slug": "architectury-api",
            "title": "Architectury",
        }
    ]


# A dependency project's title is shown as the dependency's label, and the user did not
# type it, so a title the display-name rule refuses is made to fit it as the installed
# project's is. A dependency has no file to fall back to, so a title with nothing left
# to show is stored as no title, and the label falls back to the slug, then the project
# id.
@pytest.mark.parametrize(
    ("title", "stored"),
    [
        pytest.param("Archi\ntectury", "Archi_tectury", id="c0"),
        pytest.param("Archi\u2028tectury", "Archi_tectury", id="u+2028"),
        pytest.param("Archi\ud800tectury", "Archi_tectury", id="lone-surrogate"),
        pytest.param("  Architectury  ", "Architectury", id="stripped"),
        pytest.param("x" * 250, "x" * 200, id="cut-to-200"),
        pytest.param(" \t ", None, id="blank"),
        pytest.param("\u200b\u3000", None, id="renders-empty"),
    ],
)
async def test_capture_fits_a_dependency_title_to_the_display_name_rule(
    title: str, stored: str | None
) -> None:
    catalog = FakeCatalogProvider()
    catalog.seed_project(
        _project(project_id="ARCH", slug="architectury-api", title=title)
    )
    version = replace(
        _version()[0],
        dependencies=[
            CatalogDependency(
                version_id=None, project_id="ARCH", dependency_type="required"
            )
        ],
    )

    [dep] = await capture_catalog_dependencies(catalog, version)

    assert dep["title"] == stored
    assert dep["slug"] == "architectury-api"


async def test_install_from_catalog_captures_incompatible_catalog_deps() -> None:
    # The selected version's INCOMPATIBLE catalog edges are captured at ingest, keyed by
    # project_id and marked ``incompatible`` (distinct from the ``required`` flag), with
    # the dep project's slug/title for display. Embedded edges are not stored.
    uow = FakeUnitOfWork()
    server = _server()
    uow.servers.seed(server)

    mod_project = _project(project_id="MOD", slug="mod", title="Mod")
    mod_version, content = _version()
    mod_version = CatalogVersion(
        version_id=mod_version.version_id,
        version_number=mod_version.version_number,
        name=mod_version.name,
        game_versions=mod_version.game_versions,
        loaders=mod_version.loaders,
        files=mod_version.files,
        date_published=mod_version.date_published,
        dependencies=[
            CatalogDependency(
                version_id=None, project_id="RIVAL", dependency_type="incompatible"
            ),
            CatalogDependency(
                version_id=None, project_id="EMB", dependency_type="embedded"
            ),
        ],
    )
    catalog = FakeCatalogProvider()
    catalog.seed_project(mod_project, [mod_version])
    catalog.seed_file(mod_version.files[0].url, content)
    catalog.seed_project(_project(project_id="RIVAL", slug="rival-mod", title="Rival"))

    uc = InstallFromCatalog(
        uow=uow,
        catalog=catalog,
        file_store=FakeFileStore(),
        cache=FakePluginCacheStore(),
        clock=FakeClock(_NOW),
    )
    plugin = await uc(
        community_id=_COMMUNITY,
        server_id=server.id,
        project_id="MOD",
        version_id="ver-1",
    )
    assert plugin.catalog_dependencies == [
        {
            "project_id": "RIVAL",
            "incompatible": True,
            "slug": "rival-mod",
            "title": "Rival",
        }
    ]


async def test_install_from_catalog_paper_server() -> None:
    uow = FakeUnitOfWork()
    server = _server(server_type=ServerType.PAPER)
    uow.servers.seed(server)
    fs = FakeFileStore()

    project = _project(title="WorldGuard")
    version, content = _version(filename="worldguard-7.0.jar")
    catalog = FakeCatalogProvider()
    catalog.seed_project(project, [version])
    catalog.seed_file(version.files[0].url, content)

    uc = InstallFromCatalog(
        uow=uow,
        catalog=catalog,
        file_store=fs,
        cache=FakePluginCacheStore(),
        clock=FakeClock(_NOW),
    )
    plugin = await uc(
        community_id=_COMMUNITY,
        server_id=server.id,
        project_id="proj-1",
        version_id="ver-1",
    )
    assert plugin.rel_path == "plugins/worldguard-7.0.jar"
    assert plugin.loader_type is LoaderType.PLUGIN


def _geyser_project() -> CatalogProject:
    """A GeyserMC-sourced Floodgate project."""
    return CatalogProject(
        project_id="geysermc-floodgate",
        slug="geysermc-floodgate",
        title="Floodgate",
        description="Bedrock auth companion",
        body="Floodgate",
        author="GeyserMC",
        icon_url=None,
        downloads=0,
        categories=["bedrock"],
        game_versions=[],
        loaders=["paper"],
        source="geyser",
    )


def _geyser_version(
    *,
    version_id: str = "2.2.5-138",
    build: str = "138",
    content: bytes = b"floodgate-jar",
    sha256: str | None = None,
) -> tuple[CatalogVersion, bytes]:
    computed = sha256 or hashlib.sha256(content).hexdigest()
    url = (
        "https://download.geysermc.org/v2/projects/floodgate"
        f"/versions/2.2.5/builds/{build}/downloads/spigot"
    )
    version = CatalogVersion(
        version_id=version_id,
        version_number="2.2.5",
        name=f"Floodgate 2.2.5 (build {build})",
        game_versions=[],
        loaders=["paper"],
        files=[
            CatalogFile(
                url=url,
                filename="floodgate-spigot.jar",
                size=0,
                sha512="",
                primary=True,
                sha256=computed,
            ),
        ],
        date_published="2026-06-29T18:24:08.000Z",
    )
    return version, content


async def test_install_from_catalog_geyser_source_stores_provenance() -> None:
    # A Floodgate install from GeyserMC records the GEYSER source and verifies the
    # sha256 (Modrinth's sha512 is absent for this artifact).
    uow = FakeUnitOfWork()
    server = _server(server_type=ServerType.PAPER)
    uow.servers.seed(server)
    fs = FakeFileStore()
    cache = FakePluginCacheStore()

    project = _geyser_project()
    version, content = _geyser_version()
    catalog = FakeCatalogProvider()
    catalog.seed_project(project, [version])
    catalog.seed_file(version.files[0].url, content)

    uc = InstallFromCatalog(
        uow=uow,
        catalog=catalog,
        file_store=fs,
        cache=cache,
        clock=FakeClock(_NOW),
    )
    plugin = await uc(
        community_id=_COMMUNITY,
        server_id=server.id,
        project_id="geysermc-floodgate",
        version_id="2.2.5-138",
    )
    assert plugin.source is PluginSource.GEYSER
    assert plugin.source_project_id == "geysermc-floodgate"
    assert plugin.checksum_sha512 == hashlib.sha512(content).hexdigest()
    assert plugin.sha256 == hashlib.sha256(content).hexdigest()
    assert plugin.rel_path == "plugins/floodgate-spigot.jar"
    assert plugin.size_bytes == len(content)
    assert b"".join([chunk async for chunk in cache.open(plugin.sha256)]) == content


async def test_install_from_catalog_geyser_sha256_mismatch() -> None:
    uow = FakeUnitOfWork()
    server = _server(server_type=ServerType.PAPER)
    uow.servers.seed(server)

    project = _geyser_project()
    version, _ = _geyser_version(sha256="0" * 64)  # Wrong checksum
    catalog = FakeCatalogProvider()
    catalog.seed_project(project, [version])
    catalog.seed_file(version.files[0].url, b"floodgate-jar")

    uc = InstallFromCatalog(
        uow=uow,
        catalog=catalog,
        file_store=FakeFileStore(),
        cache=FakePluginCacheStore(),
        clock=FakeClock(_NOW),
    )
    with pytest.raises(CatalogChecksumMismatchError):
        await uc(
            community_id=_COMMUNITY,
            server_id=server.id,
            project_id="geysermc-floodgate",
            version_id="2.2.5-138",
        )


async def test_install_from_catalog_checksum_mismatch() -> None:
    uow = FakeUnitOfWork()
    server = _server()
    uow.servers.seed(server)

    project = _project()
    version, _ = _version(sha512="0" * 128)  # Wrong checksum
    catalog = FakeCatalogProvider()
    catalog.seed_project(project, [version])
    catalog.seed_file(version.files[0].url, b"fake-jar-bytes")

    uc = InstallFromCatalog(
        uow=uow,
        catalog=catalog,
        file_store=FakeFileStore(),
        cache=FakePluginCacheStore(),
        clock=FakeClock(_NOW),
    )
    with pytest.raises(CatalogChecksumMismatchError):
        await uc(
            community_id=_COMMUNITY,
            server_id=server.id,
            project_id="proj-1",
            version_id="ver-1",
        )


async def test_install_from_catalog_version_not_found() -> None:
    uow = FakeUnitOfWork()
    server = _server()
    uow.servers.seed(server)

    project = _project()
    catalog = FakeCatalogProvider()
    catalog.seed_project(project)  # No versions seeded

    uc = InstallFromCatalog(
        uow=uow,
        catalog=catalog,
        file_store=FakeFileStore(),
        cache=FakePluginCacheStore(),
        clock=FakeClock(_NOW),
    )
    with pytest.raises(CatalogProjectNotFoundError):
        await uc(
            community_id=_COMMUNITY,
            server_id=server.id,
            project_id="proj-1",
            version_id="nonexistent",
        )


async def test_install_from_catalog_not_at_rest() -> None:
    uow = FakeUnitOfWork()
    server = _server(
        desired_state=DesiredState.RUNNING,
        observed_state=ObservedState.RUNNING,
    )
    uow.servers.seed(server)

    project = _project()
    version, content = _version()
    catalog = FakeCatalogProvider()
    catalog.seed_project(project, [version])
    catalog.seed_file(version.files[0].url, content)

    uc = InstallFromCatalog(
        uow=uow,
        catalog=catalog,
        file_store=FakeFileStore(),
        cache=FakePluginCacheStore(),
        clock=FakeClock(_NOW),
    )
    with pytest.raises(ServerFilesUnsettledError):
        await uc(
            community_id=_COMMUNITY,
            server_id=server.id,
            project_id="proj-1",
            version_id="ver-1",
        )


async def test_install_from_catalog_duplicate() -> None:
    uow = FakeUnitOfWork()
    server = _server()
    uow.servers.seed(server)
    fs = FakeFileStore()

    project = _project()
    version, content = _version()
    catalog = FakeCatalogProvider()
    catalog.seed_project(project, [version])
    catalog.seed_file(version.files[0].url, content)

    uc = InstallFromCatalog(
        uow=uow,
        catalog=catalog,
        file_store=fs,
        cache=FakePluginCacheStore(),
        clock=FakeClock(_NOW),
    )
    # First install.
    await uc(
        community_id=_COMMUNITY,
        server_id=server.id,
        project_id="proj-1",
        version_id="ver-1",
    )
    # Second install (same filename).
    with pytest.raises(PluginAlreadyExistsError):
        await uc(
            community_id=_COMMUNITY,
            server_id=server.id,
            project_id="proj-1",
            version_id="ver-1",
        )


async def test_install_from_catalog_duplicate_project_different_version() -> None:
    """Installing the same Modrinth project at a different version is rejected.

    Two versions of the same mod crash at MC runtime. The guard checks
    source_project_id, not just rel_path. The row stores the project's canonical id even
    when the install named its slug, so a later install by id is the same project.
    """
    uow = FakeUnitOfWork()
    server = _server()
    uow.servers.seed(server)
    fs = FakeFileStore()

    project = _project()
    ver_a, content_a = _version(
        version_id="ver-1",
        version_number="0.92.0",
        filename="fabric-api-0.92.0.jar",
    )
    ver_b_content = b"different-jar-bytes-v2"
    ver_b, _ = _version(
        version_id="ver-2",
        version_number="0.93.0",
        filename="fabric-api-0.93.0.jar",
        file_content=ver_b_content,
    )
    catalog = FakeCatalogProvider()
    catalog.seed_project(project, [ver_a, ver_b])
    catalog.seed_file(ver_a.files[0].url, content_a)
    catalog.seed_file(ver_b.files[0].url, ver_b_content)

    uc = InstallFromCatalog(
        uow=uow,
        catalog=catalog,
        file_store=fs,
        cache=FakePluginCacheStore(),
        clock=FakeClock(_NOW),
    )
    # First install, by slug, succeeds and stores the canonical id.
    first = await uc(
        community_id=_COMMUNITY,
        server_id=server.id,
        project_id="fabric-api",
        version_id="ver-1",
    )
    assert first.source_project_id == "proj-1"
    # Second install of the SAME project at a DIFFERENT version is rejected,
    # whether it names the project by id or by slug.
    for project_id in ("proj-1", "fabric-api"):
        with pytest.raises(PluginAlreadyExistsError):
            await uc(
                community_id=_COMMUNITY,
                server_id=server.id,
                project_id=project_id,
                version_id="ver-2",
            )


async def test_install_from_catalog_by_slug_refused_by_a_slug_row() -> None:
    """A stored row may hold a slug as its project id; an install by that slug at
    another version is still the same project."""
    uow = FakeUnitOfWork()
    server = _server()
    uow.servers.seed(server)
    uow.plugins.seed(_plugin(server_id=server.id, source_project_id="fabric-api"))

    project = _project()
    version, content = _version(
        version_id="ver-2",
        version_number="0.93.0",
        filename="fabric-api-0.93.0.jar",
        file_content=b"different-jar-bytes-v2",
    )
    catalog = FakeCatalogProvider()
    catalog.seed_project(project, [version])
    catalog.seed_file(version.files[0].url, content)

    uc = InstallFromCatalog(
        uow=uow,
        catalog=catalog,
        file_store=FakeFileStore(),
        cache=FakePluginCacheStore(),
        clock=FakeClock(_NOW),
    )
    with pytest.raises(PluginAlreadyExistsError):
        await uc(
            community_id=_COMMUNITY,
            server_id=server.id,
            project_id="fabric-api",
            version_id="ver-2",
        )


async def test_install_from_catalog_different_project_succeeds() -> None:
    """Installing a different Modrinth project on the same server succeeds."""
    uow = FakeUnitOfWork()
    server = _server()
    uow.servers.seed(server)
    fs = FakeFileStore()

    proj_a = _project(project_id="proj-1", slug="fabric-api", title="Fabric API")
    ver_a, content_a = _version(
        version_id="ver-1",
        version_number="0.92.0",
        filename="fabric-api-0.92.0.jar",
    )
    proj_b = _project(project_id="proj-2", slug="lithium", title="Lithium")
    content_b = b"lithium-jar-bytes"
    ver_b, _ = _version(
        version_id="ver-10",
        version_number="0.15.3",
        filename="lithium-0.15.3.jar",
        file_content=content_b,
    )

    catalog = FakeCatalogProvider()
    catalog.seed_project(proj_a, [ver_a])
    catalog.seed_project(proj_b, [ver_b])
    catalog.seed_file(ver_a.files[0].url, content_a)
    catalog.seed_file(ver_b.files[0].url, content_b)

    uc = InstallFromCatalog(
        uow=uow,
        catalog=catalog,
        file_store=fs,
        cache=FakePluginCacheStore(),
        clock=FakeClock(_NOW),
    )
    await uc(
        community_id=_COMMUNITY,
        server_id=server.id,
        project_id="proj-1",
        version_id="ver-1",
    )
    # Different project succeeds.
    plugin_b = await uc(
        community_id=_COMMUNITY,
        server_id=server.id,
        project_id="proj-2",
        version_id="ver-10",
    )
    assert plugin_b.source_project_id == "proj-2"


async def test_install_from_catalog_local_upload_unaffected_by_project_guard() -> None:
    """A local upload (no source_project_id) does not block a Modrinth install."""
    uow = FakeUnitOfWork()
    server = _server()
    uow.servers.seed(server)

    # Seed a pre-existing local plugin (no source_project_id).
    local_plugin = _plugin(
        server_id=server.id,
        source=PluginSource.LOCAL,
        source_project_id=None,
        source_version_id=None,
        rel_path="mods/some-local-mod.jar",
        filename="some-local-mod.jar",
        display_name="Local Mod",
    )
    uow.plugins.seed(local_plugin)

    project = _project()
    version, content = _version()
    catalog = FakeCatalogProvider()
    catalog.seed_project(project, [version])
    catalog.seed_file(version.files[0].url, content)

    uc = InstallFromCatalog(
        uow=uow,
        catalog=catalog,
        file_store=FakeFileStore(),
        cache=FakePluginCacheStore(),
        clock=FakeClock(_NOW),
    )
    # Modrinth install should succeed despite the existing local plugin.
    plugin = await uc(
        community_id=_COMMUNITY,
        server_id=server.id,
        project_id="proj-1",
        version_id="ver-1",
    )
    assert plugin.source_project_id == "proj-1"


async def test_install_from_catalog_unavailable() -> None:
    uow = FakeUnitOfWork()
    server = _server()
    uow.servers.seed(server)

    catalog = FakeCatalogProvider(unavailable=True)
    uc = InstallFromCatalog(
        uow=uow,
        catalog=catalog,
        file_store=FakeFileStore(),
        cache=FakePluginCacheStore(),
        clock=FakeClock(_NOW),
    )
    with pytest.raises(CatalogUpstreamFailedError):
        await uc(
            community_id=_COMMUNITY,
            server_id=server.id,
            project_id="proj-1",
            version_id="ver-1",
        )


async def test_install_from_catalog_empty_sha512_fails() -> None:
    """Mandatory checksum: empty sha512 must raise CatalogChecksumMismatchError."""
    uow = FakeUnitOfWork()
    server = _server()
    uow.servers.seed(server)

    project = _project()
    file_content = b"fake-jar-bytes"
    version = CatalogVersion(
        version_id="ver-1",
        version_number="0.92.0",
        name="Fabric API 0.92.0",
        game_versions=["1.20.4"],
        loaders=["fabric"],
        files=[
            CatalogFile(
                url="https://cdn.modrinth.com/data/fabric-api-0.92.0.jar",
                filename="fabric-api-0.92.0.jar",
                size=len(file_content),
                sha512="",  # Empty hash
                primary=True,
            ),
        ],
        date_published="2024-01-15T12:00:00Z",
    )
    catalog = FakeCatalogProvider()
    catalog.seed_project(project, [version])
    catalog.seed_file(version.files[0].url, file_content)

    uc = InstallFromCatalog(
        uow=uow,
        catalog=catalog,
        file_store=FakeFileStore(),
        cache=FakePluginCacheStore(),
        clock=FakeClock(_NOW),
    )
    with pytest.raises(CatalogChecksumMismatchError, match="no sha512"):
        await uc(
            community_id=_COMMUNITY,
            server_id=server.id,
            project_id="proj-1",
            version_id="ver-1",
        )


async def test_install_from_catalog_filters_versions_by_loader_and_game_version() -> (
    None
):
    """InstallFromCatalog passes loader and game_versions to list_versions."""
    uow = FakeUnitOfWork()
    server = _server()
    uow.servers.seed(server)
    fs = FakeFileStore()

    project = _project()
    version, content = _version()
    catalog = FakeCatalogProvider()
    catalog.seed_project(project, [version])
    catalog.seed_file(version.files[0].url, content)

    # Capture the list_versions call args via a recording subclass.
    list_versions_calls: list[tuple[str, str | None, list[str] | None]] = []
    _original = catalog.list_versions

    async def _recording_list_versions(
        project_id_or_slug: str,
        *,
        loader: str | None = None,
        game_versions: list[str] | None = None,
    ) -> list[CatalogVersion]:
        list_versions_calls.append((project_id_or_slug, loader, game_versions))
        return await _original(
            project_id_or_slug, loader=loader, game_versions=game_versions
        )

    catalog.list_versions = _recording_list_versions  # type: ignore[method-assign]

    uc = InstallFromCatalog(
        uow=uow,
        catalog=catalog,
        file_store=fs,
        cache=FakePluginCacheStore(),
        clock=FakeClock(_NOW),
    )
    await uc(
        community_id=_COMMUNITY,
        server_id=server.id,
        project_id="proj-1",
        version_id="ver-1",
    )
    # Should have been called with loader and game_versions.
    assert len(list_versions_calls) == 1
    _proj_id, _loader, _gv = list_versions_calls[0]
    assert _loader == "fabric"
    assert _gv == ["1.20.4"]


async def test_install_from_catalog_non_jar_filename_fails() -> None:
    """Catalog filenames must end with .jar."""
    uow = FakeUnitOfWork()
    server = _server()
    uow.servers.seed(server)

    project = _project()
    file_content = b"fake-content"
    computed = hashlib.sha512(file_content).hexdigest()
    version = CatalogVersion(
        version_id="ver-1",
        version_number="0.92.0",
        name="Fabric API 0.92.0",
        game_versions=["1.20.4"],
        loaders=["fabric"],
        files=[
            CatalogFile(
                url="https://cdn.modrinth.com/data/fabric-api-0.92.0.zip",
                filename="fabric-api-0.92.0.zip",
                size=len(file_content),
                sha512=computed,
                primary=True,
            ),
        ],
        date_published="2024-01-15T12:00:00Z",
    )
    catalog = FakeCatalogProvider()
    catalog.seed_project(project, [version])
    catalog.seed_file(version.files[0].url, file_content)

    uc = InstallFromCatalog(
        uow=uow,
        catalog=catalog,
        file_store=FakeFileStore(),
        cache=FakePluginCacheStore(),
        clock=FakeClock(_NOW),
    )
    with pytest.raises(InvalidFilePathError) as excinfo:
        await uc(
            community_id=_COMMUNITY,
            server_id=server.id,
            project_id="proj-1",
            version_id="ver-1",
        )
    # The catalog's name is escaped in the message.
    assert str(excinfo.value) == "catalog file is not a jar: 'fabric-api-0.92.0.zip'"


# Each character of a catalog's file name that the upload rule refuses is replaced, and
# a name still refused after that is 422 ``invalid_filename``, with nothing written.
_UNSAFE_CATALOG_FILENAMES = [
    pytest.param("a\x01b.jar", id="c0"),
    pytest.param("a\x85b.jar", id="c1"),
    pytest.param("a\ud800b.jar", id="lone-surrogate"),
    pytest.param("a\uffffb.jar", id="u+ffff"),
    pytest.param("a\ufdd0b.jar", id="u+fdd0"),
    # The line and paragraph separators.
    pytest.param("a\u2028b.jar", id="u+2028"),
    pytest.param("a\u2029b.jar", id="u+2029"),
]

# Disabling a plugin renames its file ``<name>.disabled``, which must fit the fs
# ``NAME_MAX`` of 255 bytes, so a jar's name holds at most 246.
_LONGEST_CATALOG_FILENAME = "a" * 242 + ".jar"

# 247 bytes in UTF-8: one past what a jar's name may hold.
_OVERLONG_CATALOG_FILENAMES = [
    pytest.param("a" * 243 + ".jar", id="247-bytes"),
    # The bound is bytes: 85 characters, 247 bytes.
    pytest.param("あ" * 81 + ".jar", id="247-utf8-bytes"),
]


def _install_from(
    catalog: FakeCatalogProvider, fs: FakeFileStore, uow: FakeUnitOfWork
) -> InstallFromCatalog:
    return InstallFromCatalog(
        uow=uow,
        catalog=catalog,
        file_store=fs,
        cache=FakePluginCacheStore(),
        clock=FakeClock(_NOW),
    )


@pytest.mark.parametrize("filename", _UNSAFE_CATALOG_FILENAMES)
async def test_install_from_catalog_replaces_a_refused_character(
    filename: str,
) -> None:
    uow = FakeUnitOfWork()
    server = _server()
    uow.servers.seed(server)
    fs = FakeFileStore()
    version, content = _version(filename=filename)
    catalog = FakeCatalogProvider()
    catalog.seed_project(_project(), [version])
    catalog.seed_file(version.files[0].url, content)

    plugin = await _install_from(catalog, fs, uow)(
        community_id=_COMMUNITY,
        server_id=server.id,
        project_id="proj-1",
        version_id="ver-1",
    )
    assert plugin.filename == "a_b.jar"
    assert plugin.rel_path == "mods/a_b.jar"
    assert list(fs.files) == ["mods/a_b.jar"]


async def test_install_from_catalog_keeps_the_longest_filename() -> None:
    uow = FakeUnitOfWork()
    server = _server()
    uow.servers.seed(server)
    fs = FakeFileStore()
    version, content = _version(filename=_LONGEST_CATALOG_FILENAME)
    catalog = FakeCatalogProvider()
    catalog.seed_project(_project(), [version])
    catalog.seed_file(version.files[0].url, content)

    plugin = await _install_from(catalog, fs, uow)(
        community_id=_COMMUNITY,
        server_id=server.id,
        project_id="proj-1",
        version_id="ver-1",
    )
    assert plugin.filename == _LONGEST_CATALOG_FILENAME


@pytest.mark.parametrize("filename", _OVERLONG_CATALOG_FILENAMES)
async def test_install_from_catalog_refuses_an_overlong_filename(
    filename: str,
) -> None:
    uow = FakeUnitOfWork()
    server = _server()
    uow.servers.seed(server)
    fs = FakeFileStore()
    version, content = _version(filename=filename)
    catalog = FakeCatalogProvider()
    catalog.seed_project(_project(), [version])
    catalog.seed_file(version.files[0].url, content)

    with pytest.raises(InvalidFilePathError) as excinfo:
        await _install_from(catalog, fs, uow)(
            community_id=_COMMUNITY,
            server_id=server.id,
            project_id="proj-1",
            version_id="ver-1",
        )
    assert excinfo.value.reason == "invalid_filename"
    assert catalog.downloads == []
    assert fs.files == {}
    assert uow.commits == 0


def _plugin(
    *,
    server_id: ServerId,
    source: PluginSource = PluginSource.MODRINTH,
    source_project_id: str | None = "proj-1",
    source_version_id: str | None = "ver-1",
    version_number: str | None = "0.92.0",
    rel_path: str = "mods/fabric-api-0.92.0.jar",
    filename: str = "fabric-api-0.92.0.jar",
    display_name: str = "Fabric API",
    checksum_sha512: str | None = "a" * 128,
    sha256: str | None = None,
) -> ServerPlugin:
    return ServerPlugin(
        id=PluginId.new(),
        server_id=server_id,
        rel_path=rel_path,
        filename=filename,
        display_name=display_name,
        description="A core mod library",
        loader_type=LoaderType.MOD,
        source=source,
        source_project_id=source_project_id,
        source_version_id=source_version_id,
        version_number=version_number,
        checksum_sha512=checksum_sha512,
        sha256=sha256,
        size_bytes=100,
        enabled=True,
        installed_by=None,
        created_at=_NOW,
        updated_at=_NOW,
    )


def _geyser_plugin(
    *,
    server_id: ServerId,
    source_version_id: str = "2.2.5-138",
    content: bytes = b"floodgate-jar",
) -> ServerPlugin:
    """An installed GeyserMC-sourced Floodgate plugin.

    Paper-only, server-side, ``version-build`` version id, and no SHA-512: the
    GeyserMC artifact publishes only a SHA-256, and a row can record none.
    """

    return ServerPlugin(
        id=PluginId.new(),
        server_id=server_id,
        rel_path="plugins/floodgate-spigot.jar",
        filename="floodgate-spigot.jar",
        display_name="Floodgate",
        description="Bedrock auth companion",
        loader_type=LoaderType.PLUGIN,
        source=PluginSource.GEYSER,
        source_project_id="geysermc-floodgate",
        source_version_id=source_version_id,
        version_number="2.2.5",
        checksum_sha512=None,
        sha256=hashlib.sha256(content).hexdigest(),
        size_bytes=len(content),
        enabled=True,
        installed_by=None,
        created_at=_NOW,
        updated_at=_NOW,
        side="server",
    )


async def test_check_updates_update_available() -> None:
    """CheckUpdates returns latest_version when a newer version exists."""
    uow = FakeUnitOfWork()
    server = _server()
    uow.servers.seed(server)

    plugin = _plugin(
        server_id=server.id,
        source_version_id="ver-1",
        checksum_sha512=hashlib.sha512(b"fake-jar-bytes").hexdigest(),
    )
    uow.plugins.seed(plugin)

    project = _project()
    ver_old, _ = _version(version_id="ver-1")
    ver_new, _ = _version(version_id="ver-2", version_number="0.93.0")
    catalog = FakeCatalogProvider()
    catalog.seed_project(project, [ver_new, ver_old])

    uc = CheckUpdates(uow=uow, catalog=catalog)
    results = await uc(community_id=_COMMUNITY, server_id=server.id)
    assert len(results) == 1
    assert results[0].latest_version is not None
    assert results[0].latest_version.version_id == "ver-2"


async def test_check_updates_no_update() -> None:
    """CheckUpdates returns None when the installed version is the latest."""
    uow = FakeUnitOfWork()
    server = _server()
    uow.servers.seed(server)

    plugin = _plugin(
        server_id=server.id,
        source_version_id="ver-1",
        checksum_sha512=hashlib.sha512(b"fake-jar-bytes").hexdigest(),
    )
    uow.plugins.seed(plugin)

    project = _project()
    ver, _ = _version(version_id="ver-1")
    catalog = FakeCatalogProvider()
    catalog.seed_project(project, [ver])

    uc = CheckUpdates(uow=uow, catalog=catalog)
    results = await uc(community_id=_COMMUNITY, server_id=server.id)
    assert len(results) == 1
    assert results[0].latest_version is None


async def test_check_updates_mixed_batch() -> None:
    """CheckUpdates handles mixed: one updatable, one up-to-date."""
    uow = FakeUnitOfWork()
    server = _server()
    uow.servers.seed(server)

    p1 = _plugin(
        server_id=server.id,
        source_project_id="proj-1",
        source_version_id="ver-1",
        display_name="Fabric API",
    )
    p2 = _plugin(
        server_id=server.id,
        source_project_id="proj-2",
        source_version_id="ver-3",
        display_name="Other Mod",
        rel_path="mods/other-mod.jar",
        filename="other-mod.jar",
    )
    uow.plugins.seed(p1)
    uow.plugins.seed(p2)

    proj1 = _project(project_id="proj-1")
    proj2 = _project(project_id="proj-2", slug="other-mod", title="Other Mod")
    v1_old, _ = _version(version_id="ver-1")
    v1_new, _ = _version(version_id="ver-2", version_number="0.93.0")
    v2, _ = _version(version_id="ver-3")
    catalog = FakeCatalogProvider()
    catalog.seed_project(proj1, [v1_new, v1_old])
    catalog.seed_project(proj2, [v2])

    uc = CheckUpdates(uow=uow, catalog=catalog)
    results = await uc(community_id=_COMMUNITY, server_id=server.id)
    assert len(results) == 2
    by_name = {r.plugin.display_name: r for r in results}
    assert by_name["Fabric API"].latest_version is not None
    assert by_name["Other Mod"].latest_version is None


async def test_check_updates_server_not_found() -> None:
    uow = FakeUnitOfWork()
    catalog = FakeCatalogProvider()
    uc = CheckUpdates(uow=uow, catalog=catalog)
    with pytest.raises(ServerNotFoundError):
        await uc(community_id=_COMMUNITY, server_id=ServerId.new())


async def test_check_updates_partial_catalog_unavailable() -> None:
    """CatalogUpstreamFailedError on one plugin does not fail the entire batch."""
    uow = FakeUnitOfWork()
    server = _server()
    uow.servers.seed(server)

    p1 = _plugin(
        server_id=server.id,
        source_project_id="proj-1",
        source_version_id="ver-1",
        display_name="Fabric API",
    )
    p2 = _plugin(
        server_id=server.id,
        source_project_id="proj-2",
        source_version_id="ver-3",
        display_name="Failing Mod",
        rel_path="mods/failing-mod.jar",
        filename="failing-mod.jar",
    )
    uow.plugins.seed(p1)
    uow.plugins.seed(p2)

    proj1 = _project(project_id="proj-1")
    v1_new, _ = _version(version_id="ver-2", version_number="0.93.0")
    catalog = FakeCatalogProvider()
    catalog.seed_project(proj1, [v1_new])

    # Make list_versions raise CatalogUpstreamFailedError for proj-2 only.
    _original = catalog.list_versions

    async def _partial_unavailable(
        project_id_or_slug: str,
        *,
        loader: str | None = None,
        game_versions: list[str] | None = None,
    ) -> list[CatalogVersion]:
        if project_id_or_slug == "proj-2":
            raise CatalogUpstreamFailedError("fake partial unavailable")
        return await _original(
            project_id_or_slug, loader=loader, game_versions=game_versions
        )

    catalog.list_versions = _partial_unavailable  # type: ignore[method-assign]

    uc = CheckUpdates(uow=uow, catalog=catalog)
    results = await uc(community_id=_COMMUNITY, server_id=server.id)
    assert len(results) == 2
    by_name = {r.plugin.display_name: r for r in results}
    # proj-1 should still report the update.
    assert by_name["Fabric API"].latest_version is not None
    assert by_name["Fabric API"].latest_version.version_id == "ver-2"
    # proj-2 should gracefully return no update (not raise).
    assert by_name["Failing Mod"].latest_version is None


async def test_check_updates_includes_geyser() -> None:
    """CheckUpdates covers GeyserMC-sourced plugins, not only Modrinth."""
    uow = FakeUnitOfWork()
    server = _server(server_type=ServerType.PAPER)
    uow.servers.seed(server)

    plugin = _geyser_plugin(server_id=server.id, source_version_id="2.2.5-138")
    uow.plugins.seed(plugin)

    latest, _ = _geyser_version(version_id="2.2.5-139", build="139")
    catalog = FakeCatalogProvider()
    catalog.seed_project(_geyser_project(), [latest])

    uc = CheckUpdates(uow=uow, catalog=catalog)
    results = await uc(community_id=_COMMUNITY, server_id=server.id)
    assert len(results) == 1
    assert results[0].plugin.source is PluginSource.GEYSER
    assert results[0].latest_version is not None
    assert results[0].latest_version.version_id == "2.2.5-139"


async def test_check_updates_looks_modrinth_rows_up_100_hashes_a_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # One request per row would spend the deployment's Modrinth rate limit on a few
    # views of one large server.
    uow = FakeUnitOfWork()
    server = _server()
    uow.servers.seed(server)
    hashes = [hashlib.sha512(f"jar-{i}".encode()).hexdigest() for i in range(150)]
    for i, sha512 in enumerate(hashes):
        uow.plugins.seed(
            _plugin(
                server_id=server.id,
                source_project_id=f"proj-{i}",
                source_version_id=f"old-{i}",
                rel_path=f"mods/mod-{i}.jar",
                filename=f"mod-{i}.jar",
                display_name=f"Mod {i:03d}",
                checksum_sha512=sha512,
            )
        )
    answered = {sha512: f"new-{i}" for i, sha512 in enumerate(hashes)}
    sent: list[httpx2.Request] = []

    def _upstream(request: httpx2.Request) -> httpx2.Response:
        sent.append(request)
        if request.method != "POST":
            return httpx2.Response(200, json=[])
        return httpx2.Response(
            200,
            json={
                sha512: {"id": answered[sha512], "version_number": "2.0.0"}
                for sha512 in json.loads(request.content)["hashes"]
            },
        )

    real_init = httpx2.AsyncClient.__init__

    def _mock_init(self: httpx2.AsyncClient, **kwargs: Any) -> None:
        real_init(self, transport=httpx2.MockTransport(_upstream), **kwargs)

    monkeypatch.setattr(httpx2.AsyncClient, "__init__", _mock_init)

    uc = CheckUpdates(uow=uow, catalog=get_catalog_provider())
    results = await uc(community_id=_COMMUNITY, server_id=server.id)

    assert [(r.method, r.url.path) for r in sent] == [
        ("POST", "/v2/version_files/update"),
        ("POST", "/v2/version_files/update"),
    ]
    in_order = sorted(hashes)
    assert [json.loads(r.content) for r in sent] == [
        {
            "hashes": chunk,
            "algorithm": "sha512",
            "loaders": ["fabric"],
            "game_versions": ["1.20.4"],
        }
        for chunk in (in_order[:100], in_order[100:])
    ]
    assert {
        r.plugin.checksum_sha512: r.latest_version and r.latest_version.version_id
        for r in results
    } == answered


async def test_check_updates_shows_a_gone_project_with_no_update(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # One row whose project Modrinth answers 404 for does not fail the whole check: the
    # other rows still get their update status.
    uow = FakeUnitOfWork()
    server = _server()
    uow.servers.seed(server)
    hashes = {}
    for name in ("a", "b", "gone"):
        hashes[name] = hashlib.sha512(f"jar-{name}".encode()).hexdigest()
        uow.plugins.seed(
            _plugin(
                server_id=server.id,
                source_project_id=f"proj-{name}",
                source_version_id=f"old-{name}",
                rel_path=f"mods/mod-{name}.jar",
                filename=f"mod-{name}.jar",
                display_name=f"Mod {name}",
                checksum_sha512=hashes[name],
            )
        )
    sent: list[httpx2.Request] = []

    def _upstream(request: httpx2.Request) -> httpx2.Response:
        sent.append(request)
        if request.method != "POST":
            return httpx2.Response(404)
        # The batch leaves out the file whose project is gone.
        return httpx2.Response(
            200,
            json={
                hashes[name]: {"id": f"new-{name}", "version_number": "2.0.0"}
                for name in ("a", "b")
            },
        )

    real_init = httpx2.AsyncClient.__init__

    def _mock_init(self: httpx2.AsyncClient, **kwargs: Any) -> None:
        real_init(self, transport=httpx2.MockTransport(_upstream), **kwargs)

    monkeypatch.setattr(httpx2.AsyncClient, "__init__", _mock_init)

    uc = CheckUpdates(uow=uow, catalog=get_catalog_provider())
    results = await uc(community_id=_COMMUNITY, server_id=server.id)

    assert [(r.method, r.url.path) for r in sent] == [
        ("POST", "/v2/version_files/update"),
        ("GET", "/v2/project/proj-gone/version"),
    ]
    assert {
        r.plugin.display_name: r.latest_version and r.latest_version.version_id
        for r in results
    } == {"Mod a": "new-a", "Mod b": "new-b", "Mod gone": None}


async def test_check_plugin_update_happy_path() -> None:
    uow = FakeUnitOfWork()
    server = _server()
    uow.servers.seed(server)

    plugin = _plugin(server_id=server.id, source_version_id="ver-1")
    uow.plugins.seed(plugin)

    project = _project()
    ver_new, _ = _version(version_id="ver-2", version_number="0.93.0")
    catalog = FakeCatalogProvider()
    catalog.seed_project(project, [ver_new])

    uc = CheckPluginUpdate(uow=uow, catalog=catalog)
    result = await uc(community_id=_COMMUNITY, server_id=server.id, plugin_id=plugin.id)
    assert result.latest_version is not None
    assert result.latest_version.version_id == "ver-2"


async def test_check_plugin_update_local_returns_none() -> None:
    """LOCAL plugins have no catalog source; latest_version is None."""
    uow = FakeUnitOfWork()
    server = _server()
    uow.servers.seed(server)

    plugin = _plugin(
        server_id=server.id,
        source=PluginSource.LOCAL,
        source_project_id=None,
        source_version_id=None,
    )
    uow.plugins.seed(plugin)

    catalog = FakeCatalogProvider()
    uc = CheckPluginUpdate(uow=uow, catalog=catalog)
    result = await uc(community_id=_COMMUNITY, server_id=server.id, plugin_id=plugin.id)
    assert result.latest_version is None


async def test_check_plugin_update_unknown_source_returns_none() -> None:
    """A provenance-unknown row cannot be update-checked; it must not crash."""
    uow = FakeUnitOfWork()
    server = _server()
    uow.servers.seed(server)

    plugin = _plugin(
        server_id=server.id,
        source=PluginSource.UNKNOWN,
        source_project_id=None,
        source_version_id=None,
    )
    uow.plugins.seed(plugin)

    catalog = FakeCatalogProvider()
    uc = CheckPluginUpdate(uow=uow, catalog=catalog)
    result = await uc(community_id=_COMMUNITY, server_id=server.id, plugin_id=plugin.id)
    assert result.latest_version is None


async def test_check_plugin_update_not_found() -> None:
    uow = FakeUnitOfWork()
    server = _server()
    uow.servers.seed(server)
    catalog = FakeCatalogProvider()
    uc = CheckPluginUpdate(uow=uow, catalog=catalog)
    with pytest.raises(PluginNotFoundError):
        await uc(community_id=_COMMUNITY, server_id=server.id, plugin_id=PluginId.new())


async def test_check_plugin_update_geyser_available() -> None:
    """A GeyserMC Floodgate with an older build reports an in-place update.

    The ``version-build`` id ("2.2.5-139" != "2.2.5-138") is compared as a whole,
    so a newer resolved build is detected.
    """
    uow = FakeUnitOfWork()
    server = _server(server_type=ServerType.PAPER)
    uow.servers.seed(server)

    plugin = _geyser_plugin(server_id=server.id, source_version_id="2.2.5-138")
    uow.plugins.seed(plugin)

    latest, _ = _geyser_version(version_id="2.2.5-139", build="139")
    catalog = FakeCatalogProvider()
    catalog.seed_project(_geyser_project(), [latest])

    uc = CheckPluginUpdate(uow=uow, catalog=catalog)
    result = await uc(community_id=_COMMUNITY, server_id=server.id, plugin_id=plugin.id)
    assert result.latest_version is not None
    assert result.latest_version.version_id == "2.2.5-139"


async def test_check_plugin_update_geyser_no_update() -> None:
    """When the installed build is the latest, no update is offered."""
    uow = FakeUnitOfWork()
    server = _server(server_type=ServerType.PAPER)
    uow.servers.seed(server)

    plugin = _geyser_plugin(server_id=server.id, source_version_id="2.2.5-138")
    uow.plugins.seed(plugin)

    latest, _ = _geyser_version(version_id="2.2.5-138", build="138")
    catalog = FakeCatalogProvider()
    catalog.seed_project(_geyser_project(), [latest])

    uc = CheckPluginUpdate(uow=uow, catalog=catalog)
    result = await uc(community_id=_COMMUNITY, server_id=server.id, plugin_id=plugin.id)
    assert result.latest_version is None


async def test_update_plugin_same_filename() -> None:
    """Update with same filename overwrites the file in place."""
    uow = FakeUnitOfWork()
    server = _server()
    uow.servers.seed(server)
    fs = FakeFileStore()
    fs.files["mods/fabric-api-0.92.0.jar"] = b"old"

    plugin = _plugin(server_id=server.id, source_version_id="ver-1")
    uow.plugins.seed(plugin)

    project = _project()
    new_content = b"new-jar-bytes"
    ver_new, _ = _version(
        version_id="ver-2",
        version_number="0.93.0",
        filename="fabric-api-0.92.0.jar",  # same filename
        file_content=new_content,
    )
    catalog = FakeCatalogProvider()
    catalog.seed_project(project, [ver_new])
    catalog.seed_file(ver_new.files[0].url, new_content)

    uc = UpdatePlugin(
        uow=uow,
        catalog=catalog,
        file_store=fs,
        cache=FakePluginCacheStore(),
        clock=FakeClock(_NOW),
    )
    result = await uc(
        community_id=_COMMUNITY,
        server_id=server.id,
        plugin_id=plugin.id,
        version_id="ver-2",
    )
    assert result.source_version_id == "ver-2"
    assert result.version_number == "0.93.0"
    assert result.checksum_sha512 == hashlib.sha512(new_content).hexdigest()
    assert fs.files["mods/fabric-api-0.92.0.jar"] == new_content
    assert fs.kept_versions == []
    assert uow.commits == 2


async def test_update_plugin_reparses_manifest() -> None:
    # The updated jar's manifest is re-parsed so the stored dependency metadata
    # tracks the new version.
    import io
    import json
    import zipfile

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(
            "fabric.mod.json",
            json.dumps(
                {
                    "id": "fabric-api",
                    "version": "0.93.0",
                    "depends": {"minecraft": "1.20.4", "newdep": ">=1.0.0"},
                }
            ),
        )
    new_content = buf.getvalue()

    uow = FakeUnitOfWork()
    server = _server()
    uow.servers.seed(server)

    plugin = _plugin(server_id=server.id, source_version_id="ver-1")
    uow.plugins.seed(plugin)

    ver_new, _ = _version(
        version_id="ver-2",
        version_number="0.93.0",
        filename="fabric-api-0.92.0.jar",
        file_content=new_content,
    )
    catalog = FakeCatalogProvider()
    catalog.seed_project(_project(), [ver_new])
    catalog.seed_file(ver_new.files[0].url, new_content)

    uc = UpdatePlugin(
        uow=uow,
        catalog=catalog,
        file_store=FakeFileStore(),
        cache=FakePluginCacheStore(),
        clock=FakeClock(_NOW),
    )
    result = await uc(
        community_id=_COMMUNITY,
        server_id=server.id,
        plugin_id=plugin.id,
        version_id="ver-2",
    )
    assert result.mod_identifier == "fabric-api"
    deps = {d["mod_identifier"]: d for d in result.dependencies}
    assert "newdep" in deps
    # The new jar's own version, which ranges are compared with.
    assert result.provided_versions == {"fabric-api": ["0.93.0"]}


@pytest.mark.parametrize("cached", [False, True], ids=["downloaded", "cached"])
@pytest.mark.parametrize("algorithm", ["sha256", "sha512"])
@pytest.mark.parametrize("door", ["install", "update"])
async def test_a_catalog_jar_is_hashed_and_parsed_off_the_event_loop(
    door: str, algorithm: str, cached: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Opening the jar parses its whole zip directory, seconds for a crafted jar:
    # on the event loop it would stall every other request, and
    # on the default executor it would hold a worker the fs Storage calls need.
    # Verifying the jar against its published digest hashes all of it, so that
    # would stall them too, as would the SHA-512 a GeyserMC jar is hashed for.
    threads: list[str] = []
    hash_threads: list[int] = []

    def parse(content: bytes, *, loader: str) -> ParsedManifest:
        threads.append(threading.current_thread().name)
        return ParsedManifest.empty()

    def digest(name: str) -> Any:
        def run(content: bytes) -> object:
            hash_threads.append(threading.get_ident())
            return hashlib.new(name, content)

        return run

    monkeypatch.setattr(catalog_module, "parse_manifest_at_ingest", parse)
    monkeypatch.setattr(
        catalog_module,
        "hashlib",
        SimpleNamespace(sha256=digest("sha256"), sha512=digest("sha512")),
    )
    uow = FakeUnitOfWork()
    server = _server()
    uow.servers.seed(server)
    catalog = FakeCatalogProvider()
    fs = FakeFileStore()
    cache = FakePluginCacheStore()
    version, content = _version(version_id="ver-2")
    sha256 = hashlib.sha256(content).hexdigest()
    if cached:
        cache.blobs[sha256] = content
        uow.plugins.seed(
            _plugin(
                server_id=ServerId.new(),
                checksum_sha512=version.files[0].sha512,
                sha256=sha256,
            )
        )
    if algorithm == "sha256":
        file = replace(version.files[0], sha512="", sha256=sha256)
        version = replace(version, files=[file])
    url = version.files[0].url
    catalog.seed_project(_project(), [version])
    catalog.seed_file(url, content)
    if door == "install":
        await InstallFromCatalog(
            uow=uow, catalog=catalog, file_store=fs, cache=cache, clock=FakeClock(_NOW)
        )(
            community_id=_COMMUNITY,
            server_id=server.id,
            project_id="proj-1",
            version_id="ver-2",
        )
    else:
        plugin = _plugin(server_id=server.id, source_version_id="ver-1")
        uow.plugins.seed(plugin)
        await UpdatePlugin(
            uow=uow, catalog=catalog, file_store=fs, cache=cache, clock=FakeClock(_NOW)
        )(
            community_id=_COMMUNITY,
            server_id=server.id,
            plugin_id=plugin.id,
            version_id="ver-2",
        )

    assert catalog.downloads == ([] if cached else [url])
    assert len(threads) == 1
    assert threads[0].startswith("archive-validation")
    assert len(hash_threads) == (2 if algorithm == "sha256" else 1)
    assert threading.get_ident() not in hash_threads


async def test_update_plugin_different_filename() -> None:
    """Update with different filename writes new file and deletes old."""
    uow = FakeUnitOfWork()
    server = _server()
    uow.servers.seed(server)
    fs = FakeFileStore()
    fs.files["mods/fabric-api-0.92.0.jar"] = b"old"

    plugin = _plugin(server_id=server.id, source_version_id="ver-1")
    uow.plugins.seed(plugin)

    project = _project()
    new_content = b"new-jar-bytes-v2"
    ver_new, _ = _version(
        version_id="ver-2",
        version_number="0.93.0",
        filename="fabric-api-0.93.0.jar",  # different filename
        file_content=new_content,
    )
    catalog = FakeCatalogProvider()
    catalog.seed_project(project, [ver_new])
    catalog.seed_file(ver_new.files[0].url, new_content)

    uc = UpdatePlugin(
        uow=uow,
        catalog=catalog,
        file_store=fs,
        cache=FakePluginCacheStore(),
        clock=FakeClock(_NOW),
    )
    result = await uc(
        community_id=_COMMUNITY,
        server_id=server.id,
        plugin_id=plugin.id,
        version_id="ver-2",
    )
    assert result.rel_path == "mods/fabric-api-0.93.0.jar"
    assert result.filename == "fabric-api-0.93.0.jar"
    assert "mods/fabric-api-0.93.0.jar" in fs.files
    assert "mods/fabric-api-0.92.0.jar" not in fs.files
    assert fs.kept_versions == []


def _update_to(
    catalog: FakeCatalogProvider, fs: FakeFileStore, uow: FakeUnitOfWork
) -> UpdatePlugin:
    return UpdatePlugin(
        uow=uow,
        catalog=catalog,
        file_store=fs,
        cache=FakePluginCacheStore(),
        clock=FakeClock(_NOW),
    )


def _seed_update(
    filename: str,
) -> tuple[FakeUnitOfWork, FakeFileStore, FakeCatalogProvider, Server, ServerPlugin]:
    uow = FakeUnitOfWork()
    server = _server()
    uow.servers.seed(server)
    fs = FakeFileStore()
    fs.files["mods/fabric-api-0.92.0.jar"] = b"old"
    plugin = _plugin(server_id=server.id, source_version_id="ver-1")
    uow.plugins.seed(plugin)
    new_content = b"new-jar-bytes-v2"
    ver_new, _ = _version(
        version_id="ver-2", filename=filename, file_content=new_content
    )
    catalog = FakeCatalogProvider()
    catalog.seed_project(_project(), [ver_new])
    catalog.seed_file(ver_new.files[0].url, new_content)
    return uow, fs, catalog, server, plugin


@pytest.mark.parametrize(
    ("change", "files"),
    [
        pytest.param({}, set(), id="removed"),
        pytest.param({"enabled": False}, {"mods/new.jar.disabled"}, id="disabled"),
        pytest.param({"side": "client"}, set(), id="client"),
    ],
)
async def test_update_plugin_keeps_a_change_made_during_the_download(
    change: dict[str, Any], files: set[str]
) -> None:
    uow, fs, catalog, server, plugin = _seed_update("new.jar")
    old_path = plugin.rel_path
    download = catalog.download_file

    async def download_and_change(url: str) -> bytes:
        # What a second request does meanwhile, under the lock that is free here.
        old = fs.files.pop(old_path)
        if not change:
            await uow.plugins.delete(plugin.id)
        elif "enabled" in change:
            path = f"{old_path}.disabled"
            fs.files[path] = old
            await uow.plugins.update(replace(plugin, rel_path=path, **change))
        else:
            await uow.plugins.update(replace(plugin, **change))
        return await download(url)

    catalog.download_file = download_and_change  # type: ignore[method-assign]
    update = _update_to(catalog, fs, uow)(
        community_id=_COMMUNITY,
        server_id=server.id,
        plugin_id=plugin.id,
        version_id="ver-2",
    )
    if change:
        updated = await update
        assert (updated.enabled, updated.side) == (
            change.get("enabled", True),
            change.get("side", "both"),
        )
    else:
        with pytest.raises(PluginNotFoundError):
            await update

    assert set(fs.files) == files


@pytest.mark.parametrize("filename", _UNSAFE_CATALOG_FILENAMES)
async def test_update_plugin_replaces_a_refused_character(filename: str) -> None:
    uow, fs, catalog, server, plugin = _seed_update(filename)
    result = await _update_to(catalog, fs, uow)(
        community_id=_COMMUNITY,
        server_id=server.id,
        plugin_id=plugin.id,
        version_id="ver-2",
    )
    assert result.filename == "a_b.jar"
    assert result.rel_path == "mods/a_b.jar"
    assert list(fs.files) == ["mods/a_b.jar"]


async def test_update_plugin_keeps_the_longest_filename() -> None:
    uow, fs, catalog, server, plugin = _seed_update(_LONGEST_CATALOG_FILENAME)
    result = await _update_to(catalog, fs, uow)(
        community_id=_COMMUNITY,
        server_id=server.id,
        plugin_id=plugin.id,
        version_id="ver-2",
    )
    assert result.filename == _LONGEST_CATALOG_FILENAME


@pytest.mark.parametrize("filename", _OVERLONG_CATALOG_FILENAMES)
async def test_update_plugin_refuses_an_overlong_filename(filename: str) -> None:
    uow, fs, catalog, server, plugin = _seed_update(filename)
    with pytest.raises(InvalidFilePathError) as excinfo:
        await _update_to(catalog, fs, uow)(
            community_id=_COMMUNITY,
            server_id=server.id,
            plugin_id=plugin.id,
            version_id="ver-2",
        )
    assert excinfo.value.reason == "invalid_filename"
    assert catalog.downloads == []
    assert fs.files == {"mods/fabric-api-0.92.0.jar": b"old"}
    assert uow.commits == 0


async def test_update_disabled_plugin_keeps_disabled_path_no_orphan() -> None:
    """Updating a DISABLED server/both plugin must keep the .disabled invariant: the new
    bytes land at the new .disabled path, the old .disabled file is removed, and
    rel_path stays suffixed."""

    uow = FakeUnitOfWork()
    server = _server()
    uow.servers.seed(server)
    fs = FakeFileStore()
    fs.files["mods/fabric-api-0.92.0.jar.disabled"] = b"old"

    plugin = _plugin(
        server_id=server.id,
        source_version_id="ver-1",
        rel_path="mods/fabric-api-0.92.0.jar.disabled",
    )
    plugin.enabled = False
    uow.plugins.seed(plugin)

    project = _project()
    new_content = b"new-jar-bytes-v2"
    ver_new, _ = _version(
        version_id="ver-2",
        version_number="0.93.0",
        filename="fabric-api-0.93.0.jar",  # different filename
        file_content=new_content,
    )
    catalog = FakeCatalogProvider()
    catalog.seed_project(project, [ver_new])
    catalog.seed_file(ver_new.files[0].url, new_content)

    uc = UpdatePlugin(
        uow=uow,
        catalog=catalog,
        file_store=fs,
        cache=FakePluginCacheStore(),
        clock=FakeClock(_NOW),
    )
    result = await uc(
        community_id=_COMMUNITY,
        server_id=server.id,
        plugin_id=plugin.id,
        version_id="ver-2",
    )

    assert result.enabled is False
    assert result.rel_path == "mods/fabric-api-0.93.0.jar.disabled"
    assert fs.files["mods/fabric-api-0.93.0.jar.disabled"] == new_content
    # The old .disabled file is gone (no orphan) and no clean file was written.
    assert "mods/fabric-api-0.92.0.jar.disabled" not in fs.files
    assert "mods/fabric-api-0.93.0.jar" not in fs.files


async def test_update_plugin_not_at_rest() -> None:
    uow = FakeUnitOfWork()
    server = _server(
        desired_state=DesiredState.RUNNING,
        observed_state=ObservedState.RUNNING,
    )
    uow.servers.seed(server)

    plugin = _plugin(server_id=server.id)
    uow.plugins.seed(plugin)

    project = _project()
    new_content = b"new-jar"
    ver_new, _ = _version(
        version_id="ver-2", version_number="0.93.0", file_content=new_content
    )
    catalog = FakeCatalogProvider()
    catalog.seed_project(project, [ver_new])
    catalog.seed_file(ver_new.files[0].url, new_content)

    uc = UpdatePlugin(
        uow=uow,
        catalog=catalog,
        file_store=FakeFileStore(),
        cache=FakePluginCacheStore(),
        clock=FakeClock(_NOW),
    )
    with pytest.raises(ServerFilesUnsettledError):
        await uc(
            community_id=_COMMUNITY,
            server_id=server.id,
            plugin_id=plugin.id,
            version_id="ver-2",
        )


@pytest.mark.parametrize(
    "observed", [ObservedState.STOPPED, ObservedState.CRASHED, ObservedState.UNKNOWN]
)
@pytest.mark.parametrize("door", ["install", "update"])
async def test_a_catalog_door_refuses_a_server_a_worker_still_holds(
    door: str, observed: ObservedState
) -> None:
    # A stop holds its Worker until the final snapshot settles, and that snapshot
    # publishes over the store. ApplyPluginResolution installs through
    # InstallFromCatalog, so it is refused the same way.
    uow = FakeUnitOfWork()
    server = _server(observed_state=observed)
    server.assigned_worker_id = WorkerId(uuid.uuid4())
    uow.servers.seed(server)
    plugin = _plugin(server_id=server.id)
    uow.plugins.seed(plugin)
    fs = FakeFileStore()
    fs.files[plugin.rel_path] = b"old-jar"

    project = _project()
    new_content = b"new-jar"
    version, _ = _version(
        version_id="ver-2",
        version_number="0.93.0",
        filename="fabric-api-0.93.0.jar",
        file_content=new_content,
    )
    catalog = FakeCatalogProvider()
    catalog.seed_project(project, [version])
    catalog.seed_file(version.files[0].url, new_content)
    cache, clock = FakePluginCacheStore(), FakeClock(_NOW)

    with pytest.raises(ServerAssignedError):
        if door == "install":
            uow.plugins.by_id.clear()
            await InstallFromCatalog(
                uow=uow, catalog=catalog, file_store=fs, cache=cache, clock=clock
            )(
                community_id=_COMMUNITY,
                server_id=server.id,
                project_id="proj-1",
                version_id="ver-2",
            )
        else:
            await UpdatePlugin(
                uow=uow, catalog=catalog, file_store=fs, cache=cache, clock=clock
            )(
                community_id=_COMMUNITY,
                server_id=server.id,
                plugin_id=plugin.id,
                version_id="ver-2",
            )

    assert fs.files == {plugin.rel_path: b"old-jar"}
    assert fs.writes == []
    if door == "update":
        assert uow.plugins.by_id == {plugin.id: plugin}
    else:
        assert uow.plugins.by_id == {}


async def test_update_plugin_checksum_mismatch() -> None:
    uow = FakeUnitOfWork()
    server = _server()
    uow.servers.seed(server)

    plugin = _plugin(server_id=server.id)
    uow.plugins.seed(plugin)

    project = _project()
    ver_new, _ = _version(version_id="ver-2", version_number="0.93.0", sha512="0" * 128)
    catalog = FakeCatalogProvider()
    catalog.seed_project(project, [ver_new])
    catalog.seed_file(ver_new.files[0].url, b"fake-jar-bytes")

    uc = UpdatePlugin(
        uow=uow,
        catalog=catalog,
        file_store=FakeFileStore(),
        cache=FakePluginCacheStore(),
        clock=FakeClock(_NOW),
    )
    with pytest.raises(CatalogChecksumMismatchError):
        await uc(
            community_id=_COMMUNITY,
            server_id=server.id,
            plugin_id=plugin.id,
            version_id="ver-2",
        )


async def test_update_plugin_local_raises() -> None:
    """LOCAL plugins cannot be updated from catalog."""
    uow = FakeUnitOfWork()
    server = _server()
    uow.servers.seed(server)

    plugin = _plugin(
        server_id=server.id,
        source=PluginSource.LOCAL,
        source_project_id=None,
    )
    uow.plugins.seed(plugin)

    catalog = FakeCatalogProvider()
    uc = UpdatePlugin(
        uow=uow,
        catalog=catalog,
        file_store=FakeFileStore(),
        cache=FakePluginCacheStore(),
        clock=FakeClock(_NOW),
    )
    with pytest.raises(PluginNotFoundError):
        await uc(
            community_id=_COMMUNITY,
            server_id=server.id,
            plugin_id=plugin.id,
            version_id="ver-2",
        )


async def test_update_plugin_geyser_reresolves_latest() -> None:
    """Updating a GeyserMC Floodgate downloads the newer build in place.

    The GeyserMC artifact carries a SHA-256 (no SHA-512), so the update verifies
    against it and stores ``checksum_sha512=None``, matching the install path.
    """
    uow = FakeUnitOfWork()
    server = _server(server_type=ServerType.PAPER)
    uow.servers.seed(server)
    fs = FakeFileStore()

    plugin = _geyser_plugin(server_id=server.id, source_version_id="2.2.5-138")
    uow.plugins.seed(plugin)

    new_content = b"floodgate-jar-139"
    latest, _ = _geyser_version(
        version_id="2.2.5-139", build="139", content=new_content
    )
    catalog = FakeCatalogProvider()
    catalog.seed_project(_geyser_project(), [latest])
    catalog.seed_file(latest.files[0].url, new_content)

    uc = UpdatePlugin(
        uow=uow,
        catalog=catalog,
        file_store=fs,
        cache=FakePluginCacheStore(),
        clock=FakeClock(_NOW),
    )
    result = await uc(
        community_id=_COMMUNITY,
        server_id=server.id,
        plugin_id=plugin.id,
        version_id="2.2.5-139",
    )
    assert result.source_version_id == "2.2.5-139"
    assert result.version_number == "2.2.5"
    assert result.sha256 == hashlib.sha256(new_content).hexdigest()
    assert result.checksum_sha512 == hashlib.sha512(new_content).hexdigest()
    assert "plugins/floodgate-spigot.jar" in fs.files
    assert uow.commits == 2


async def test_update_plugin_rel_path_collision() -> None:
    """Update rejects a new filename that collides with another plugin."""
    uow = FakeUnitOfWork()
    server = _server()
    uow.servers.seed(server)
    fs = FakeFileStore()

    plugin_a = _plugin(
        server_id=server.id,
        source_project_id="proj-1",
        source_version_id="ver-1",
        rel_path="mods/fabric-api-0.92.0.jar",
        filename="fabric-api-0.92.0.jar",
        display_name="Fabric API",
    )
    plugin_b = _plugin(
        server_id=server.id,
        source_project_id="proj-2",
        source_version_id="ver-10",
        rel_path="mods/other-mod-1.0.jar",
        filename="other-mod-1.0.jar",
        display_name="Other Mod",
    )
    uow.plugins.seed(plugin_a)
    uow.plugins.seed(plugin_b)

    project = _project(project_id="proj-2", slug="other-mod", title="Other Mod")
    # New version of other-mod has the same filename as plugin_a's jar.
    new_content = b"colliding-jar"
    ver_new, _ = _version(
        version_id="ver-11",
        version_number="2.0.0",
        filename="fabric-api-0.92.0.jar",  # collides with plugin_a
        file_content=new_content,
    )
    catalog = FakeCatalogProvider()
    catalog.seed_project(project, [ver_new])
    catalog.seed_file(ver_new.files[0].url, new_content)

    uc = UpdatePlugin(
        uow=uow,
        catalog=catalog,
        file_store=fs,
        cache=FakePluginCacheStore(),
        clock=FakeClock(_NOW),
    )
    with pytest.raises(PluginAlreadyExistsError):
        await uc(
            community_id=_COMMUNITY,
            server_id=server.id,
            plugin_id=plugin_b.id,
            version_id="ver-11",
        )


async def test_list_plugin_dependencies_happy_path() -> None:
    uow = FakeUnitOfWork()
    server = _server()
    uow.servers.seed(server)

    plugin = _plugin(server_id=server.id, source_version_id="ver-1")
    uow.plugins.seed(plugin)

    dep_project = _project(project_id="dep-1", slug="dep-mod", title="Dep Mod")
    project = _project()
    ver, _ = _version(version_id="ver-1")
    # Manually create a version with dependencies
    ver_with_deps = CatalogVersion(
        version_id="ver-1",
        version_number="0.92.0",
        name="Fabric API 0.92.0",
        game_versions=["1.20.4"],
        loaders=["fabric"],
        files=ver.files,
        date_published="2024-01-15T12:00:00Z",
        dependencies=[
            CatalogDependency(
                version_id="dep-ver-1",
                project_id="dep-1",
                dependency_type="required",
            ),
            CatalogDependency(
                version_id=None,
                project_id="opt-1",
                dependency_type="optional",
            ),
        ],
    )
    catalog = FakeCatalogProvider()
    catalog.seed_project(project, [ver_with_deps])
    catalog.seed_project(dep_project)

    uc = ListPluginDependencies(uow=uow, catalog=catalog)
    deps = await uc(community_id=_COMMUNITY, server_id=server.id, plugin_id=plugin.id)
    assert len(deps) == 2
    required = next(d for d in deps if d.dependency_type == "required")
    assert required.project_id == "dep-1"
    assert required.project_title == "Dep Mod"
    assert required.project_slug == "dep-mod"
    assert required.installed is False

    optional = next(d for d in deps if d.dependency_type == "optional")
    assert optional.project_id == "opt-1"
    assert optional.version_id is None
    assert optional.project_title is None  # not seeded, so lookup fails gracefully


async def test_list_plugin_dependencies_local_returns_empty() -> None:
    uow = FakeUnitOfWork()
    server = _server()
    uow.servers.seed(server)

    plugin = _plugin(
        server_id=server.id,
        source=PluginSource.LOCAL,
        source_project_id=None,
    )
    uow.plugins.seed(plugin)

    catalog = FakeCatalogProvider()
    uc = ListPluginDependencies(uow=uow, catalog=catalog)
    deps = await uc(community_id=_COMMUNITY, server_id=server.id, plugin_id=plugin.id)
    assert deps == []


async def test_list_plugin_dependencies_not_found() -> None:
    uow = FakeUnitOfWork()
    server = _server()
    uow.servers.seed(server)

    catalog = FakeCatalogProvider()
    uc = ListPluginDependencies(uow=uow, catalog=catalog)
    with pytest.raises(PluginNotFoundError):
        await uc(community_id=_COMMUNITY, server_id=server.id, plugin_id=PluginId.new())


async def test_list_plugin_dependencies_installed_flag() -> None:
    """The installed flag is True when the dependency project is installed."""
    uow = FakeUnitOfWork()
    server = _server()
    uow.servers.seed(server)

    plugin = _plugin(server_id=server.id, source_version_id="ver-1")
    uow.plugins.seed(plugin)

    dep_plugin = _plugin(
        server_id=server.id,
        source_project_id="dep-1",
        source_version_id="dep-ver-1",
        display_name="Dep Mod",
        rel_path="mods/dep-mod.jar",
        filename="dep-mod.jar",
    )
    uow.plugins.seed(dep_plugin)

    dep_project = _project(project_id="dep-1", slug="dep-mod", title="Dep Mod")
    project = _project()
    ver, _ = _version(version_id="ver-1")
    ver_with_deps = CatalogVersion(
        version_id="ver-1",
        version_number="0.92.0",
        name="Fabric API 0.92.0",
        game_versions=["1.20.4"],
        loaders=["fabric"],
        files=ver.files,
        date_published="2024-01-15T12:00:00Z",
        dependencies=[
            CatalogDependency(
                version_id="dep-ver-1",
                project_id="dep-1",
                dependency_type="required",
            ),
        ],
    )
    catalog = FakeCatalogProvider()
    catalog.seed_project(project, [ver_with_deps])
    catalog.seed_project(dep_project)

    uc = ListPluginDependencies(uow=uow, catalog=catalog)
    deps = await uc(community_id=_COMMUNITY, server_id=server.id, plugin_id=plugin.id)
    assert len(deps) == 1
    assert deps[0].installed is True


async def test_list_plugin_dependencies_counts_a_local_jar_whose_id_is_the_slug() -> (
    None
):
    """A jar uploaded by hand whose mod id is the dependency's slug is installed.

    It has no project id, so only the slug can match it.
    """
    uow = FakeUnitOfWork()
    server = _server()
    uow.servers.seed(server)

    plugin = _plugin(server_id=server.id, source_version_id="ver-1")
    uow.plugins.seed(plugin)
    local = replace(
        _plugin(
            server_id=server.id,
            source=PluginSource.LOCAL,
            source_project_id=None,
            source_version_id=None,
            display_name="Dep Mod",
            rel_path="mods/dep-mod.jar",
            filename="dep-mod.jar",
        ),
        mod_identifier="dep-mod",
    )
    uow.plugins.seed(local)

    ver, _ = _version(version_id="ver-1")
    ver_with_deps = replace(
        ver,
        dependencies=[
            CatalogDependency(
                version_id=None, project_id="dep-1", dependency_type="required"
            ),
        ],
    )
    catalog = FakeCatalogProvider()
    catalog.seed_project(_project(), [ver_with_deps])
    catalog.seed_project(_project(project_id="dep-1", slug="dep-mod", title="Dep"))

    uc = ListPluginDependencies(uow=uow, catalog=catalog)
    deps = await uc(community_id=_COMMUNITY, server_id=server.id, plugin_id=plugin.id)
    assert [(d.project_id, d.installed) for d in deps] == [("dep-1", True)]


@pytest.mark.parametrize(
    ("mod_identifier", "provides"),
    [
        pytest.param("dep-1", [], id="mod-id"),
        pytest.param("bundle", ["dep-1"], id="provides"),
    ],
)
async def test_list_plugin_dependencies_counts_a_jar_that_provides_the_project_id(
    mod_identifier: str, provides: list[str]
) -> None:
    """A jar whose mod id or ``provides`` is the dependency's project id is installed.

    Neither is the project's slug, so only the project id can match it. The
    checklist finds the project there too, so the two agree.
    """
    uow = FakeUnitOfWork()
    server = _server()
    uow.servers.seed(server)

    plugin = replace(
        _plugin(server_id=server.id, source_version_id="ver-1"),
        catalog_dependencies=[
            {"project_id": "dep-1", "required": True, "slug": None, "title": None}
        ],
    )
    uow.plugins.seed(plugin)
    local = replace(
        _plugin(
            server_id=server.id,
            source=PluginSource.LOCAL,
            source_project_id=None,
            source_version_id=None,
            display_name="Dep Mod",
            rel_path="mods/dep-mod.jar",
            filename="dep-mod.jar",
        ),
        mod_identifier=mod_identifier,
        provides=provides,
    )
    uow.plugins.seed(local)

    ver, _ = _version(version_id="ver-1")
    ver_with_deps = replace(
        ver,
        dependencies=[
            CatalogDependency(
                version_id=None, project_id="dep-1", dependency_type="required"
            ),
        ],
    )
    catalog = FakeCatalogProvider()
    catalog.seed_project(_project(), [ver_with_deps])
    catalog.seed_project(_project(project_id="dep-1", slug="dep-mod", title="Dep"))

    uc = ListPluginDependencies(uow=uow, catalog=catalog)
    deps = await uc(community_id=_COMMUNITY, server_id=server.id, plugin_id=plugin.id)
    checklist = validate_plugin_set(
        server_type="fabric", mc_version="1.20.4", plugins=[plugin, local]
    )

    assert [(d.project_id, d.installed) for d in deps] == [("dep-1", True)]
    assert checklist.missing_catalog_deps == []


async def test_list_plugin_dependencies_does_not_check_the_set_on_the_event_loop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    threads: list[threading.Thread] = []

    def recorded(plugins: list[ServerPlugin]) -> ProvidedSet:
        threads.append(threading.current_thread())
        return provided_set(plugins)

    monkeypatch.setattr(catalog_module, "provided_set", recorded)
    uow = FakeUnitOfWork()
    server = _server()
    uow.servers.seed(server)
    plugin = _plugin(server_id=server.id, source_version_id="ver-1")
    uow.plugins.seed(plugin)
    ver, _ = _version(version_id="ver-1")
    catalog = FakeCatalogProvider()
    catalog.seed_project(_project(), [ver])

    await ListPluginDependencies(uow=uow, catalog=catalog)(
        community_id=_COMMUNITY, server_id=server.id, plugin_id=plugin.id
    )

    assert len(threads) == 1
    # Nor on the default executor, which every storage call shares.
    assert threads[0].name.startswith("plugin-check")


async def test_install_from_catalog_stores_sha256_and_caches_blob() -> None:
    """A Modrinth install caches the jar under its sha256 and records the address."""
    uow = FakeUnitOfWork()
    server = _server()
    uow.servers.seed(server)

    project = _project()
    version, content = _version()
    catalog = FakeCatalogProvider()
    catalog.seed_project(project, [version])
    catalog.seed_file(version.files[0].url, content)
    cache = FakePluginCacheStore()

    uc = InstallFromCatalog(
        uow=uow,
        catalog=catalog,
        file_store=FakeFileStore(),
        cache=cache,
        clock=FakeClock(_NOW),
    )
    plugin = await uc(
        community_id=_COMMUNITY,
        server_id=server.id,
        project_id="proj-1",
        version_id="ver-1",
    )
    expected_sha256 = hashlib.sha256(content).hexdigest()
    assert plugin.sha256 == expected_sha256
    assert plugin.checksum_sha512 == hashlib.sha512(content).hexdigest()
    cached = b"".join([chunk async for chunk in cache.open(expected_sha256)])
    assert cached == content
    # The first install downloaded once.
    assert catalog.downloads == [version.files[0].url]


async def test_install_from_catalog_same_version_skips_redownload() -> None:
    """A second per-server install of the same version serves from the download cache.

    The first install downloads + caches; the second resolves the version's
    published sha512 to the cached sha256 and skips the HTTP fetch entirely.
    """
    uow = FakeUnitOfWork()
    server_a = _server()
    server_b = _server()
    uow.servers.seed(server_a)
    uow.servers.seed(server_b)

    project = _project()
    version, content = _version()
    catalog = FakeCatalogProvider()
    catalog.seed_project(project, [version])
    catalog.seed_file(version.files[0].url, content)
    cache = FakePluginCacheStore()

    uc = InstallFromCatalog(
        uow=uow,
        catalog=catalog,
        file_store=FakeFileStore(),
        cache=cache,
        clock=FakeClock(_NOW),
    )

    plugin_a = await uc(
        community_id=_COMMUNITY,
        server_id=server_a.id,
        project_id="proj-1",
        version_id="ver-1",
    )
    plugin_b = await uc(
        community_id=_COMMUNITY,
        server_id=server_b.id,
        project_id="proj-1",
        version_id="ver-1",
    )

    expected_sha256 = hashlib.sha256(content).hexdigest()
    assert plugin_a.sha256 == expected_sha256
    assert plugin_b.sha256 == expected_sha256
    # Downloaded only once across both per-server installs (download cache hit).
    assert catalog.downloads == [version.files[0].url]


async def test_install_from_catalog_cache_hit_skips_download_when_url_dead() -> None:
    """A cached version installs even if the catalog can no longer serve the file.

    Pre-seed the DB index (sha512 -> sha256) and the cache blob, then drop the
    file from the catalog. A successful install proves the bytes came from the
    cache, not an HTTP download.
    """
    uow = FakeUnitOfWork()
    server = _server()
    uow.servers.seed(server)

    project = _project()
    version, content = _version()
    catalog = FakeCatalogProvider()
    catalog.seed_project(project, [version])
    # NOTE: deliberately do NOT seed_file, so download_file would raise.

    sha256 = hashlib.sha256(content).hexdigest()
    cache = FakePluginCacheStore()
    cache.blobs[sha256] = content
    # Seed the download-cache index: a prior install on another server.
    prior = _plugin(
        server_id=ServerId.new(),
        checksum_sha512=version.files[0].sha512,
        sha256=sha256,
    )
    uow.plugins.seed(prior)

    uc = InstallFromCatalog(
        uow=uow,
        catalog=catalog,
        file_store=FakeFileStore(),
        cache=cache,
        clock=FakeClock(_NOW),
    )
    plugin = await uc(
        community_id=_COMMUNITY,
        server_id=server.id,
        project_id="proj-1",
        version_id="ver-1",
    )
    assert plugin.sha256 == sha256
    # No HTTP download happened (the cache served the bytes).
    assert catalog.downloads == []


@pytest.mark.parametrize("corrupted", [True, False])
async def test_a_cached_blob_with_another_sha512_is_a_cache_miss(
    corrupted: bool,
) -> None:
    """A blob that is not the published file never decides the install.

    Either the blob was corrupted in object storage, or a row, of any community,
    names a blob its SHA-512 is not the digest of.
    """
    uow = FakeUnitOfWork()
    server = _server()
    uow.servers.seed(server)

    project = _project()
    version, content = _version()
    catalog = FakeCatalogProvider()
    catalog.seed_project(project, [version])
    catalog.seed_file(version.files[0].url, content)

    sha256 = hashlib.sha256(content).hexdigest()
    cache = FakePluginCacheStore()
    named = sha256 if corrupted else hashlib.sha256(b"other-bytes").hexdigest()
    cache.blobs[named] = b"other-bytes"
    # Seed the download-cache index so the cache-hit path is taken.
    prior = _plugin(
        server_id=ServerId.new(),
        checksum_sha512=version.files[0].sha512,
        sha256=named,
    )
    uow.plugins.seed(prior)

    uc = InstallFromCatalog(
        uow=uow,
        catalog=catalog,
        file_store=FakeFileStore(),
        cache=cache,
        clock=FakeClock(_NOW),
    )
    plugin = await uc(
        community_id=_COMMUNITY,
        server_id=server.id,
        project_id="proj-1",
        version_id="ver-1",
    )

    assert plugin.sha256 == sha256
    assert cache.blobs[sha256] == content
    assert catalog.downloads == [version.files[0].url]


async def test_cache_hit_does_not_reupload_blob() -> None:
    """A cache hit skips the upload.

    The real object-store adapter's ``put`` skips the upload when the blob already
    exists (dedup-on-ingest), so a put would not protect the blob from the GC.
    ``RunPluginCacheGc`` re-checks live() before each delete instead.
    """
    uow = FakeUnitOfWork()
    server = _server()
    uow.servers.seed(server)

    project = _project()
    version, content = _version()
    catalog = FakeCatalogProvider()
    catalog.seed_project(project, [version])

    sha256 = hashlib.sha256(content).hexdigest()
    cache = FakePluginCacheStore()
    cache.blobs[sha256] = content
    prior = _plugin(
        server_id=ServerId.new(),
        checksum_sha512=version.files[0].sha512,
        sha256=sha256,
    )
    uow.plugins.seed(prior)

    uc = InstallFromCatalog(
        uow=uow,
        catalog=catalog,
        file_store=FakeFileStore(),
        cache=cache,
        clock=FakeClock(_NOW),
    )
    plugin = await uc(
        community_id=_COMMUNITY,
        server_id=server.id,
        project_id="proj-1",
        version_id="ver-1",
    )
    assert plugin.sha256 == sha256
    # No put call on the cache-hit path (the blob already exists).
    assert cache.puts == []


async def test_cache_blob_deleted_after_lookup_falls_back_to_download() -> None:
    """A blob the GC deleted under the resolver installs via the download path.

    The download-cache index resolves the version's sha512 to a cached sha256, but the
    blob is gone by the time it is read. The miss is a cache miss, not a 500: the jar is
    downloaded, verified, and re-ingested.
    """
    uow = FakeUnitOfWork()
    server = _server()
    uow.servers.seed(server)

    project = _project()
    version, content = _version()
    catalog = FakeCatalogProvider()
    catalog.seed_project(project, [version])
    catalog.seed_file(version.files[0].url, content)

    sha256 = hashlib.sha256(content).hexdigest()
    # Models the GC race: the index resolves the content key, but the cache holds no
    # blob, so the read raises the modelled miss.
    cache = FakePluginCacheStore()
    # Seed the download-cache index: a prior install on another server.
    prior = _plugin(
        server_id=ServerId.new(),
        checksum_sha512=version.files[0].sha512,
        sha256=sha256,
    )
    uow.plugins.seed(prior)

    uc = InstallFromCatalog(
        uow=uow,
        catalog=catalog,
        file_store=FakeFileStore(),
        cache=cache,
        clock=FakeClock(_NOW),
    )
    plugin = await uc(
        community_id=_COMMUNITY,
        server_id=server.id,
        project_id="proj-1",
        version_id="ver-1",
    )
    assert plugin.sha256 == sha256
    # The race was actually run: the index resolved and the cache was read. The download
    # below happens on the no-index path too, so it does not show that.
    assert cache.opens == [sha256]
    # Recovered by downloading once and re-ingesting the blob once.
    assert catalog.downloads == [version.files[0].url]
    assert cache.puts == [sha256]


async def test_geyser_cache_blob_deleted_after_lookup_falls_back_to_download() -> None:
    """The sha256-keyed resolver recovers from the same GC race."""
    uow = FakeUnitOfWork()
    server = _server(server_type=ServerType.PAPER)
    uow.servers.seed(server)

    project = _geyser_project()
    version, content = _geyser_version()
    catalog = FakeCatalogProvider()
    catalog.seed_project(project, [version])
    catalog.seed_file(version.files[0].url, content)
    # Models the GC race: the published sha256 is the content key, but the cache holds
    # no blob, so the read raises the modelled miss.
    cache = FakePluginCacheStore()

    uc = InstallFromCatalog(
        uow=uow,
        catalog=catalog,
        file_store=FakeFileStore(),
        cache=cache,
        clock=FakeClock(_NOW),
    )
    plugin = await uc(
        community_id=_COMMUNITY,
        server_id=server.id,
        project_id="geysermc-floodgate",
        version_id="2.2.5-138",
    )
    expected_sha256 = hashlib.sha256(content).hexdigest()
    assert plugin.sha256 == expected_sha256
    # The race was actually run: the cache was read for the published sha256. The
    # download below happens on either path, so it does not show that.
    assert cache.opens == [expected_sha256]
    assert catalog.downloads == [version.files[0].url]
    assert cache.puts == [expected_sha256]


def _geyser_manifest_jar() -> bytes:
    """A minimal Paper jar whose plugin.yml declares the Geyser-Spigot name."""
    import io
    import zipfile

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("plugin.yml", "name: Geyser-Spigot\nversion: 2.4.2\n")
    return buf.getvalue()


def _geyser_install_uc(
    uow: FakeUnitOfWork,
    *,
    project_id: str,
    slug: str,
    file_content: bytes,
    bedrock_port_range: PortRange | None,
    file_store: FakeFileStore | None = None,
) -> InstallFromCatalog:
    project = _project(project_id=project_id, slug=slug, title="Geyser")
    version, content = _version(filename="Geyser-Spigot.jar", file_content=file_content)
    catalog = FakeCatalogProvider()
    catalog.seed_project(project, [version])
    catalog.seed_file(version.files[0].url, content)
    return InstallFromCatalog(
        uow=uow,
        catalog=catalog,
        file_store=file_store or FakeFileStore(),
        cache=FakePluginCacheStore(),
        clock=FakeClock(_NOW),
        bedrock_port_range=bedrock_port_range,
    )


async def test_install_from_catalog_geyser_by_project_id_allocates_port() -> None:
    # Secondary signal: the jar carries no readable manifest, but the Modrinth
    # project identifies Geyser.
    uow = FakeUnitOfWork()
    server = _server(server_type=ServerType.PAPER)
    uow.servers.seed(server)
    uc = _geyser_install_uc(
        uow,
        project_id="wKkoqHrH",
        slug="geyser",
        file_content=b"not-a-zip",
        bedrock_port_range=PortRange(start=19132, end=19141),
    )
    await uc(
        community_id=_COMMUNITY,
        server_id=server.id,
        project_id="wKkoqHrH",
        version_id="ver-1",
    )
    assert uow.servers.by_id[server.id].bedrock_port == 19132


async def test_install_from_catalog_geyser_by_manifest_name_allocates_port() -> None:
    # Primary signal: the manifest name identifies Geyser even under an
    # unrecognized catalog project id (e.g. a re-hosted build).
    uow = FakeUnitOfWork()
    server = _server(server_type=ServerType.PAPER)
    uow.servers.seed(server)
    uc = _geyser_install_uc(
        uow,
        project_id="other-project",
        slug="other-geyser",
        file_content=_geyser_manifest_jar(),
        bedrock_port_range=PortRange(start=19132, end=19141),
    )
    await uc(
        community_id=_COMMUNITY,
        server_id=server.id,
        project_id="other-project",
        version_id="ver-1",
    )
    assert uow.servers.by_id[server.id].bedrock_port == 19132


async def test_install_from_catalog_refuses_a_jar_newer_than_the_server_s_java() -> (
    None
):
    # Geyser 2.10.1-b1184's plugin.yml names a class of class-file major 65, Java 21;
    # the platform runs Paper 1.20.4 on Java 17.
    import io
    import zipfile

    main = "org.geysermc.geyser.platform.spigot.GeyserSpigotPlugin"
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("plugin.yml", f"name: Geyser-Spigot\nmain: {main}\n")
        zf.writestr(
            main.replace(".", "/") + ".class",
            b"\xca\xfe\xba\xbe\x00\x00\x00\x41" + bytes(64),
        )
    uow = FakeUnitOfWork()
    server = _server(server_type=ServerType.PAPER, mc_version="1.20.4")
    uow.servers.seed(server)
    fs = FakeFileStore()
    uc = _geyser_install_uc(
        uow,
        project_id="wKkoqHrH",
        slug="geyser",
        file_content=buf.getvalue(),
        bedrock_port_range=PortRange(start=19132, end=19141),
        file_store=fs,
    )

    with pytest.raises(PluginJavaIncompatibleError) as refused:
        await uc(
            community_id=_COMMUNITY,
            server_id=server.id,
            project_id="wKkoqHrH",
            version_id="ver-1",
        )

    assert (refused.value.required_java, refused.value.server_java) == (21, 17)
    assert uow.plugins.by_id == {}
    assert fs.files == {}
    assert uow.servers.by_id[server.id].bedrock_port is None


async def test_install_from_catalog_geyser_without_gate_leaves_port_unset() -> None:
    uow = FakeUnitOfWork()
    server = _server(server_type=ServerType.PAPER)
    uow.servers.seed(server)
    uc = _geyser_install_uc(
        uow,
        project_id="wKkoqHrH",
        slug="geyser",
        file_content=b"not-a-zip",
        bedrock_port_range=None,
    )
    await uc(
        community_id=_COMMUNITY,
        server_id=server.id,
        project_id="wKkoqHrH",
        version_id="ver-1",
    )
    assert uow.servers.by_id[server.id].bedrock_port is None


async def test_install_from_catalog_non_geyser_does_not_allocate() -> None:
    uow = FakeUnitOfWork()
    server = _server(server_type=ServerType.PAPER)
    uow.servers.seed(server)
    project = _project(project_id="proj-1", slug="worldguard", title="WorldGuard")
    version, content = _version(filename="worldguard.jar")
    catalog = FakeCatalogProvider()
    catalog.seed_project(project, [version])
    catalog.seed_file(version.files[0].url, content)
    uc = InstallFromCatalog(
        uow=uow,
        catalog=catalog,
        file_store=FakeFileStore(),
        cache=FakePluginCacheStore(),
        clock=FakeClock(_NOW),
        bedrock_port_range=PortRange(start=19132, end=19141),
    )
    await uc(
        community_id=_COMMUNITY,
        server_id=server.id,
        project_id="proj-1",
        version_id="ver-1",
    )
    assert uow.servers.by_id[server.id].bedrock_port is None


async def test_install_from_catalog_geyser_exhausted_window_aborts_install() -> None:
    uow = FakeUnitOfWork()
    other = _server(server_type=ServerType.PAPER)
    other.bedrock_port = 19132
    uow.servers.seed(other)
    server = _server(server_type=ServerType.PAPER)
    uow.servers.seed(server)
    fs = FakeFileStore()
    uc = _geyser_install_uc(
        uow,
        project_id="wKkoqHrH",
        slug="geyser",
        file_content=b"not-a-zip",
        bedrock_port_range=PortRange(start=19132, end=19132),
        file_store=fs,
    )
    with pytest.raises(PortRangeExhaustedError):
        await uc(
            community_id=_COMMUNITY,
            server_id=server.id,
            project_id="wKkoqHrH",
            version_id="ver-1",
        )
    assert uow.commits == 0
    assert uow.servers.by_id[server.id].bedrock_port is None
    # The file store is outside the SQL transaction: the failed install must not
    # leave an orphaned working-set jar behind (allocation runs before the write).
    assert fs.files == {}


class _FailingCommitUoW(FakeUnitOfWork):
    """A UoW whose commit always raises, simulating a DB commit failure."""

    async def commit(self) -> None:
        raise RuntimeError("simulated commit failure")


async def test_install_from_catalog_failed_commit_leaves_no_orphan_jar() -> None:
    """A failed DB commit must not leave a working-set jar behind."""
    uow = _FailingCommitUoW()
    server = _server()
    uow.servers.seed(server)
    fs = FakeFileStore()

    project = _project()
    version, content = _version()
    catalog = FakeCatalogProvider()
    catalog.seed_project(project, [version])
    catalog.seed_file(version.files[0].url, content)

    uc = InstallFromCatalog(
        uow=uow,
        catalog=catalog,
        file_store=fs,
        cache=FakePluginCacheStore(),
        clock=FakeClock(_NOW),
    )
    with pytest.raises(RuntimeError, match="simulated commit failure"):
        await uc(
            community_id=_COMMUNITY,
            server_id=server.id,
            project_id="proj-1",
            version_id="ver-1",
        )
    # The jar must NOT have been written to the working set.
    assert fs.files == {}


async def test_update_plugin_failed_commit_leaves_files_unchanged() -> None:
    """A failed DB commit must not write/delete working-set files."""
    uow = _FailingCommitUoW()
    server = _server()
    uow.servers.seed(server)
    fs = FakeFileStore()
    fs.files["mods/fabric-api-0.92.0.jar"] = b"old"

    plugin = _plugin(server_id=server.id, source_version_id="ver-1")
    uow.plugins.seed(plugin)

    project = _project()
    new_content = b"new-jar-bytes-v2"
    ver_new, _ = _version(
        version_id="ver-2",
        version_number="0.93.0",
        filename="fabric-api-0.93.0.jar",  # different filename
        file_content=new_content,
    )
    catalog = FakeCatalogProvider()
    catalog.seed_project(project, [ver_new])
    catalog.seed_file(ver_new.files[0].url, new_content)

    uc = UpdatePlugin(
        uow=uow,
        catalog=catalog,
        file_store=fs,
        cache=FakePluginCacheStore(),
        clock=FakeClock(_NOW),
    )
    with pytest.raises(RuntimeError, match="simulated commit failure"):
        await uc(
            community_id=_COMMUNITY,
            server_id=server.id,
            plugin_id=plugin.id,
            version_id="ver-2",
        )
    # The old jar must still exist and the new jar must NOT have been written.
    assert "mods/fabric-api-0.92.0.jar" in fs.files
    assert "mods/fabric-api-0.93.0.jar" not in fs.files


def _lost_lock() -> FakeLifecycleLock:
    lock = FakeLifecycleLock()
    lock.checks_before_loss = 0
    return lock


async def test_install_from_catalog_that_lost_the_lock_commits_and_writes_nothing() -> (
    None
):
    uow = FakeUnitOfWork()
    server = _server()
    uow.servers.seed(server)
    fs = FakeFileStore()
    project = _project()
    version, content = _version()
    catalog = FakeCatalogProvider()
    catalog.seed_project(project, [version])
    catalog.seed_file(version.files[0].url, content)

    with pytest.raises(LifecycleLockLostError):
        await InstallFromCatalog(
            uow=uow,
            catalog=catalog,
            file_store=fs,
            cache=FakePluginCacheStore(),
            clock=FakeClock(_NOW),
            lifecycle_lock=_lost_lock(),
        )(
            community_id=_COMMUNITY,
            server_id=server.id,
            project_id="proj-1",
            version_id="ver-1",
        )

    assert uow.commits == 0
    assert fs.files == {}


async def test_update_plugin_that_lost_the_lock_commits_and_writes_nothing() -> None:
    uow = FakeUnitOfWork()
    server = _server()
    uow.servers.seed(server)
    fs = FakeFileStore()
    plugin = _plugin(server_id=server.id, source_version_id="ver-1")
    uow.plugins.seed(plugin)
    new_content = b"new-jar-bytes"
    ver_new, _ = _version(
        version_id="ver-2",
        version_number="0.93.0",
        filename="fabric-api-0.92.0.jar",
        file_content=new_content,
    )
    catalog = FakeCatalogProvider()
    catalog.seed_project(_project(), [ver_new])
    catalog.seed_file(ver_new.files[0].url, new_content)

    with pytest.raises(LifecycleLockLostError):
        await UpdatePlugin(
            uow=uow,
            catalog=catalog,
            file_store=fs,
            cache=FakePluginCacheStore(),
            clock=FakeClock(_NOW),
            lifecycle_lock=_lost_lock(),
        )(
            community_id=_COMMUNITY,
            server_id=server.id,
            plugin_id=plugin.id,
            version_id="ver-2",
        )

    assert uow.commits == 0
    assert fs.files == {}

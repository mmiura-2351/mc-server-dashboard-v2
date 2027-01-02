"""Unit tests for the plugin-set validator.

The validator is a pure function over (server loader + MC version, the server's
installed plugins) returning a checklist of findings. These tests cover each
finding kind in isolation -- the canonical missing-Fabric-API case, a
data-supported conflict, a present-but-out-of-range dep, and MC mismatch -- plus
a fully-valid set that yields nothing.

There is no per-plugin loader-mismatch finding: every plugin in a server shares the
server's loader, so a mismatch is structurally impossible.
"""

from __future__ import annotations

import datetime as dt
import io
import json
import uuid
import zipfile
from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from typing import Any

import pytest

from mc_server_dashboard_api.servers.application.catalog_deps import (
    MAX_SERVER_RANGE_CHARS,
    ProvidedSet,
)
from mc_server_dashboard_api.servers.application.plugin_manifest import parse_manifest
from mc_server_dashboard_api.servers.application.plugin_resolution import (
    resolve_closure,
)
from mc_server_dashboard_api.servers.application.plugin_validation import (
    Conflict,
    MissingCatalogDependency,
    MissingDependency,
    PluginValidation,
    validate_plugin_set,
)
from mc_server_dashboard_api.servers.application.version_range import MAX_RANGE_CHARS
from mc_server_dashboard_api.servers.domain.catalog_provider import (
    CatalogFile,
    CatalogProject,
    CatalogVersion,
)
from mc_server_dashboard_api.servers.domain.plugin import (
    LoaderType,
    PluginId,
    PluginSide,
    PluginSource,
    ServerPlugin,
)
from mc_server_dashboard_api.servers.domain.value_objects import ServerId
from tests.servers.fakes import FakeCatalogProvider

_NOW = dt.datetime(2026, 6, 20, 12, 0, 0, tzinfo=dt.timezone.utc)


def _jar(entries: Mapping[str, str | bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, data in entries.items():
            zf.writestr(name, data)
    return buf.getvalue()


def _plugin(
    *,
    mod_identifier: str | None,
    provides: list[str] | None = None,
    mc_versions: list[str] | None = None,
    dependencies: list[dict[str, object]] | None = None,
    version: str | None = "1.0.0",
    source: PluginSource = PluginSource.LOCAL,
    source_project_id: str | None = None,
    catalog_dependencies: list[dict[str, object]] | None = None,
    enabled: bool = True,
) -> ServerPlugin:
    name = mod_identifier or "plugin"
    return ServerPlugin(
        id=PluginId.new(),
        server_id=ServerId(uuid.uuid4()),
        rel_path=f"mods/{name}.jar",
        filename=f"{name}.jar",
        display_name=name,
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
            if mod_identifier and version is not None
            else {}
        ),
        dependencies=dependencies or [],
        mc_versions=mc_versions if mc_versions is not None else ["1.21"],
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
    project_id: str, *, slug: str | None = None, title: str | None = None
) -> dict[str, object]:
    return {
        "project_id": project_id,
        "incompatible": True,
        "slug": slug,
        "title": title,
    }


def _dep(
    mod_identifier: str, *, required: bool, version_range: str = ""
) -> dict[str, object]:
    return {
        "mod_identifier": mod_identifier,
        "version_range": version_range,
        "required": required,
    }


class TestMissingDeps:
    def test_required_dep_absent_is_flagged(self) -> None:
        plugin = _plugin(
            mod_identifier="sodium",
            dependencies=[_dep("fabric-api", required=True, version_range=">=0.90.0")],
        )
        result = validate_plugin_set(
            server_type="fabric", mc_version="1.21", plugins=[plugin]
        )

        assert len(result.missing_deps) == 1
        finding = result.missing_deps[0]
        assert finding.mod_id == "sodium"
        assert finding.depends_on == "fabric-api"
        assert finding.version_range == ">=0.90.0"

    def test_required_dep_present_by_identifier(self) -> None:
        sodium = _plugin(
            mod_identifier="sodium",
            dependencies=[_dep("fabric-api", required=True)],
        )
        fabric_api = _plugin(mod_identifier="fabric-api")
        result = validate_plugin_set(
            server_type="fabric", mc_version="1.21", plugins=[sodium, fabric_api]
        )

        assert result.missing_deps == []

    def test_required_dep_satisfied_by_provides(self) -> None:
        sodium = _plugin(
            mod_identifier="sodium",
            dependencies=[_dep("fabric-api", required=True)],
        )
        all_in_one = _plugin(mod_identifier="qfapi", provides=["fabric-api"])
        result = validate_plugin_set(
            server_type="fabric", mc_version="1.21", plugins=[sodium, all_in_one]
        )

        assert result.missing_deps == []

    def test_optional_dep_absent_is_not_flagged(self) -> None:
        plugin = _plugin(
            mod_identifier="sodium",
            dependencies=[_dep("modmenu", required=False)],
        )
        result = validate_plugin_set(
            server_type="fabric", mc_version="1.21", plugins=[plugin]
        )

        assert result.missing_deps == []

    def test_plugin_without_manifest_id_is_ignored(self) -> None:
        # A jar with no recognized manifest carries no mod_identifier; it cannot
        # satisfy a dep nor declare one, so it does not affect the checklist.
        sodium = _plugin(
            mod_identifier="sodium",
            dependencies=[_dep("fabric-api", required=True)],
        )
        unknown = _plugin(mod_identifier="fabric-api")
        unknown.mod_identifier = None
        result = validate_plugin_set(
            server_type="fabric", mc_version="1.21", plugins=[sodium, unknown]
        )

        assert len(result.missing_deps) == 1


class TestVersionUnsatisfied:
    def test_present_but_out_of_range_is_flagged(self) -> None:
        sodium = _plugin(
            mod_identifier="sodium",
            dependencies=[_dep("fabric-api", required=True, version_range=">=0.90.0")],
        )
        fabric_api = _plugin(mod_identifier="fabric-api", version="0.80.0")
        result = validate_plugin_set(
            server_type="fabric", mc_version="1.21", plugins=[sodium, fabric_api]
        )

        assert result.missing_deps == []
        assert len(result.version_unsatisfied) == 1
        finding = result.version_unsatisfied[0]
        assert finding.mod_id == "sodium"
        assert finding.depends_on == "fabric-api"
        assert finding.version_range == ">=0.90.0"
        assert finding.present_version == "0.80.0"

    def test_present_and_in_range_is_not_flagged(self) -> None:
        sodium = _plugin(
            mod_identifier="sodium",
            dependencies=[_dep("fabric-api", required=True, version_range=">=0.90.0")],
        )
        fabric_api = _plugin(mod_identifier="fabric-api", version="0.95.0")
        result = validate_plugin_set(
            server_type="fabric", mc_version="1.21", plugins=[sodium, fabric_api]
        )

        assert result.version_unsatisfied == []

    def test_a_nested_mod_is_compared_at_its_own_version(self) -> None:
        # Fabric API 0.97.3 nests fabric-networking-api-v1 3.1.9: a range on the nested
        # id is compared with 3.1.9, not with 0.97.3.
        nested = _jar(
            {
                "fabric.mod.json": json.dumps(
                    {"id": "fabric-networking-api-v1", "version": "3.1.9+2fc1ea2b4f"}
                )
            }
        )
        meta = parse_manifest(
            _jar(
                {
                    "fabric.mod.json": json.dumps(
                        {
                            "id": "fabric-api",
                            "version": "0.97.3+1.20.4",
                            "jars": [
                                {
                                    "file": (
                                        "META-INF/jars/"
                                        "fabric-networking-api-v1-0.97.3.jar"
                                    )
                                }
                            ],
                        }
                    ),
                    "META-INF/jars/fabric-networking-api-v1-0.97.3.jar": nested,
                }
            ),
            server_type="fabric",
        )
        fabric_api = _plugin(mod_identifier="fabric-api", provides=meta.provides)
        fabric_api.provided_versions = meta.provided_versions
        luckperms = _plugin(
            mod_identifier="luckperms",
            dependencies=[
                _dep("fabric-networking-api-v1", required=True, version_range=">=1.0.0")
            ],
        )
        result = validate_plugin_set(
            server_type="fabric", mc_version="1.21", plugins=[luckperms, fabric_api]
        )

        assert result.missing_deps == []
        assert result.version_unsatisfied == []

    def test_empty_range_present_is_not_flagged(self) -> None:
        sodium = _plugin(
            mod_identifier="sodium",
            dependencies=[_dep("fabric-api", required=True)],
        )
        fabric_api = _plugin(mod_identifier="fabric-api", version="0.1.0")
        result = validate_plugin_set(
            server_type="fabric", mc_version="1.21", plugins=[sodium, fabric_api]
        )

        assert result.version_unsatisfied == []

    def test_a_disabled_copy_in_range_does_not_meet_an_enabled_plugin(self) -> None:
        app = _plugin(mod_identifier="app", dependencies=[_needs("lib", ">=2.0.0")])
        lib = _plugin(mod_identifier="lib", version="1.0.0")
        newer = _plugin(mod_identifier="lib", version="2.0.0", enabled=False)
        result = validate_plugin_set(
            server_type="fabric", mc_version="1.21", plugins=[app, lib, newer]
        )

        assert [
            (f.mod_id, f.depends_on, f.present_version)
            for f in result.version_unsatisfied
        ] == [("app", "lib", "1.0.0")]

    def test_forge_maven_interval_out_of_range_is_flagged(self) -> None:
        jei = _plugin(
            mod_identifier="jei",
            dependencies=[_dep("forge-lib", required=True, version_range="[2.0,)")],
        )
        lib = _plugin(mod_identifier="forge-lib", version="1.5")
        result = validate_plugin_set(
            server_type="forge", mc_version="1.21", plugins=[jei, lib]
        )

        assert len(result.version_unsatisfied) == 1
        assert result.version_unsatisfied[0].version_range == "[2.0,)"

    def test_an_unknown_version_is_not_a_finding(self) -> None:
        # No version is recorded for these jars: they declared none, or their rows
        # predate the record. A range on them cannot be evaluated, which errs toward
        # not-a-finding.
        mod = _plugin(
            mod_identifier="mod-a",
            dependencies=[
                _dep("lib", required=True, version_range=">=0.90.0"),
                {
                    "mod_identifier": "old-lib",
                    "version_range": "<6.2",
                    "required": False,
                    "conflict": True,
                },
            ],
        )
        lib = _plugin(mod_identifier="lib", version=None)
        old_lib = _plugin(mod_identifier="old-lib", version=None)
        result = validate_plugin_set(
            server_type="fabric", mc_version="1.21", plugins=[mod, lib, old_lib]
        )

        assert result.missing_deps == []
        assert result.version_unsatisfied == []
        assert result.conflicts == []


def _fabric_jar(
    mod_id: str,
    version: str,
    *nested: bytes,
    provides: Sequence[str] = (),
    depends: Mapping[str, str] | None = None,
    environment: str = "*",
) -> bytes:
    """A Fabric jar of ``mod_id`` at ``version`` that nests the jars ``nested``."""

    jars = {f"META-INF/jars/nested-{i}.jar": jar for i, jar in enumerate(nested)}
    manifest = {
        "id": mod_id,
        "version": version,
        "provides": list(provides),
        "environment": environment,
        "depends": depends or {},
        "jars": [{"file": path} for path in jars],
    }
    return _jar({"fabric.mod.json": json.dumps(manifest), **jars})


def _row(jar: bytes) -> ServerPlugin:
    """The row an upload of ``jar`` records, its ids read by the real parser."""

    meta = parse_manifest(jar, server_type="fabric")
    plugin = _plugin(
        mod_identifier=meta.mod_identifier,
        provides=meta.provides,
        dependencies=meta.dependencies,
    )
    plugin.aliases = meta.aliases
    plugin.mod_sides = meta.mod_sides
    plugin.provided_versions = meta.provided_versions
    return plugin


def _needs(mod_id: str, version_range: str) -> dict[str, object]:
    return _dep(mod_id, required=True, version_range=version_range)


def _breaks(mod_id: str, version_range: str) -> dict[str, object]:
    return {
        "mod_identifier": mod_id,
        "version_range": version_range,
        "required": False,
        "conflict": True,
    }


class TestCopiesOfOneId:
    """An id several jars, or a jar and its nested mods, provide.

    Fabric Loader loads one copy of the id, any one the requirements on it
    accept, so every copy's version counts.
    """

    @pytest.mark.parametrize(
        "rows",
        [
            # Fabric API nests fabric-api-base 0.4.37 and Mod Menu nests 0.4.35,
            # in either row order, or both nested in one jar.
            pytest.param(
                lambda base: [
                    _fabric_jar("fabric-api", "1.0.0", base("0.4.37")),
                    _fabric_jar("modmenu", "1.0.0", base("0.4.35")),
                ],
                id="fabric-api-row-first",
            ),
            pytest.param(
                lambda base: [
                    _fabric_jar("modmenu", "1.0.0", base("0.4.35")),
                    _fabric_jar("fabric-api", "1.0.0", base("0.4.37")),
                ],
                id="modmenu-row-first",
            ),
            pytest.param(
                lambda base: [
                    _fabric_jar(
                        "bundle",
                        "1.0.0",
                        _fabric_jar("modmenu", "1.0.0", base("0.4.35")),
                        base("0.4.37"),
                    )
                ],
                id="one-jar",
            ),
        ],
    )
    def test_a_newer_copy_meets_a_minimum_an_older_copy_misses(
        self, rows: Callable[[Callable[[str], bytes]], list[bytes]]
    ) -> None:
        def base(version: str) -> bytes:
            return _fabric_jar("fabric-api-base", version)

        dependant = _plugin(
            mod_identifier="needs-base",
            dependencies=[
                _needs("fabric-api-base", ">=0.4.36"),
                _breaks("fabric-api-base", "<0.4.36"),
            ],
        )
        result = validate_plugin_set(
            server_type="fabric",
            mc_version="1.21",
            plugins=[dependant, *(_row(jar) for jar in rows(base))],
        )

        assert result.missing_deps == []
        assert result.version_unsatisfied == []
        assert result.conflicts == []

    @pytest.mark.parametrize(
        "side",
        [
            pytest.param("server", id="on-the-server"),
            pytest.param("client", id="on-players-machines"),
        ],
    )
    def test_copies_that_each_meet_one_requirer_are_a_finding(
        self, side: PluginSide
    ) -> None:
        old = _plugin(mod_identifier="old", dependencies=[_needs("lib", "<2.0.0")])
        new = _plugin(mod_identifier="new", dependencies=[_needs("lib", ">=2.0.0")])
        any_version = _plugin(mod_identifier="any", dependencies=[_needs("lib", "*")])
        result = validate_plugin_set(
            server_type="fabric",
            mc_version="1.21",
            plugins=[
                old,
                replace(new, side=side),
                any_version,
                _plugin(mod_identifier="lib", version="1.0.0"),
                replace(_plugin(mod_identifier="lib", version="2.0.0"), side=side),
            ],
        )

        assert [
            (f.mod_id, f.present_version, f.exclusive_ranges)
            for f in result.version_unsatisfied
        ] == [(mod_id, "1.0.0, 2.0.0", True) for mod_id in ("old", "new")]

    def test_a_requirer_is_listed_once_for_a_dependency(self) -> None:
        # new is unmet on the server, and at odds with old on a player's machine.
        old = _plugin(mod_identifier="old", dependencies=[_needs("lib", "<2.0.0")])
        new = _plugin(mod_identifier="new", dependencies=[_needs("lib", ">=2.0.0")])
        lib = _plugin(mod_identifier="lib", version="1.0.0")
        newer = _plugin(mod_identifier="lib", version="2.0.0")
        result = validate_plugin_set(
            server_type="fabric",
            mc_version="1.21",
            plugins=[old, new, lib, replace(newer, side="client")],
        )

        assert [(f.mod_id, f.exclusive_ranges) for f in result.version_unsatisfied] == [
            ("new", False),
            ("old", True),
        ]

    @pytest.mark.parametrize("on_modrinth", [False, True])
    @pytest.mark.parametrize(
        ("side", "provides", "missing"),
        [
            ("client", ["lib"], True),
            ("both", ["lib"], True),
            ("server", ["lib"], False),
            ("client", ["bundle", "lib"], True),
        ],
        ids=["client", "both", "server", "nested"],
    )
    def test_a_server_plugin_is_not_there_for_players(
        self, side: PluginSide, provides: list[str], missing: bool, on_modrinth: bool
    ) -> None:
        app = _plugin(
            mod_identifier="app",
            dependencies=[] if on_modrinth else [_needs("lib", "")],
        )
        if on_modrinth:
            app = replace(
                app,
                source=PluginSource.MODRINTH,
                catalog_dependencies=[{"project_id": "lib", "required": True}],
            )
        lib = _plugin(mod_identifier=provides[0], provides=provides[1:])
        result = validate_plugin_set(
            server_type="fabric",
            mc_version="1.21",
            plugins=[replace(app, side=side), replace(lib, side="server")],
        )

        assert len(result.missing_deps + result.missing_catalog_deps) == missing

    def test_requirers_that_load_apart_may_have_a_copy_each(self) -> None:
        old = _plugin(mod_identifier="old", dependencies=[_needs("lib", "<2.0.0")])
        new = _plugin(mod_identifier="new", dependencies=[_needs("lib", ">=2.0.0")])
        lib = _plugin(mod_identifier="lib", version="1.0.0")
        newer = _plugin(mod_identifier="lib", version="2.0.0")
        result = validate_plugin_set(
            server_type="fabric",
            mc_version="1.21",
            plugins=[
                replace(old, side="server"),
                replace(lib, side="server"),
                replace(new, side="client"),
                replace(newer, side="client"),
            ],
        )

        assert result.version_unsatisfied == []

    def test_an_older_copy_meets_a_range_a_newer_copy_misses(self) -> None:
        # A jar of lib 1.5.0 and a jar that nests lib 2.1.0: Fabric Loader loads
        # 1.5.0 for a dependency on ^1.5.0.
        lib = _fabric_jar("lib", "1.5.0")
        bundle = _fabric_jar("bundle", "1.0.0", _fabric_jar("lib", "2.1.0"))
        dependant = _plugin(
            mod_identifier="needs", dependencies=[_needs("lib", "^1.5.0")]
        )
        result = validate_plugin_set(
            server_type="fabric",
            mc_version="1.21",
            plugins=[dependant, _row(lib), _row(bundle)],
        )

        assert result.missing_deps == []
        assert result.version_unsatisfied == []

    @pytest.mark.parametrize(
        ("side", "conflicts", "missing"),
        [
            pytest.param("server", [], [], id="on-the-server"),
            # A player's machine loads it.
            pytest.param(
                "both", ["picky", "bundle"], ["absent"], id="on-players-machines-too"
            ),
        ],
    )
    def test_a_jar_does_not_load_outside_its_environment(
        self, side: PluginSide, conflicts: list[str], missing: list[str]
    ) -> None:
        # picky breaks bundle, and bundle breaks picky and needs a mod nobody has. On a
        # server Fabric Loader 0.16.9 starts, since bundle is for clients only.
        picky = _plugin(mod_identifier="picky", dependencies=[_breaks("bundle", "*")])
        bundle = _plugin(
            mod_identifier="bundle",
            dependencies=[_breaks("picky", "*"), _needs("absent", "")],
        )
        bundle.side, bundle.mod_sides = side, {"bundle": "client"}

        result = validate_plugin_set(
            server_type="fabric", mc_version="1.21", plugins=[picky, bundle]
        )

        assert [f.mod_id for f in result.conflicts] == conflicts
        assert [f.depends_on for f in result.missing_deps] == missing

    @pytest.mark.parametrize(
        ("needed", "broken"),
        [
            pytest.param(">=3.0.0", None, id="needed"),
            pytest.param("", "<3.0.0", id="broken"),
        ],
    )
    def test_a_jar_nested_in_a_loaded_one_may_be_skipped_too(
        self, needed: str, broken: str | None
    ) -> None:
        # Fabric Loader 0.16.9 starts the server: it skips both copies of lib, which are
        # for clients only, and the 3.0.0 jar meets the dependency.
        host = _fabric_jar(
            "host", "1.0.0", _fabric_jar("lib", "2.0.0", environment="client")
        )
        app = _plugin(mod_identifier="app", dependencies=[_needs("lib", needed)])
        picky = _plugin(
            mod_identifier="picky",
            dependencies=[_breaks("lib", broken)] if broken else [],
        )
        app.side = picky.side = "server"

        result = validate_plugin_set(
            server_type="fabric",
            mc_version="1.21",
            plugins=[
                app,
                picky,
                _row(host),
                _row(_fabric_jar("lib", "3.0.0", environment="client")),
            ],
        )

        assert (result.version_unsatisfied, result.conflicts) == ([], [])

    @pytest.mark.parametrize(
        ("needed", "broken"),
        [
            pytest.param("<2.0.0", None, id="needed"),
            pytest.param("", ">=3.0.0", id="broken"),
        ],
    )
    def test_a_jar_of_unknown_side_does_not_stand_in_for_a_skipped_one(
        self, needed: str, broken: str | None
    ) -> None:
        # Fabric Loader 0.16.9 starts the server: it skips each lib, and the nested one
        # meets the dependency. The row of lib 3.0.0 is from before sides were stored.
        old = _row(_fabric_jar("lib", "3.0.0", environment="client"))
        old.aliases = old.mod_sides = None
        host = _fabric_jar(
            "host", "1.0.0", _fabric_jar("lib", "1.0.0", environment="client")
        )
        skipped = _fabric_jar("lib", "1.0.0", environment="client")
        app = _plugin(mod_identifier="app", dependencies=[_needs("lib", needed)])
        picky = _plugin(
            mod_identifier="picky",
            dependencies=[_breaks("lib", broken)] if broken else [],
        )
        app.side = picky.side = "server"

        result = validate_plugin_set(
            server_type="fabric",
            mc_version="1.21",
            plugins=[app, picky, old, _row(skipped if broken else host)],
        )

        assert (result.version_unsatisfied, result.conflicts) == ([], [])

    @pytest.mark.parametrize("beside", [True, False])
    def test_a_skipped_nested_mod_does_not_provide_what_it_declares(
        self, beside: bool
    ) -> None:
        # Fabric Loader 0.16.9 starts the server only with the lib nested beside bundle.
        nested = [
            _fabric_jar("bundle", "2.0.0", provides=["lib"], environment="client"),
            *([_fabric_jar("lib", "2.0.0")] if beside else []),
        ]
        app = _plugin(mod_identifier="app", dependencies=[_needs("lib", "")])
        app.side = "server"

        result = validate_plugin_set(
            server_type="fabric",
            mc_version="1.21",
            plugins=[app, _row(_fabric_jar("host", "1.0.0", *nested))],
        )

        assert [f.depends_on for f in result.missing_deps] == (
            [] if beside else ["lib"]
        )

    @pytest.mark.parametrize("nests", [True, False], ids=["nests", "declares"])
    @pytest.mark.parametrize(
        ("environment", "app_side", "missing"),
        [
            pytest.param("client", "server", ["lib"], id="client-jar-on-the-server"),
            pytest.param("server", "client", ["lib"], id="server-jar-on-the-client"),
            pytest.param("client", "client", [], id="client-jar-on-the-client"),
            pytest.param("*", "both", [], id="jar-for-both"),
        ],
    )
    async def test_a_jar_outside_its_environment_provides_its_own_id_alone(
        self, environment: str, app_side: PluginSide, missing: list[str], nests: bool
    ) -> None:
        app = _plugin(
            mod_identifier="app",
            dependencies=[_needs("bundle", ""), _needs("lib", "")],
        )
        app.side = app_side
        jar = _fabric_jar(
            "bundle",
            "1.0.0",
            *([_fabric_jar("lib", "1.0.0")] if nests else []),
            provides=[] if nests else ["lib"],
            environment=environment,
        )
        plugins = [app, _row(jar)]

        result = validate_plugin_set(
            server_type="fabric", mc_version="1.21", plugins=plugins
        )
        plan = await resolve_closure(
            server_type="fabric",
            mc_version="1.21",
            plugins=plugins,
            catalog=FakeCatalogProvider(),
        )

        assert [f.depends_on for f in result.missing_deps] == missing
        assert [
            e.dep_identifier for e in plan.entries if e.status != "already_satisfied"
        ] == missing

    @pytest.mark.parametrize(
        ("bundle", "status"),
        [
            # What Fabric Loader 0.16.9 does with lib 1.0.0 beside bundle: it refuses
            # to start, or it loads lib in place of the nested copy.
            pytest.param(
                _fabric_jar("bundle", "2.0.0", provides=["lib"]),
                "needs_other_version",
                id="declared",
            ),
            pytest.param(
                _fabric_jar("bundle", "2.0.0", _fabric_jar("lib", "2.0.0")),
                "needs_import",
                id="nested",
            ),
            # On a server it skips such a jar, whatever side the plugin is set to.
            pytest.param(
                _fabric_jar("bundle", "2.0.0", provides=["lib"], environment="client"),
                "needs_import",
                id="declared-for-clients-only",
            ),
        ],
    )
    async def test_a_separate_copy_does_not_replace_an_alias_of_a_jar(
        self, bundle: bytes, status: str
    ) -> None:
        old = _plugin(mod_identifier="old", dependencies=[_needs("lib", "<2.0.0")])
        old.side = "server"
        lib = _plugin(mod_identifier="lib", version="1.0.0")
        catalog = FakeCatalogProvider()
        project = CatalogProject(
            project_id="LIB",
            slug="lib",
            title="Lib",
            description="",
            body="",
            author=None,
            icon_url=None,
            downloads=0,
            categories=[],
            game_versions=["1.21"],
            loaders=["fabric"],
        )
        version = CatalogVersion(
            version_id="LIB1",
            version_number="1.0.0",
            name="Lib 1.0.0",
            game_versions=["1.21"],
            loaders=["fabric"],
            files=[
                CatalogFile(
                    url="https://cdn.modrinth.com/data/lib.jar",
                    filename="lib.jar",
                    size=1,
                    sha512="",
                    primary=True,
                )
            ],
            date_published="2024-01-15T12:00:00Z",
        )
        catalog.seed_project(project, versions=[version])

        plan = await resolve_closure(
            server_type="fabric",
            mc_version="1.21",
            plugins=[old, _row(bundle)],
            catalog=catalog,
        )
        with_lib = validate_plugin_set(
            server_type="fabric", mc_version="1.21", plugins=[old, _row(bundle), lib]
        )

        held = status == "needs_other_version"
        assert [(e.status, e.out_of_range_providers) for e in plan.entries] == [
            (status, ("bundle",) if held else ())
        ]
        assert [
            (f.mod_id, f.present_version) for f in with_lib.version_unsatisfied
        ] == ([("old", "2.0.0")] if held else [])

    @pytest.mark.parametrize("with_coroutil", [True, False])
    def test_a_nested_copy_of_a_jar_brings_its_alias(self, with_coroutil: bool) -> None:
        # The descriptors of three 1.19.2 mods, as far as they matter here. Fabric
        # Loader 0.16.9 loads the Fabric API that CoroUtil nests, and refuses the other
        # two without CoroUtil.
        def fabric_api(version: str) -> bytes:
            return _fabric_jar("fabric-api", version, provides=["fabric"])

        jars = [
            fabric_api("0.76.1+1.19.2"),
            _fabric_jar("melody", "1.0.1", depends={"fabric": ">=0.77.0"}),
        ]
        if with_coroutil:
            jars.append(
                _fabric_jar(
                    "coroutil",
                    "1.19.2-1.3.6",
                    fabric_api("0.77.0+1.19.2"),
                    _fabric_jar(
                        "forgeconfigapiport", "4.2.11", depends={"fabric": ">=0.55.1"}
                    ),
                    depends={"fabric-api": "*"},
                )
            )
        result = validate_plugin_set(
            server_type="fabric",
            mc_version="1.19.2",
            plugins=[_row(jar) for jar in jars],
        )

        assert result.missing_deps == []
        assert [(f.mod_id, f.depends_on) for f in result.version_unsatisfied] == (
            [] if with_coroutil else [("melody", "fabric")]
        )

    @pytest.mark.parametrize("requirer_enabled", [True, False])
    async def test_a_disabled_copy_of_the_jar_that_holds_an_id_can_be_enabled(
        self, requirer_enabled: bool
    ) -> None:
        # Fabric Loader 0.16.9 loads Fabric API 0.77.0 once it is enabled beside 0.76.1.
        # The disabled jar of another mod that provides the id does not help.
        old, new = (
            _row(_fabric_jar("fabric-api", version, provides=["fabric"]))
            for version in ("0.76.1+1.19.2", "0.77.0+1.19.2")
        )
        other = _row(_fabric_jar("fabric", "0.78.0"))
        melody = _row(_fabric_jar("melody", "1.0.1", depends={"fabric": ">=0.77.0"}))
        new.enabled = other.enabled = False
        new.display_name, other.display_name = "Fabric API 0.77.0", "other"
        melody.enabled = requirer_enabled
        plugins = [old, new, other, melody]

        result = validate_plugin_set(
            server_type="fabric", mc_version="1.19.2", plugins=plugins
        )
        plan = await resolve_closure(
            server_type="fabric",
            mc_version="1.19.2",
            plugins=plugins,
            catalog=FakeCatalogProvider(),
        )

        assert [f.mod_id for f in result.version_unsatisfied] == (
            ["melody"] if requirer_enabled else []
        )
        assert [(e.status, e.disabled_providers) for e in plan.entries] == [
            ("needs_enable", ("Fabric API 0.77.0",))
            if requirer_enabled
            else ("already_satisfied", ())
        ]

    async def test_a_disabled_copy_has_its_own_version_for_an_id_it_holds(self) -> None:
        # Fabric Loader 0.16.9 loads bundle 1.5.0 once it is enabled, and not the lib
        # nested in it, so it still refuses the set.
        bundle = _row(
            _fabric_jar(
                "bundle", "1.5.0", _fabric_jar("lib", "2.0.0"), provides=["lib"]
            )
        )
        bundle.enabled = False

        plan = await resolve_closure(
            server_type="fabric",
            mc_version="1.21",
            plugins=[
                _row(_fabric_jar("new", "1.0.0", depends={"lib": ">=2.0.0"})),
                _row(_fabric_jar("bundle", "1.0.0", provides=["lib"])),
                bundle,
            ],
            catalog=FakeCatalogProvider(),
        )

        assert [(e.status, e.disabled_providers) for e in plan.entries] == [
            ("unresolvable", ())
        ]

    @pytest.mark.parametrize("lib_enabled", [True, False])
    async def test_a_disabled_copy_that_no_longer_declares_an_id_frees_it(
        self, lib_enabled: bool
    ) -> None:
        # Once bundle 2.0.0 is enabled, the loader loads it, and lib beside it. Neither
        # disabled jar is enough alone, but a disabled plugin is judged against both.
        new = _row(_fabric_jar("new", "1.0.0", depends={"lib": ">=2.0.0"}))
        lib = _row(_fabric_jar("lib", "2.0.0"))
        bundle = _row(_fabric_jar("bundle", "2.0.0"))
        bundle.enabled, bundle.display_name = False, "bundle 2.0.0"
        new.enabled = lib.enabled = lib_enabled
        plugins = [
            new,
            _row(_fabric_jar("bundle", "1.0.0", provides=["lib"])),
            lib,
            bundle,
        ]

        result = validate_plugin_set(
            server_type="fabric", mc_version="1.21", plugins=plugins
        )
        plan = await resolve_closure(
            server_type="fabric",
            mc_version="1.21",
            plugins=plugins,
            catalog=FakeCatalogProvider(),
        )

        assert [f.mod_id for f in result.version_unsatisfied] == (
            ["new"] if lib_enabled else []
        )
        assert [(e.status, e.disabled_providers) for e in plan.entries] == [
            ("needs_enable", ("bundle 2.0.0",))
            if lib_enabled
            else ("already_satisfied", ())
        ]

    @pytest.mark.parametrize("declares", [True, False])
    def test_an_alias_is_held_when_every_copy_of_the_jar_declares_it(
        self, declares: bool
    ) -> None:
        # Fabric Loader 0.16.9 loads the nested bundle, and lib beside it, when that
        # bundle does not declare lib.
        nested = _fabric_jar("bundle", "1.5.0", provides=["lib"] if declares else [])
        jars = [
            _fabric_jar("new", "1.0.0", depends={"lib": ">=2.0.0"}),
            _fabric_jar("bundle", "1.0.0", provides=["lib"]),
            _fabric_jar("host", "1.0.0", nested),
            _fabric_jar("lib", "2.0.0"),
        ]
        result = validate_plugin_set(
            server_type="fabric", mc_version="1.21", plugins=[_row(jar) for jar in jars]
        )

        assert [f.mod_id for f in result.version_unsatisfied] == (
            ["new"] if declares else []
        )

    @pytest.mark.parametrize(
        ("lib_version", "required", "conflicts"),
        [
            # Fabric Loader refuses the 2.1.0 copy and loads 1.5.0.
            pytest.param("1.5.0", False, [], id="a-copy-outside-the-range"),
            pytest.param(
                "2.5.0", False, [("picky", "lib")], id="every-copy-in-the-range"
            ),
            # It leaves out the nested copy, unless a mod needs it.
            pytest.param(None, False, [], id="nested-and-not-needed"),
            pytest.param(None, True, [("picky", "lib")], id="nested-and-needed"),
        ],
    )
    def test_a_break_is_a_conflict_only_when_every_copy_is_in_its_range(
        self, lib_version: str | None, required: bool, conflicts: list[tuple[str, str]]
    ) -> None:
        bundle = _fabric_jar("bundle", "1.0.0", _fabric_jar("lib", "2.1.0"))
        picky = _plugin(
            mod_identifier="picky", dependencies=[_breaks("lib", ">=2.0.0")]
        )
        app = _plugin(mod_identifier="app", dependencies=[_needs("lib", "")])
        rows = [_row(bundle)]
        if lib_version is not None:
            rows.append(_row(_fabric_jar("lib", lib_version)))
        if required:
            rows.append(app)
        result = validate_plugin_set(
            server_type="fabric", mc_version="1.21", plugins=[picky, *rows]
        )

        assert [(c.mod_id, c.conflicts_with) for c in result.conflicts] == conflicts

    @pytest.mark.parametrize("needed", [True, False])
    def test_a_nested_mod_in_copies_that_declare_apart_is_left_out(
        self, needed: bool
    ) -> None:
        # Fabric Loader 0.16.9 leaves out both copies of sub, unless app needs one.
        host = _fabric_jar(
            "host",
            "1.0.0",
            _fabric_jar("sub", "1.0.0", provides=["lib"]),
            _fabric_jar("sub", "2.0.0", provides=["bundle", "lib"]),
        )
        app = _plugin(
            mod_identifier="app",
            dependencies=[_needs("bundle", "")] if needed else [],
        )
        picky = _plugin(mod_identifier="picky", dependencies=[_breaks("bundle", "*")])

        result = validate_plugin_set(
            server_type="fabric", mc_version="1.21", plugins=[picky, app, _row(host)]
        )

        assert [c.conflicts_with for c in result.conflicts] == (
            ["bundle"] if needed else []
        )

    @pytest.mark.parametrize(
        ("needs", "broken", "separate", "conflicts"),
        [
            # What Fabric Loader 0.16.9 does with these sets.
            pytest.param(("lib-api", ""), "lib", False, True, id="by-its-alias"),
            pytest.param(("lib", ""), "lib-api", False, True, id="by-its-id"),
            pytest.param(("lib-api", ""), "lib", True, False, id="another-copy-does"),
            pytest.param(
                ("lib-api", ">=2.0.0"), "lib", True, True, id="the-other-is-too-old"
            ),
        ],
    )
    def test_a_nested_mod_is_needed_by_any_of_its_names(
        self, needs: tuple[str, str], broken: str, separate: bool, conflicts: bool
    ) -> None:
        nested = [_fabric_jar("lib", "2.1.0", provides=["lib-api"])]
        if separate:
            nested.append(_fabric_jar("lib-api", "1.0.0"))
        result = validate_plugin_set(
            server_type="fabric",
            mc_version="1.21",
            plugins=[
                _plugin(mod_identifier="app", dependencies=[_needs(*needs)]),
                _plugin(mod_identifier="picky", dependencies=[_breaks(broken, "*")]),
                _row(_fabric_jar("bundle", "1.0.0", *nested)),
            ],
        )

        assert [(c.mod_id, c.conflicts_with) for c in result.conflicts] == (
            [("picky", broken)] if conflicts else []
        )

    @pytest.mark.parametrize(
        ("required", "broken", "conflicts"),
        [
            # What Fabric Loader 0.16.9 does with these sets.
            pytest.param([">=2.0.0"], [">=2.0.0"], ["p0"], id="the-usable-copy"),
            pytest.param([], [">=2.0.0"], [], id="the-copy-nobody-needs"),
            pytest.param([], [">=2.0.0", "<2.0.0"], ["p0", "p1"], id="one-copy-each"),
        ],
    )
    def test_a_break_is_judged_by_the_copies_the_requirements_accept(
        self, required: list[str], broken: list[str], conflicts: list[str]
    ) -> None:
        result = validate_plugin_set(
            server_type="fabric",
            mc_version="1.21",
            plugins=[
                *(
                    _plugin(mod_identifier="srv", dependencies=[_needs("lib", text)])
                    for text in required
                ),
                *(
                    _plugin(mod_identifier=f"p{i}", dependencies=[_breaks("lib", text)])
                    for i, text in enumerate(broken)
                ),
                _plugin(mod_identifier="lib", version="1.0.0"),
                _plugin(mod_identifier="lib", version="2.0.0"),
            ],
        )

        assert result == PluginValidation(
            conflicts=[
                Conflict(mod_id=name, conflicts_with="lib") for name in conflicts
            ]
        )

    @pytest.mark.parametrize(
        "version",
        [
            pytest.param("1." + "9" * 5000, id="5000-digits"),
            pytest.param("1.0.²", id="a-superscript-digit"),
        ],
    )
    def test_a_version_that_cannot_be_compared_is_not_a_finding(
        self, version: str
    ) -> None:
        # Rows as an import may carry them: the parser does not record a
        # version this long. The odd copy comes first, so it is compared.
        odd = _plugin(mod_identifier="lib", version=version)
        lib = _plugin(mod_identifier="lib", version="1.0.0")
        dependant = _plugin(
            mod_identifier="needs",
            dependencies=[_needs("lib", ">=1.0.0"), _breaks("lib", "<1.0.0")],
        )
        result = validate_plugin_set(
            server_type="fabric", mc_version="1.21", plugins=[dependant, odd, lib]
        )

        assert result.missing_deps == []
        assert result.version_unsatisfied == []
        assert result.conflicts == []

    def test_a_range_too_long_to_compare_is_not_a_finding(self) -> None:
        # Each range parses and decides 1.0.0 (or the server's 1.21), but is longer than
        # the cap, so it is unknown and not compared.
        pad = " >=0.0.0" * (MAX_RANGE_CHARS // 8)
        lib = _plugin(mod_identifier="lib", version="1.0.0")
        dependant = _plugin(
            mod_identifier="needs",
            mc_versions=[">=2.0.0" + pad],
            dependencies=[
                _needs("lib", ">=2.0.0" + pad),
                _breaks("lib", "<2.0.0" + pad),
            ],
        )
        result = validate_plugin_set(
            server_type="fabric", mc_version="1.21", plugins=[dependant, lib]
        )

        assert result.version_unsatisfied == []
        assert result.conflicts == []
        assert result.mc_mismatch == []

    def test_one_jar_has_at_most_128_entries_evaluated(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # A 6 KB jar declaring 3,189 requirements on its own id, each a 508-character
        # range no version meets. With the id at 8 versions of 127 characters,
        # validating them all took 25.8 s.
        version = ".".join(["1"] * 64)
        unmet = "||".join([">9.9"] * 85)
        depends = [{"id": "evil", "versions": unmet}] * 3189
        manifest = {
            "quilt_loader": {"id": "evil", "version": version, "depends": depends}
        }
        meta = parse_manifest(
            _jar({"quilt.mod.json": json.dumps(manifest)}), server_type="fabric"
        )
        jar = _plugin(
            mod_identifier=meta.mod_identifier, dependencies=meta.dependencies
        )
        jar.provided_versions = {"evil": [f"{version[:-1]}{i}" for i in range(8)]}
        evaluated = 0
        satisfies = ProvidedSet.satisfies

        def counted(self: ProvidedSet, *args: Any, **kwargs: Any) -> bool:
            nonlocal evaluated
            evaluated += 1
            return satisfies(self, *args, **kwargs)

        monkeypatch.setattr(ProvidedSet, "satisfies", counted)

        validate_plugin_set(server_type="fabric", mc_version="1.21", plugins=[jar])

        assert evaluated == 128


class TestConflicts:
    def test_marked_conflict_present_is_flagged(self) -> None:
        optifabric = _plugin(
            mod_identifier="optifabric",
            dependencies=[
                {
                    "mod_identifier": "sodium",
                    "version_range": "",
                    "required": False,
                    "conflict": True,
                }
            ],
        )
        sodium = _plugin(mod_identifier="sodium")
        result = validate_plugin_set(
            server_type="fabric", mc_version="1.21", plugins=[optifabric, sodium]
        )

        assert len(result.conflicts) == 1
        assert result.conflicts[0].mod_id == "optifabric"
        assert result.conflicts[0].conflicts_with == "sodium"

    @pytest.mark.parametrize("on_modrinth", [False, True])
    @pytest.mark.parametrize(
        ("breaker", "target", "conflicts"),
        [
            pytest.param(("both", False), ("both", True), False, id="breaker-disabled"),
            pytest.param(("both", True), ("both", False), False, id="target-disabled"),
            pytest.param(("server", True), ("client", True), False, id="apart"),
            pytest.param(("client", True), ("both", True), True, id="on-players"),
            pytest.param(("server", True), ("both", True), True, id="on-the-server"),
        ],
    )
    def test_plugins_conflict_only_where_both_load(
        self,
        breaker: tuple[PluginSide, bool],
        target: tuple[PluginSide, bool],
        conflicts: bool,
        on_modrinth: bool,
    ) -> None:
        srv = _plugin(
            mod_identifier="srv", dependencies=[] if on_modrinth else [_breaks("x", "")]
        )
        if on_modrinth:
            srv = replace(
                srv,
                source=PluginSource.MODRINTH,
                source_project_id="SRV",
                catalog_dependencies=[{"project_id": "X", "incompatible": True}],
            )
        x = replace(_plugin(mod_identifier="x"), source_project_id="X")
        result = validate_plugin_set(
            server_type="fabric",
            mc_version="1.21",
            plugins=[
                replace(srv, side=breaker[0], enabled=breaker[1]),
                replace(x, side=target[0], enabled=target[1]),
            ],
        )

        assert [(c.mod_id, c.conflicts_with) for c in result.conflicts] == (
            [("srv", "x")] if conflicts else []
        )

    @pytest.mark.parametrize(
        ("side", "enabled"),
        [
            pytest.param("both", False, id="disabled"),
            pytest.param("client", True, id="client"),
        ],
    )
    def test_a_copy_that_the_server_does_not_load_hides_no_conflict(
        self, side: PluginSide, enabled: bool
    ) -> None:
        srv = _plugin(mod_identifier="srv", dependencies=[_breaks("lib", "<2.0.0")])
        old = _plugin(mod_identifier="lib", version="1.0.0")
        new = _plugin(mod_identifier="lib", version="2.0.0")
        result = validate_plugin_set(
            server_type="fabric",
            mc_version="1.21",
            plugins=[srv, old, replace(new, side=side, enabled=enabled)],
        )

        assert [(c.mod_id, c.conflicts_with) for c in result.conflicts] == [
            ("srv", "lib")
        ]

    def test_marked_conflict_absent_is_not_flagged(self) -> None:
        optifabric = _plugin(
            mod_identifier="optifabric",
            dependencies=[
                {
                    "mod_identifier": "sodium",
                    "version_range": "",
                    "required": False,
                    "conflict": True,
                }
            ],
        )
        result = validate_plugin_set(
            server_type="fabric", mc_version="1.21", plugins=[optifabric]
        )

        assert result.conflicts == []

    def test_parsed_break_against_present_plugin_is_flagged(self) -> None:
        breaking = _plugin(
            mod_identifier="optifabric",
            dependencies=parse_manifest(
                _jar(
                    {
                        "fabric.mod.json": json.dumps(
                            {
                                "id": "optifabric",
                                "version": "1.0.0",
                                "breaks": {"sodium": "*"},
                            }
                        )
                    }
                ),
                server_type="fabric",
            ).dependencies,
        )
        sodium = _plugin(mod_identifier="sodium")
        result = validate_plugin_set(
            server_type="fabric", mc_version="1.21", plugins=[breaking, sodium]
        )

        assert len(result.conflicts) == 1
        assert result.conflicts[0].conflicts_with == "sodium"

    def test_break_range_out_of_range_is_not_flagged(self) -> None:
        # REI breaks cloth-config2 only below 6.2; Cloth Config v15.0.140 provides
        # cloth-config2 -- well above the range, so no conflict.
        rei = _plugin(
            mod_identifier="roughlyenoughitems",
            dependencies=parse_manifest(
                _jar(
                    {
                        "fabric.mod.json": json.dumps(
                            {
                                "id": "roughlyenoughitems",
                                "version": "1.0.0",
                                "breaks": {"cloth-config2": "<6.2-"},
                            }
                        )
                    }
                ),
                server_type="fabric",
            ).dependencies,
        )
        cloth = _plugin(
            mod_identifier="cloth-config",
            provides=["cloth-config2"],
            version="15.0.140",
        )
        result = validate_plugin_set(
            server_type="fabric", mc_version="1.21", plugins=[rei, cloth]
        )

        assert result.conflicts == []

    def test_break_range_in_range_is_flagged(self) -> None:
        # The same break edge fires when the present cloth-config2 (v6.1) falls inside
        # the declared ``<6.2`` break range.
        rei = _plugin(
            mod_identifier="roughlyenoughitems",
            dependencies=parse_manifest(
                _jar(
                    {
                        "fabric.mod.json": json.dumps(
                            {
                                "id": "roughlyenoughitems",
                                "version": "1.0.0",
                                "breaks": {"cloth-config2": "<6.2-"},
                            }
                        )
                    }
                ),
                server_type="fabric",
            ).dependencies,
        )
        cloth = _plugin(
            mod_identifier="cloth-config",
            provides=["cloth-config2"],
            version="6.1",
        )
        result = validate_plugin_set(
            server_type="fabric", mc_version="1.21", plugins=[rei, cloth]
        )

        assert len(result.conflicts) == 1
        assert result.conflicts[0].mod_id == "roughlyenoughitems"
        assert result.conflicts[0].conflicts_with == "cloth-config2"

    def test_break_empty_range_is_flagged_regardless_of_version(self) -> None:
        # An empty break range means "any version" -- still a conflict.
        breaking = _plugin(
            mod_identifier="optifabric",
            dependencies=[
                {
                    "mod_identifier": "sodium",
                    "version_range": "",
                    "required": False,
                    "conflict": True,
                }
            ],
        )
        sodium = _plugin(mod_identifier="sodium", version="0.5.99")
        result = validate_plugin_set(
            server_type="fabric", mc_version="1.21", plugins=[breaking, sodium]
        )

        assert len(result.conflicts) == 1
        assert result.conflicts[0].conflicts_with == "sodium"

    def test_catalog_incompatible_against_installed_project_is_flagged(self) -> None:
        # A Modrinth catalog ``incompatible`` edge, keyed by project_id, is flagged when
        # an installed plugin has that source_project_id; the finding reports that
        # plugin's mod_identifier.
        mod = _plugin(
            mod_identifier="mod-a",
            source=PluginSource.MODRINTH,
            source_project_id="MODA",
            catalog_dependencies=[_incompatible_catalog_dep("RIVAL")],
        )
        rival = _plugin(
            mod_identifier="rival",
            source=PluginSource.MODRINTH,
            source_project_id="RIVAL",
        )
        result = validate_plugin_set(
            server_type="fabric", mc_version="1.21", plugins=[mod, rival]
        )

        assert len(result.conflicts) == 1
        assert result.conflicts[0].mod_id == "mod-a"
        assert result.conflicts[0].conflicts_with == "rival"

    def test_catalog_incompatible_target_absent_is_not_flagged(self) -> None:
        mod = _plugin(
            mod_identifier="mod-a",
            source=PluginSource.MODRINTH,
            source_project_id="MODA",
            catalog_dependencies=[_incompatible_catalog_dep("RIVAL")],
        )
        result = validate_plugin_set(
            server_type="fabric", mc_version="1.21", plugins=[mod]
        )

        assert result.conflicts == []

    @pytest.mark.parametrize(
        ("mod_id", "rival_id", "expected"),
        [
            pytest.param(
                None,
                "rival",
                Conflict(mod_id="Mod A", conflicts_with="rival"),
                id="declaring-end-without-id",
            ),
            pytest.param(
                "mod-a",
                None,
                Conflict(mod_id="mod-a", conflicts_with="Rival"),
                id="target-end-without-id",
            ),
            pytest.param(
                None,
                None,
                Conflict(mod_id="Mod A", conflicts_with="Rival"),
                id="both-without-id",
            ),
        ],
    )
    def test_catalog_incompatible_between_plugins_without_a_mod_id_is_flagged(
        self, mod_id: str | None, rival_id: str | None, expected: Conflict
    ) -> None:
        # A catalog install whose jar gave no mod id is still an end of a catalog
        # incompatible edge, named by its display name.
        mod = replace(
            _plugin(
                mod_identifier=mod_id,
                source=PluginSource.MODRINTH,
                source_project_id="MODA",
                catalog_dependencies=[_incompatible_catalog_dep("RIVAL")],
            ),
            display_name="Mod A",
        )
        rival = replace(
            _plugin(
                mod_identifier=rival_id,
                source=PluginSource.MODRINTH,
                source_project_id="RIVAL",
            ),
            display_name="Rival",
        )
        result = validate_plugin_set(
            server_type="fabric", mc_version="1.21", plugins=[mod, rival]
        )

        assert result.conflicts == [expected]


class TestMcMismatch:
    def test_version_not_listed_is_flagged(self) -> None:
        plugin = _plugin(mod_identifier="sodium", mc_versions=["1.20.4"])
        result = validate_plugin_set(
            server_type="fabric", mc_version="1.21", plugins=[plugin]
        )

        assert len(result.mc_mismatch) == 1
        finding = result.mc_mismatch[0]
        assert finding.mod_id == "sodium"
        assert finding.mod_mc_versions == ["1.20.4"]
        assert finding.server_mc_version == "1.21"

    def test_version_listed_is_ok(self) -> None:
        plugin = _plugin(mod_identifier="sodium", mc_versions=["1.20.4", "1.21"])
        result = validate_plugin_set(
            server_type="fabric", mc_version="1.21", plugins=[plugin]
        )

        assert result.mc_mismatch == []

    def test_unconstrained_plugin_is_never_flagged(self) -> None:
        plugin = _plugin(mod_identifier="sodium", mc_versions=[])
        result = validate_plugin_set(
            server_type="fabric", mc_version="1.21", plugins=[plugin]
        )

        assert result.mc_mismatch == []

    @pytest.mark.parametrize("server_type", ["forge", "neoforge"])
    def test_forge_interval_covering_server_version_is_ok(
        self, server_type: str
    ) -> None:
        # A Forge or NeoForge mod declares its MC compat as a Maven interval;
        # the server version inside it must not be flagged (no false positive).
        mod = _plugin(mod_identifier="jei", mc_versions=["[1.20.4,1.21)"])
        result = validate_plugin_set(
            server_type=server_type, mc_version="1.20.4", plugins=[mod]
        )

        assert result.mc_mismatch == []

    def test_forge_interval_excluding_server_version_is_flagged(self) -> None:
        mod = _plugin(mod_identifier="jei", mc_versions=["[1.20.4,1.21)"])
        result = validate_plugin_set(
            server_type="forge", mc_version="1.21", plugins=[mod]
        )

        assert len(result.mc_mismatch) == 1


class TestPaperMcMismatch:
    # A Bukkit/Paper ``api-version`` is a major.minor *minimum floor*, not an exact
    # version: a server at any ``1.21.x`` (or newer) satisfies ``api-version: 1.21``; an
    # older minor does not.

    def test_patch_level_server_satisfies_api_version(self) -> None:
        plugin = _plugin(mod_identifier="EssentialsX", mc_versions=["1.21"])
        result = validate_plugin_set(
            server_type="paper", mc_version="1.21.1", plugins=[plugin]
        )

        assert result.mc_mismatch == []

    def test_exact_minor_server_satisfies_api_version(self) -> None:
        plugin = _plugin(mod_identifier="EssentialsX", mc_versions=["1.21"])
        result = validate_plugin_set(
            server_type="paper", mc_version="1.21.0", plugins=[plugin]
        )

        assert result.mc_mismatch == []

    def test_older_minor_server_is_flagged(self) -> None:
        plugin = _plugin(mod_identifier="EssentialsX", mc_versions=["1.21"])
        result = validate_plugin_set(
            server_type="paper", mc_version="1.20.4", plugins=[plugin]
        )

        assert len(result.mc_mismatch) == 1
        assert result.mc_mismatch[0].mod_id == "EssentialsX"

    def test_newer_minor_server_satisfies_api_version(self) -> None:
        plugin = _plugin(mod_identifier="EssentialsX", mc_versions=["1.21"])
        result = validate_plugin_set(
            server_type="paper", mc_version="1.22", plugins=[plugin]
        )

        assert result.mc_mismatch == []


def _paper_plugin(paper_plugin_yml: str) -> ServerPlugin:
    """The row an upload of a jar with ``paper_plugin_yml`` records, read by the real
    parser."""

    meta = parse_manifest(
        _jar({"paper-plugin.yml": paper_plugin_yml}), server_type="paper"
    )
    return _plugin(
        mod_identifier=meta.mod_identifier,
        provides=meta.provides,
        mc_versions=meta.mc_versions,
        dependencies=meta.dependencies,
    )


class TestPaperPluginDependencies:
    # Paper reads a paper plugin's dependencies from ``dependencies.server``, and takes
    # an entry without ``required`` for a required one.

    @pytest.mark.parametrize(
        "required", ["      required: true\n", ""], ids=["required", "default"]
    )
    def test_a_required_server_dependency_absent_is_flagged(
        self, required: str
    ) -> None:
        plugin = _paper_plugin(
            """\
name: Shop
version: 1.0.0
main: example.shop.Shop
api-version: '1.21'
dependencies:
  server:
    Vault:
      load: BEFORE
"""
            + required
        )
        result = validate_plugin_set(
            server_type="paper", mc_version="1.21.4", plugins=[plugin]
        )

        assert [(f.mod_id, f.depends_on) for f in result.missing_deps] == [
            ("Shop", "Vault")
        ]

    def test_an_optional_server_dependency_absent_is_not_flagged(self) -> None:
        # Paper does not read ``depend``, a ``plugin.yml`` key, in a paper-plugin.yml.
        plugin = _paper_plugin(
            """\
name: Shop
version: 1.0.0
main: example.shop.Shop
api-version: '1.21'
depend: [Vault]
dependencies:
  server:
    Vault:
      load: BEFORE
      required: false
"""
        )
        result = validate_plugin_set(
            server_type="paper", mc_version="1.21.4", plugins=[plugin]
        )

        assert result.missing_deps == []

    def test_a_flow_mapping_entry_is_read(self) -> None:
        plugin = _paper_plugin(
            """\
name: Shop
version: 1.0.0
main: example.shop.Shop
api-version: '1.21'
dependencies:
  server:
    Vault: {required: true}
    Economy: {load: BEFORE, required: false}
"""
        )
        result = validate_plugin_set(
            server_type="paper", mc_version="1.21.4", plugins=[plugin]
        )

        assert [(f.mod_id, f.depends_on) for f in result.missing_deps] == [
            ("Shop", "Vault")
        ]

    def test_the_legacy_list_is_read_as_paper_migrates_it(self) -> None:
        # Paper migrates this form (``LegacyPaperMeta``), and there an entry without
        # ``required`` is optional.
        plugin = _paper_plugin(
            """\
name: Shop
version: 1.0.0
main: example.shop.Shop
api-version: '1.21'
dependencies:
  - name: eco
    required: true
  - name: Vault
"""
        )
        result = validate_plugin_set(
            server_type="paper", mc_version="1.21.4", plugins=[plugin]
        )

        assert [(f.mod_id, f.depends_on) for f in result.missing_deps] == [
            ("Shop", "eco")
        ]

    @pytest.mark.parametrize(
        "entry",
        [
            '    Vault:\n      "required": false\n',
            "    Vault:\n      {required: false}\n",
        ],
        ids=["quoted-key", "flow-mapping-next-line"],
    )
    def test_other_spellings_of_required_false_are_read(self, entry: str) -> None:
        plugin = _paper_plugin(
            """\
name: Shop
version: 1.0.0
main: example.shop.Shop
api-version: '1.21'
dependencies:
  server:
"""
            + entry
        )
        result = validate_plugin_set(
            server_type="paper", mc_version="1.21.4", plugins=[plugin]
        )

        assert result.missing_deps == []

    def test_a_list_item_with_a_comment_is_read(self) -> None:
        # The comment holds ``: ``, which does not make the item a mapping.
        eco = _paper_plugin(
            """\
name: Eco
version: 2.0.0
main: example.eco.Eco
api-version: '1.21'
provides:
  - OldEco # alias: pre-2.0 name
"""
        )
        shop = _paper_plugin(
            """\
name: Shop
version: 1.0.0
main: example.shop.Shop
api-version: '1.21'
dependencies:
  server:
    OldEco:
      required: true
"""
        )
        result = validate_plugin_set(
            server_type="paper", mc_version="1.21.4", plugins=[eco, shop]
        )

        assert result.missing_deps == []


class TestFullyValidSet:
    def test_no_findings(self) -> None:
        sodium = _plugin(
            mod_identifier="sodium",
            mc_versions=["1.21"],
            dependencies=[_dep("fabric-api", required=True)],
        )
        fabric_api = _plugin(mod_identifier="fabric-api", mc_versions=["1.21"])
        result = validate_plugin_set(
            server_type="fabric", mc_version="1.21", plugins=[sodium, fabric_api]
        )

        assert result == PluginValidation()

    def test_empty_set_is_valid(self) -> None:
        result = validate_plugin_set(
            server_type="fabric", mc_version="1.21", plugins=[]
        )

        assert result == PluginValidation()


class TestMissingCatalogDeps:
    # A Modrinth-sourced plugin whose jar manifest declares no deps but whose
    # Modrinth catalog declares required deps (keyed by project_id). The canonical
    # case: Roughly Enough Items, manifest depends only on minecraft, catalog
    # requires Architectury / Cloth Config / Fabric API.

    def test_unsatisfied_catalog_dep_is_flagged(self) -> None:
        rei = _plugin(
            mod_identifier="roughlyenoughitems",
            source=PluginSource.MODRINTH,
            source_project_id="nfn13YXA",
            catalog_dependencies=[
                _catalog_dep("lhGA9TYQ", slug="architectury-api", title="Architectury")
            ],
        )
        result = validate_plugin_set(
            server_type="fabric", mc_version="1.21.1", plugins=[rei]
        )

        assert len(result.missing_catalog_deps) == 1
        finding = result.missing_catalog_deps[0]
        assert finding.mod_id == "roughlyenoughitems"
        assert finding.project_id == "lhGA9TYQ"
        assert finding.slug == "architectury-api"
        assert finding.title == "Architectury"
        # The manifest-driven missing-deps list is untouched.
        assert result.missing_deps == []

    def test_catalog_dep_satisfied_by_installed_project_id(self) -> None:
        rei = _plugin(
            mod_identifier="roughlyenoughitems",
            source=PluginSource.MODRINTH,
            source_project_id="nfn13YXA",
            catalog_dependencies=[_catalog_dep("lhGA9TYQ")],
        )
        architectury = _plugin(
            mod_identifier="architectury",
            source=PluginSource.MODRINTH,
            source_project_id="lhGA9TYQ",
        )
        result = validate_plugin_set(
            server_type="fabric", mc_version="1.21.1", plugins=[rei, architectury]
        )

        assert result.missing_catalog_deps == []

    def test_catalog_dep_satisfied_by_a_local_jar_whose_id_is_its_slug(
        self,
    ) -> None:
        # A jar uploaded by hand has no project id; its manifest id equals the
        # dependency's slug, so the dependency is present.
        chunky = _plugin(
            mod_identifier="chunky",
            source=PluginSource.MODRINTH,
            source_project_id="fALzjamp",
            catalog_dependencies=[
                _catalog_dep("P7dR8mSH", slug="fabric-api", title="Fabric API")
            ],
        )
        fabric_api = _plugin(mod_identifier="fabric-api")
        result = validate_plugin_set(
            server_type="fabric", mc_version="1.21.1", plugins=[chunky, fabric_api]
        )

        assert result.missing_catalog_deps == []

    def test_optional_catalog_dep_is_not_flagged(self) -> None:
        rei = _plugin(
            mod_identifier="roughlyenoughitems",
            source=PluginSource.MODRINTH,
            source_project_id="nfn13YXA",
            catalog_dependencies=[_catalog_dep("modmenu", required=False)],
        )
        result = validate_plugin_set(
            server_type="fabric", mc_version="1.21.1", plugins=[rei]
        )

        assert result.missing_catalog_deps == []

    def test_local_plugin_catalog_deps_are_ignored(self) -> None:
        # A local upload never carries catalog deps; even if some were present
        # they must not be evaluated (only Modrinth-sourced plugins are).
        local = _plugin(
            mod_identifier="some-mod",
            source=PluginSource.LOCAL,
            source_project_id=None,
            catalog_dependencies=[_catalog_dep("lhGA9TYQ")],
        )
        result = validate_plugin_set(
            server_type="fabric", mc_version="1.21.1", plugins=[local]
        )

        assert result.missing_catalog_deps == []


class TestClientProviders:
    # A client-side plugin's jar is cached and listed, but not on the server.
    # mod-a requires somelib by mod id and chunky by catalog project; hud, a
    # client-side mod itself, requires it by mod id too.
    _MOD_A = _plugin(
        mod_identifier="mod-a", dependencies=[_dep("somelib", required=True)]
    )
    _CHUNKY = _plugin(
        mod_identifier="chunky",
        source=PluginSource.MODRINTH,
        source_project_id="CHUNKY",
        catalog_dependencies=[_catalog_dep("SOMELIB", slug="somelib")],
    )
    _HUD = replace(
        _plugin(mod_identifier="hud", dependencies=[_dep("somelib", required=True)]),
        side="client",
    )
    _SOMELIB = replace(
        _plugin(
            mod_identifier="somelib",
            source=PluginSource.MODRINTH,
            source_project_id="SOMELIB",
        ),
        side="client",
    )

    def test_the_checklist_lists_what_only_a_client_plugin_provides(self) -> None:
        result = validate_plugin_set(
            server_type="fabric",
            mc_version="1.21",
            plugins=[self._MOD_A, self._CHUNKY, self._HUD, self._SOMELIB],
        )

        # hud reads no finding: both jars are on the client.
        assert result.missing_deps == [
            MissingDependency(mod_id="mod-a", depends_on="somelib", version_range="")
        ]
        assert result.missing_catalog_deps == [
            MissingCatalogDependency(
                mod_id="chunky", project_id="SOMELIB", slug="somelib", title=None
            )
        ]

    @pytest.mark.parametrize(
        ("requirers", "satisfied"),
        [
            ([_HUD, _MOD_A, _CHUNKY], {"somelib": False, "SOMELIB": False}),
            ([_HUD], {"somelib": True}),
        ],
        ids=["on-the-server", "client-only"],
    )
    async def test_resolve_satisfies_only_a_client_plugin_with_a_client_plugin(
        self, requirers: list[ServerPlugin], satisfied: dict[str, bool]
    ) -> None:
        plan = await resolve_closure(
            server_type="fabric",
            mc_version="1.21",
            plugins=[*requirers, self._SOMELIB],
            catalog=FakeCatalogProvider(),
        )

        assert {
            e.dep_identifier: e.status == "already_satisfied" for e in plan.entries
        } == satisfied

    async def test_each_requirer_is_judged_by_what_it_accepts(self) -> None:
        # hud loads the client copy of somelib. oldmod is disabled, so the disabled
        # copy on the server meets it. Neither needs that copy enabled.
        on_server = _plugin(
            mod_identifier="server-lib", provides=["somelib"], enabled=False
        )
        oldmod = replace(self._MOD_A, enabled=False)
        plugins = [self._HUD, oldmod, self._SOMELIB, on_server]

        result = validate_plugin_set(
            server_type="fabric", mc_version="1.21", plugins=plugins
        )
        plan = await resolve_closure(
            server_type="fabric",
            mc_version="1.21",
            plugins=plugins,
            catalog=FakeCatalogProvider(),
        )

        assert result.missing_deps == []
        assert [(e.dep_identifier, e.status) for e in plan.entries] == [
            ("somelib", "already_satisfied")
        ]


class TestDisabledProviders:
    def test_an_enabled_plugins_dependency_only_a_disabled_plugin_provides(
        self,
    ) -> None:
        # A disabled plugin's jar is <name>.jar.disabled, which the loader does not
        # load: it meets no enabled plugin's requirement, by mod id or by catalog
        # project. A disabled plugin's own requirement is judged against every row, so
        # mod-b reads no finding.
        mod_a = _plugin(
            mod_identifier="mod-a", dependencies=[_dep("fabric-api", required=True)]
        )
        chunky = _plugin(
            mod_identifier="chunky",
            source=PluginSource.MODRINTH,
            source_project_id="fALzjamp",
            catalog_dependencies=[
                _catalog_dep("P7dR8mSH", slug="fabric-api", title="Fabric API")
            ],
        )
        mod_b = _plugin(
            mod_identifier="mod-b",
            dependencies=[_dep("fabric-api", required=True)],
            enabled=False,
        )
        fabric_api = _plugin(
            mod_identifier="fabric-api",
            source=PluginSource.MODRINTH,
            source_project_id="P7dR8mSH",
            enabled=False,
        )
        result = validate_plugin_set(
            server_type="fabric",
            mc_version="1.21",
            plugins=[mod_a, chunky, mod_b, fabric_api],
        )

        assert result.missing_deps == [
            MissingDependency(
                mod_id="mod-a", depends_on="fabric-api", version_range="", disabled=True
            )
        ]
        assert result.missing_catalog_deps == [
            MissingCatalogDependency(
                mod_id="chunky",
                project_id="P7dR8mSH",
                slug="fabric-api",
                title="Fabric API",
                disabled=True,
            )
        ]
        assert result.version_unsatisfied == []

    async def test_a_catalog_dependency_is_found_by_a_slug_another_plugin_stored(
        self,
    ) -> None:
        # Only Chunky stored the project's slug, the mod id of the disabled jar uploaded
        # by hand; the other mod stored none. Both findings read disabled, as Resolve
        # plans needs_enable: both match a project by every slug any plugin stored for
        # it.
        chunky = _plugin(
            mod_identifier="chunky",
            source=PluginSource.MODRINTH,
            source_project_id="CHUNKY",
            catalog_dependencies=[_catalog_dep("P7dR8mSH", slug="fabric-api")],
        )
        other = _plugin(
            mod_identifier="other",
            source=PluginSource.MODRINTH,
            source_project_id="OTHER",
            catalog_dependencies=[_catalog_dep("P7dR8mSH")],
        )
        fabric_api = _plugin(mod_identifier="fabric-api", enabled=False)
        plugins = [chunky, other, fabric_api]

        result = validate_plugin_set(
            server_type="fabric", mc_version="1.21", plugins=plugins
        )
        plan = await resolve_closure(
            server_type="fabric",
            mc_version="1.21",
            plugins=plugins,
            catalog=FakeCatalogProvider(unavailable=True),
        )

        assert [(f.mod_id, f.disabled) for f in result.missing_catalog_deps] == [
            ("chunky", True),
            ("other", True),
        ]
        assert [(e.dep_identifier, e.status) for e in plan.entries] == [
            ("P7dR8mSH", "needs_enable")
        ]

    @pytest.mark.parametrize(
        ("provider_enabled", "findings", "status"),
        [
            pytest.param(False, [("other", True)], "needs_enable", id="disabled"),
            pytest.param(True, [], "already_satisfied", id="enabled"),
        ],
    )
    async def test_a_catalog_dependency_is_found_by_a_mod_id_equal_to_its_project_id(
        self,
        provider_enabled: bool,
        findings: list[tuple[str, bool]],
        status: str,
    ) -> None:
        # The requirer stored no slug, and a jar uploaded by hand declares the project
        # id as its mod id. The checklist finds the project there, as Resolve does
        # without the catalog.
        other = _plugin(
            mod_identifier="other",
            source=PluginSource.MODRINTH,
            source_project_id="OTHER",
            catalog_dependencies=[_catalog_dep("P7dR8mSH")],
        )
        provider = _plugin(mod_identifier="P7dR8mSH", enabled=provider_enabled)
        plugins = [other, provider]

        result = validate_plugin_set(
            server_type="fabric", mc_version="1.21", plugins=plugins
        )
        plan = await resolve_closure(
            server_type="fabric",
            mc_version="1.21",
            plugins=plugins,
            catalog=FakeCatalogProvider(unavailable=True),
        )

        assert [(f.mod_id, f.disabled) for f in result.missing_catalog_deps] == findings
        assert [(e.dep_identifier, e.status) for e in plan.entries] == [
            ("P7dR8mSH", status)
        ]

    @pytest.mark.parametrize("provider_enabled", [True, False])
    async def test_a_manifest_dependency_is_not_found_by_a_project_id(
        self, provider_enabled: bool
    ) -> None:
        # A jar declares a project id as a manifest dependency. The plugin that is that
        # catalog project provides another mod id, so it does not meet the dependency,
        # enabled or not: the checklist lists it missing, and Resolve plans neither
        # already_satisfied nor needs_enable.
        requirer = _plugin(
            mod_identifier="requirer",
            dependencies=[_dep("P7dR8mSH", required=True)],
        )
        provider = _plugin(
            mod_identifier="fabric-api",
            source=PluginSource.MODRINTH,
            source_project_id="P7dR8mSH",
            enabled=provider_enabled,
        )
        plugins = [requirer, provider]

        result = validate_plugin_set(
            server_type="fabric", mc_version="1.21", plugins=plugins
        )
        plan = await resolve_closure(
            server_type="fabric",
            mc_version="1.21",
            plugins=plugins,
            catalog=FakeCatalogProvider(unavailable=True),
        )

        assert result.missing_deps == [
            MissingDependency(
                mod_id="requirer",
                depends_on="P7dR8mSH",
                version_range="",
                disabled=False,
            )
        ]
        assert [(e.dep_identifier, e.status) for e in plan.entries] == [
            ("P7dR8mSH", "unresolvable")
        ]

    async def test_a_manifest_and_a_catalog_dependency_with_one_id_are_planned_apart(
        self,
    ) -> None:
        # One jar declares project P7dR8mSH's id as a manifest dependency, and another
        # plugin has a catalog dependency on that project, which only a disabled plugin
        # is. Each is planned by its own namespace's rule, as when it is alone, and says
        # which kind it is.
        m_requirer = _plugin(
            mod_identifier="m-requirer",
            dependencies=[_dep("P7dR8mSH", required=True)],
        )
        c_requirer = _plugin(
            mod_identifier="c-requirer",
            source=PluginSource.MODRINTH,
            source_project_id="CREQUIRE",
            catalog_dependencies=[_catalog_dep("P7dR8mSH")],
        )
        provider = _plugin(
            mod_identifier="other-mod",
            source=PluginSource.MODRINTH,
            source_project_id="P7dR8mSH",
            enabled=False,
        )

        plan = await resolve_closure(
            server_type="fabric",
            mc_version="1.21",
            plugins=[m_requirer, c_requirer, provider],
            catalog=FakeCatalogProvider(unavailable=True),
        )

        assert [
            (e.dep_identifier, e.status, e.disabled_providers) for e in plan.entries
        ] == [
            ("P7dR8mSH", "unresolvable", ()),
            ("P7dR8mSH", "needs_enable", ("other-mod",)),
        ]
        assert [e.kind for e in plan.entries] == ["manifest", "catalog"]

    async def test_a_catalog_dependency_of_a_plugin_without_a_mod_id(self) -> None:
        # A catalog install whose jar gave no mod id still stores its catalog
        # dependencies. The finding names it by its display name ("plugin", not the file
        # name "plugin.jar"), and reads disabled, as Resolve plans needs_enable.
        requirer = _plugin(
            mod_identifier=None,
            source=PluginSource.MODRINTH,
            source_project_id="CHUNKY",
            catalog_dependencies=[_catalog_dep("P7dR8mSH", slug="fabric-api")],
        )
        fabric_api = _plugin(
            mod_identifier="fabric-api",
            source=PluginSource.MODRINTH,
            source_project_id="P7dR8mSH",
            enabled=False,
        )
        plugins = [requirer, fabric_api]

        result = validate_plugin_set(
            server_type="fabric", mc_version="1.21", plugins=plugins
        )
        plan = await resolve_closure(
            server_type="fabric",
            mc_version="1.21",
            plugins=plugins,
            catalog=FakeCatalogProvider(unavailable=True),
        )

        assert result.missing_catalog_deps == [
            MissingCatalogDependency(
                mod_id="plugin",
                project_id="P7dR8mSH",
                slug="fabric-api",
                title=None,
                disabled=True,
            )
        ]
        assert [(e.dep_identifier, e.status) for e in plan.entries] == [
            ("P7dR8mSH", "needs_enable")
        ]


def test_ranges_past_the_bound_of_a_server_are_not_compared() -> None:
    # Ranges that each jar may hold took seconds to compare once many jars held them.
    fitting = MAX_SERVER_RANGE_CHARS // MAX_RANGE_CHARS

    def ranged(text: str) -> str:
        return text.ljust(MAX_RANGE_CHARS)

    plugins = [
        _plugin(
            mod_identifier=f"m{i}",
            mc_versions=[],
            dependencies=[_dep("lib", required=True, version_range=ranged(f">=9.{i}"))],
        )
        for i in range(fitting + 2)
    ]
    breaks = _dep("lib", required=False, version_range=ranged("<2"))
    breaks["conflict"] = True
    breaker = _plugin(
        mod_identifier="breaker", mc_versions=[ranged("<1.0")], dependencies=[breaks]
    )

    result = validate_plugin_set(
        server_type="fabric",
        mc_version="1.21.1",
        plugins=[_plugin(mod_identifier="lib", mc_versions=[]), *plugins, breaker],
    )

    assert len(result.version_unsatisfied) == fitting
    assert (result.conflicts, result.mc_mismatch) == ([], [])

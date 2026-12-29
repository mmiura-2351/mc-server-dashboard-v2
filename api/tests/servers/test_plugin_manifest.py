"""Tests for the jar manifest parser.

Builds tiny synthetic jars (zips) carrying one loader manifest each and asserts
the structured metadata extracted from them: mod identifier, provides, MC-version
compatibility, and dependencies. The parser is told which loader family to look
for (derived from the server's ``ServerType`` at ingest time), so a Forge server
reads ``META-INF/(neoforge.)mods.toml`` and a Paper server reads
``(paper-)plugin.yml``.

Jars are constructed programmatically with ``zipfile.ZipFile`` + ``io.BytesIO``
(the resource-pack zip test precedent).
"""

from __future__ import annotations

import io
import json
import logging
import random
import struct
import time
import tomllib
import zipfile
from collections.abc import Callable
from typing import NoReturn

import pytest

from mc_server_dashboard_api.servers.application.plugin_manifest import (
    ParsedManifest,
    parse_manifest,
    parse_manifest_at_ingest,
)
from mc_server_dashboard_api.servers.domain.errors import InvalidModJarError


def _make_jar(entries: dict[str, str | bytes]) -> bytes:
    """Build a jar (zip) in memory from {path: content} pairs."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, data in entries.items():
            zf.writestr(name, data)
    return buf.getvalue()


_MANIFEST = json.dumps({"id": "examplemod", "description": "lorem ipsum " * 60})


def _manifest_jar(method: int = zipfile.ZIP_DEFLATED) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", method) as zf:
        zf.writestr("fabric.mod.json", _MANIFEST)
        zf.writestr("Main.class", b"x")
    return buf.getvalue()


def _central_entry(jar: bytearray, name: bytes) -> int:
    """The offset of ``name``'s central-directory header in ``jar``."""
    at = jar.find(b"PK\x01\x02")
    while jar[at + 46 : at + 46 + struct.unpack_from("<H", jar, at + 28)[0]] != name:
        at = jar.find(b"PK\x01\x02", at + 4)
    return at


def _damaged_manifest(method: int) -> bytes:
    """A jar whose manifest's compressed bytes are overwritten past their start."""
    jar = bytearray(_manifest_jar(method))
    entry = _central_entry(jar, b"fabric.mod.json")
    (local,) = struct.unpack_from("<I", jar, entry + 42)
    name_len, extra_len = struct.unpack_from("<HH", jar, local + 26)
    start = local + 30 + name_len + extra_len
    jar[start + 4 : start + 20] = b"\xff" * 16
    return bytes(jar)


def _manifest_with_a_bad_local_header() -> bytes:
    """A jar whose manifest's local header has lost its signature."""
    jar = bytearray(_manifest_jar())
    jar[0:4] = b"XXXX"  # the manifest's local header is the jar's first bytes
    return bytes(jar)


def _encrypted_manifest() -> bytes:
    """A jar whose manifest is flagged encrypted (general-purpose bit 0)."""
    jar = bytearray(_manifest_jar())
    jar[_central_entry(jar, b"fabric.mod.json") + 8] |= 0x01
    jar[6] |= 0x01  # the manifest's local header is the jar's first bytes
    return bytes(jar)


def _zip64_offset_past_any_seek() -> bytes:
    """A jar whose manifest's zip64 local-header offset is 2**63."""
    jar = bytearray(_manifest_jar())
    entry = _central_entry(jar, b"fabric.mod.json")
    extra = struct.pack("<HHQ", 0x0001, 8, 2**63)
    jar[entry + 42 : entry + 46] = struct.pack("<I", 0xFFFFFFFF)
    jar[entry + 30 : entry + 32] = struct.pack("<H", len(extra))
    after_name = entry + 46 + len(b"fabric.mod.json")
    jar[after_name:after_name] = extra
    eocd = jar.rfind(b"PK\x05\x06")
    (cd_size,) = struct.unpack_from("<I", jar, eocd + 12)
    jar[eocd + 12 : eocd + 16] = struct.pack("<I", cd_size + len(extra))
    return bytes(jar)


def _utf8_flagged_undecodable_name() -> bytes:
    """A jar with a member flagged UTF-8 (bit 11) whose name is not UTF-8."""
    jar = bytearray(_manifest_jar())
    entry = _central_entry(jar, b"Main.class")
    jar[entry + 46 : entry + 50] = b"\xff\xfe\xfd\xfc"
    jar[entry + 9] |= 0x08
    return bytes(jar)


def _manifest_running_past_the_end() -> bytes:
    """A jar whose manifest claims more stored bytes than the jar holds.

    The other member's entry points at the manifest's local header too, so
    ``zipfile`` only warns about the overlap and reads on to the end.
    """
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_STORED) as zf:
        zf.writestr("fabric.mod.json", _MANIFEST)
        zf.writestr("Main.class", b"x")
    jar = bytearray(buf.getvalue())
    other = _central_entry(jar, b"Main.class")
    jar[other + 42 : other + 46] = struct.pack("<I", 0)
    manifest = _central_entry(jar, b"fabric.mod.json")
    jar[manifest + 20 : manifest + 28] = struct.pack("<II", 100_000, 100_000)
    return bytes(jar)


class TestFabric:
    def test_extracts_core_fields(self) -> None:
        manifest = {
            "schemaVersion": 1,
            "id": "examplemod",
            "version": "1.2.3",
            "depends": {
                "fabricloader": ">=0.15.0",
                "minecraft": "~1.20.4",
                "fabric-api": "*",
            },
            "recommends": {"modmenu": "*"},
            "breaks": {"oldmod": "<1.0.0"},
            "provides": ["examplemod-api"],
        }
        jar = _make_jar({"fabric.mod.json": json.dumps(manifest)})

        meta = parse_manifest(jar, server_type="fabric")

        assert meta.mod_identifier == "examplemod"
        assert meta.provides == ["examplemod-api"]

    def test_mc_versions_from_minecraft_depend(self) -> None:
        manifest = {
            "id": "m",
            "version": "1.0.0",
            "depends": {"minecraft": "~1.20.4"},
        }
        meta = parse_manifest(
            _make_jar({"fabric.mod.json": json.dumps(manifest)}), server_type="fabric"
        )
        assert meta.mc_versions == ["~1.20.4"]

    def test_mc_versions_accepts_list_range(self) -> None:
        manifest = {
            "id": "m",
            "version": "1.0.0",
            "depends": {"minecraft": [">=1.20", "<1.21"]},
        }
        meta = parse_manifest(
            _make_jar({"fabric.mod.json": json.dumps(manifest)}), server_type="fabric"
        )
        assert meta.mc_versions == [">=1.20", "<1.21"]

    def test_dependencies_exclude_loader_and_minecraft(self) -> None:
        manifest = {
            "id": "m",
            "version": "1.0.0",
            "depends": {
                "fabricloader": ">=0.15.0",
                "minecraft": "1.20.4",
                "mixinextras": ">=0.3.2",
                "java": ">=17",
                "fabric-api": ">=0.90.0",
            },
        }
        meta = parse_manifest(
            _make_jar({"fabric.mod.json": json.dumps(manifest)}), server_type="fabric"
        )
        deps = {d["mod_identifier"]: d for d in meta.dependencies}
        assert "fabricloader" not in deps
        assert "mixinextras" not in deps
        assert "minecraft" not in deps
        assert "java" not in deps
        assert deps["fabric-api"] == {
            "mod_identifier": "fabric-api",
            "version_range": ">=0.90.0",
            "required": True,
            "conflict": False,
        }

    def test_recommends_are_optional_dependencies(self) -> None:
        manifest = {
            "id": "m",
            "version": "1.0.0",
            "recommends": {"modmenu": "*"},
        }
        meta = parse_manifest(
            _make_jar({"fabric.mod.json": json.dumps(manifest)}), server_type="fabric"
        )
        deps = {d["mod_identifier"]: d for d in meta.dependencies}
        assert deps["modmenu"]["required"] is False

    def test_breaks_become_conflict_entries(self) -> None:
        manifest = {
            "id": "m",
            "version": "1.0.0",
            "breaks": {"oldmod": "<1.0.0"},
        }
        meta = parse_manifest(
            _make_jar({"fabric.mod.json": json.dumps(manifest)}), server_type="fabric"
        )
        deps = {d["mod_identifier"]: d for d in meta.dependencies}
        assert deps["oldmod"] == {
            "mod_identifier": "oldmod",
            "version_range": "<1.0.0",
            "required": False,
            "conflict": True,
        }

    def test_normal_deps_are_not_conflicts(self) -> None:
        manifest = {
            "id": "m",
            "version": "1.0.0",
            "depends": {"fabric-api": "*"},
        }
        meta = parse_manifest(
            _make_jar({"fabric.mod.json": json.dumps(manifest)}), server_type="fabric"
        )
        deps = {d["mod_identifier"]: d for d in meta.dependencies}
        assert deps["fabric-api"]["conflict"] is False


class TestSide:
    """Side auto-detection from the Fabric ``environment`` field."""

    def test_environment_client_maps_to_client(self) -> None:
        manifest = {"id": "m", "version": "1.0.0", "environment": "client"}
        meta = parse_manifest(
            _make_jar({"fabric.mod.json": json.dumps(manifest)}), server_type="fabric"
        )
        assert meta.side == "client"

    def test_environment_server_maps_to_server(self) -> None:
        manifest = {"id": "m", "version": "1.0.0", "environment": "server"}
        meta = parse_manifest(
            _make_jar({"fabric.mod.json": json.dumps(manifest)}), server_type="fabric"
        )
        assert meta.side == "server"

    def test_environment_star_maps_to_both(self) -> None:
        manifest = {"id": "m", "version": "1.0.0", "environment": "*"}
        meta = parse_manifest(
            _make_jar({"fabric.mod.json": json.dumps(manifest)}), server_type="fabric"
        )
        assert meta.side == "both"

    def test_missing_environment_defaults_to_both(self) -> None:
        manifest = {"id": "m", "version": "1.0.0"}
        meta = parse_manifest(
            _make_jar({"fabric.mod.json": json.dumps(manifest)}), server_type="fabric"
        )
        assert meta.side == "both"

    def test_forge_side_defaults_to_both(self) -> None:
        # Forge/NeoForge side hints are unreliable -> default both.
        toml = '[[mods]]\nmodId = "m"\nversion = "1.0.0"\n'
        meta = parse_manifest(
            _make_jar({"META-INF/mods.toml": toml}), server_type="forge"
        )
        assert meta.side == "both"


class TestQuilt:
    def test_quilt_parsed_on_fabric_server(self) -> None:
        # A Fabric server can run Quilt mods; the parser tries quilt.mod.json too.
        manifest = {
            "schema_version": 1,
            "quilt_loader": {
                "id": "examplemod",
                "version": "2.0.0",
                "depends": [
                    {"id": "quilt_base", "versions": ">=1.0.0"},
                    {"id": "minecraft", "versions": "1.20.4"},
                    {"id": "qsl", "versions": "*", "optional": True},
                ],
                "provides": [{"id": "examplemod-api"}],
            },
        }
        jar = _make_jar({"quilt.mod.json": json.dumps(manifest)})

        meta = parse_manifest(jar, server_type="fabric")

        assert meta.mod_identifier == "examplemod"
        assert meta.provides == ["examplemod-api"]
        assert meta.mc_versions == ["1.20.4"]
        deps = {d["mod_identifier"]: d for d in meta.dependencies}
        assert "minecraft" not in deps
        assert deps["quilt_base"]["required"] is True
        assert deps["qsl"]["required"] is False

    def test_quilt_breaks_become_conflict_entries(self) -> None:
        manifest = {
            "quilt_loader": {
                "id": "m",
                "version": "1.0.0",
                "breaks": [{"id": "oldmod", "versions": "<1.0.0"}],
            }
        }
        meta = parse_manifest(
            _make_jar({"quilt.mod.json": json.dumps(manifest)}), server_type="fabric"
        )
        deps = {d["mod_identifier"]: d for d in meta.dependencies}
        assert deps["oldmod"] == {
            "mod_identifier": "oldmod",
            "version_range": "<1.0.0",
            "required": False,
            "conflict": True,
        }


class TestForge:
    def test_extracts_core_fields(self) -> None:
        toml = """
modLoader = "javafml"
loaderVersion = "[47,)"

[[mods]]
modId = "examplemod"
version = "3.1.0"

[[dependencies.examplemod]]
modId = "forge"
mandatory = true
versionRange = "[47,)"
side = "BOTH"

[[dependencies.examplemod]]
modId = "minecraft"
mandatory = true
versionRange = "[1.20.4,1.21)"
side = "BOTH"

[[dependencies.examplemod]]
modId = "jei"
mandatory = false
versionRange = "*"
side = "BOTH"
"""
        jar = _make_jar({"META-INF/mods.toml": toml})

        meta = parse_manifest(jar, server_type="forge")

        assert meta.mod_identifier == "examplemod"
        assert meta.mc_versions == ["[1.20.4,1.21)"]
        deps = {d["mod_identifier"]: d for d in meta.dependencies}
        assert "forge" not in deps
        assert "minecraft" not in deps
        assert deps["jei"] == {
            "mod_identifier": "jei",
            "version_range": "*",
            "required": False,
            "conflict": False,
        }

    def test_incompatible_dependency_becomes_conflict(self) -> None:
        toml = """
[[mods]]
modId = "m"
version = "1.0.0"

[[dependencies.m]]
modId = "oldmod"
type = "incompatible"
versionRange = "[1.0,2.0)"
"""
        meta = parse_manifest(
            _make_jar({"META-INF/mods.toml": toml}), server_type="forge"
        )
        deps = {d["mod_identifier"]: d for d in meta.dependencies}
        assert deps["oldmod"] == {
            "mod_identifier": "oldmod",
            "version_range": "[1.0,2.0)",
            "required": False,
            "conflict": True,
        }

    @pytest.mark.parametrize(
        ("filename", "needed"),
        [
            ("META-INF/mods.toml", "mandatory = true"),
            ("META-INF/neoforge.mods.toml", 'type = "required"'),
        ],
    )
    def test_a_client_side_dependency_is_not_required(
        self, filename: str, needed: str
    ) -> None:
        toml = '[[mods]]\nmodId = "m"\nversion = "1.0.0"\n' + "".join(
            f'[[dependencies.m]]\nmodId = "{side.lower()}lib"\n{needed}\n'
            f'versionRange = "[1.0,)"\nside = "{side}"\n'
            for side in ("CLIENT", "SERVER", "BOTH")
        )

        meta = parse_manifest(_make_jar({filename: toml}), server_type="forge")

        assert {d["mod_identifier"]: d["required"] for d in meta.dependencies} == {
            "clientlib": False,
            "serverlib": True,
            "bothlib": True,
        }

    def test_a_client_side_incompatibility_is_not_a_conflict(self) -> None:
        toml = '[[mods]]\nmodId = "m"\nversion = "1.0.0"\n' + "".join(
            f'[[dependencies.m]]\nmodId = "{side.lower()}lib"\n'
            f'type = "incompatible"\nside = "{side}"\n'
            for side in ("CLIENT", "SERVER", "BOTH")
        )

        meta = parse_manifest(
            _make_jar({"META-INF/neoforge.mods.toml": toml}), server_type="forge"
        )

        assert {
            d["mod_identifier"]: (d["required"], d["conflict"])
            for d in meta.dependencies
        } == {
            "clientlib": (False, False),
            "serverlib": (False, True),
            "bothlib": (False, True),
        }

    def test_the_dependency_type_is_read_in_any_case(self) -> None:
        types = ("REQUIRED", "OPTIONAL", "Incompatible", "Discouraged")
        toml = '[[mods]]\nmodId = "m"\nversion = "1.0.0"\n' + "".join(
            f'[[dependencies.m]]\nmodId = "{kind.lower()}lib"\ntype = "{kind}"\n'
            for kind in types
        )

        meta = parse_manifest(
            _make_jar({"META-INF/neoforge.mods.toml": toml}), server_type="forge"
        )

        assert {
            d["mod_identifier"]: (d["required"], d["conflict"])
            for d in meta.dependencies
        } == {
            "requiredlib": (True, False),
            "optionallib": (False, False),
            "incompatiblelib": (False, True),
            "discouragedlib": (False, True),
        }

    def test_optional_dependency_is_not_conflict(self) -> None:
        toml = """
[[mods]]
modId = "m"
version = "1.0.0"

[[dependencies.m]]
modId = "jei"
mandatory = false
versionRange = "*"
"""
        meta = parse_manifest(
            _make_jar({"META-INF/mods.toml": toml}), server_type="forge"
        )
        deps = {d["mod_identifier"]: d for d in meta.dependencies}
        assert deps["jei"]["conflict"] is False
        assert deps["jei"]["required"] is False

    def test_neoforge_parsed_on_forge_server(self) -> None:
        # A Forge server reads both mods.toml and neoforge.mods.toml.
        toml = """
[[mods]]
modId = "neomod"
version = "1.0.0"

[[dependencies.neomod]]
modId = "neoforge"
type = "required"
versionRange = "[21,)"

[[dependencies.neomod]]
modId = "minecraft"
type = "required"
versionRange = "[1.21,1.22)"

[[dependencies.neomod]]
modId = "somelib"
type = "optional"
versionRange = "*"
"""
        meta = parse_manifest(
            _make_jar({"META-INF/neoforge.mods.toml": toml}), server_type="forge"
        )
        assert meta.mod_identifier == "neomod"
        assert meta.mc_versions == ["[1.21,1.22)"]
        deps = {d["mod_identifier"]: d for d in meta.dependencies}
        assert "neoforge" not in deps
        assert "minecraft" not in deps
        assert deps["somelib"]["required"] is False


_MOUSETWEAKS_TOML = """
[[mods]]
modId = "mousetweaks"
version = "${file.jarVersion}"
"""


class TestProvidedVersions:
    """The version the jar declares, for each id it provides."""

    @pytest.mark.parametrize(
        ("server_type", "entries", "expected"),
        [
            pytest.param(
                "fabric",
                {
                    "fabric.mod.json": json.dumps(
                        {
                            "id": "luckperms",
                            "version": "5.4.113",
                            "provides": ["luckperms-api"],
                        }
                    )
                },
                {"luckperms": ["5.4.113"], "luckperms-api": ["5.4.113"]},
                id="fabric",
            ),
            pytest.param(
                "fabric",
                {
                    "quilt.mod.json": json.dumps(
                        {"quilt_loader": {"id": "examplemod", "version": "2.0.0"}}
                    )
                },
                {"examplemod": ["2.0.0"]},
                id="quilt",
            ),
            pytest.param(
                "forge",
                {
                    "META-INF/mods.toml": _MOUSETWEAKS_TOML,
                    "META-INF/MANIFEST.MF": (
                        "Manifest-Version: 1.0\r\n"
                        "Implementation-Version: 2.25.1\r\n"
                        "\r\n"
                    ),
                },
                {"mousetweaks": ["2.25.1"]},
                id="forge-jar-version",
            ),
            pytest.param(
                "neoforge",
                {
                    "META-INF/mods.toml": _MOUSETWEAKS_TOML,
                    "META-INF/MANIFEST.MF": (
                        "Manifest-Version: 1.0\r\n"
                        "Implementation-Version: 2.25.1\r\n"
                        "\r\n"
                    ),
                },
                {"mousetweaks": ["2.25.1"]},
                id="neoforge-jar-version",
            ),
            # Without an Implementation-Version the version is unknown, not the
            # placeholder, which no range accepts.
            pytest.param(
                "forge",
                {"META-INF/mods.toml": _MOUSETWEAKS_TOML},
                {},
                id="forge-jar-version-unknown",
            ),
        ],
    )
    def test_the_jar_version_comes_back_for_each_provided_id(
        self, server_type: str, entries: dict[str, str | bytes], expected: object
    ) -> None:
        meta = parse_manifest(_make_jar(entries), server_type=server_type)

        assert meta.provided_versions == expected

    def test_provided_versions_stay_within_the_budget(self) -> None:
        # The jar's version is listed for each id it provides, so without a budget a
        # crafted 0.68 MB jar would store 83 MB.
        version = "1" + ".1" * 63
        ids = [f"alias-{i}" for i in range(1000)]
        jar = _make_jar(
            {
                "fabric.mod.json": json.dumps(
                    {"id": "bundle", "version": version, "provides": ids}
                )
            }
        )

        meta = parse_manifest_at_ingest(jar, loader="fabric")

        assert len(json.dumps(meta.provided_versions)) <= 64 * 1024
        assert meta.provided_versions["bundle"] == [version]
        # The ids past the budget have an unknown version: still provided.
        assert meta.provides == ids


def _quilt_jar_depending_on(count: int) -> bytes:
    """A Quilt jar ``evil`` declaring ``count`` dependencies, each a 508-character
    range, one id per entry."""

    unmet = "||".join([">9.9"] * 85)
    depends = [{"id": f"dep-{i}", "versions": unmet} for i in range(count)]
    manifest = {"quilt_loader": {"id": "evil", "version": "1.0", "depends": depends}}
    return _make_jar({"quilt.mod.json": json.dumps(manifest)})


class TestDependencyCap:
    """The dependency entries a jar keeps."""

    def test_a_manifest_past_the_cap_keeps_its_first_128_entries(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        with caplog.at_level(logging.WARNING):
            meta = parse_manifest(_quilt_jar_depending_on(3189), server_type="fabric")

        ids = [dep["mod_identifier"] for dep in meta.dependencies]
        assert ids == [f"dep-{i}" for i in range(128)]
        [warning] = [r for r in caplog.records if r.levelno == logging.WARNING]
        assert "'evil'" in warning.getMessage()
        assert "3061" in warning.getMessage()

    def test_a_manifest_at_the_cap_keeps_all_its_entries(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        with caplog.at_level(logging.WARNING):
            meta = parse_manifest(_quilt_jar_depending_on(128), server_type="fabric")

        assert len(meta.dependencies) == 128
        assert not [r for r in caplog.records if r.levelno == logging.WARNING]


def _fabric_jar_filled_by_its_id(dependencies: int) -> bytes:
    """A jar with a 2 MiB ``fabric.mod.json`` whose ``id`` fills what its
    ``dependencies`` missing dependencies leave."""

    def manifest(mod_id: str) -> str:
        depends = {f"missing-{i}": "*" for i in range(dependencies)}
        return json.dumps(
            {"schemaVersion": 1, "id": mod_id, "version": "1.0.0", "depends": depends}
        )

    mod_id = "a" * (2 * 1024 * 1024 - len(manifest("")))
    return _make_jar({"fabric.mod.json": manifest(mod_id)})


class TestModIdCap:
    """The longest own mod id a jar keeps."""

    def test_an_id_past_the_cap_is_neither_kept_nor_logged_whole(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        with caplog.at_level(logging.WARNING):
            meta = parse_manifest(
                _fabric_jar_filled_by_its_id(129), server_type="fabric"
            )

        assert len(meta.mod_identifier) <= 128
        assert caplog.records
        assert all("a" * 129 not in record.getMessage() for record in caplog.records)


def _filled_manifest(build: Callable[[str], dict[str, object]], letter: str) -> str:
    """``build(s)`` as JSON, with ``s`` as long as the 2 MiB manifest cap allows."""

    room = 2 * 1024 * 1024 - len(json.dumps(build("")))
    return json.dumps(build(letter * room))


# One server per crafted jar, the baseline, and one with 20 jars whose fields are each
# within any per-field cap.
_ISSUE_5020_SERVERS = (
    "baseline",
    "a-long-alias",
    "b-many-aliases",
    "c-long-nested-id",
    "d-long-dependency-id",
    "e-long-range",
    "f-long-minecraft",
    "many-x20",
)


def _issue_5020_jars(server: str) -> list[bytes]:
    """The jars the server ``server`` holds."""

    head = {"schemaVersion": 1, "version": "1.0.0"}

    def jar(manifest: str, extra: dict[str, str | bytes] | None = None) -> bytes:
        return _make_jar({"fabric.mod.json": manifest, **(extra or {})})

    if server == "baseline":
        manifest = {
            **head,
            "id": "probe-base",
            "provides": ["probe-alias"],
            "depends": {"probe-dep": ">=1.0.0"},
        }
        return [jar(json.dumps(manifest))]
    if server == "a-long-alias":
        return [
            jar(
                _filled_manifest(
                    lambda s: {**head, "id": "probe-a", "provides": [s]}, "a"
                )
            )
        ]
    if server == "b-many-aliases":
        aliases = [f"{i:05d}" + "b" * 95 for i in range(20161)]
        return [jar(json.dumps({**head, "id": "probe-b", "provides": aliases}))]
    if server == "c-long-nested-id":
        nested = _make_jar(
            {"fabric.mod.json": _filled_manifest(lambda s: {**head, "id": s}, "c")}
        )
        manifest = {**head, "id": "probe-c", "jars": [{"file": "META-INF/jars/n.jar"}]}
        return [jar(json.dumps(manifest), {"META-INF/jars/n.jar": nested})]
    if server == "d-long-dependency-id":
        return [
            jar(
                _filled_manifest(
                    lambda s: {**head, "id": "probe-d", "depends": {s: "*"}}, "d"
                )
            )
        ]
    if server == "e-long-range":
        return [
            jar(
                _filled_manifest(
                    lambda s: {**head, "id": "probe-e", "depends": {"probe-dep": s}},
                    "e",
                )
            )
        ]
    if server == "f-long-minecraft":
        return [
            jar(
                _filled_manifest(
                    lambda s: {**head, "id": "probe-f", "depends": {"minecraft": s}},
                    "f",
                )
            )
        ]
    assert server == "many-x20", server
    return [
        jar(
            json.dumps(
                {
                    **head,
                    "id": f"probe-m{k:02d}",
                    "provides": [f"{k:02d}{i:04d}" + "m" * 94 for i in range(600)],
                }
            )
        )
        for k in range(20)
    ]


class TestManifestFieldCaps:
    """The ids, ranges and Minecraft versions a jar keeps."""

    @pytest.mark.parametrize("server", _ISSUE_5020_SERVERS[1:-1])
    def test_a_crafted_jar_keeps_its_fields_within_their_caps(
        self, server: str
    ) -> None:
        [jar] = _issue_5020_jars(server)

        meta = parse_manifest(jar, server_type="fabric")

        assert meta.mod_identifier == f"probe-{server[0]}"
        assert all(len(pid) <= 128 for pid in meta.provides)
        assert len(json.dumps(meta.provides)) <= 64 * 1024
        for dep in meta.dependencies:
            assert len(str(dep["mod_identifier"])) <= 128
            assert len(str(dep["version_range"])) <= 512
        assert all(len(entry) <= 512 for entry in meta.mc_versions)
        assert len(json.dumps(meta.mc_versions)) <= 4 * 1024


class TestNestedJars:
    """The mods nested in a Fabric jar."""

    def test_a_nested_jar_over_the_cap_is_skipped(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from mc_server_dashboard_api.servers.application import plugin_manifest

        monkeypatch.setattr(plugin_manifest, "_MAX_NESTED_JAR_BYTES", 4096)
        big = _make_jar(
            {
                "fabric.mod.json": json.dumps({"id": "big-lib", "version": "1.0.0"}),
                # Random bytes do not compress, so the nested jar passes the cap.
                "Blob.class": random.Random(0).randbytes(8192),
            }
        )
        small = _make_jar(
            {"fabric.mod.json": json.dumps({"id": "small-lib", "version": "2.0.0"})}
        )
        jar = _make_jar(
            {
                "fabric.mod.json": json.dumps(
                    {
                        "id": "examplemod",
                        "version": "3.0.0",
                        "jars": [
                            {"file": "META-INF/jars/big-lib.jar"},
                            {"file": "META-INF/jars/small-lib.jar"},
                        ],
                    }
                ),
                "META-INF/jars/big-lib.jar": big,
                "META-INF/jars/small-lib.jar": small,
            }
        )

        meta = parse_manifest(jar, server_type="fabric")

        assert meta.mod_identifier == "examplemod"
        assert meta.provides == ["small-lib"]
        assert meta.provided_versions == {
            "examplemod": ["3.0.0"],
            "small-lib": ["2.0.0"],
        }

    @pytest.mark.parametrize(
        ("long_version", "listed"),
        [
            # A copy at a 20,001-character version beside a copy listed 511 times:
            # comparing them all would take a second, and a minute with aliases.
            pytest.param("1" + ".1" * 10_000, 511, id="listed-511-times"),
            # int() refuses a component of more than 4,300 digits.
            pytest.param("1." + "9" * 5000, 1, id="5000-digits"),
        ],
    )
    def test_a_version_too_long_to_compare_is_unknown(
        self, long_version: str, listed: int
    ) -> None:
        def lib(version: str) -> bytes:
            return _make_jar(
                {"fabric.mod.json": json.dumps({"id": "lib", "version": version})}
            )

        jar = _make_jar(
            {
                "fabric.mod.json": json.dumps(
                    {
                        "id": "bundle",
                        "version": "1.0.0",
                        "jars": [{"file": "META-INF/jars/long.jar"}]
                        + [{"file": "META-INF/jars/short.jar"}] * listed,
                    }
                ),
                "META-INF/jars/long.jar": lib(long_version),
                "META-INF/jars/short.jar": lib("1"),
            }
        )

        meta = parse_manifest_at_ingest(jar, loader="fabric")

        assert meta.provides == ["lib"]
        assert meta.provided_versions == {"bundle": ["1.0.0"]}


class TestPaper:
    def test_plugin_yml(self) -> None:
        yml = """
name: ExamplePlugin
version: 4.2.0
main: com.example.ExamplePlugin
api-version: '1.20'
depend: [Vault, WorldEdit]
softdepend: [PlaceholderAPI]
"""
        jar = _make_jar({"plugin.yml": yml})

        meta = parse_manifest(jar, server_type="paper")

        assert meta.mod_identifier == "ExamplePlugin"
        assert meta.mc_versions == ["1.20"]
        deps = {d["mod_identifier"]: d for d in meta.dependencies}
        assert deps["Vault"]["required"] is True
        assert deps["WorldEdit"]["required"] is True
        assert deps["PlaceholderAPI"]["required"] is False

    def test_plugin_yml_block_list_deps(self) -> None:
        yml = """
name: P
version: 1.0.0
depend:
  - Vault
  - WorldEdit
softdepend:
  - PlaceholderAPI
"""
        meta = parse_manifest(_make_jar({"plugin.yml": yml}), server_type="paper")
        deps = {d["mod_identifier"]: d for d in meta.dependencies}
        assert deps["Vault"]["required"] is True
        assert deps["PlaceholderAPI"]["required"] is False

    def test_plugin_yml_trailing_comments_stripped(self) -> None:
        # Trailing inline comments are common in real descriptors; they must not pollute
        # the scalar value.
        yml = """
name: ExamplePlugin # the plugin name
version: 4.2.0   # release
api-version: '1.20' # min server
"""
        meta = parse_manifest(_make_jar({"plugin.yml": yml}), server_type="paper")
        assert meta.mod_identifier == "ExamplePlugin"
        assert meta.mc_versions == ["1.20"]

    def test_plugin_yml_inline_list_dep_with_trailing_comment(self) -> None:
        # `depend: [Vault] # comment` must keep the dependency: the unquoted trailing
        # comment is stripped before the `]`-terminated list is parsed.
        yml = """
name: P
version: 1.0.0
depend: [Vault, WorldEdit] # needs these
"""
        meta = parse_manifest(_make_jar({"plugin.yml": yml}), server_type="paper")
        deps = {d["mod_identifier"]: d for d in meta.dependencies}
        assert deps["Vault"]["required"] is True
        assert deps["WorldEdit"]["required"] is True

    def test_plugin_yml_block_list_dep_with_trailing_comment(self) -> None:
        yml = """
name: P
version: 1.0.0
depend:
  - Vault # economy
  - WorldEdit
"""
        meta = parse_manifest(_make_jar({"plugin.yml": yml}), server_type="paper")
        deps = {d["mod_identifier"]: d for d in meta.dependencies}
        assert deps["Vault"]["required"] is True
        assert deps["WorldEdit"]["required"] is True

    def test_plugin_yml_hash_inside_quoted_scalar_kept(self) -> None:
        # A `#` inside a quoted scalar is not a comment and must be preserved.
        yml = 'name: "Foo # Bar"\nversion: 1.0.0\n'
        meta = parse_manifest(_make_jar({"plugin.yml": yml}), server_type="paper")
        assert meta.mod_identifier == "Foo # Bar"

    def test_plugin_yml_hash_without_leading_space_kept(self) -> None:
        # A `#` not preceded by whitespace does not begin a comment (YAML rule).
        yml = "name: Foo#Bar\nversion: 1.0.0\n"
        meta = parse_manifest(_make_jar({"plugin.yml": yml}), server_type="paper")
        assert meta.mod_identifier == "Foo#Bar"

    def test_paper_manifest_side_is_server(self) -> None:
        """Paper plugins are always server-side only."""
        yml = "name: P\nversion: 1.0.0\n"
        meta = parse_manifest(_make_jar({"plugin.yml": yml}), server_type="paper")
        assert meta.side == "server"

    def test_paper_plugin_yml_preferred(self) -> None:
        paper_yml = "name: NewStyle\nversion: 1.0.0\n"
        plugin_yml = "name: OldStyle\nversion: 0.0.1\n"
        meta = parse_manifest(
            _make_jar({"plugin.yml": plugin_yml, "paper-plugin.yml": paper_yml}),
            server_type="paper",
        )
        assert meta.mod_identifier == "NewStyle"


class TestLoaderTargeting:
    def test_paper_server_ignores_fabric_manifest(self) -> None:
        # A Paper server reads only the plugin descriptor: a stray fabric.mod.json
        # must not be picked up.
        fabric = json.dumps({"id": "fabricmod", "version": "1.0.0"})
        plugin = "name: RealPlugin\nversion: 1.0.0\n"
        jar = _make_jar({"fabric.mod.json": fabric, "plugin.yml": plugin})
        meta = parse_manifest(jar, server_type="paper")
        assert meta.mod_identifier == "RealPlugin"

    def test_fabric_server_ignores_plugin_yml(self) -> None:
        fabric = json.dumps({"id": "realmod", "version": "1.0.0"})
        plugin = "name: StrayPlugin\nversion: 0.0.1\n"
        jar = _make_jar({"fabric.mod.json": fabric, "plugin.yml": plugin})
        meta = parse_manifest(jar, server_type="fabric")
        assert meta.mod_identifier == "realmod"


class TestUnknownAndGarbled:
    def test_no_manifest_returns_empty(self) -> None:
        jar = _make_jar({"META-INF/MANIFEST.MF": "Manifest-Version: 1.0\n"})
        meta = parse_manifest(jar, server_type="fabric")
        assert meta == ParsedManifest.empty()
        assert meta.mod_identifier == ""

    def test_garbled_fabric_json_returns_empty(self) -> None:
        jar = _make_jar({"fabric.mod.json": "{ this is not json"})
        meta = parse_manifest(jar, server_type="fabric")
        assert meta.mod_identifier == ""

    def test_garbled_forge_toml_returns_empty(self) -> None:
        jar = _make_jar({"META-INF/mods.toml": "this = = not toml"})
        meta = parse_manifest(jar, server_type="forge")
        assert meta.mod_identifier == ""

    def test_fabric_without_id_returns_empty(self) -> None:
        jar = _make_jar({"fabric.mod.json": json.dumps({"version": "1.0.0"})})
        meta = parse_manifest(jar, server_type="fabric")
        assert meta.mod_identifier == ""

    # A huge integer raises ``ValueError`` and deep nesting ``RecursionError`` from the
    # JSON and TOML parsers, not their decode errors.
    @pytest.mark.parametrize(
        ("server_type", "member", "body"),
        [
            pytest.param(
                "fabric",
                "fabric.mod.json",
                '{"id": "x", "v": ' + "9" * 5000 + "}",
                id="fabric-huge-int",
            ),
            pytest.param(
                "fabric", "fabric.mod.json", "[" * 200_000, id="fabric-deep-nesting"
            ),
            pytest.param(
                "fabric",
                "quilt.mod.json",
                '{"quilt_loader": {"id": "x"}, "v": ' + "9" * 5000 + "}",
                id="quilt-huge-int",
            ),
            pytest.param(
                "fabric", "quilt.mod.json", "[" * 200_000, id="quilt-deep-nesting"
            ),
            pytest.param(
                "forge",
                "META-INF/mods.toml",
                "v = " + "9" * 5000 + "\n",
                id="forge-huge-int",
            ),
            pytest.param(
                "forge",
                "META-INF/mods.toml",
                "v = " + "[" * 200_000 + "\n",
                id="forge-deep-nesting",
            ),
        ],
    )
    def test_manifest_the_parser_cannot_hold_returns_empty(
        self, server_type: str, member: str, body: str
    ) -> None:
        jar = _make_jar({member: body})
        meta = parse_manifest(jar, server_type=server_type)
        assert meta == ParsedManifest.empty()


class TestInvalidJar:
    def test_non_zip_bytes_raise(self) -> None:
        with pytest.raises(InvalidModJarError):
            parse_manifest(b"not a zip at all", server_type="fabric")

    def test_empty_bytes_raise(self) -> None:
        with pytest.raises(InvalidModJarError):
            parse_manifest(b"", server_type="fabric")

    # Each jar passes ``is_zipfile`` but does not read back: the class ``zipfile``
    # raises for it is in its id.
    @pytest.mark.parametrize(
        "jar",
        [
            pytest.param(_manifest_with_a_bad_local_header(), id="BadZipFile"),
            pytest.param(_damaged_manifest(zipfile.ZIP_DEFLATED), id="zlib.error"),
            pytest.param(_encrypted_manifest(), id="RuntimeError-encrypted"),
            pytest.param(_zip64_offset_past_any_seek(), id="OverflowError"),
            pytest.param(_utf8_flagged_undecodable_name(), id="UnicodeDecodeError"),
            pytest.param(
                _manifest_running_past_the_end(),
                id="EOFError",
                marks=pytest.mark.filterwarnings("ignore:Overlapped entries"),
            ),
        ],
    )
    def test_unreadable_zip_raises(self, jar: bytes) -> None:
        with pytest.raises(InvalidModJarError):
            parse_manifest(jar, server_type="fabric")


class TestManifestCost:
    @pytest.mark.parametrize(
        "toml",
        [
            pytest.param("a." * 10_000 + "a=1", id="one-dotted-key"),
            pytest.param(
                "[" + "a." * 600 + "a]\n" + "".join(f"k{i}=1\n" for i in range(2000)),
                id="keys-below-a-dotted-header",
            ),
            pytest.param("".join(f"[t{i}]\n" for i in range(40_000)), id="too-long"),
        ],
    )
    def test_a_costly_toml_manifest_is_not_parsed(
        self, toml: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # ``tomllib``'s time and memory grow with the square of a dotted key's parts:
        # the first manifest took 404 MiB from a jar of 179 bytes.
        def parsed(raw: str) -> NoReturn:
            raise AssertionError("a costly manifest was parsed")

        monkeypatch.setattr(tomllib, "loads", parsed)
        jar = _make_jar({"META-INF/mods.toml": toml})

        assert parse_manifest(jar, server_type="forge") == ParsedManifest.empty()

    def test_a_long_continued_attribute_is_read_in_linear_time(self) -> None:
        # Joining the lines one by one took about 7 s of CPU for this one.
        jar = _make_jar(
            {
                "META-INF/mods.toml": _MOUSETWEAKS_TOML,
                "META-INF/MANIFEST.MF": "A: "
                + "x" * 2**19
                + "\n"
                + " a\n" * 2**17
                + "Implementation-Version: 2.\n 26\n",
            }
        )

        started = time.thread_time()
        manifest = parse_manifest(jar, server_type="forge")
        assert time.thread_time() - started < 1
        assert manifest.provided_versions["mousetweaks"] == ["2.26"]


class TestZipSafety:
    def test_too_many_entries_raise(self) -> None:
        from mc_server_dashboard_api.servers.application import plugin_manifest

        entries: dict[str, str | bytes] = {
            f"f{i}.txt": b"x" for i in range(plugin_manifest._MAX_ENTRY_COUNT + 1)
        }
        with pytest.raises(InvalidModJarError):
            parse_manifest(_make_jar(entries), server_type="fabric")

    @pytest.mark.parametrize("declared", ["every-entry", "one-entry"])
    def test_too_many_entries_are_refused_before_the_directory_is_parsed(
        self, declared: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Opening a zip builds an entry for every record in its central directory, about
        # 2.7 us each, so seconds for a crafted jar near the cap. ``ZipFile`` reads the
        # directory's bytes and ignores the count the end record declares, so a jar
        # whose end record declares one entry is refused as well.
        from mc_server_dashboard_api.servers.application import plugin_manifest

        monkeypatch.setattr(plugin_manifest, "_MAX_ENTRY_COUNT", 2)
        jar = _make_jar({"fabric.mod.json": _MANIFEST, "a.class": "a", "b.class": "b"})
        if declared == "one-entry":
            out = bytearray(jar)
            struct.pack_into("<HH", out, out.rfind(b"PK\x05\x06") + 8, 1, 1)
            jar = bytes(out)

        def opened(*args: object, **kwargs: object) -> NoReturn:
            raise AssertionError("ZipFile parsed the directory before the cap")

        monkeypatch.setattr(zipfile, "ZipFile", opened)

        with pytest.raises(InvalidModJarError, match="too many entries"):
            parse_manifest(jar, server_type="fabric")

    def test_decompression_bomb_raises(self) -> None:
        from mc_server_dashboard_api.servers.application import plugin_manifest

        bomb = b"\x00" * (plugin_manifest._MAX_MANIFEST_BYTES + 1)
        entries: dict[str, str | bytes] = {"fabric.mod.json": bomb}
        with pytest.raises(InvalidModJarError):
            parse_manifest(_make_jar(entries), server_type="fabric")

    # ``zipfile`` inflates a bzip2 or LZMA member with no limit per read, so one read
    # could pass the size cap many times over. A JVM reads only stored and deflated
    # members, so one in another method is refused before it is opened, as one past the
    # cap is.
    @pytest.mark.parametrize(
        "method",
        [
            pytest.param(zipfile.ZIP_BZIP2, id="bzip2"),
            pytest.param(zipfile.ZIP_LZMA, id="lzma"),
        ],
    )
    def test_a_member_no_jvm_reads_is_refused_before_it_is_opened(
        self, method: int, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        jar = _manifest_jar(method)

        def opened(*args: object, **kwargs: object) -> NoReturn:
            raise AssertionError("the member was opened to be decompressed")

        monkeypatch.setattr(zipfile.ZipFile, "open", opened)

        with pytest.raises(InvalidModJarError):
            parse_manifest(jar, server_type="fabric")

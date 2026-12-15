"""Detection of an archive's server type and version on import (issue #4988).

An archive this system did not export, imported without ``server_type`` or
``mc_version``, gets the missing one from the archive: the type from the names
of its members, the version from its world's ``level.dat``. The reader of
``level.dat`` reads bytes the uploader chose, so each bound it keeps is pinned
here with the import's answer when it trips.

``import_fixtures/level-1.20.4.dat`` was written by nbtlib 2.0.4, a library
independent of the reader, with the tags a Minecraft 1.20.4 dedicated server
writes (Minecraft Wiki, "Java Edition level format": ``Data``, ``DataVersion``
3700, ``WorldGenSettings``, ``GameRules``, ``DragonFight``, ...), ``Version``
after the nested compounds and lists, so the reader passes them all to reach
it. The other files are built here, byte by byte, to break one bound each.
"""

from __future__ import annotations

import gzip
import io
import struct
import tracemalloc
import uuid
from pathlib import Path
from typing import Any

import pytest

from mc_server_dashboard_api.servers.adapters.cronsim_next_run_calculator import (
    CronsimNextRunCalculator,
)
from mc_server_dashboard_api.servers.application.export_import import ImportServer
from mc_server_dashboard_api.servers.application.import_detection import (
    MAX_LEVEL_DAT_BYTES,
    MAX_NBT_DEPTH,
    MAX_NBT_TAGS,
    detected_server_type,
    level_dat_version,
)
from mc_server_dashboard_api.servers.application.manage_server import CreateServer
from mc_server_dashboard_api.servers.domain.entities import Server
from mc_server_dashboard_api.servers.domain.errors import ImportSourceError
from mc_server_dashboard_api.servers.domain.value_objects import (
    CommunityId,
    ServerType,
)
from tests.servers.fakes import (
    FakeClock,
    FakeFileStore,
    FakeUnitOfWork,
    FakeVersionValidator,
)
from tests.servers.test_export_import import _NOW, _PORT_RANGE, _zip

_LEVEL_DAT_1_20_4 = (
    Path(__file__).parent / "import_fixtures" / "level-1.20.4.dat"
).read_bytes()

# --- NBT, written here for the files the fixture is not ----------------------


def _named(kind: int, name: bytes, payload: bytes) -> bytes:
    return bytes([kind]) + struct.pack(">H", len(name)) + name + payload


def _compound(*entries: bytes) -> bytes:
    return b"".join(entries) + b"\x00"


def _string(text: bytes) -> bytes:
    return struct.pack(">H", len(text)) + text


def _length(count: int) -> bytes:
    return struct.pack(">i", count)


def _data(name: bytes) -> bytes:
    """A ``Data`` compound whose ``Version`` is named ``name``."""

    version = _compound(
        _named(3, b"Id", _length(3120)),
        _named(8, b"Name", _string(name)),
        _named(8, b"Series", _string(b"main")),
        _named(1, b"Snapshot", b"\x00"),
    )
    return _named(10, b"Data", _compound(_named(10, b"Version", version)))


def _level_dat(*before: bytes, name: bytes = b"1.20.4", level: int = 9) -> bytes:
    """A gzipped level.dat: ``before``, then a ``Data`` naming ``name``."""

    return gzip.compress(_named(10, b"", _compound(*before, _data(name))), level)


# Compounds in compounds below the root, the innermost at level 513: the root
# is at level 1.
_TOO_DEEP = (
    _named(10, b"a", b"".join(_named(10, b"a", b"") for _ in range(MAX_NBT_DEPTH - 1)))
    + b"\x00" * MAX_NBT_DEPTH
)

# --- the server type, from the names below R --------------------------------

# Each layout as its installer or first start leaves it, less what no rule reads.
# Paper 1.20.6 to 1.21.11 unpack these beside NeoForge's own libraries
# (``META-INF/libraries.list`` of paper-1.21.1-133.jar).
_PAPER_LIBRARIES = [
    "libraries/net/neoforged/AutoRenamingTool/2.0.3/AutoRenamingTool-2.0.3.jar",
    "libraries/net/neoforged/installertools/cli-utils/2.1.4/cli-utils-2.1.4.jar",
    "libraries/net/neoforged/javadoctor/gson-io/2.0.17/gson-io-2.0.17.jar",
    "libraries/net/neoforged/javadoctor/spec/2.0.17/spec-2.0.17.jar",
    "libraries/net/neoforged/srgutils/1.0.9/srgutils-1.0.9.jar",
]
_PAPER = [
    "server.properties",
    "bukkit.yml",
    "spigot.yml",
    "commands.yml",
    "config/paper-global.yml",
    "cache/mojang_1.21.1.jar",
    "versions/1.21.1/paper-1.21.1.jar",
    *_PAPER_LIBRARIES,
    "plugins/EssentialsX.jar",
]
_FABRIC = [
    "server.properties",
    ".fabric/server/1.20.4-server.jar",
    ".fabric/server/fabric-loader-server-0.15.3-minecraft-1.20.4.jar",
    "libraries/net/fabricmc/fabric-loader/0.15.3/fabric-loader-0.15.3.jar",
    "libraries/net/fabricmc/intermediary/1.20.4/intermediary-1.20.4.jar",
    "mods/fabric-api.jar",
]
_FORGE = [
    "server.properties",
    "run.sh",
    "user_jvm_args.txt",
    "libraries/net/minecraftforge/forge/1.20.1-47.2.0/unix_args.txt",
    "mods/create.jar",
]
_VANILLA = [
    "server.properties",
    "eula.txt",
    "server.jar",
    "versions/1.20.4/server-1.20.4.jar",
    "libraries/com/mojang/brigadier/1.2.9/brigadier-1.2.9.jar",
    "world/level.dat",
]


@pytest.mark.parametrize(
    ("paths", "expected"),
    [
        pytest.param(_FORGE, ServerType.FORGE, id="forge-libraries"),
        pytest.param(
            ["server.properties", "forge-1.12.2-14.23.5.2860.jar", "mods/ic2.jar"],
            ServerType.FORGE,
            id="forge-legacy-jar",
        ),
        pytest.param(
            ["server.properties", "fabric-server-launcher.properties"],
            ServerType.FABRIC,
            id="fabric-launcher-properties",
        ),
        pytest.param(_FABRIC, ServerType.FABRIC, id="fabric-loader-library"),
        pytest.param(_PAPER, ServerType.PAPER, id="paper"),
        pytest.param(
            ["server.properties", "bukkit.yml", "spigot.yml", "purpur.yml"],
            ServerType.PAPER,
            id="purpur",
        ),
        pytest.param(_VANILLA, ServerType.VANILLA, id="vanilla"),
        pytest.param(
            [*_VANILLA, "world/forge-1.20.1.jar", "config/bukkit.yml"],
            ServerType.VANILLA,
            id="markers-not-at-the-root",
        ),
        pytest.param([*_VANILLA, "mods/sodium.jar"], None, id="a-mod-and-no-marker"),
        pytest.param(
            [*_VANILLA, "plugins/sub/Old.JAR.disabled"],
            None,
            id="a-disabled-plugin-and-no-marker",
        ),
        pytest.param(
            [
                "server.properties",
                "run.sh",
                "libraries/net/neoforged/neoforge/20.4.80/unix_args.txt",
            ],
            None,
            id="neoforge",
        ),
        pytest.param(
            [
                "server.properties",
                "run.sh",
                "libraries/net/neoforged/forge/1.20.1-47.1.106/unix_args.txt",
            ],
            None,
            id="neoforge-1.20.1",
        ),
        pytest.param(
            [
                "server.properties",
                "quilt-server-launch.jar",
                "libraries/org/quiltmc/quilt-loader/0.23.1/quilt-loader-0.23.1.jar",
                "libraries/net/fabricmc/intermediary/1.20.4/intermediary-1.20.4.jar",
            ],
            None,
            id="quilt",
        ),
        pytest.param(
            ["level.dat", "region/r.0.0.mca", "bukkit.yml"], None, id="a-world"
        ),
    ],
)
def test_the_type_of_a_server_folder_is_read_from_its_names(
    paths: list[str], expected: ServerType | None
) -> None:
    assert detected_server_type(set(paths)) is expected


# --- the import -------------------------------------------------------------


async def _import(
    members: dict[str, bytes],
    uow: FakeUnitOfWork,
    store: FakeFileStore,
    *,
    validator: FakeVersionValidator | None = None,
    **fields: Any,
) -> Server:
    """Import an archive of ``members``, sending only the ``fields`` given."""

    return await ImportServer(
        create_server=CreateServer(
            uow=uow,
            clock=FakeClock(_NOW),
            version_validator=validator or FakeVersionValidator(),
            file_store=store,
            port_range=_PORT_RANGE,
        ),
        file_store=store,
        calculator=CronsimNextRunCalculator(),
    )(
        community_id=CommunityId(uuid.uuid4()),
        name="fresh",
        content=io.BytesIO(_zip(members)),
        **fields,
    )


# A Paper server folder as the Finder zips it, in one folder, whose world is
# the one its level-name names; the default world's folder beside it holds an
# older world.
_PAPER_FOLDER = {
    f"survival/{path}": data
    for path, data in {
        "server.properties": b"motd=hi\nlevel-name=smp\n",
        "bukkit.yml": b"settings:\n  allow-end: true\n",
        "spigot.yml": b"config-version: 12\n",
        "config/paper-global.yml": b"_version: 29\n",
        **dict.fromkeys(_PAPER_LIBRARIES, b"jar"),
        "smp/level.dat": _LEVEL_DAT_1_20_4,
        "smp/region/r.0.0.mca": b"region",
        "world/level.dat": _level_dat(name=b"1.19.2"),
    }.items()
}


async def test_a_paper_folder_imported_with_no_fields_is_paper_of_its_world() -> None:
    validator = FakeVersionValidator(offered={"paper": {"1.20.4"}})
    store = FakeFileStore()

    server = await _import(_PAPER_FOLDER, FakeUnitOfWork(), store, validator=validator)

    assert (server.server_type, server.mc_version) == (ServerType.PAPER, "1.20.4")
    # The detected pair passes the create's validator, as a given one does.
    assert validator.calls == [("paper", "1.20.4")]
    assert store.files["smp/level.dat"] == _LEVEL_DAT_1_20_4


@pytest.mark.parametrize(
    ("fields", "expected"),
    [
        ({"server_type": "fabric"}, ("fabric", "1.20.4")),
        ({"mc_version": "1.21.1"}, ("paper", "1.21.1")),
        ({"server_type": "fabric", "mc_version": "1.21.1"}, ("fabric", "1.21.1")),
    ],
)
async def test_a_field_given_wins_over_what_the_archive_says(
    fields: dict[str, str], expected: tuple[str, str]
) -> None:
    validator = FakeVersionValidator()

    server = await _import(
        _PAPER_FOLDER, FakeUnitOfWork(), FakeFileStore(), validator=validator, **fields
    )

    assert (server.server_type.value, server.mc_version) == expected
    assert validator.calls == [expected]


class _CountingReader(io.BytesIO):
    """Bytes, counting those read."""

    read_bytes = 0

    def read(self, size: int | None = -1) -> bytes:
        chunk = super().read(size)
        self.read_bytes += len(chunk)
        return chunk


def _bedrock_level_dat() -> bytes:
    """A Bedrock level.dat: an 8-byte header, then little-endian NBT, unzipped."""

    nbt = (
        b"\x0a\x00\x00"
        + b"\x08\x09\x00LevelName\x05\x00world"
        + b"\x03\x0e\x00StorageVersion"
        + struct.pack("<i", 10)
        + b"\x00"
    )
    return struct.pack("<ii", 10, len(nbt)) + nbt


_MIB = 1024 * 1024
# 17 MiB of byte arrays, to come before the version.
_BULK = tuple(_named(7, b"bulk%d" % i, _length(_MIB) + bytes(_MIB)) for i in range(17))


@pytest.mark.parametrize(
    "level_dat",
    [
        pytest.param(gzip.decompress(_LEVEL_DAT_1_20_4), id="not-gzip"),
        pytest.param(_bedrock_level_dat(), id="bedrock"),
        pytest.param(_LEVEL_DAT_1_20_4[: len(_LEVEL_DAT_1_20_4) // 2], id="cut-short"),
        # Stored, so it reads as many bytes as it inflates.
        pytest.param(_level_dat(*_BULK, level=0), id="reads-past-16-mib"),
        # A bomb: 17 KiB that inflate to 17 MiB.
        pytest.param(_level_dat(*_BULK), id="inflates-past-16-mib"),
        pytest.param(_level_dat(_TOO_DEEP), id="nests-past-512"),
        pytest.param(
            # A list of compounds, which would otherwise read as empty.
            _level_dat(_named(9, b"x", b"\x0a" + _length(-1))),
            id="negative-length",
        ),
        pytest.param(
            _level_dat(_named(12, b"x", _length(2**31 - 1))), id="length-of-16-gib"
        ),
        pytest.param(_level_dat(_named(13, b"x", b"")), id="unknown-tag"),
        pytest.param(
            _level_dat(
                _named(9, b"x", b"\x0a" + _length(MAX_NBT_TAGS) + bytes(MAX_NBT_TAGS))
            ),
            id="more-tags-than-its-bound",
        ),
    ],
)
async def test_a_level_dat_past_the_readers_bounds_is_not_detected(
    level_dat: bytes,
) -> None:
    # One past each bound, the version after it: the reader stops at the
    # bound, in no more memory than a chunk, and the import, which then has
    # no version, creates nothing.
    reader = _CountingReader(level_dat)
    tracemalloc.start()
    try:
        version = level_dat_version(reader)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert version is None
    assert reader.read_bytes <= MAX_LEVEL_DAT_BYTES + 1
    assert peak < _MIB

    uow, store = FakeUnitOfWork(), FakeFileStore()
    with pytest.raises(ImportSourceError) as raised:
        await _import(
            {"server.properties": b"motd=hi\n", "world/level.dat": level_dat},
            uow,
            store,
            server_type="paper",
        )
    assert raised.value.reason == "missing_mc_version"
    assert uow.servers.by_id == {}
    assert store.files == {}

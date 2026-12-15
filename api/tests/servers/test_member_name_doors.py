"""The member-name rule at every door that creates a name (issues #3969, #3973).

Each files-API door that creates a name refuses one the platform may not create,
with a named 422 reason, before anything is written:

- ``path_too_deep``: more than 128 directory levels, counted as the Worker
  counts them (the root is level 0, only directories count);
- ``name_too_long``: a component over 255 bytes in UTF-8;
- ``path_too_long``: a path over 847 bytes, or a directory make-dir creates
  over 842;
- ``invalid_name_character``: a character no uploaded file's name may carry.

The cases run the real use cases over the real Storage adapters, fs and object,
so the two backends give one answer. Reads, deletes and a rename away stay open,
so a name that already exists stays reachable.
"""

from __future__ import annotations

import asyncio
import contextlib
import datetime as dt
import errno
import io
import os
import tarfile
import uuid
import zipfile
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path

import pytest

from mc_server_dashboard_api.member_name import (
    MAX_MADE_DIRECTORY_PATH_BYTES,
    MAX_PATH_BYTES,
)
from mc_server_dashboard_api.servers.adapters.file_store import StorageFileStoreAdapter
from mc_server_dashboard_api.servers.application import files as files_module
from mc_server_dashboard_api.servers.application.files import (
    DeleteFile,
    ListDir,
    MakeDir,
    ReadFile,
    RenameFile,
    RollbackFile,
    UploadFile,
    WriteFile,
)
from mc_server_dashboard_api.servers.domain.entities import Server
from mc_server_dashboard_api.servers.domain.errors import (
    FileAlreadyExistsError,
    InvalidFilePathError,
    ServerFileNotFoundError,
    ServerFileStorageUnavailableError,
)
from mc_server_dashboard_api.servers.domain.upload_filename import (
    is_refused_filename_character,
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
from mc_server_dashboard_api.storage.adapters.object_store import (
    ObjectStorage,
    S3Object,
)
from mc_server_dashboard_api.storage.domain.value_objects import (
    CommunityId as StorageCommunityId,
)
from mc_server_dashboard_api.storage.domain.value_objects import (
    ServerId as StorageServerId,
)
from tests.servers.fakes import FakeControlPlane, FakeFileStore, FakeUnitOfWork
from tests.storage.conftest import StorageHarness, build_harness
from tests.storage.fake_s3 import FakeS3Client, FakeS3Store
from tests.storage.helpers import ingest_member_name_rule_lifted, snapshot_dir

_NOW = dt.datetime(2025, 1, 1, tzinfo=dt.UTC)


def _nested(directories: int, leaf: str | None = None) -> str:
    """A path of ``directories`` one-letter directories, then ``leaf`` if given."""

    parts = ["d"] * directories
    if leaf is not None:
        parts.append(leaf)
    return "/".join(parts)


def _long_path(size: int) -> str:
    """A path of exactly ``size`` bytes: 200-byte directories, then the rest."""

    parts: list[str] = []
    left = size
    while left > 201:
        parts.append("p" * 200)
        left -= 201
    parts.append("p" * left)
    return "/".join(parts)


def _server(community: uuid.UUID, server: uuid.UUID, *, running: bool) -> Server:
    return Server(
        id=ServerId(server),
        community_id=CommunityId(community),
        name=ServerName("survival"),
        mc_edition="java",
        mc_version="1.21.1",
        server_type=ServerType.VANILLA,
        config={},
        desired_state=DesiredState.RUNNING if running else DesiredState.STOPPED,
        observed_state=ObservedState.RUNNING if running else ObservedState.STOPPED,
        observed_at=_NOW,
        assigned_worker_id=WorkerId(uuid.uuid4()) if running else None,
        created_at=_NOW,
        updated_at=_NOW,
    )


@dataclass
class _Doors:
    """The file use cases over one real backend, for one stopped server."""

    community: CommunityId
    server: ServerId
    store: StorageFileStoreAdapter
    uow: FakeUnitOfWork

    async def write(self, rel_path: str, content: bytes = b"x") -> None:
        await WriteFile(
            uow=self.uow, control_plane=FakeControlPlane(), file_store=self.store
        )(
            community_id=self.community,
            server_id=self.server,
            rel_path=rel_path,
            content=content,
        )

    async def mkdir(self, rel_path: str) -> None:
        await MakeDir(uow=self.uow, file_store=self.store)(
            community_id=self.community, server_id=self.server, rel_path=rel_path
        )

    async def rename(self, from_path: str, to_path: str) -> None:
        await RenameFile(uow=self.uow, file_store=self.store)(
            community_id=self.community,
            server_id=self.server,
            from_path=from_path,
            to_path=to_path,
        )

    async def upload(
        self, dir_path: str, filename: str, content: bytes, *, extract: bool
    ) -> None:
        await UploadFile(uow=self.uow, file_store=self.store)(
            community_id=self.community,
            server_id=self.server,
            dir_path=dir_path,
            filename=filename,
            content=io.BytesIO(content),
            extract=extract,
        )

    async def read(self, rel_path: str) -> bytes:
        return await ReadFile(
            uow=self.uow, control_plane=FakeControlPlane(), file_store=self.store
        )(community_id=self.community, server_id=self.server, rel_path=rel_path)

    async def names(self, rel_path: str = ".") -> list[str]:
        listing = await ListDir(
            uow=self.uow, control_plane=FakeControlPlane(), file_store=self.store
        )(community_id=self.community, server_id=self.server, rel_path=rel_path)
        return sorted(entry.name for entry in listing.entries)

    async def delete(self, rel_path: str) -> None:
        await DeleteFile(uow=self.uow, file_store=self.store)(
            community_id=self.community, server_id=self.server, rel_path=rel_path
        )

    async def rollback(self, rel_path: str, version_id: str) -> None:
        await RollbackFile(uow=self.uow, file_store=self.store)(
            community_id=self.community,
            server_id=self.server,
            rel_path=rel_path,
            version_id=version_id,
        )


@pytest.fixture(params=["fs", "object"])
async def doors(request: pytest.FixtureRequest, tmp_path: Path) -> _Doors:
    """A published working set holding ``seed.txt``, on each backend."""

    harness = build_harness(request.param, tmp_path)
    community, server = uuid.uuid4(), uuid.uuid4()
    await harness.publish(
        StorageCommunityId(community), StorageServerId(server), {"seed.txt": b"s"}
    )
    uow = FakeUnitOfWork()
    uow.servers.seed(_server(community, server, running=False))
    return _Doors(
        community=CommunityId(community),
        server=ServerId(server),
        store=StorageFileStoreAdapter(storage=harness.storage),
        uow=uow,
    )


async def _refusal(call: Awaitable[object]) -> str:
    """The 422 reason ``call`` is refused with."""

    with pytest.raises(InvalidFilePathError) as caught:
        await call
    return caught.value.reason


# --- depth ------------------------------------------------------------------


async def test_a_write_129_components_deep_is_admitted(doors: _Doors) -> None:
    path = _nested(128, "f")

    await doors.write(path, b"deep")

    assert await doors.read(path) == b"deep"


async def test_a_write_130_components_deep_is_too_deep(doors: _Doors) -> None:
    assert await _refusal(doors.write(_nested(129, "f"))) == "path_too_deep"
    assert await doors.names() == ["seed.txt"]


async def test_a_directory_128_levels_deep_is_made(doors: _Doors) -> None:
    await doors.mkdir(_nested(128))

    assert await doors.names(_nested(128)) == []


async def test_a_directory_129_levels_deep_is_too_deep(doors: _Doors) -> None:
    assert await _refusal(doors.mkdir(_nested(129))) == "path_too_deep"
    assert await doors.names() == ["seed.txt"]


async def test_a_file_renamed_129_components_deep_is_admitted(doors: _Doors) -> None:
    await doors.rename("seed.txt", _nested(128, "f"))

    assert await doors.read(_nested(128, "f")) == b"s"


async def test_a_file_renamed_130_components_deep_is_too_deep(doors: _Doors) -> None:
    assert await _refusal(doors.rename("seed.txt", _nested(129, "f"))) == (
        "path_too_deep"
    )
    assert await doors.read("seed.txt") == b"s"


async def test_a_directory_renamed_129_levels_deep_is_too_deep(doors: _Doors) -> None:
    # The destination itself is a directory, so it is a level: an empty one may
    # land at level 128, not 129.
    await doors.mkdir("src")

    assert await _refusal(doors.rename("src", _nested(129))) == "path_too_deep"

    await doors.rename("src", _nested(128))
    assert await doors.names(_nested(128)) == []


async def test_a_directory_rename_counts_the_subtree_it_moves(doors: _Doors) -> None:
    # ``src`` holds a directory 127 levels below it. Moved to ``dst`` (level 1)
    # its deepest directory is at level 128; moved to ``a/dst`` (level 2), at 129.
    await doors.mkdir("src/" + _nested(127))

    assert await _refusal(doors.rename("src", "a/dst")) == "path_too_deep"
    assert await doors.names() == ["seed.txt", "src"]

    await doors.rename("src", "dst")
    assert await doors.names("dst/" + _nested(127)) == []


async def test_a_directory_rename_counts_the_files_of_the_subtree(
    doors: _Doors,
) -> None:
    # The file is 128 directories below the destination's parent level once
    # moved: a file may sit at level 128, not 129.
    await doors.write("src/" + _nested(126, "f"))

    assert await _refusal(doors.rename("src", "a/b/dst")) == "path_too_deep"

    await doors.rename("src", "a/dst")
    assert await doors.read("a/dst/" + _nested(126, "f")) == b"x"


async def test_a_directory_rename_measures_the_paths_it_moves(doors: _Doors) -> None:
    # 600 bytes below ``src``, so the moved paths are 1,006 bytes long.
    inner = _long_path(600)
    await doors.write("src/" + inner)
    destination = "/".join(["q" * 200] * 2) + "/dst"

    assert await _refusal(doors.rename("src", destination)) == "path_too_long"
    assert await doors.read("src/" + inner) == b"x"


async def test_an_upload_counts_the_directory_it_lands_in(doors: _Doors) -> None:
    await doors.upload(_nested(128), "f.txt", b"u", extract=False)
    assert await doors.read(_nested(128, "f.txt")) == b"u"

    assert await _refusal(doors.upload(_nested(129), "f.txt", b"u", extract=False)) == (
        "path_too_deep"
    )
    assert await doors.names() == ["d", "seed.txt"]


def _zip(members: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, mode="w") as zf:
        for name, data in members.items():
            zf.writestr(name, data)
    return buf.getvalue()


def _tar_gz(members: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for name, data in members.items():
            info = tarfile.TarInfo(name=name)
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
    return buf.getvalue()


_Archive = Callable[[dict[str, bytes]], bytes]

_ARCHIVES = [("a.zip", _zip), ("a.tar.gz", _tar_gz)]


@pytest.mark.parametrize(("filename", "archive"), _ARCHIVES)
async def test_an_extract_judges_each_member_joined_to_its_directory(
    doors: _Doors, filename: str, archive: _Archive
) -> None:
    # ``x/y`` adds two levels to every member, so ``d``*127 + ``f`` lands at 129
    # directories. The first member is fine: nothing at all is written.
    content = archive({"ok.txt": b"1", _nested(127, "f"): b"2"})

    assert await _refusal(doors.upload("x/y", filename, content, extract=True)) == (
        "path_too_deep"
    )
    assert await doors.names() == ["seed.txt"]

    content = archive({"ok.txt": b"1", _nested(126, "f"): b"2"})
    await doors.upload("x/y", filename, content, extract=True)
    assert await doors.read("x/y/" + _nested(126, "f")) == b"2"


# --- component length ---------------------------------------------------------


async def test_a_255_byte_name_is_written_and_rewritten(doors: _Doors) -> None:
    # The second write retains the first as a version. On fs both go through a
    # staged file, whose name must not be built from the target's (issue #3973).
    name = "n" * 255

    await doors.write(name, b"one")
    await doors.write(name, b"two")

    assert await doors.read(name) == b"two"


async def test_a_255_byte_directory_name_is_made(doors: _Doors) -> None:
    await doors.mkdir("n" * 255)

    assert "n" * 255 in await doors.names()


async def test_a_256_byte_name_is_too_long_at_every_door(doors: _Doors) -> None:
    name = "n" * 256

    assert await _refusal(doors.write(name)) == "name_too_long"
    assert await _refusal(doors.mkdir(name)) == "name_too_long"
    assert await _refusal(doors.rename("seed.txt", name)) == "name_too_long"
    assert await _refusal(doors.upload(name, "f", b"u", extract=False)) == (
        "name_too_long"
    )
    assert await doors.names() == ["seed.txt"]


@pytest.mark.parametrize(("filename", "archive"), _ARCHIVES)
async def test_an_extract_member_of_256_bytes_is_too_long(
    doors: _Doors, filename: str, archive: _Archive
) -> None:
    content = archive({"ok.txt": b"1", "n" * 256: b"2"})

    assert await _refusal(doors.upload(".", filename, content, extract=True)) == (
        "name_too_long"
    )
    assert await doors.names() == ["seed.txt"]


async def test_a_multibyte_name_is_measured_in_utf8_bytes(doors: _Doors) -> None:
    await doors.write("\u3042" * 85, b"kana")
    assert await doors.read("\u3042" * 85) == b"kana"

    assert await _refusal(doors.write("\u3042" * 86)) == "name_too_long"


# --- path length --------------------------------------------------------------


async def test_a_path_over_847_bytes_is_too_long_at_every_door(doors: _Doors) -> None:
    path = _long_path(848)

    assert await _refusal(doors.write(path)) == "path_too_long"
    assert await _refusal(doors.mkdir(path)) == "path_too_long"
    assert await _refusal(doors.rename("seed.txt", path)) == "path_too_long"
    assert await doors.names() == ["seed.txt"]


# --- characters ---------------------------------------------------------------

# One of each class the upload rule refuses (issue #3922), and characters it
# admits. Each is expected refused exactly when the upload rule refuses it, so
# the doors and the upload agree on every one.
_CHARACTERS = [
    "\\",  # a backslash
    "\x85",  # C1
    "\ufdd0",  # a noncharacter in U+FDD0..U+FDEF
    "\ufffe",  # the BMP's last two code points
    "\U0001ffff",  # the last two of another plane
    "\u2028",  # a line separator, refused once the upload rule refuses Zl
    # A lone surrogate is refused before the rule, as a path with no bytes (the
    # test below).
    " ",
    "\u200b",
    "\u202e",
    "\u0378",  # unassigned
    "\u3042",
    "\U0001f600",
]


@pytest.mark.parametrize("character", _CHARACTERS, ids=lambda c: f"U+{ord(c):04X}")
async def test_the_doors_refuse_the_characters_the_upload_rule_refuses(
    doors: _Doors, character: str
) -> None:
    name = f"a{character}b"
    if not is_refused_filename_character(character):
        await doors.write(name)
        await doors.mkdir(name + "-dir")
        assert await doors.read(name) == b"x"
        return

    assert await _refusal(doors.write(name)) == "invalid_name_character"
    assert await _refusal(doors.write(f"{name}/f")) == "invalid_name_character"
    assert await _refusal(doors.mkdir(name)) == "invalid_name_character"
    assert await _refusal(doors.rename("seed.txt", name)) == "invalid_name_character"
    assert await doors.names() == ["seed.txt"]


@pytest.mark.parametrize(("filename", "archive"), _ARCHIVES)
@pytest.mark.parametrize(
    ("member", "reason"),
    [
        ("a\\b", "invalid_name_character"),
        ("a\x85b", "invalid_name_character"),
        ("a\ufffeb", "invalid_name_character"),
        # Refused by the path's own check, as at every other door, but now
        # before the first member is written.
        ("a\x01b", "invalid_path"),
    ],
)
async def test_an_extract_refuses_a_member_name_no_file_may_carry(
    doors: _Doors, filename: str, archive: _Archive, member: str, reason: str
) -> None:
    content = archive({"ok.txt": b"1", member: b"2"})

    assert await _refusal(doors.upload(".", filename, content, extract=True)) == (
        reason
    )
    assert await doors.names() == ["seed.txt"]


async def test_a_control_character_stays_an_invalid_path(doors: _Doors) -> None:
    # C0 and DEL were refused before the rule, by the path's own check; the
    # doors keep that answer.
    assert await _refusal(doors.write("a\x01b")) == "invalid_path"
    assert await _refusal(doors.mkdir("a\x7fb")) == "invalid_path"


@pytest.mark.parametrize("path", ["a\ud800b", "d\udc7f/f"])
async def test_a_path_with_no_utf8_encoding_is_an_invalid_path_at_every_door(
    doors: _Doors, path: str
) -> None:
    # A lone surrogate that is no surrogate escape has no bytes, so no backend
    # holds such a name: fs raised a raw UnicodeEncodeError where a door looked
    # it up, and botocore cannot send the key (issue #3989). The doors that only
    # name an entry refuse it as the doors that create one do.
    assert await _refusal(doors.write(path)) == "invalid_path"
    assert await _refusal(doors.mkdir(path)) == "invalid_path"
    assert await _refusal(doors.rename("seed.txt", path)) == "invalid_path"
    assert await _refusal(doors.rename(path, "moved")) == "invalid_path"
    assert await _refusal(doors.read(path)) == "invalid_path"
    assert await _refusal(doors.delete(path)) == "invalid_path"
    assert await doors.names() == ["seed.txt"]
    # A surrogate escape is the one byte it stands for: a name a snapshot can
    # hold, so it is looked up.
    with pytest.raises(ServerFileNotFoundError):
        await doors.read("a\udcffb")


# --- the directory-marker name (issue #4538) --------------------------------------

# The object store keeps a directory make-dir creates as a zero-byte
# ``<dir>/.dir`` marker: its listing hides that name and every make-dir of the
# directory writes it again. A user's file there would be hidden, then emptied,
# so every door that creates a name refuses a ``.dir`` component on both
# backends. ``path_exists`` asks the store itself, which the listing does not.
_MARKER_NAMED = "d/.dir"


async def _rollback_to_a_deleted_marker_name(doors: _Doors) -> None:
    # The name exists only as a version, written below the doors: a rollback to
    # it creates the name again.
    await doors.store.write_file(
        community_id=doors.community,
        server_id=doors.server,
        rel_path=_MARKER_NAMED,
        content=b"v",
    )
    await doors.store.delete_file(
        community_id=doors.community, server_id=doors.server, rel_path=_MARKER_NAMED
    )
    [version] = await doors.store.list_versions(
        community_id=doors.community, server_id=doors.server, rel_path=_MARKER_NAMED
    )
    await doors.rollback(_MARKER_NAMED, version.version_id)


_MARKER_NAME_DOORS: dict[str, Callable[[_Doors], Awaitable[None]]] = {
    "write": lambda doors: doors.write(_MARKER_NAMED),
    "mkdir": lambda doors: doors.mkdir(_MARKER_NAMED),
    "upload": lambda doors: doors.upload("d", ".dir", b"u", extract=False),
    "upload-into": lambda doors: doors.upload(
        _MARKER_NAMED, "f.txt", b"u", extract=False
    ),
    "extract": lambda doors: doors.upload(
        ".", "a.zip", _zip({_MARKER_NAMED: b"u"}), extract=True
    ),
    "rename": lambda doors: doors.rename("seed.txt", _MARKER_NAMED),
    "rollback": _rollback_to_a_deleted_marker_name,
}


@pytest.mark.parametrize(
    "door", _MARKER_NAME_DOORS.values(), ids=_MARKER_NAME_DOORS.keys()
)
async def test_the_directory_marker_name_is_reserved_at_every_door(
    doors: _Doors, door: Callable[[_Doors], Awaitable[None]]
) -> None:
    assert await _refusal(door(doors)) == "reserved_name"
    assert not await doors.store.path_exists(
        community_id=doors.community, server_id=doors.server, rel_path=_MARKER_NAMED
    )
    assert await doors.read("seed.txt") == b"s"


@pytest.mark.parametrize(("filename", "archive"), _ARCHIVES)
async def test_an_extract_makes_the_folder_an_empty_marker_member_stands_for(
    doors: _Doors, filename: str, archive: _Archive
) -> None:
    # A backup of the object store holds a folder make-dir created as an empty
    # ``<folder>/.dir`` member. Extracted, it is that folder, not a file: on fs
    # a ``.dir`` file would be listed in it.
    content = archive({"empty/.dir": b"", "a/b.txt": b"b"})

    await doors.upload(".", filename, content, extract=True)

    assert await doors.names() == ["a", "empty", "seed.txt"]
    assert await doors.names("empty") == []
    assert await doors.read("a/b.txt") == b"b"


# --- the running write ----------------------------------------------------------


async def test_a_running_write_is_refused_before_it_reaches_the_worker() -> None:
    community, server = uuid.uuid4(), uuid.uuid4()
    uow = FakeUnitOfWork()
    uow.servers.seed(_server(community, server, running=True))
    control_plane = FakeControlPlane()
    write = WriteFile(uow=uow, control_plane=control_plane, file_store=FakeFileStore())

    for path, reason in [
        (_nested(129, "f"), "path_too_deep"),
        ("n" * 256, "name_too_long"),
        ("a\\b", "invalid_name_character"),
    ]:
        with pytest.raises(InvalidFilePathError) as caught:
            await write(
                community_id=CommunityId(community),
                server_id=ServerId(server),
                rel_path=path,
                content=b"x",
            )
        assert caught.value.reason == reason
    assert control_plane.dispatched == []


# --- the working-set root (issue #4260) -------------------------------------------

# Every one normalises to the root, as the store acts on it.
_ROOT_SPELLINGS = ["", ".", "./", ".//", "./.", "././"]


async def _working_set(doors: _Doors) -> dict[str, bytes]:
    """Every file the store holds, read from the store whatever the server's state."""

    stream = doors.store.download_dir(
        community_id=doors.community, server_id=doors.server, rel_path="."
    )
    blob = b"".join([chunk async for chunk in stream])
    with zipfile.ZipFile(io.BytesIO(blob)) as zf:
        return {name: zf.read(name) for name in zf.namelist()}


async def _assert_refuses_the_root(
    doors: _Doors, door: Callable[[], Awaitable[None]]
) -> None:
    """At rest and running alike ``invalid_path``, with the working set untouched."""

    await doors.write("world/level.dat", b"l")
    before = await _working_set(doors)
    assert before["seed.txt"] == b"s" and before["world/level.dat"] == b"l"

    for running in (False, True):
        doors.uow.servers.seed(
            _server(doors.community.value, doors.server.value, running=running)
        )
        assert await _refusal(door()) == "invalid_path"
        assert await _working_set(doors) == before


@pytest.mark.parametrize("root", _ROOT_SPELLINGS)
async def test_a_delete_refuses_every_spelling_of_the_root(
    doors: _Doors, root: str
) -> None:
    await _assert_refuses_the_root(doors, lambda: doors.delete(root))


@pytest.mark.parametrize("root", _ROOT_SPELLINGS)
async def test_a_rename_refuses_every_spelling_of_the_root(
    doors: _Doors, root: str
) -> None:
    await _assert_refuses_the_root(doors, lambda: doors.rename(root, "moved"))


# --- a directory renamed below itself (issue #4320) -------------------------------


@pytest.mark.parametrize("to_path", ["world/x", "./world/x", "world/sub/x"])
async def test_a_directory_renamed_below_itself_is_refused(
    doors: _Doors, to_path: str
) -> None:
    # fs ``rename(2)`` fails on it and the object copy loop nests the subtree in
    # itself, so both backends refuse it with nothing moved.
    await doors.write("world/level.dat", b"l")
    await doors.write("world/sub/r.txt", b"r")
    before = await _working_set(doors)

    assert await _refusal(doors.rename("world", to_path)) == "invalid_path"
    assert await _working_set(doors) == before


# --- an extract member the store would refuse (issue #4317) -----------------------


@pytest.mark.parametrize("member", [".", "", "world"])
async def test_an_extract_member_onto_a_directory_writes_nothing(
    doors: _Doors, member: str
) -> None:
    # The store refuses a file write onto the root or a directory only when it
    # reaches that member, which left the members before it written.
    await doors.write("world/level.dat", b"l")
    before = await _working_set(doors)
    content = _tar_gz({"first.txt": b"1", member: b"x"})

    assert await _refusal(doors.upload(".", "a.tar.gz", content, extract=True)) == (
        "invalid_path"
    )
    assert await _working_set(doors) == before


@pytest.mark.parametrize(
    ("members", "error"),
    [
        (["d/x", "d"], InvalidFilePathError),
        (["d", "d/x"], FileAlreadyExistsError),
    ],
    ids=["file-onto-a-member-directory", "file-below-a-member-file"],
)
async def test_an_extract_whose_members_collide_writes_nothing(
    doors: _Doors, members: list[str], error: type[Exception]
) -> None:
    # The later member collides with what an earlier one writes: refused as the
    # same name already in the store is, before the earlier one is written.
    before = await _working_set(doors)
    content = _tar_gz(dict.fromkeys(members, b"x"))

    with pytest.raises(error):
        await doors.upload(".", "a.tar.gz", content, extract=True)
    assert await _working_set(doors) == before


# --- names that already exist stay reachable --------------------------------------


@pytest.fixture(params=["fs", "object"])
async def odd(request: pytest.FixtureRequest, tmp_path: Path) -> _Doors:
    """A working set already holding names the doors refuse, as a snapshot can,
    and a tree past the depth bound, as a store written before the snapshot
    ingest refused one can (issue #4607)."""

    harness = build_harness(request.param, tmp_path)
    community, server = uuid.uuid4(), uuid.uuid4()
    with ingest_member_name_rule_lifted():
        await harness.publish(
            StorageCommunityId(community),
            StorageServerId(server),
            {
                "a\\b": b"odd",
                _nested(129, "f"): b"deep",
                "a\x85b": b"c1",
                "box/a\\b": b"inner",
                # Directories no ``RelPath`` can spell: reached only through a
                # parent.
                "ctl/a\x01b/f": b"c0",
                "ctl/a\x7fb/g": b"del",
                "deepctl/a\x01b/" + _nested(126, "f"): b"c0-deep",
            },
        )
    uow = FakeUnitOfWork()
    uow.servers.seed(_server(community, server, running=False))
    return _Doors(
        community=CommunityId(community),
        server=ServerId(server),
        store=StorageFileStoreAdapter(storage=harness.storage),
        uow=uow,
    )


async def test_an_existing_odd_name_is_read_and_listed(odd: _Doors) -> None:
    assert await odd.read("a\\b") == b"odd"
    assert await odd.read(_nested(129, "f")) == b"deep"
    assert "a\x85b" in await odd.names()


async def test_an_existing_odd_name_is_renamed_away(odd: _Doors) -> None:
    await odd.rename("a\\b", "ab")
    await odd.rename(_nested(129, "f"), "shallow")

    assert await odd.read("ab") == b"odd"
    assert await odd.read("shallow") == b"deep"


async def test_a_directory_holding_an_odd_name_is_moved(odd: _Doors) -> None:
    # A directory rename creates no component: the names it moves keep the
    # characters they had, so only how deep and long they end up is judged.
    await odd.rename("box", "moved")

    assert await odd.read("moved/a\\b") == b"inner"


async def test_an_existing_odd_name_is_deleted(odd: _Doors) -> None:
    await odd.delete("a\x85b")
    await odd.delete(_nested(129, "f"))

    with pytest.raises(ServerFileNotFoundError):
        await odd.read("a\x85b")
    with pytest.raises(ServerFileNotFoundError):
        await odd.read(_nested(129, "f"))


async def test_a_rollback_creating_a_deleted_name_the_rule_refuses_is_refused(
    odd: _Doors,
) -> None:
    # The delete kept a version, and a rollback to it creates the name again, so
    # it is judged as any other door's new name is (issue #4008).
    path = _nested(129, "f")
    await odd.delete(path)
    [version] = await odd.store.list_versions(
        community_id=odd.community, server_id=odd.server, rel_path=path
    )

    assert await _refusal(odd.rollback(path, version.version_id)) == "path_too_deep"
    with pytest.raises(ServerFileNotFoundError):
        await odd.read(path)


async def test_a_tree_already_too_deep_is_renamed_at_its_own_level(
    odd: _Doors,
) -> None:
    # ``d`` to ``e`` adds no level and no byte, so the 129-level tree moves.
    await odd.rename("d", "e")

    assert await odd.read("e/" + _nested(128, "f")) == b"deep"


async def test_a_tree_already_too_deep_moves_to_a_longer_name_at_its_own_level(
    odd: _Doors,
) -> None:
    # ``d`` to ``dd`` adds a byte but no level: its length is judged, its depth
    # is not, so the 129-level tree moves.
    await odd.rename("d", "dd")

    assert await odd.read("dd/" + _nested(128, "f")) == b"deep"


async def test_a_tree_already_too_deep_is_not_moved_deeper(odd: _Doors) -> None:
    assert await _refusal(odd.rename("d", "x/d")) == "path_too_deep"
    assert await odd.read(_nested(129, "f")) == b"deep"


async def test_a_directory_holding_control_character_directories_is_moved(
    odd: _Doors,
) -> None:
    # No shorter (nothing is measured), then longer (the extent is): neither is
    # refused for names below that no path can spell.
    await odd.rename("ctl", "c")
    await odd.rename("c", "control-characters")

    assert await odd.names("control-characters") == ["a\x01b", "a\x7fb"]


async def test_a_deeper_move_is_judged_by_the_extent_below(odd: _Doors) -> None:
    # ``deepctl`` holds a directory 127 levels below it, through a C0-named one.
    assert await _refusal(odd.rename("deepctl", "x/deepctl")) == "path_too_deep"
    # Fewer bytes but one more level is measured too.
    assert await _refusal(odd.rename("deepctl", "x/d")) == "path_too_deep"

    await odd.rename("deepctl", "deeper-control-characters")
    assert await odd.names("deeper-control-characters") == ["a\x01b"]


class _CountingClient(FakeS3Client):
    """A fake S3 client that counts the prefix listings it is asked for."""

    def __init__(self, store: FakeS3Store, listings: list[str]) -> None:
        super().__init__(store)
        self._listings = listings

    async def list_objects(self, prefix: str) -> list[S3Object]:
        self._listings.append(prefix)
        return await super().list_objects(prefix)


async def _listings_to_move(directories: int) -> int:
    """How many prefix listings a deeper move of a tree of ``directories`` makes."""

    store, listings = FakeS3Store(), list[str]()

    @contextlib.asynccontextmanager
    async def factory() -> AsyncIterator[_CountingClient]:
        yield _CountingClient(store, listings)

    storage = ObjectStorage(factory)
    community, server = uuid.uuid4(), uuid.uuid4()
    await StorageHarness(storage=storage, _sweep=storage.sweep).publish(
        StorageCommunityId(community),
        StorageServerId(server),
        {f"src/d{i}/f": b"x" for i in range(directories)},
    )
    uow = FakeUnitOfWork()
    uow.servers.seed(_server(community, server, running=False))
    listings.clear()
    await RenameFile(uow=uow, file_store=StorageFileStoreAdapter(storage=storage))(
        community_id=CommunityId(community),
        server_id=ServerId(server),
        from_path="src",
        to_path="a/src",
    )
    return len(listings)


async def test_a_deeper_move_lists_the_object_store_a_fixed_number_of_times() -> None:
    # One prefix listing measures the subtree, however many directories it has.
    assert await _listings_to_move(1) == await _listings_to_move(50)


async def test_an_over_long_path_is_refused_before_its_characters_are_scanned(
    doors: _Doors, monkeypatch: pytest.MonkeyPatch
) -> None:
    scanned: list[str] = []

    def counting(c: str) -> bool:
        scanned.append(c)
        return is_refused_filename_character(c)

    monkeypatch.setattr(files_module, "is_refused_filename_character", counting)
    huge = "n" * (1024 * 1024)

    assert await _refusal(doors.write(huge)) == "name_too_long"
    assert await _refusal(doors.rename("seed.txt", huge)) == "name_too_long"
    assert scanned == []


@pytest.mark.parametrize(("filename", "archive"), _ARCHIVES)
async def test_an_extract_judges_its_members_off_the_event_loop(
    doors: _Doors,
    monkeypatch: pytest.MonkeyPatch,
    filename: str,
    archive: _Archive,
) -> None:
    on_loop: list[bool] = []
    judge = files_module._refuse_unnamable

    def recording(rel_path: str, *, is_dir: bool) -> None:
        try:
            asyncio.get_running_loop()
            on_loop.append(True)
        except RuntimeError:
            on_loop.append(False)
        judge(rel_path, is_dir=is_dir)

    monkeypatch.setattr(files_module, "_refuse_unnamable", recording)
    content = archive({f"m{i}.txt": b"x" for i in range(20)})

    await doors.upload(".", filename, content, extract=True)

    assert on_loop == [False] * 20


async def test_a_directory_rename_measures_the_paths_it_moves_to_the_byte(
    doors: _Doors,
) -> None:
    # 600 bytes below ``src``: a 247-byte destination makes the moved path
    # 247 + 1 + 600 = 848 bytes, the separator included.
    await doors.write("src/" + _long_path(600))

    assert await _refusal(doors.rename("src", _long_path(247))) == "path_too_long"


async def test_a_directory_moved_to_847_bytes_is_admitted(doors: _Doors) -> None:
    await doors.write("src/" + _long_path(600))

    await doors.rename("src", _long_path(246))
    assert await doors.read(_long_path(246) + "/" + _long_path(600)) == b"x"


async def test_a_longer_name_at_the_same_level_is_measured(doors: _Doors) -> None:
    # ``a/src`` to a 195-byte name adds no level but 192 bytes, so the 650 bytes
    # below make a 2 + 195 + 1 + 650 = 848-byte path; 194 bytes make 847.
    await doors.write("a/src/" + _long_path(650))

    assert await _refusal(doors.rename("a/src", "a/" + "n" * 195)) == "path_too_long"

    await doors.rename("a/src", "a/" + "n" * 194)
    assert await doors.read("a/" + "n" * 194 + "/" + _long_path(650)) == b"x"


async def test_a_tree_already_too_long_moves_one_level_deeper_at_its_own_length(
    tmp_path: Path,
) -> None:
    # 200 + 1 + 647 = 848 bytes is already past the limit; a 200-byte
    # destination one level deeper adds a level but no byte, so its depth is
    # judged and its length is not.
    harness = build_harness("object", tmp_path)
    community, server = uuid.uuid4(), uuid.uuid4()
    # As a store written before the ingest held the rule (issue #3975).
    with ingest_member_name_rule_lifted():
        await harness.publish(
            StorageCommunityId(community),
            StorageServerId(server),
            {"x" * 200 + "/" + _long_path(647): b"long"},
        )
    uow = FakeUnitOfWork()
    uow.servers.seed(_server(community, server, running=False))
    doors = _Doors(
        community=CommunityId(community),
        server=ServerId(server),
        store=StorageFileStoreAdapter(storage=harness.storage),
        uow=uow,
    )

    await doors.rename("x" * 200, "a/" + "x" * 198)

    assert await doors.read("a/" + "x" * 198 + "/" + _long_path(647)) == b"long"


async def test_a_directory_is_made_up_to_842_bytes(doors: _Doors) -> None:
    # The object store keeps it as a marker ``<dir>/.dir`` (issue #1125), 5 bytes
    # longer, which every later hydrate, snapshot and restore carries as a file
    # (issue #3979). Both backends answer alike.
    assert await _refusal(doors.mkdir(_long_path(843))) == "path_too_long"
    assert await doors.names() == ["seed.txt"]

    await doors.mkdir(_long_path(842))
    assert await doors.names(_long_path(842)) == []


@pytest.mark.parametrize(
    ("doors", "longest"),
    [("fs", MAX_PATH_BYTES), ("object", MAX_MADE_DIRECTORY_PATH_BYTES)],
    indirect=["doors"],
)
async def test_an_empty_directory_moves_as_far_as_its_marker_lets_it(
    doors: _Doors, longest: int
) -> None:
    # Nothing below adds a separator. On object the move carries the directory's
    # ``.dir`` marker, which must stay within the cap (issue #3979); fs holds
    # none.
    await doors.mkdir("e")

    assert await _refusal(doors.rename("e", _long_path(longest + 1))) == (
        "path_too_long"
    )
    await doors.rename("e", _long_path(longest))
    assert await doors.names(_long_path(longest)) == []


async def test_a_directory_renamed_to_level_129_is_too_deep(doors: _Doors) -> None:
    # Nothing is below it, so only the destination itself, a level, is judged.
    await doors.mkdir("e")

    assert await _refusal(doors.rename("e", _nested(129))) == "path_too_deep"

    await doors.rename("e", _nested(128))
    assert await doors.names(_nested(128)) == []


async def test_a_directory_already_at_level_129_is_renamed_beside_itself(
    odd: _Doors,
) -> None:
    # The same number of components: the destination's depth is not judged.
    await odd.rename(_nested(129), _nested(128) + "/e")

    assert await odd.read(_nested(128) + "/e/f") == b"deep"


async def test_a_file_already_too_deep_is_renamed_beside_itself(odd: _Doors) -> None:
    await odd.rename(_nested(129, "f"), _nested(129, "g"))

    assert await odd.read(_nested(129, "g")) == b"deep"


@dataclass(frozen=True)
class _FsDoors:
    doors: _Doors
    # The live snapshot directory the working set's paths are joined to.
    root: Path


@pytest.fixture
async def fs_doors(tmp_path: Path) -> _FsDoors:
    harness = build_harness("fs", tmp_path)
    community, server = uuid.uuid4(), uuid.uuid4()
    await harness.publish(
        StorageCommunityId(community), StorageServerId(server), {"seed.txt": b"s"}
    )
    uow = FakeUnitOfWork()
    uow.servers.seed(_server(community, server, running=False))
    return _FsDoors(
        doors=_Doors(
            community=CommunityId(community),
            server=ServerId(server),
            store=StorageFileStoreAdapter(storage=harness.storage),
            uow=uow,
        ),
        root=snapshot_dir(
            tmp_path, StorageCommunityId(community), StorageServerId(server)
        ),
    )


def _create_below(root: Path, rel: str, data: bytes) -> None:
    """Write ``root/rel`` one name at a time, as a path past PATH_MAX needs."""

    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
    try:
        *directories, leaf = rel.split("/")
        for name in directories:
            with contextlib.suppress(FileExistsError):
                os.mkdir(name, dir_fd=fd)
            child = os.open(name, os.O_RDONLY | os.O_DIRECTORY, dir_fd=fd)
            os.close(fd)
            fd = child
        out = os.open(leaf, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o640, dir_fd=fd)
        try:
            os.write(out, data)
        finally:
            os.close(out)
    finally:
        os.close(fd)


async def test_a_growing_move_past_path_max_is_answered_by_the_rule(
    fs_doors: _FsDoors,
) -> None:
    # The reviewer's reproduction (r2), as a tree a rename could leave under the
    # earlier 4,095-byte limit (issue #3979): a file past PATH_MAX (4,096) in
    # absolute terms, which a walk joining absolute paths cannot open. A walk by
    # descriptor measures it, and the rule answers a move that grows it.
    doors = fs_doors.doors
    prefix = len(os.fsencode(fs_doors.root)) + 1
    inner = _long_path(4100 - prefix - len("a/") - len("/f")) + "/f"
    _create_below(fs_doors.root, "a/" + inner, b"x")

    assert await _refusal(doors.rename("a", "a" + "x" * 40)) == "path_too_long"
    assert await doors.names() == ["a", "seed.txt"]


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads a mode-000 directory")
async def test_a_subtree_the_walk_cannot_open_fails_as_its_other_doors_do(
    fs_doors: _FsDoors,
) -> None:
    # A standing fault (EACCES) stays the error it is when the same directory is
    # listed, read or made into; the tree is not moved.
    doors = fs_doors.doors
    await doors.write("a/locked/f")
    locked = fs_doors.root / "a" / "locked"
    locked.chmod(0)
    try:
        with pytest.raises(PermissionError):
            await doors.rename("a", "longer")
    finally:
        locked.chmod(0o755)
    assert await doors.read("a/locked/f") == b"x"


async def test_a_transient_fault_under_the_walk_is_the_store_unavailable(
    fs_doors: _FsDoors, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The adapter's errno posture (issue #2555): EIO is the retryable type.
    doors = fs_doors.doors
    await doors.write("a/b/f")
    real_scandir = os.scandir

    def failing(path: int) -> object:
        if isinstance(path, int):
            raise OSError(errno.EIO, "Input/output error")
        return real_scandir(path)

    monkeypatch.setattr(os, "scandir", failing)

    with pytest.raises(ServerFileStorageUnavailableError):
        await doors.rename("a", "longer")


async def test_a_file_already_too_long_is_renamed_at_its_own_length(
    tmp_path: Path,
) -> None:
    # On object only, as fs cannot hold a path this long: a 4,097-byte path
    # renamed to another of 4,097 bytes adds no byte, so its length is not judged.
    harness = build_harness("object", tmp_path)
    community, server = uuid.uuid4(), uuid.uuid4()
    # As a store written before the ingest held the rule (issue #3975).
    with ingest_member_name_rule_lifted():
        await harness.publish(
            StorageCommunityId(community),
            StorageServerId(server),
            {_long_path(4096) + "a": b"long"},
        )
    uow = FakeUnitOfWork()
    uow.servers.seed(_server(community, server, running=False))
    doors = _Doors(
        community=CommunityId(community),
        server=ServerId(server),
        store=StorageFileStoreAdapter(storage=harness.storage),
        uow=uow,
    )

    await doors.rename(_long_path(4096) + "a", _long_path(4096) + "b")

    assert await doors.read(_long_path(4096) + "b") == b"long"


async def test_a_too_deep_file_moves_to_a_new_chain_of_the_same_shape(
    odd: _Doors,
) -> None:
    # The accepted exception (review r3): a move that grows no name may keep a
    # chain already past the bound, under new directories too.
    await odd.rename(_nested(129, "f"), "e/" * 129 + "f")

    assert await odd.read("e/" * 129 + "f") == b"deep"


@pytest.fixture(params=["fs", "object"])
async def deep300(request: pytest.FixtureRequest, tmp_path: Path) -> _Doors:
    """A working set holding a file 300 directory levels deep, as a store written
    before the snapshot ingest refused one can (issue #4607)."""

    harness = build_harness(request.param, tmp_path)
    community, server = uuid.uuid4(), uuid.uuid4()
    with ingest_member_name_rule_lifted():
        await harness.publish(
            StorageCommunityId(community),
            StorageServerId(server),
            {_nested(300, "f"): b"deep"},
        )
    uow = FakeUnitOfWork()
    uow.servers.seed(_server(community, server, running=False))
    return _Doors(
        community=CommunityId(community),
        server=ServerId(server),
        store=StorageFileStoreAdapter(storage=harness.storage),
        uow=uow,
    )


async def test_a_300_level_tree_moves_to_a_longer_name_at_its_own_level(
    deep300: _Doors,
) -> None:
    # As on the base: the move adds a byte but no level.
    await deep300.rename("d", "dd")

    assert await deep300.read("dd/" + _nested(299, "f")) == b"deep"


async def test_a_300_level_tree_is_not_moved_deeper(deep300: _Doors) -> None:
    assert await _refusal(deep300.rename("d", "x/d")) == "path_too_deep"


def _open_descriptors() -> int:
    return len(os.listdir("/proc/self/fd"))


@pytest.mark.parametrize("deep300", ["fs"], indirect=True)
async def test_the_walk_of_a_300_level_tree_holds_at_most_130_descriptors(
    deep300: _Doors, monkeypatch: pytest.MonkeyPatch
) -> None:
    # It stops at the level that decides the depth, as the Worker's walk stops
    # at its bound, rather than holding one descriptor per level of the tree.
    doors = deep300
    held: list[int] = []
    real_scandir = os.scandir

    def counting(path: int) -> object:
        if isinstance(path, int):
            held.append(_open_descriptors())
        return real_scandir(path)

    before = _open_descriptors()
    monkeypatch.setattr(os, "scandir", counting)

    await doors.rename("d", "dd")
    assert await _refusal(doors.rename("dd", "x/d")) == "path_too_deep"

    assert 0 < max(held) - before <= 130
    assert _open_descriptors() == before


async def _object_doors(tmp_path: Path, files: dict[str, bytes]) -> _Doors:
    """Doors over the object backend, its working set published as ``files``,
    which may be past the depth bound, as a store written before the snapshot
    ingest refused that can hold (issue #4607)."""

    harness = build_harness("object", tmp_path)
    community, server = uuid.uuid4(), uuid.uuid4()
    with ingest_member_name_rule_lifted():
        await harness.publish(
            StorageCommunityId(community), StorageServerId(server), files
        )
    uow = FakeUnitOfWork()
    uow.servers.seed(_server(community, server, running=False))
    return _Doors(
        community=CommunityId(community),
        server=ServerId(server),
        store=StorageFileStoreAdapter(storage=harness.storage),
        uow=uow,
    )


async def test_a_name_below_the_depth_cut_is_not_measured_for_its_length(
    tmp_path: Path,
) -> None:
    # An 842-byte file 130 components deep: below ``d``, it is past the level
    # (128) at which the measure stops, so ``d`` moved 9 bytes longer is admitted
    # although the file is moved to 851 bytes (review r4). The directory holding
    # it is already past the depth bound, which a move that does not deepen it
    # may keep.
    deep = "d/" + ("L" * 200 + "/") * 2 + "x/" * 126 + "f" * 186
    assert len(deep.encode()) == 842 and len(deep.split("/")) == 130
    doors = await _object_doors(tmp_path, {deep: b"deep"})

    await doors.rename("d", "d" * 10)

    assert await doors.read("d" * 10 + deep[1:]) == b"deep"


async def test_the_names_directly_below_a_moved_directory_are_measured(
    tmp_path: Path,
) -> None:
    # A level-129 directory of 655 bytes holding a 185-byte file, moved 9 bytes
    # longer beside itself: however deep the directory, the measure takes in at
    # least the names directly in it, so the file moved to 850 bytes is refused
    # (review r4).
    source = "/".join(["L" * 200] * 2 + ["x"] * 127)
    assert len(source.encode()) == 655 and len(source.split("/")) == 129
    doors = await _object_doors(tmp_path, {source + "/" + "f" * 185: b"x"})

    destination = source[:-1] + "x" * 10
    assert await _refusal(doors.rename(source, destination)) == "path_too_long"
    assert await doors.read(source + "/" + "f" * 185) == b"x"

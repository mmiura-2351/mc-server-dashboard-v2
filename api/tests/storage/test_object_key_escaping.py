"""Names that are not UTF-8, and DEL, through both backends (issue #4503).

A name is bytes: fs holds any, while an S3 key must be UTF-8. The object adapter
escapes such a name into its keys (:mod:`...adapters.object_key`, STORAGE.md
Section 7.3), so a backup or a snapshot holding one restores, publishes and
hydrates on either backend with the same bytes in every name. The names are
compared as bytes, as the hydrate tar carries them.
"""

from __future__ import annotations

import json
import logging
import random
import uuid

import pytest

from mc_server_dashboard_api.storage.adapters.object_key import (
    escape_key_name,
    unescape_key_name,
)
from mc_server_dashboard_api.storage.adapters.object_store import ObjectStorage
from mc_server_dashboard_api.storage.domain.value_objects import (
    CommunityId,
    RelPath,
    ServerId,
)
from tests.storage.conftest import StorageHarness
from tests.storage.fake_s3 import FakeS3Store, fake_s3_factory
from tests.storage.helpers import (
    drain,
    new_scope,
    read_tar,
    region_targz,
    stream_of,
)

# The byte 0xFF, which ``tarfile`` decodes to a surrogate escape, and DEL.
_NAMES = {"world/a\udcffb.dat": b"not utf-8", "x\x7fy": b"del"}
_NAME_BYTES = {b"world/a\xffb.dat": b"not utf-8", b"x\x7fy": b"del"}


def _as_bytes(files: dict[str, bytes]) -> dict[bytes, bytes]:
    return {
        name.encode("utf-8", "surrogateescape"): data for name, data in files.items()
    }


async def _hydrated(
    harness: StorageHarness, community: CommunityId, server: ServerId
) -> dict[bytes, bytes]:
    stream = harness.storage.open_hydrate_source(community, server)
    return _as_bytes(read_tar(await drain(stream)))


async def test_a_restore_hydrates_names_that_are_not_utf8_byte_identical(
    harness: StorageHarness,
) -> None:
    community, server = new_scope()
    key = await harness.storage.put_backup(
        community, server, stream_of(region_targz(_NAMES))
    )

    await harness.storage.restore_backup(community, server, key)

    assert await _hydrated(harness, community, server) == _NAME_BYTES


async def test_a_snapshot_hydrates_names_that_are_not_utf8_byte_identical(
    harness: StorageHarness,
) -> None:
    community, server = new_scope()

    await harness.publish(community, server, _NAMES)

    assert await _hydrated(harness, community, server) == _NAME_BYTES


async def test_a_backup_of_names_that_are_not_utf8_round_trips_healthy(
    harness: StorageHarness,
) -> None:
    storage = harness.storage
    community, server = new_scope()
    await harness.publish(community, server, _NAMES)

    key = await storage.create_backup_from_current(community, server)

    assert (await storage.check_backup_health(community, server, key)).healthy
    packed = read_tar(await drain(storage.open_backup(community, server, key)))
    assert _as_bytes(packed) == _NAME_BYTES
    await harness.publish(community, server, {"other": b"x"})
    await storage.restore_backup(community, server, key)
    assert await _hydrated(harness, community, server) == _NAME_BYTES


def _seeded(
    snapshot: str, keys: dict[str, bytes]
) -> tuple[ObjectStorage, CommunityId, ServerId]:
    """An object store whose live snapshot is ``snapshot``, holding ``keys``."""

    store = FakeS3Store()
    storage = ObjectStorage(fake_s3_factory(store))
    community, server = new_scope()
    server_prefix = storage._server_prefix(community, server)
    prefix = f"{server_prefix}snapshots/{snapshot}/"
    for name, data in keys.items():
        store.objects[prefix + name] = data
    store.objects[server_prefix + "current.json"] = json.dumps(
        {"snapshot": prefix}
    ).encode()
    return storage, community, server


async def test_a_snapshot_from_before_the_escaping_reads_its_keys_as_they_are() -> None:
    # A key stored before the escaping may hold DEL and two hex digits as plain
    # characters; read as an escape it would turn into the byte 0xFF.
    storage, community, server = _seeded(uuid.uuid4().hex, {"a\x7fffb": b"plain"})

    hydrated = read_tar(await drain(storage.open_hydrate_source(community, server)))

    assert hydrated == {"a\x7fffb": b"plain"}
    listed = await storage.list_dir(community, server, RelPath("."))
    assert [entry.name for entry in listed] == ["a\x7fffb"]


async def test_a_tagged_key_whose_escape_is_not_canonical_is_left_out_with_a_warning(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # None of these is what the escaping writes: an escaped `..`, uppercase hex,
    # an escaped ASCII letter, and two escapes that spell the UTF-8 of "é".
    bad = ["\x7f2e\x7f2e/x", "a\x7fFFb", "\x7f41", "\x7fc3\x7fa9"]
    storage, community, server = _seeded(
        f"e1-{uuid.uuid4().hex}", {"ok": b"1", **dict.fromkeys(bad, b"2")}
    )

    with caplog.at_level(logging.WARNING):
        hydrated = read_tar(await drain(storage.open_hydrate_source(community, server)))
        listed = await storage.list_dir(community, server, RelPath("."))

    assert hydrated == {"ok": b"1"}
    assert [entry.name for entry in listed] == ["ok"]
    warned = [
        r.getMessage() for r in caplog.records if "not a canonical" in r.getMessage()
    ]
    for name in bad:
        assert any(repr(name)[1:-1] in message for message in warned), name


def test_any_name_bytes_round_trip_through_a_utf8_key() -> None:
    rng = random.Random(4503)
    # Pieces that make every kind of byte run: lone bytes of every value, and
    # whole UTF-8 characters, DEL and `/` among them.
    pieces = [bytes([b]) for b in range(1, 256)] + [
        c.encode() for c in ("\x7f", "/", "é", "日", "\U0001f600", "a", ".")
    ]
    for _ in range(5000):
        raw = b"".join(rng.choice(pieces) for _ in range(rng.randint(0, 24)))
        key = escape_key_name(raw.decode("utf-8", "surrogateescape"))

        key.encode("utf-8")  # a key a request can carry
        assert key.count("/") == raw.count(b"/")  # no escape crosses `/`
        name = unescape_key_name(key)
        assert name is not None
        assert name.encode("utf-8", "surrogateescape") == raw


async def test_the_version_ring_keeps_a_name_that_is_not_utf8(
    harness: StorageHarness,
) -> None:
    storage = harness.storage
    community, server = new_scope()
    path = RelPath("world/a\udcffb.dat")
    await harness.publish(community, server, {path.value: b"v1"})

    await storage.write_file(community, server, path, b"v2")

    (listed,) = await storage.list_file_versions(community, server, path)
    version = listed.version_id
    assert await storage.read_file_version(community, server, path, version) == b"v1"
    await storage.rollback_file(community, server, path, version)
    assert await storage.read_file(community, server, path) == b"v1"

"""S3Client contract against the in-memory fake and an actual S3 endpoint."""

from __future__ import annotations

import asyncio
import datetime as dt
import os
import uuid
from collections.abc import AsyncIterator

import pytest

from mc_server_dashboard_api.storage.adapters.object_client import (
    make_s3_client_factory,
)
from mc_server_dashboard_api.storage.adapters.object_store import S3Client, S3Object
from mc_server_dashboard_api.storage.domain.errors import (
    NotFoundError,
    ObjectKeyUnencodableError,
)
from tests.storage.fake_s3 import FakeS3Client, FakeS3Store
from tests.store_clock import StoreClock

_ENDPOINT = os.environ.get("MCD_TEST_S3_ENDPOINT")


@pytest.fixture(params=["fake", "live-s3"])
async def s3(
    request: pytest.FixtureRequest,
) -> AsyncIterator[tuple[S3Client, str, StoreClock, bool]]:
    clock = StoreClock()
    prefix = f"contract/{uuid.uuid4().hex}/"
    if request.param == "fake":
        yield FakeS3Client(FakeS3Store(clock=clock)), prefix, clock, True
        return
    if _ENDPOINT is None:
        pytest.skip("MCD_TEST_S3_ENDPOINT not set (no live S3 endpoint)")
    factory = make_s3_client_factory(
        endpoint=_ENDPOINT,
        bucket=os.environ.get("MCD_TEST_S3_BUCKET", "mcsd"),
        access_key=os.environ.get("MCD_TEST_S3_ACCESS_KEY", "mcsdaccess"),
        secret_key=os.environ.get("MCD_TEST_S3_SECRET_KEY", "mcsdsecret"),
        connect_timeout=10.0,
        read_timeout=60.0,
        retry_max_attempts=5,
    )
    async with factory() as client:
        try:
            yield client, prefix, clock, False
        finally:
            for obj in await client.list_objects(prefix):
                await client.delete_object(obj.key)


async def _read(client: S3Client, key: str) -> bytes:
    return b"".join([chunk async for chunk in await client.get_object(key)])


def _assert_store_time(obj: S3Object, clock: StoreClock, controlled: bool) -> None:
    assert obj.last_modified.tzinfo is not None
    assert obj.last_modified.utcoffset() == dt.timedelta(0)
    if controlled:
        assert obj.last_modified == clock.now
    else:
        # The live service owns its clock and may report only whole seconds. A
        # bounded value still catches an absent/sentinel LastModified mapping.
        assert dt.datetime(2000, 1, 1, tzinfo=dt.UTC) < obj.last_modified
        assert obj.last_modified < dt.datetime(3000, 1, 1, tzinfo=dt.UTC)


async def test_put_overwrites_one_object(
    s3: tuple[S3Client, str, StoreClock, bool],
) -> None:
    client, prefix, clock, controlled = s3
    key = prefix + "one"
    await client.put_object(key, b"old")
    clock.advance()

    await client.put_object(key, b"newer")

    assert await _read(client, key) == b"newer"
    (obj,) = await client.list_objects(prefix)
    assert (obj.key, obj.size) == (key, 5)
    _assert_store_time(obj, clock, controlled)


async def test_multipart_upload_is_listed_with_store_time(
    s3: tuple[S3Client, str, StoreClock, bool],
) -> None:
    client, prefix, clock, controlled = s3
    key = prefix + "multipart"

    async def parts() -> AsyncIterator[bytes]:
        yield b"part-one"
        yield b"part-two"

    await client.upload_multipart(key, parts())

    assert await _read(client, key) == b"part-onepart-two"
    (obj,) = await client.list_objects(prefix)
    assert (obj.key, obj.size) == (key, len(b"part-onepart-two"))
    _assert_store_time(obj, clock, controlled)


async def test_copy_creates_a_separate_object_with_store_time(
    s3: tuple[S3Client, str, StoreClock, bool],
) -> None:
    client, prefix, clock, controlled = s3
    source = prefix + "source"
    destination = prefix + "destination"
    await client.put_object(source, b"copy-me")
    clock.advance()

    await client.copy_object(source, destination)

    assert await _read(client, destination) == b"copy-me"
    (obj,) = await client.list_objects(destination)
    assert (obj.key, obj.size) == (destination, len(b"copy-me"))
    _assert_store_time(obj, clock, controlled)


async def test_missing_and_deleted_objects_are_absent(
    s3: tuple[S3Client, str, StoreClock, bool],
) -> None:
    client, prefix, _, _ = s3
    key = prefix + "one"
    assert await client.head_object(key) is None
    with pytest.raises(NotFoundError):
        await client.get_object(key)

    await client.delete_object(key)
    await client.put_object(key, b"contents")
    assert await client.head_object(key) == len(b"contents")
    await client.delete_object(key)
    await client.delete_object(key)

    assert await client.head_object(key) is None
    assert await client.list_objects(prefix) == []


async def test_first_key_is_the_lowest_key_under_its_prefix(
    s3: tuple[S3Client, str, StoreClock, bool],
) -> None:
    client, prefix, _clock, _controlled = s3
    assert await client.first_key(prefix) is None

    await client.put_object(prefix + "jars/two.jar", b"jar")
    await client.put_object(prefix + "jars/one.jar", b"jar")

    assert await client.first_key(prefix + "jars/") == prefix + "jars/one.jar"
    assert await client.first_key(prefix) == prefix + "jars/one.jar"
    assert await client.first_key(prefix + "communities/") is None


async def test_first_key_starts_after_a_given_key(
    s3: tuple[S3Client, str, StoreClock, bool],
) -> None:
    # The claim skips past one community's keys to sample the next community.
    client, prefix, _clock, _controlled = s3
    namespace = prefix + "communities/"
    await client.put_object(namespace + "a/servers/s/generation", b"1")
    await client.put_object(namespace + "a/servers/t/generation", b"1")
    await client.put_object(namespace + "b/servers/s/generation", b"1")

    assert await client.first_key(namespace, start_after=namespace + "a0") == (
        namespace + "b/servers/s/generation"
    )
    assert await client.first_key(namespace, start_after=namespace + "b0") is None


async def test_first_key_finds_a_deep_key_behind_deleted_siblings(
    s3: tuple[S3Client, str, StoreClock, bool],
) -> None:
    # The store owner claim reads "no key" as an empty store it may take.
    # SeaweedFS keeps a deleted key's directories, and 4.33 lists
    # only MaxKeys + 2 of them per directory, so a one-key listing behind three
    # emptied siblings reported none. Eight leave a margin.
    client, prefix, _clock, _controlled = s3
    namespace = prefix + "communities/"
    for i in range(8):
        gone = f"{namespace}a{i:02d}/servers/s/incoming/t1/level.dat"
        await client.put_object(gone, b"gone")
        await client.delete_object(gone)
    assert await client.first_key(namespace) is None

    live = namespace + "zz/servers/s/snapshots/x/world/level.dat"
    await client.put_object(live, b"w")

    assert await client.first_key(namespace) == live
    assert await client.first_key(namespace, start_after=namespace + "a00") == live


async def test_put_if_absent_never_replaces_an_existing_object(
    s3: tuple[S3Client, str, StoreClock, bool],
) -> None:
    # The store owner marker is claimed with this write: a second
    # writer must be refused, and the first writer's body must stay.
    client, prefix, _, _ = s3
    key = prefix + "claimed"

    assert await client.put_object_if_absent(key, b"first") is True
    assert await client.put_object_if_absent(key, b"second") is False

    assert await _read(client, key) == b"first"


async def test_put_if_absent_admits_one_of_many_concurrent_writers(
    s3: tuple[S3Client, str, StoreClock, bool],
) -> None:
    # Two APIs starting together on an unmarked bucket race the same create: the
    # store must let exactly one of them through.
    client, prefix, _, _ = s3
    key = prefix + "raced"
    bodies = [f"writer-{i}".encode() for i in range(8)]

    created = await asyncio.gather(
        *(client.put_object_if_absent(key, body) for body in bodies)
    )

    assert created.count(True) == 1
    assert await _read(client, key) == bodies[created.index(True)]


async def test_a_backslash_is_an_ordinary_key_character(
    s3: tuple[S3Client, str, StoreClock, bool],
) -> None:
    # Storage reads `\` in a name as an ordinary character, so the store must
    # keep it in the key. SeaweedFS rewrites it to `/` unless it runs with
    # -s3.allowBackslashInKey, so `dir\b` would land on `dir/b`, and `\b` on `b`,
    # overwriting each.
    client, prefix, _, _ = s3
    bodies = {"b": b"1", "\\b": b"2", "dir/b": b"3", "dir\\b": b"4"}
    for name, body in bodies.items():
        await client.put_object(prefix + name, body)

    for name, body in bodies.items():
        assert await _read(client, prefix + name) == body
    listed = sorted(obj.key for obj in await client.list_objects(prefix))
    assert listed == sorted(prefix + name for name in bodies)


@pytest.mark.parametrize("folders", [3, 120], ids=["probed", "scanned"])
async def test_a_level_has_its_objects_and_the_folders_that_hold_one(
    s3: tuple[S3Client, str, StoreClock, bool], folders: int
) -> None:
    # SeaweedFS goes on listing a folder whose keys were all deleted. An empty folder's
    # own key, which a cut-off write leaves, is no object, and hides none after it.
    client, prefix, _, _ = s3
    kept = ["a.txt", "a/deep/er/1", "a-b/1", "mods/z.jar"]
    left = ["left/", "", *(f"mods/{i:02}.jar/" for i in range(12))]
    await asyncio.gather(*(client.put_object(prefix + name, b"") for name in left))
    gone = [f"gone/{i}" for i in range(12)]
    many = [f"d{i:03}/f" for i in range(folders)]
    await asyncio.gather(
        *(client.put_object(prefix + name, b"x") for name in [*kept, *gone, *many])
    )
    await asyncio.gather(*(client.delete_object(prefix + name) for name in gone))

    level = [obj.key[len(prefix) :] for obj in await client.list_level(prefix)]

    assert {name.partition("/")[0] for name in level} == {
        name.partition("/")[0] for name in [*kept, *many]
    }
    assert await client.list_level(prefix + "gone/") == []


async def test_a_key_that_is_not_utf8_is_refused_and_stores_nothing(
    s3: tuple[S3Client, str, StoreClock, bool],
) -> None:
    # botocore cannot encode a key holding a surrogate escape (a name byte that
    # is not UTF-8), so the fake refuses one as the real client does: a fake
    # that stored it would hide that refusal from every adapter test.
    client, prefix, _, _ = s3
    key = prefix + "a\udcffb.dat"

    async def parts() -> AsyncIterator[bytes]:
        yield b"x"

    with pytest.raises(ObjectKeyUnencodableError):
        await client.put_object(key, b"x")
    with pytest.raises(ObjectKeyUnencodableError):
        await client.upload_multipart(key, parts())
    with pytest.raises(ObjectKeyUnencodableError):
        await client.head_object(key)

    assert await client.list_objects(prefix) == []

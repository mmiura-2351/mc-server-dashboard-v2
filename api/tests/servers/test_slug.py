"""Tests for server slug: generation, validation, create, rename."""

from __future__ import annotations

import datetime as dt
import re
import uuid
from unittest.mock import patch

import pytest

from mc_server_dashboard_api.servers.application.manage_server import (
    CreateServer,
    UpdateServer,
)
from mc_server_dashboard_api.servers.domain.entities import Server
from mc_server_dashboard_api.servers.domain.errors import (
    InvalidSlugError,
    PermissionDeniedError,
    SlugAlreadyTakenError,
    SlugExhaustedError,
)
from mc_server_dashboard_api.servers.domain.ports import PortRange
from mc_server_dashboard_api.servers.domain.slug import (
    _RESERVED,
    _SLUG_CHARS,
    _SLUG_LENGTH,
    generate_slug,
    validate_slug,
)
from mc_server_dashboard_api.servers.domain.value_objects import (
    CommunityId,
    DesiredState,
    ObservedState,
    ServerId,
    ServerName,
    ServerType,
)
from tests.servers.fakes import (
    FakeClock,
    FakeFileStore,
    FakeServerRepository,
    FakeUnitOfWork,
    FakeVersionValidator,
)

_COMMUNITY = CommunityId(uuid.uuid4())
_PORTS = PortRange(start=25565, end=25664)
_NOW = dt.datetime(2026, 6, 12, 12, 0, tzinfo=dt.timezone.utc)

_SLUG_PATTERN = re.compile(r"^[a-z0-9]{6}$")


def test_validate_slug_accepts_valid_dns_label() -> None:
    validate_slug("amber-falcon-42")  # no exception


def test_validate_slug_accepts_single_char_alphanumeric() -> None:
    validate_slug("a")
    validate_slug("0")


def test_validate_slug_accepts_63_char_label() -> None:
    validate_slug("a" * 63)


def test_validate_slug_rejects_64_chars() -> None:
    with pytest.raises(InvalidSlugError):
        validate_slug("a" * 64)


def test_validate_slug_rejects_leading_hyphen() -> None:
    with pytest.raises(InvalidSlugError):
        validate_slug("-amber")


def test_validate_slug_rejects_trailing_hyphen() -> None:
    with pytest.raises(InvalidSlugError):
        validate_slug("amber-")


def test_validate_slug_rejects_uppercase() -> None:
    with pytest.raises(InvalidSlugError):
        validate_slug("Amber-falcon-42")


def test_validate_slug_rejects_spaces() -> None:
    with pytest.raises(InvalidSlugError):
        validate_slug("amber falcon")


def test_validate_slug_rejects_empty() -> None:
    with pytest.raises(InvalidSlugError):
        validate_slug("")


def test_validate_slug_rejects_reserved_words() -> None:
    for word in _RESERVED:
        with pytest.raises(InvalidSlugError):
            validate_slug(word)


def test_validate_slug_reserved_list_is_not_empty() -> None:
    assert len(_RESERVED) > 0
    assert "api" in _RESERVED
    assert "relay" in _RESERVED
    assert "www" in _RESERVED


def test_generate_slug_has_correct_length() -> None:
    slug = generate_slug(taken=set())
    assert len(slug) == _SLUG_LENGTH


def test_generate_slug_matches_6char_alphanumeric_pattern() -> None:
    slug = generate_slug(taken=set())
    assert _SLUG_PATTERN.match(slug), f"unexpected slug format: {slug!r}"


def test_generate_slug_uses_only_allowed_charset() -> None:
    for _ in range(50):
        slug = generate_slug(taken=set())
        for ch in slug:
            assert ch in _SLUG_CHARS, f"unexpected char {ch!r} in slug {slug!r}"


def test_generate_slug_is_not_in_taken() -> None:
    taken: set[str] = set()
    for _ in range(20):
        slug = generate_slug(taken=taken)
        assert slug not in taken
        taken.add(slug)


def test_generate_slug_retries_on_collision() -> None:
    """If the first candidate is taken, a different slug is returned."""
    first = "aaaaaa"
    second = "aaaaab"
    taken = {first}
    calls: list[str] = []

    def _fixed_choice(seq: str) -> str:
        call_num = len(calls)
        # The first six calls (first candidate) return 'a'; the second candidate ends in
        # 'b'.
        if call_num < _SLUG_LENGTH:
            ch = "a"
        elif call_num < _SLUG_LENGTH * 2 - 1:
            ch = "a"
        else:
            ch = "b"
        calls.append(ch)
        return ch

    _choice_path = "mc_server_dashboard_api.servers.domain.slug.secrets.choice"
    with patch(_choice_path, _fixed_choice):
        slug = generate_slug(taken=taken)

    assert slug == second
    assert len(calls) == _SLUG_LENGTH * 2


def test_generate_slug_retries_on_reserved_word() -> None:
    """A generated slug is not a reserved word.

    No reserved word has a generated slug's length, so this does not reach the retry.
    """
    slug = generate_slug(taken=set())
    assert slug not in _RESERVED


def test_generate_slug_raises_when_all_attempts_taken() -> None:
    fixed = "aaaaaa"

    def _always_a(seq: str) -> str:
        return "a"

    with patch("mc_server_dashboard_api.servers.domain.slug.secrets.choice", _always_a):
        with pytest.raises(SlugExhaustedError):
            generate_slug(taken={fixed})


def test_generate_slug_result_passes_validation() -> None:
    for _ in range(50):
        slug = generate_slug(taken=set())
        validate_slug(slug)


def _make_create_use_case() -> CreateServer:
    return CreateServer(
        uow=FakeUnitOfWork(),
        clock=FakeClock(_NOW),
        version_validator=FakeVersionValidator(),
        file_store=FakeFileStore(),
        port_range=_PORTS,
    )


async def test_create_server_assigns_slug() -> None:
    use_case = _make_create_use_case()
    server = await use_case(
        community_id=_COMMUNITY,
        name="survival",
        mc_edition="java",
        mc_version="1.21.1",
        server_type="vanilla",
        config={},
    )
    assert server.slug
    assert _SLUG_PATTERN.match(server.slug), (
        f"expected 6-char slug, got {server.slug!r}"
    )
    validate_slug(server.slug)


async def test_create_server_auto_slug_is_6_chars() -> None:
    use_case = _make_create_use_case()
    server = await use_case(
        community_id=_COMMUNITY,
        name="survival",
        mc_edition="java",
        mc_version="1.21.1",
        server_type="vanilla",
        config={},
    )
    assert len(server.slug) == 6


async def test_create_server_slug_is_unique_across_creates() -> None:
    uow = FakeUnitOfWork()
    use_case = CreateServer(
        uow=uow,
        clock=FakeClock(_NOW),
        version_validator=FakeVersionValidator(),
        file_store=FakeFileStore(),
        port_range=_PORTS,
    )
    s1 = await use_case(
        community_id=_COMMUNITY,
        name="s1",
        mc_edition="java",
        mc_version="1.21.1",
        server_type="vanilla",
        config={},
    )
    s2 = await use_case(
        community_id=_COMMUNITY,
        name="s2",
        mc_edition="java",
        mc_version="1.21.1",
        server_type="vanilla",
        config={},
    )
    assert s1.slug != s2.slug


async def test_create_server_explicit_valid_slug_is_used() -> None:
    use_case = _make_create_use_case()
    server = await use_case(
        community_id=_COMMUNITY,
        name="survival",
        mc_edition="java",
        mc_version="1.21.1",
        server_type="vanilla",
        config={},
        slug="myslug",
    )
    assert server.slug == "myslug"


async def test_create_server_explicit_slug_invalid_raises_invalid_slug_error() -> None:
    use_case = _make_create_use_case()
    with pytest.raises(InvalidSlugError):
        await use_case(
            community_id=_COMMUNITY,
            name="survival",
            mc_edition="java",
            mc_version="1.21.1",
            server_type="vanilla",
            config={},
            slug="INVALID-UPPER",
        )


async def test_create_server_explicit_slug_reserved_raises_invalid_slug_error() -> None:
    use_case = _make_create_use_case()
    with pytest.raises(InvalidSlugError):
        await use_case(
            community_id=_COMMUNITY,
            name="survival",
            mc_edition="java",
            mc_version="1.21.1",
            server_type="vanilla",
            config={},
            slug="api",
        )


async def test_create_server_explicit_slug_taken_raises_slug_already_taken() -> None:
    uow = FakeUnitOfWork()
    use_case = CreateServer(
        uow=uow,
        clock=FakeClock(_NOW),
        version_validator=FakeVersionValidator(),
        file_store=FakeFileStore(),
        port_range=_PORTS,
    )
    await use_case(
        community_id=_COMMUNITY,
        name="first",
        mc_edition="java",
        mc_version="1.21.1",
        server_type="vanilla",
        config={},
        slug="taken1",
    )
    with pytest.raises(SlugAlreadyTakenError):
        await use_case(
            community_id=_COMMUNITY,
            name="second",
            mc_edition="java",
            mc_version="1.21.1",
            server_type="vanilla",
            config={},
            slug="taken1",
        )


async def test_create_server_blank_slug_generates_random() -> None:
    """A blank slug at create time is treated as omitted."""
    use_case = _make_create_use_case()
    server = await use_case(
        community_id=_COMMUNITY,
        name="survival",
        mc_edition="java",
        mc_version="1.21.1",
        server_type="vanilla",
        config={},
        slug="",
    )
    assert server.slug
    assert len(server.slug) > 0


async def test_create_server_none_slug_generates_random() -> None:
    use_case = _make_create_use_case()
    server = await use_case(
        community_id=_COMMUNITY,
        name="survival",
        mc_edition="java",
        mc_version="1.21.1",
        server_type="vanilla",
        config={},
        slug=None,
    )
    assert server.slug
    assert _SLUG_PATTERN.match(server.slug)


def _server(
    *,
    slug: str = "amber-falcon-42",
    desired: DesiredState = DesiredState.STOPPED,
    observed: ObservedState = ObservedState.STOPPED,
) -> Server:
    return Server(
        id=ServerId.new(),
        community_id=_COMMUNITY,
        name=ServerName("survival"),
        mc_edition="java",
        mc_version="1.21.1",
        server_type=ServerType.VANILLA,
        config={},
        game_port=25565,
        slug=slug,
        desired_state=desired,
        observed_state=observed,
        observed_at=None,
        assigned_worker_id=None,
        created_at=_NOW,
        updated_at=_NOW,
    )


def _make_update_use_case(repo: FakeServerRepository) -> UpdateServer:
    uow = FakeUnitOfWork(servers=repo)
    return UpdateServer(
        uow=uow,
        clock=FakeClock(_NOW),
        file_store=FakeFileStore(),
        port_range=_PORTS,
    )


async def _authorize_allow(perm: str) -> bool:
    return True


async def _authorize_deny(perm: str) -> bool:
    return False


async def test_rename_slug_happy_path() -> None:
    server = _server(slug="amber-falcon-42")
    repo = FakeServerRepository()
    repo.seed(server)
    use_case = _make_update_use_case(repo)

    updated = await use_case(
        community_id=_COMMUNITY,
        server_id=server.id,
        slug="cedar-wolf-07",
        authorize=_authorize_allow,
    )
    assert updated.slug == "cedar-wolf-07"


async def test_rename_slug_same_slug_is_noop() -> None:
    server = _server(slug="amber-falcon-42")
    repo = FakeServerRepository()
    repo.seed(server)
    use_case = _make_update_use_case(repo)

    updated = await use_case(
        community_id=_COMMUNITY,
        server_id=server.id,
        slug="amber-falcon-42",
        authorize=_authorize_allow,
    )
    assert updated.slug == "amber-falcon-42"


async def test_rename_slug_invalid_raises_422_error() -> None:
    server = _server()
    repo = FakeServerRepository()
    repo.seed(server)
    use_case = _make_update_use_case(repo)

    with pytest.raises(InvalidSlugError):
        await use_case(
            community_id=_COMMUNITY,
            server_id=server.id,
            slug="INVALID-UPPER",
            authorize=_authorize_allow,
        )


async def test_rename_slug_reserved_raises_invalid_error() -> None:
    server = _server()
    repo = FakeServerRepository()
    repo.seed(server)
    use_case = _make_update_use_case(repo)

    with pytest.raises(InvalidSlugError):
        await use_case(
            community_id=_COMMUNITY,
            server_id=server.id,
            slug="api",
            authorize=_authorize_allow,
        )


async def test_rename_slug_taken_raises_conflict() -> None:
    server1 = _server(slug="amber-falcon-42")
    server2 = _server(slug="cedar-wolf-07")
    repo = FakeServerRepository()
    repo.seed(server1)
    repo.seed(server2)
    use_case = _make_update_use_case(repo)

    with pytest.raises(SlugAlreadyTakenError):
        await use_case(
            community_id=_COMMUNITY,
            server_id=server1.id,
            slug="cedar-wolf-07",  # taken by server2
            authorize=_authorize_allow,
        )


async def test_rename_slug_requires_server_update_permission() -> None:
    server = _server()
    repo = FakeServerRepository()
    repo.seed(server)
    use_case = _make_update_use_case(repo)

    with pytest.raises(PermissionDeniedError) as exc_info:
        await use_case(
            community_id=_COMMUNITY,
            server_id=server.id,
            slug="cedar-wolf-07",
            authorize=_authorize_deny,
        )
    assert exc_info.value.permission == "server:update"


async def test_rename_slug_allowed_while_running() -> None:
    """The slug routes joins, and is looked up at join time, so a rename does not
    require the server to be at rest (docs/app/RELAY.md Section 3)."""
    server = _server(
        desired=DesiredState.RUNNING,
        observed=ObservedState.RUNNING,
    )
    repo = FakeServerRepository()
    repo.seed(server)
    use_case = _make_update_use_case(repo)

    updated = await use_case(
        community_id=_COMMUNITY,
        server_id=server.id,
        slug="cedar-wolf-07",
        authorize=_authorize_allow,
    )
    assert updated.slug == "cedar-wolf-07"

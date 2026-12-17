"""Adapter tests for :class:`MojangPlayerDirectory` (issue #4984).

The real adapter is driven over an httpx2 ``MockTransport``, with the SSRF
guard's resolver stubbed to a public address: no test touches Mojang or DNS.
"""

from __future__ import annotations

import functools
import uuid
from collections.abc import Callable

import httpx2
import pytest

from mc_server_dashboard_api.servers.adapters.mojang_player_directory import (
    MojangPlayerDirectory,
)
from mc_server_dashboard_api.servers.domain.errors import PlayerLookupFailedError
from mc_server_dashboard_api.servers.domain.groups import Player
from mc_server_dashboard_api.versions.adapters import ssrf_guard

_Handler = Callable[[httpx2.Request], httpx2.Response]

# Mojang's answer for ``JEB_``, observed 2026-12-14.
_JEB_ID = "853c80ef3c3749fdaa49938b674adae6"
_JEB_BODY = b'{"id":"853c80ef3c3749fdaa49938b674adae6","name":"jeb_"}'
_JEB = Player(uuid.UUID("853c80ef-3c37-49fd-aa49-938b674adae6"), "jeb_")


def _install_transport(
    monkeypatch: pytest.MonkeyPatch, handler: _Handler
) -> list[httpx2.Request]:
    """Route the adapter's client through ``handler``; return the requests sent."""

    sent: list[httpx2.Request] = []

    def recording(request: httpx2.Request) -> httpx2.Response:
        sent.append(request)
        return handler(request)

    transport = httpx2.MockTransport(recording)
    monkeypatch.setattr(
        httpx2,
        "AsyncClient",
        functools.partial(httpx2.AsyncClient, transport=transport),
    )

    async def _public_resolver(_host: str) -> list[str]:
        return ["93.184.216.34"]

    monkeypatch.setattr(ssrf_guard, "_async_resolve_host", _public_resolver)
    return sent


def _answer(status_code: int, body: bytes) -> _Handler:
    return lambda _request: httpx2.Response(status_code, content=body)


def _raise(error: type[httpx2.TransportError]) -> _Handler:
    def handler(request: httpx2.Request) -> httpx2.Response:
        raise error("no answer", request=request)

    return handler


_OVERSIZED = b'{"id":"%s","name":"jeb_","pad":"%s"}' % (
    _JEB_ID.encode(),
    b"x" * (64 * 1024),
)


@pytest.mark.parametrize(
    ("handler", "expected"),
    [
        pytest.param(_answer(200, _JEB_BODY), _JEB, id="200"),
        pytest.param(_answer(404, b'{"errorMessage":"none"}'), None, id="404"),
        # The status alone fails these: each carries a profile body.
        pytest.param(_answer(403, _JEB_BODY), PlayerLookupFailedError, id="403"),
        pytest.param(_answer(429, _JEB_BODY), PlayerLookupFailedError, id="429"),
        pytest.param(_answer(500, _JEB_BODY), PlayerLookupFailedError, id="500"),
        pytest.param(
            _raise(httpx2.ConnectError), PlayerLookupFailedError, id="connect"
        ),
        pytest.param(_raise(httpx2.ReadTimeout), PlayerLookupFailedError, id="timeout"),
        pytest.param(_answer(200, b"not json"), PlayerLookupFailedError, id="not-json"),
        pytest.param(_answer(200, b"[]"), PlayerLookupFailedError, id="not-an-object"),
        pytest.param(
            _answer(200, b'{"name":"jeb_"}'), PlayerLookupFailedError, id="no-id"
        ),
        pytest.param(
            _answer(200, b'{"id":"zz","name":"jeb_"}'),
            PlayerLookupFailedError,
            id="id-not-a-uuid",
        ),
        pytest.param(
            _answer(200, b'{"id":"%s","name":" "}' % _JEB_ID.encode()),
            PlayerLookupFailedError,
            id="blank-name",
        ),
        pytest.param(_answer(200, _OVERSIZED), PlayerLookupFailedError, id="oversized"),
    ],
)
async def test_mojang_answer_becomes_a_player_no_player_or_a_lookup_failure(
    monkeypatch: pytest.MonkeyPatch,
    handler: _Handler,
    expected: Player | None | type[PlayerLookupFailedError],
) -> None:
    sent = _install_transport(monkeypatch, handler)
    directory = MojangPlayerDirectory()

    if expected is PlayerLookupFailedError:
        with pytest.raises(PlayerLookupFailedError):
            await directory.find_java_player("JEB_")
    else:
        assert await directory.find_java_player("JEB_") == expected
    assert [(r.headers["host"], r.url.path) for r in sent] == [
        ("api.minecraftservices.com", "/minecraft/profile/lookup/name/JEB_")
    ]


@pytest.mark.parametrize(
    "name",
    ["a-b", "x" * 17, "", "jeb_\n", "../jeb_", "jeb_/x", "jéb_"],
)
async def test_a_name_no_java_account_can_have_sends_no_request(
    monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    sent = _install_transport(monkeypatch, _answer(200, _JEB_BODY))

    assert await MojangPlayerDirectory().find_java_player(name) is None
    assert sent == []

"""One server's unreadable pointer does not stop the API from starting.

The startup sweep reads each server's pointer to tell its live snapshot from the
superseded ones. A pointer the store answers with a fault, or one whose body is
not a pointer, names no live snapshot, so the sweep logs that server and keeps
every snapshot it has, and the rest of the pass goes on. This drives the real
``create_app`` lifespan on the object backend, over the in-memory S3 stub.
"""

from __future__ import annotations

import json
import logging
import uuid

import pytest

from mc_server_dashboard_api.app import create_app
from tests.storage.fake_s3 import FakeS3Store
from tests.storage.faulty_s3 import Faults, faulty_s3_factory

_COMMUNITY = uuid.UUID("10000000-0000-4000-8000-000000000001")


def _published(store: FakeS3Store, server: int) -> str:
    """Seed a server with its live snapshot and a superseded one; its prefix."""

    prefix = f"communities/{_COMMUNITY}/servers/{uuid.UUID(int=server)}/"
    store.objects[prefix + "snapshots/live/level.dat"] = b"live"
    store.objects[prefix + "snapshots/old/level.dat"] = b"superseded"
    store.objects[prefix + "current.json"] = json.dumps(
        {"snapshot": prefix + "snapshots/live/"}
    ).encode()
    return prefix


async def test_the_api_starts_past_servers_whose_pointer_cannot_be_read(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    store = FakeS3Store()
    faults = Faults()
    monkeypatch.setenv("MCD_API_STORAGE__BACKEND", "object")
    monkeypatch.setenv("MCD_API_STORAGE__OBJECT__ENDPOINT", "http://s3.invalid:8333")
    monkeypatch.setenv("MCD_API_STORAGE__OBJECT__BUCKET", "mcsd")
    monkeypatch.setenv("MCD_API_STORAGE__OBJECT__ACCESS_KEY", "ak")
    monkeypatch.setenv("MCD_API_STORAGE__OBJECT__SECRET_KEY", "sk")
    monkeypatch.setattr(
        "mc_server_dashboard_api.app.make_s3_client_factory",
        lambda **_kwargs: faulty_s3_factory(store, faults),
    )
    # The healthy server sorts last, so the sweep reaches it only past the
    # damaged ones.
    failing = _published(store, 1)
    garbled = _published(store, 2)
    shapeless = _published(store, 3)
    healthy = _published(store, 4)
    # The store answers the pointer's read with a 5xx; its HEAD still answers.
    faults.when = lambda op, key: op == "get_object" and key == failing + "current.json"
    store.objects[garbled + "current.json"] = b""
    store.objects[shapeless + "current.json"] = b"{}"
    app = create_app()

    with caplog.at_level(logging.ERROR):
        async with app.router.lifespan_context(app):
            pass

    for prefix in (failing, garbled, shapeless):
        assert prefix + "snapshots/live/level.dat" in store.objects
        assert prefix + "snapshots/old/level.dat" in store.objects
        assert any(
            rec.levelno == logging.ERROR and repr(prefix) in rec.getMessage()
            for rec in caplog.records
        ), prefix
    assert healthy + "snapshots/live/level.dat" in store.objects
    assert healthy + "snapshots/old/level.dat" not in store.objects

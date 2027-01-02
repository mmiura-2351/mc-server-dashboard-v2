"""Every use case that names a server or group refuses one of another community.

The route gate checks the caller against the community in the path, not against the
server or group the path names. ``load_server`` and ``_load_group`` make that match
inside the use case, so a use case that skips it hands one community's Owner another
community's server. This test finds every use case method that takes ``community_id``
with a ``server_id`` or a ``group_id``, so a new one joins by itself, and calls it with
the id of another community's row.
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import importlib
import inspect
import io
import pkgutil
import tarfile
import uuid
from collections.abc import Callable, Iterator
from typing import Any
from unittest.mock import MagicMock

import pytest

import mc_server_dashboard_api.servers.application as use_case_package
from mc_server_dashboard_api.servers.domain.entities import Server
from mc_server_dashboard_api.servers.domain.errors import (
    GroupNotFoundError,
    ServerNotFoundError,
)
from mc_server_dashboard_api.servers.domain.groups import (
    GroupId,
    GroupKind,
    GroupName,
    PlayerGroup,
)
from mc_server_dashboard_api.servers.domain.value_objects import (
    CommunityId,
    DesiredState,
    ObservedState,
    ServerId,
    ServerName,
    ServerType,
)
from tests.servers.fakes import FakeUnitOfWork

_NOW = dt.datetime(2026, 7, 11, 12, 0, tzinfo=dt.timezone.utc)
_OURS = CommunityId(uuid.uuid4())
_THEIRS = CommunityId(uuid.uuid4())

# They stream the backup that ``DownloadBackup.resolve`` read, and read no row.
_READS_NO_ROW = {"DownloadBackup.archive_size", "DownloadBackup.archive_stream"}

# The use case methods discovery finds today. A rename that hides some from it fails
# here, instead of leaving the test to run fewer cases, or none and skip.
_FOUND_TODAY = 84


def _use_cases() -> list[Any]:
    cases = list(_discover())
    assert len(cases) >= _FOUND_TODAY, f"discovery found only {len(cases)} cases"
    return cases


def _discover() -> Iterator[Any]:
    """Each public method that takes ``community_id`` and a server or group id."""

    for info in pkgutil.iter_modules(
        use_case_package.__path__, use_case_package.__name__ + "."
    ):
        module = importlib.import_module(info.name)
        for cls in vars(module).values():
            if not (
                inspect.isclass(cls)
                and cls.__module__ == info.name
                and dataclasses.is_dataclass(cls)
                and "uow" in {field.name for field in dataclasses.fields(cls)}
            ):
                continue
            for name, method in vars(cls).items():
                if (
                    not inspect.isfunction(method)
                    or (name.startswith("_") and name != "__call__")
                    or f"{cls.__name__}.{name}" in _READS_NO_ROW
                ):
                    continue
                parameters = inspect.signature(method).parameters
                if "community_id" not in parameters:
                    continue
                for target in ("server_id", "group_id"):
                    if target in parameters:
                        yield pytest.param(
                            cls,
                            name,
                            target,
                            id=f"{cls.__name__}.{name}-{target}",
                        )


def _server(community: CommunityId) -> Server:
    return Server(
        id=ServerId.new(),
        community_id=community,
        name=ServerName("srv"),
        mc_edition="java",
        mc_version="1.21.1",
        server_type=ServerType.PAPER,
        config={},
        desired_state=DesiredState.STOPPED,
        observed_state=ObservedState.STOPPED,
        observed_at=_NOW,
        assigned_worker_id=None,
        created_at=_NOW,
        updated_at=_NOW,
    )


def _group(community: CommunityId) -> PlayerGroup:
    return PlayerGroup(
        id=GroupId.new(),
        community_id=community,
        name=GroupName("ops"),
        kind=GroupKind.OP,
        players=[],
    )


def _tar_gz() -> bytes:
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w:gz") as archive:
        member = tarfile.TarInfo("world/level.dat")
        member.size = 1
        archive.addfile(member, io.BytesIO(b"x"))
    return out.getvalue()


def _valid_arguments() -> dict[str, Any]:
    """Valid values for the arguments a use case checks before it reads the row.

    ``content`` is an upload's stream here; a ``bytes`` parameter gets bytes.
    """

    return {
        "content": io.BytesIO(_tar_gz()),
        "filename": "plugin.jar",
        "name": "ops",
        "side": "client",
        "by": "name",
        "max_results": 10,
        "keep_last": 3,
    }


async def _run(call: Callable[..., Any], arguments: dict[str, Any]) -> None:
    result = call(**arguments)
    if inspect.isasyncgen(result):
        await anext(result)
    else:
        await result


@pytest.mark.parametrize(("use_case", "method", "target"), _use_cases())
async def test_a_row_of_another_community_is_not_found(
    use_case: type, method: str, target: str
) -> None:
    uow = FakeUnitOfWork()
    servers = {community: _server(community) for community in (_OURS, _THEIRS)}
    groups = {community: _group(community) for community in (_OURS, _THEIRS)}
    for server in servers.values():
        uow.servers.seed(server)
    for group in groups.values():
        uow.groups.seed(group)
    # Only the target is another community's: a group use case that also names a
    # server gets our own server, so the group's match is the one that must refuse.
    known = {
        **_valid_arguments(),
        "community_id": _OURS,
        "server_id": servers[_THEIRS if target == "server_id" else _OURS].id,
        "group_id": groups[_THEIRS if target == "group_id" else _OURS].id,
    }
    collaborators = {
        field.name: MagicMock()
        for field in dataclasses.fields(use_case)
        if field.init
        and field.default is dataclasses.MISSING
        and field.default_factory is dataclasses.MISSING
    }
    call = getattr(use_case(**{**collaborators, "uow": uow}), method)
    arguments = {
        name: b"x" if parameter.annotation == "bytes" else known.get(name, MagicMock())
        for name, parameter in inspect.signature(call).parameters.items()
        if parameter.default is parameter.empty or name in known
    }
    with pytest.raises(
        ServerNotFoundError if target == "server_id" else GroupNotFoundError
    ):
        await _run(call, arguments)

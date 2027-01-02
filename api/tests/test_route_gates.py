"""Each route of the API refuses the callers its gate must refuse.

``_GATES`` lists every HTTP route of the API, method by method, and every Web socket
route (method ``WS``), with the gate it must have. The first test fails for a route
missing from it, and for a row with no route. The second sends each gated route the
callers its gate must refuse, with fakes for the token check, the membership and the
permissions. A Web socket route refuses before it accepts, with the close code
``_WS_REFUSALS`` maps to each status below.

- no token: 401;
- for a route that asks a permission: a non-member gets 404 from the membership
  check, platform admin or not, except where a platform admin passes by design
  (community delete); a member gets 403 once the checker refuses that code, and the
  checker is asked for no other;
- for a route whose use case asks the permission: a non-member gets 404 from the
  membership check, platform admin or not;
- for a platform-admin route, or one that needs ``server:update`` in some community:
  an ordinary user gets 403.

The OpenAPI document and the docs assets are not in the table.
"""

from __future__ import annotations

import enum
import re
import uuid
from dataclasses import dataclass

import pytest
from fastapi import FastAPI, WebSocket
from fastapi.routing import APIRoute, APIWebSocketRoute, iter_route_contexts
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from mc_server_dashboard_api.community.domain.permission_checker import (
    MembershipVisibility,
    PermissionChecker,
)
from mc_server_dashboard_api.community.domain.value_objects import (
    AuthUser,
    CommunityId,
    Permission,
    ResourceRef,
    UserId,
)
from mc_server_dashboard_api.dependencies import (
    get_authenticate_request,
    get_current_user_ws,
    get_membership_visibility,
    get_permission_checker,
    holds_server_update_in_any_community,
)
from mc_server_dashboard_api.identity.application.authenticate_request import (
    Authentication,
)
from tests.client_utils import enter_client
from tests.identity.fakes import make_authentication, make_user


@dataclass(frozen=True)
class _Asks:
    """The route asks the caller's community for ``code``."""

    code: str
    admin_passes: bool = False


class _Gate(enum.Enum):
    PUBLIC = "anyone"
    SIGNED_IN = "a signed-in user"
    ADMIN = "a platform admin"
    SERVER_UPDATER = "server:update in some community, or a platform admin"
    MEMBER = "a member; the use case asks for the permission"
    WORKER = "the Worker credential"


_MEMBERSHIP = "membership"

# The close code a Web socket route refuses with, for the status an HTTP route answers.
_WS_REFUSALS = {4401: 401, 4403: 403, 4404: 404}

_C = "/communities/{community_id}"
_S = _C + "/servers/{server_id}"

_GATES: dict[tuple[str, str], _Asks | _Gate] = {
    ("GET", "/admin/communities"): _Gate.ADMIN,
    ("GET", "/admin/communities/{community_id}/servers"): _Gate.ADMIN,
    ("DELETE", "/admin/communities/{community_id}/servers/{server_id}"): _Gate.ADMIN,
    (
        "POST",
        "/admin/communities/{community_id}/servers/{server_id}/clear-torn-working-set",
    ): _Gate.ADMIN,
    ("POST", "/admin/communities/{community_id}/servers/{server_id}/stop"): _Gate.ADMIN,
    ("GET", "/admin/servers/statistics"): _Gate.ADMIN,
    ("GET", "/admin/users"): _Gate.ADMIN,
    ("POST", "/admin/users"): _Gate.ADMIN,
    ("DELETE", "/admin/users/{user_id}"): _Gate.ADMIN,
    ("POST", "/admin/users/{user_id}/deactivate"): _Gate.ADMIN,
    ("PUT", "/admin/users/{user_id}/platform-admin"): _Gate.ADMIN,
    ("POST", "/admin/users/{user_id}/reactivate"): _Gate.ADMIN,
    ("GET", "/audit"): _Gate.ADMIN,
    ("POST", "/auth/login"): _Gate.PUBLIC,
    ("POST", "/auth/logout"): _Gate.PUBLIC,
    ("POST", "/auth/refresh"): _Gate.PUBLIC,
    ("POST", "/auth/session"): _Gate.PUBLIC,
    ("GET", "/backups/statistics"): _Gate.ADMIN,
    ("GET", "/communities"): _Gate.SIGNED_IN,
    ("POST", "/communities"): _Gate.ADMIN,
    ("DELETE", _C): _Asks("community:delete", admin_passes=True),
    ("GET", _C): _Asks("community:read"),
    ("PATCH", _C): _Asks("community:update"),
    ("GET", _C + "/audit"): _Asks("audit:read"),
    ("WS", _C + "/events"): _Asks("server:read"),
    ("GET", _C + "/grants"): _Asks("grant:read"),
    ("POST", _C + "/grants"): _Asks("grant:manage"),
    ("DELETE", _C + "/grants/{grant_id}"): _Asks("grant:manage"),
    ("GET", _C + "/groups"): _Asks("group:read"),
    ("POST", _C + "/groups"): _Asks("group:manage"),
    ("DELETE", _C + "/groups/{group_id}"): _Asks("group:manage"),
    ("GET", _C + "/groups/{group_id}"): _Asks("group:read"),
    ("PATCH", _C + "/groups/{group_id}"): _Asks("group:manage"),
    ("POST", _C + "/groups/{group_id}/players"): _Asks("group:manage"),
    ("DELETE", _C + "/groups/{group_id}/players/{player_uuid}"): _Asks("group:manage"),
    ("GET", _C + "/groups/{group_id}/servers"): _Asks("group:read"),
    ("DELETE", _C + "/groups/{group_id}/servers/{server_id}"): _Asks("group:manage"),
    ("PUT", _C + "/groups/{group_id}/servers/{server_id}"): _Asks("group:manage"),
    ("GET", _C + "/me/permissions"): _Gate.SIGNED_IN,
    ("GET", _C + "/members"): _Asks("member:read"),
    ("POST", _C + "/members"): _Asks("member:add"),
    ("DELETE", _C + "/members/{user_id}"): _Asks("member:remove"),
    ("PUT", _C + "/members/{user_id}/roles"): _Asks("role:manage"),
    ("GET", _C + "/modpacks/projects/{project_id_or_slug}"): _Asks("server:create"),
    ("GET", _C + "/modpacks/search"): _Asks("server:create"),
    ("GET", _C + "/player-profiles/{username}"): _Asks("group:manage"),
    ("GET", _C + "/roles"): _Asks("role:read"),
    ("POST", _C + "/roles"): _Asks("role:manage"),
    ("DELETE", _C + "/roles/{role_id}"): _Asks("role:manage"),
    ("GET", _C + "/roles/{role_id}"): _Asks("role:read"),
    ("PATCH", _C + "/roles/{role_id}"): _Asks("role:manage"),
    ("GET", _C + "/servers"): _Asks("server:read"),
    ("POST", _C + "/servers"): _Asks("server:create"),
    ("POST", _C + "/servers/import"): _Asks("server:create"),
    ("POST", _C + "/servers/modpack"): _Asks("server:create"),
    ("POST", _C + "/servers/modpack/catalog"): _Asks("server:create"),
    ("DELETE", _S): _Asks("server:delete"),
    ("GET", _S): _Asks("server:read"),
    ("PATCH", _S): _Gate.MEMBER,
    ("GET", _S + "/backups"): _Asks("backup:read"),
    ("POST", _S + "/backups"): _Asks("backup:create"),
    ("DELETE", _S + "/backups/retention"): _Asks("backup:schedule"),
    ("PUT", _S + "/backups/retention"): _Asks("backup:schedule"),
    ("GET", _S + "/backups/statistics"): _Asks("backup:read"),
    ("POST", _S + "/backups/upload"): _Asks("backup:create"),
    ("DELETE", _S + "/backups/{backup_id}"): _Asks("backup:delete"),
    ("GET", _S + "/backups/{backup_id}/download"): _Asks("backup:read"),
    ("HEAD", _S + "/backups/{backup_id}/download"): _Asks("backup:read"),
    ("POST", _S + "/backups/{backup_id}/download-grant"): _Asks("backup:read"),
    ("POST", _S + "/backups/{backup_id}/restore"): _Asks("backup:restore"),
    ("POST", _S + "/catalog/install"): _Asks("plugin:manage"),
    ("GET", _S + "/catalog/projects/{project_id_or_slug}"): _Asks("plugin:read"),
    ("GET", _S + "/catalog/search"): _Asks("plugin:read"),
    ("GET", _S + "/client-mods"): _Asks("plugin:read"),
    ("GET", _S + "/client-mods/download"): _Asks("plugin:read"),
    ("HEAD", _S + "/client-mods/download"): _Asks("plugin:read"),
    ("GET", _S + "/client-mods/mrpack"): _Asks("plugin:read"),
    ("HEAD", _S + "/client-mods/mrpack"): _Asks("plugin:read"),
    ("POST", _S + "/command"): _Asks("server:command"),
    ("WS", _S + "/events"): _Asks("server:read"),
    ("GET", _S + "/export"): _Asks("file:read"),
    ("HEAD", _S + "/export"): _Asks("file:read"),
    ("POST", _S + "/export/download-grant"): _Asks("file:read"),
    ("DELETE", _S + "/files"): _Asks("file:edit"),
    ("GET", _S + "/files"): _Asks("file:read"),
    ("PUT", _S + "/files"): _Asks("file:edit"),
    ("POST", _S + "/files/directories"): _Asks("file:edit"),
    ("GET", _S + "/files/download"): _Asks("file:read"),
    ("HEAD", _S + "/files/download"): _Asks("file:read"),
    ("POST", _S + "/files/download-grant"): _Asks("file:read"),
    ("GET", _S + "/files/history"): _Asks("file:history"),
    ("POST", _S + "/files/rename"): _Asks("file:edit"),
    ("POST", _S + "/files/rollback"): _Asks("file:rollback"),
    ("POST", _S + "/files/search"): _Asks("file:read"),
    ("POST", _S + "/files/upload"): _Asks("file:edit"),
    ("GET", _S + "/files/version"): _Asks("file:read"),
    ("GET", _S + "/groups"): _Asks("group:read"),
    ("GET", _S + "/plugins"): _Asks("plugin:read"),
    ("POST", _S + "/plugins"): _Asks("plugin:manage"),
    ("POST", _S + "/plugins/resolve"): _Asks("plugin:read"),
    ("POST", _S + "/plugins/resolve/apply"): _Asks("plugin:manage"),
    ("GET", _S + "/plugins/updates"): _Asks("plugin:read"),
    ("GET", _S + "/plugins/validate"): _Asks("plugin:read"),
    ("DELETE", _S + "/plugins/{plugin_id}"): _Asks("plugin:manage"),
    ("GET", _S + "/plugins/{plugin_id}"): _Asks("plugin:read"),
    ("GET", _S + "/plugins/{plugin_id}/dependencies"): _Asks("plugin:read"),
    ("POST", _S + "/plugins/{plugin_id}/disable"): _Asks("plugin:manage"),
    ("POST", _S + "/plugins/{plugin_id}/enable"): _Asks("plugin:manage"),
    ("POST", _S + "/plugins/{plugin_id}/side"): _Asks("plugin:manage"),
    ("POST", _S + "/plugins/{plugin_id}/update"): _Asks("plugin:manage"),
    ("GET", _S + "/plugins/{plugin_id}/updates"): _Asks("plugin:read"),
    ("POST", _S + "/release-without-snapshot"): _Asks("server:stop"),
    ("DELETE", _S + "/resource-pack"): _Asks("server:update"),
    ("GET", _S + "/resource-pack"): _Asks("server:read"),
    ("POST", _S + "/resource-pack"): _Asks("server:update"),
    ("POST", _S + "/restart"): _Asks("server:restart"),
    ("GET", _S + "/schedules"): _Asks("schedule:read"),
    ("POST", _S + "/schedules"): _Gate.MEMBER,
    ("POST", _S + "/schedules/preview"): _Asks("schedule:read"),
    ("DELETE", _S + "/schedules/{schedule_id}"): _Gate.MEMBER,
    ("GET", _S + "/schedules/{schedule_id}"): _Asks("schedule:read"),
    ("PATCH", _S + "/schedules/{schedule_id}"): _Gate.MEMBER,
    ("GET", _S + "/schedules/{schedule_id}/runs"): _Asks("schedule:read"),
    ("GET", _S + "/sessions"): _Asks("session:read"),
    ("POST", _S + "/start"): _Asks("server:start"),
    ("POST", _S + "/stop"): _Asks("server:stop"),
    ("GET", _S + "/worker"): _Gate.MEMBER,
    ("PUT", _S + "/worker"): _Gate.MEMBER,
    (
        "POST",
        "/data-plane/communities/{community_id}/servers/{server_id}/snapshot",
    ): _Gate.WORKER,
    (
        "GET",
        "/data-plane/communities/{community_id}/servers/{server_id}/working-set",
    ): _Gate.WORKER,
    ("GET", "/docs"): _Gate.PUBLIC,
    ("GET", "/healthz"): _Gate.PUBLIC,
    ("GET", "/meta"): _Gate.SIGNED_IN,
    ("GET", "/ports/available"): _Gate.SIGNED_IN,
    ("GET", "/ports/check/{port}"): _Gate.SIGNED_IN,
    (
        "GET",
        "/public/resource-packs/{resource_pack_id}/{filename:rest_of_path}",
    ): _Gate.PUBLIC,
    (
        "HEAD",
        "/public/resource-packs/{resource_pack_id}/{filename:rest_of_path}",
    ): _Gate.PUBLIC,
    ("GET", "/readyz"): _Gate.PUBLIC,
    ("GET", "/redoc"): _Gate.PUBLIC,
    ("GET", "/resource-packs"): _Gate.SIGNED_IN,
    ("POST", "/resource-packs"): _Gate.SERVER_UPDATER,
    ("DELETE", "/resource-packs/{resource_pack_id}"): _Gate.SIGNED_IN,
    ("GET", "/resource-packs/{resource_pack_id}/download"): _Gate.SIGNED_IN,
    ("HEAD", "/resource-packs/{resource_pack_id}/download"): _Gate.SIGNED_IN,
    ("GET", "/storage/capacity"): _Gate.ADMIN,
    ("POST", "/users"): _Gate.PUBLIC,
    ("DELETE", "/users/me"): _Gate.SIGNED_IN,
    ("GET", "/users/me"): _Gate.SIGNED_IN,
    ("PATCH", "/users/me"): _Gate.SIGNED_IN,
    ("PUT", "/users/me/password"): _Gate.SIGNED_IN,
    ("DELETE", "/users/me/sessions"): _Gate.SIGNED_IN,
    ("GET", "/users/me/sessions"): _Gate.SIGNED_IN,
    ("DELETE", "/users/me/sessions/{session_id}"): _Gate.SIGNED_IN,
    ("GET", "/version"): _Gate.ADMIN,
    ("GET", "/versions"): _Gate.SIGNED_IN,
    ("POST", "/versions/jar-pool/gc"): _Gate.ADMIN,
    ("GET", "/versions/jar-pool/stats"): _Gate.ADMIN,
    ("POST", "/versions/refresh"): _Gate.ADMIN,
    ("GET", "/versions/{server_type}"): _Gate.SIGNED_IN,
    ("GET", "/workers"): _Gate.ADMIN,
    ("DELETE", "/workers/{worker_id}/drain"): _Gate.ADMIN,
    ("PUT", "/workers/{worker_id}/drain"): _Gate.ADMIN,
}


class _Caller:
    """Fakes for the token check, the membership and the permissions.

    Each request says who the caller is. The checker refuses every permission.
    ``asked`` holds what the last request asked: ``_MEMBERSHIP`` for the membership,
    and each permission code the checker was asked for.
    """

    def __init__(self, app: FastAPI) -> None:
        self.member = False
        self.admin = False
        self.asked: list[str] = []
        caller = self

        async def authenticate(*, access_token: str) -> Authentication:
            return make_authentication(make_user(is_platform_admin=caller.admin))

        def authenticate_socket(websocket: WebSocket) -> Authentication | None:
            if "authorization" not in websocket.headers:
                return None
            return make_authentication(make_user(is_platform_admin=caller.admin))

        class Visibility(MembershipVisibility):
            async def is_member(
                self, *, user_id: UserId, community_id: CommunityId
            ) -> bool:
                caller.asked.append(_MEMBERSHIP)
                return caller.member

        class Checker(PermissionChecker):
            async def can(
                self, *, user: AuthUser, operation: Permission, resource: ResourceRef
            ) -> bool:
                caller.asked.append(operation.value)
                return False

        app.dependency_overrides[get_authenticate_request] = lambda: authenticate
        app.dependency_overrides[get_current_user_ws] = authenticate_socket
        app.dependency_overrides[get_membership_visibility] = Visibility
        app.dependency_overrides[get_permission_checker] = Checker
        app.dependency_overrides[holds_server_update_in_any_community] = lambda: False
        self._client = enter_client(TestClient(app))

    def status(
        self,
        route: tuple[str, str],
        *,
        token: bool = True,
        member: bool = False,
        admin: bool = False,
    ) -> int:
        """The status the route answers, or 101 for a Web socket it accepts."""

        self.member, self.admin, self.asked = member, admin, []
        method, path = route
        url = "/api" + re.sub(r"{[^}]+}", lambda _: str(uuid.uuid4()), path)
        headers = {"Authorization": "Bearer token"} if token else {}
        if method != "WS":
            return self._client.request(method, url, headers=headers).status_code
        try:
            with self._client.websocket_connect(url, headers=headers):
                return 101
        except WebSocketDisconnect as refused:
            return _WS_REFUSALS.get(refused.code, refused.code)


def test_every_route_is_in_the_table(shared_app: FastAPI) -> None:
    routes = set()
    for context in iter_route_contexts(shared_app.routes):
        path = (context.path or "").removeprefix("/api")
        if isinstance(context.original_route, APIWebSocketRoute):
            routes.add(("WS", path))
        elif isinstance(context.original_route, APIRoute):
            routes.update((method, path) for method in context.methods or ())
    assert routes == _GATES.keys()


@pytest.mark.parametrize(
    "route",
    [route for route, gate in _GATES.items() if gate is not _Gate.PUBLIC],
    ids=" ".join,
)
def test_the_route_refuses_whom_its_gate_refuses(
    shared_app: FastAPI, route: tuple[str, str]
) -> None:
    gate = _GATES[route]
    caller = _Caller(shared_app)
    assert caller.status(route, token=False) == 401
    if gate in (_Gate.ADMIN, _Gate.SERVER_UPDATER):
        assert caller.status(route) == 403
    if isinstance(gate, _Asks) or gate is _Gate.MEMBER:
        admin_passes = isinstance(gate, _Asks) and gate.admin_passes
        for admin in [False] if admin_passes else [False, True]:
            assert caller.status(route, admin=admin) == 404
            assert caller.asked == [_MEMBERSHIP]
    if isinstance(gate, _Asks):
        assert caller.status(route, member=True) == 403
        assert caller.asked == [_MEMBERSHIP, gate.code]

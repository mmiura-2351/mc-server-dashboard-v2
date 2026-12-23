"""GET /meta: deployment facts the Web UI needs before any server exists.

Whether the game-ingress relay and its Bedrock path are enabled, and the
operator's memory-limit knobs. The create form uses the relay flag to hide the
game-port control: in relay mode the port is internal plumbing the API
auto-allocates, and players join port-less via ``<slug>.<base_domain>``
(RELAY.md Section 3).

It requires an authenticated user and no permission: no community or server scopes
these facts.
"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends
from pydantic import BaseModel

from mc_server_dashboard_api.config import Settings
from mc_server_dashboard_api.dependencies import get_current_user, get_settings
from mc_server_dashboard_api.http_body_limit import RequestBodyLimitRoute
from mc_server_dashboard_api.identity.domain.entities import User

router = APIRouter(route_class=RequestBodyLimitRoute)


class MetaResponse(BaseModel):
    """Deployment facts the Web UI reads before a server exists (issue #1002)."""

    relay_enabled: bool
    # Relay enabled AND the Bedrock capability flag. When true, installing Geyser on
    # a server allocates its ``bedrock_port`` and surfaces the Bedrock join address
    # on server responses.
    bedrock_enabled: bool
    # ``None`` means the operator has not set the knob.
    default_memory_limit_mb: int | None
    max_memory_limit_mb: int | None


@router.get("/meta")
async def meta(
    _user: Annotated[User, Depends(get_current_user)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> MetaResponse:
    """Report deployment-wide UI facts (currently: whether the relay is on)."""

    return MetaResponse(
        relay_enabled=settings.relay.enabled,
        bedrock_enabled=settings.relay.enabled and settings.relay.bedrock_enabled,
        default_memory_limit_mb=settings.memory_limit.default_mb,
        max_memory_limit_mb=settings.memory_limit.max_mb,
    )

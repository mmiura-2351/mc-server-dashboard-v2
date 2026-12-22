"""GET /version: the version the running API was built from.

``api/Dockerfile`` sets ``MCSD_VERSION`` from its ``VERSION`` build arg: the
release tag for a release deploy, ``git describe --tags --always --long`` for a
deploy of ``main``, which is never a bare tag, and ``0.0.0-dev`` for a build
that passes no arg, the plain ``docker compose up -d --build`` included. A
process run from source, with the variable unset, reports ``0.0.0-dev`` too. It
is not a setting.

Platform admins only: the version tells an outside caller which known defects
the deployment carries, so it stays out of the public ``/healthz``.
"""

from __future__ import annotations

import os

from fastapi import APIRouter, Depends
from pydantic import BaseModel

from mc_server_dashboard_api.dependencies import require_platform_admin
from mc_server_dashboard_api.http_body_limit import RequestBodyLimitRoute

router = APIRouter(route_class=RequestBodyLimitRoute)

_VERSION_ENV = "MCSD_VERSION"
_UNVERSIONED = "0.0.0-dev"


class VersionResponse(BaseModel):
    version: str


@router.get("/version", dependencies=[Depends(require_platform_admin)])
async def version() -> VersionResponse:
    return VersionResponse(version=os.environ.get(_VERSION_ENV) or _UNVERSIONED)

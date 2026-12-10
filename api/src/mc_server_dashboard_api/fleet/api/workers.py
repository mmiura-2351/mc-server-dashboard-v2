"""The /workers platform-admin surface for the Worker fleet.

A minimal operability surface guarded by the platform-admin axis (FR-AUTHZ-5)
since the fleet is cross-community infrastructure, not community-scoped:

- ``GET /workers`` lists the registered Workers with their advertised
  capabilities, current liveness, drain flag, and load (FR-WRK-2). The drain
  flag stays set while a drained Worker is offline, where ``status`` reads
  ``offline`` (issue #4804).
- ``PUT``/``DELETE /workers/{worker_id}/drain`` set or clear a Worker's drain
  flag (FR-WRK-5, worker:manage); a draining Worker is excluded from placement
  AND its assigned servers are marked ``desired=stopped``. The reconciler then
  drives the graceful stop, which since #849 also takes the final snapshot (the
  stop scratch is held for it since #845). Clearing the flag only re-enables
  placement; it does not restart the servers drain stopped.

  Convergence is ASYNCHRONOUS: ``PUT`` returns immediately with the count it
  *marked*, not stopped. The stops (and snapshots) happen only after the
  reconciler's grace window (660s default) plus a tick, and only while the Worker
  stays connected — an operator MUST keep the Worker up until the stops converge,
  since if it disconnects first and stays gone, the reconciler releases each
  server ``grace_seconds`` after the disconnect with no final snapshot: the
  snapshot is skipped, not deferred (CONFIGURATION.md Section 5.6). Confirm
  convergence PER SERVER — each drain-marked server reaching unassigned, at
  ``observed=stopped`` (``unknown`` when its Worker went away first) — NOT by
  assigned load: drain decrements the placement load synchronously, so ``GET
  /workers`` assigned load drops to 0 before any stop runs.

  Clearing the drain flag before convergence opens a transient oversubscription
  window: the load was freed at drain time, so the re-enabled Worker can take new
  placements while its drained instances are still stopping. Wait for convergence
  before un-draining.
"""

from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, status
from pydantic import BaseModel

from mc_server_dashboard_api.audit.domain import operations as ops
from mc_server_dashboard_api.audit.domain.events import AuditEvent, Outcome
from mc_server_dashboard_api.audit.domain.recorder import AuditRecorder
from mc_server_dashboard_api.dependencies import (
    get_audit_recorder,
    get_list_workers,
    get_set_worker_drain,
    require_platform_admin,
)
from mc_server_dashboard_api.fleet.application.list_workers import ListWorkers
from mc_server_dashboard_api.fleet.application.set_worker_drain import SetWorkerDrain
from mc_server_dashboard_api.fleet.domain.errors import InvalidWorkerIdError
from mc_server_dashboard_api.fleet.domain.registry import WorkerSnapshot
from mc_server_dashboard_api.fleet.domain.value_objects import WorkerId
from mc_server_dashboard_api.http_body_limit import RequestBodyLimitRoute
from mc_server_dashboard_api.http_datetime import UtcDatetime
from mc_server_dashboard_api.http_problem import problem
from mc_server_dashboard_api.identity.domain.entities import User

router = APIRouter(route_class=RequestBodyLimitRoute)


class HostResourcesResponse(BaseModel):
    cpu_cores: int
    memory_bytes: int


class CapabilitiesResponse(BaseModel):
    drivers: list[str]
    max_servers: int
    resources: HostResourcesResponse


class WorkerResponse(BaseModel):
    id: str
    version: str
    status: str
    drained: bool
    assigned_count: int
    registered_at: UtcDatetime
    last_heartbeat_at: UtcDatetime
    capabilities: CapabilitiesResponse


class WorkersResponse(BaseModel):
    workers: list[WorkerResponse]


class DrainResponse(BaseModel):
    # The number of assigned servers this drain call MARKED desired=stopped — an
    # async intent count, not the number already stopped. The reconciler then
    # drives the graceful stop + final snapshot while the Worker stays connected
    # (FR-WRK-5); a Worker still gone grace_seconds after its disconnect has its
    # servers released with no final snapshot. Confirm convergence per server
    # (each reaching unassigned, at observed=stopped, or unknown when its Worker
    # went away first), NOT by assigned load — drain decrements the load
    # synchronously, so it drops to 0 before any stop runs.
    servers_stopped: int


def _to_response(snapshot: WorkerSnapshot) -> WorkerResponse:
    caps = snapshot.capabilities
    return WorkerResponse(
        id=snapshot.id.value,
        version=snapshot.version,
        status=snapshot.status.value,
        drained=snapshot.drained,
        assigned_count=snapshot.assigned_count,
        registered_at=snapshot.registered_at,
        last_heartbeat_at=snapshot.last_heartbeat_at,
        capabilities=CapabilitiesResponse(
            drivers=sorted(driver.value for driver in caps.drivers),
            max_servers=caps.max_servers,
            resources=HostResourcesResponse(
                cpu_cores=caps.resources.cpu_cores,
                memory_bytes=caps.resources.memory_bytes,
            ),
        ),
    )


def _parse_worker_id(raw: str) -> WorkerId:
    # Canonicalised like the registration id, so any spelling of the UUID names
    # the same Worker (issue #3542). A non-UUID names no Worker (registration
    # refuses one), so it is the same 404 as an unknown id.
    try:
        return WorkerId.parse(raw)
    except InvalidWorkerIdError:
        raise problem(status.HTTP_404_NOT_FOUND, "not_found") from None


@router.get("/workers", dependencies=[Depends(require_platform_admin)])
async def list_workers(
    use_case: Annotated[ListWorkers, Depends(get_list_workers)],
) -> WorkersResponse:
    return WorkersResponse(workers=[_to_response(w) for w in use_case()])


@router.put("/workers/{worker_id}/drain")
async def set_worker_drain(
    worker_id: str,
    use_case: Annotated[SetWorkerDrain, Depends(get_set_worker_drain)],
    user: Annotated[User, Depends(require_platform_admin)],
    recorder: Annotated[AuditRecorder, Depends(get_audit_recorder)],
) -> DrainResponse:
    wid = _parse_worker_id(worker_id)
    servers_stopped = await use_case(worker_id=wid, draining=True)
    if servers_stopped is None:
        raise problem(status.HTTP_404_NOT_FOUND, "not_found")
    await recorder.record(
        AuditEvent(
            operation=ops.WORKER_DRAIN_SET,
            outcome=Outcome.SUCCESS,
            actor_id=user.id.value,
            target_type=ops.TARGET_WORKER,
            target_id=uuid.UUID(wid.value),
        )
    )
    return DrainResponse(servers_stopped=servers_stopped)


@router.delete(
    "/workers/{worker_id}/drain",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def clear_worker_drain(
    worker_id: str,
    use_case: Annotated[SetWorkerDrain, Depends(get_set_worker_drain)],
    user: Annotated[User, Depends(require_platform_admin)],
    recorder: Annotated[AuditRecorder, Depends(get_audit_recorder)],
) -> None:
    wid = _parse_worker_id(worker_id)
    if await use_case(worker_id=wid, draining=False) is None:
        raise problem(status.HTTP_404_NOT_FOUND, "not_found")
    await recorder.record(
        AuditEvent(
            operation=ops.WORKER_DRAIN_CLEAR,
            outcome=Outcome.SUCCESS,
            actor_id=user.id.value,
            target_type=ops.TARGET_WORKER,
            target_id=uuid.UUID(wid.value),
        )
    )

"""HTTP edge for the resource pack library (issues #1176, #1177).

Resource packs are global (not community-scoped). The authenticated routes live
under ``/resource-packs``; the unauthenticated public download endpoint lives
under ``/public/resource-packs/{id}/{filename}`` and is served by a separate
router so the auth middleware does not apply.

Upload requires ``server:update`` in at least one community. Delete requires
the caller to be the uploader or a platform admin. List and download require
only authentication. The public endpoint requires no authentication.

Assignment routes (issue #1177) live under
``/communities/{community_id}/servers/{server_id}/resource-pack`` and are
permission-gated per server (``server:update`` for assign/unassign,
``server:read`` for get).
"""

from __future__ import annotations

import uuid
from typing import Annotated
from urllib.parse import quote

from fastapi import APIRouter, Depends, Request, status
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict
from starlette.convertors import Convertor, register_url_convertor

from mc_server_dashboard_api.audit.domain import operations as ops
from mc_server_dashboard_api.audit.domain.events import AuditEvent, Outcome
from mc_server_dashboard_api.audit.domain.recorder import AuditRecorder
from mc_server_dashboard_api.community.domain.value_objects import (
    AuthUser,
    Permission,
)
from mc_server_dashboard_api.dependencies import (
    get_assign_resource_pack,
    get_audit_recorder,
    get_current_user,
    get_delete_resource_pack,
    get_download_resource_pack,
    get_get_resource_pack_assignment,
    get_list_resource_packs,
    get_plugin_and_pack_upload_admission,
    get_settings,
    get_unassign_resource_pack,
    get_upload_resource_pack,
    require_permission,
    require_server_update_in_any_community,
)
from mc_server_dashboard_api.http_binary import binary_openapi_response
from mc_server_dashboard_api.http_body_limit import (
    MULTIPART_OVERHEAD_BYTES,
    RequestBodyLimitRoute,
    request_body_limit,
)
from mc_server_dashboard_api.http_content_disposition import content_disposition
from mc_server_dashboard_api.http_datetime import UtcDatetime
from mc_server_dashboard_api.http_head import head_response
from mc_server_dashboard_api.http_problem import ProblemException, problem
from mc_server_dashboard_api.http_streaming import (
    ClosingStreamingResponse,
    aclose_stream,
    counted,
    started,
)
from mc_server_dashboard_api.http_upload import (
    FormFile,
    upload_form_openapi,
    uploaded_form,
)
from mc_server_dashboard_api.identity.domain.entities import User
from mc_server_dashboard_api.servers.api.server_assigned import server_assigned
from mc_server_dashboard_api.servers.application.archive_validation import (
    ArchiveUploadAdmission,
)
from mc_server_dashboard_api.servers.application.resource_packs import (
    MAX_RESOURCE_PACK_BYTES,
    AssignResourcePack,
    DeleteResourcePack,
    DownloadResourcePack,
    GetResourcePackAssignment,
    ListResourcePacks,
    UnassignResourcePack,
    UploadResourcePack,
)
from mc_server_dashboard_api.servers.domain.display_name import (
    checked_display_name,
)
from mc_server_dashboard_api.servers.domain.errors import (
    FileTooLargeError,
    InvalidResourcePackError,
    PermissionDeniedError,
    PlatformManagedKeyError,
    ResourcePackInUseError,
    ResourcePackNotFoundError,
    ResourcePackStorageUnavailableError,
    ServerAssignedError,
    ServerBusyError,
    ServerFileStorageUnavailableError,
    ServerFilesUnsettledError,
    ServerNotFoundError,
    ServerPartlyDeletedError,
    UploadBusyError,
    WorkingSetSeedFailedError,
)
from mc_server_dashboard_api.servers.domain.resource_pack import (
    ResourcePack,
    ResourcePackId,
)
from mc_server_dashboard_api.servers.domain.upload_filename import (
    is_valid_upload_filename,
)

router = APIRouter(route_class=RequestBodyLimitRoute)
public_router = APIRouter(route_class=RequestBodyLimitRoute)
assignment_router = APIRouter(route_class=RequestBodyLimitRoute)

_PACK_MEDIA_TYPE = "application/zip"


class ResourcePackResponse(BaseModel):
    """One resource pack's metadata."""

    id: uuid.UUID
    filename: str
    display_name: str
    description: str | None
    sha1_hash: str
    sha256_hash: str
    size_bytes: int
    download_url: str
    uploaded_by: uuid.UUID
    created_at: UtcDatetime
    updated_at: UtcDatetime

    @classmethod
    def from_pack(cls, pack: ResourcePack, *, base_url: str) -> "ResourcePackResponse":
        download_url = (
            f"{base_url}/api/public/resource-packs/"
            f"{pack.id.value}/{quote(pack.filename, safe='')}"
        )
        return cls(
            id=pack.id.value,
            filename=pack.filename,
            display_name=pack.display_name,
            description=pack.description,
            sha1_hash=pack.sha1_hash,
            sha256_hash=pack.sha256_hash,
            size_bytes=pack.size_bytes,
            download_url=download_url,
            uploaded_by=pack.uploaded_by,
            created_at=pack.created_at,
            updated_at=pack.updated_at,
        )


class ResourcePackListResponse(BaseModel):
    resource_packs: list[ResourcePackResponse]


def _public_base_url(request: Request) -> str:
    """Resolve the externally-reachable base URL from settings.

    Falls back to an empty string when unset (the download_url will then be a
    relative path, which is acceptable in dev/test environments).
    """

    return get_settings(request).server.public_base_url or ""


# The upload's multipart form (issue #5056), under the component name FastAPI
# gave it.
class _ResourcePackUploadForm(BaseModel):
    model_config = ConfigDict(title="Body_upload_resource_pack_api_resource_packs_post")

    file: FormFile
    display_name: str


@router.post(
    "/resource-packs",
    status_code=status.HTTP_201_CREATED,
    openapi_extra=upload_form_openapi(_ResourcePackUploadForm),
)
@request_body_limit(
    MAX_RESOURCE_PACK_BYTES + MULTIPART_OVERHEAD_BYTES, reason="too_large", upload=True
)
async def upload_resource_pack(
    request: Request,
    user: Annotated[User, Depends(require_server_update_in_any_community)],
    use_case: Annotated[UploadResourcePack, Depends(get_upload_resource_pack)],
    recorder: Annotated[AuditRecorder, Depends(get_audit_recorder)],
    base_url: Annotated[str, Depends(_public_base_url)],
    admission: Annotated[
        ArchiveUploadAdmission, Depends(get_plugin_and_pack_upload_admission)
    ],
) -> ResourcePackResponse:
    """Upload a resource pack (server:update in any community, issue #1176).

    The display name is stored stripped. Stripped, one that is empty or shows as
    empty (no character outside Unicode ``Cf``, ``Zs``, ``Zl`` and ``Zp``, issue
    #4002), over 200 characters, or carries a control character, a line or
    paragraph separator or a lone surrogate is 422 ``invalid_display_name``
    (issues #3922, #3988).

    **Only a few at a time (issue #3917).** The pack is validated on the small
    pool the archive uploads validate on. This route and the plugin upload admit
    at most four uploads at a time between them, apart from the archive uploads'
    four. One past that is 503 ``upload_busy``, refused after the filename and
    the display name are checked and before the upload is read, with nothing
    stored; sending it again shortly is the remedy.
    """

    # The name goes into the object key, the public download URL and the GC's
    # log lines, so one none of them can carry is refused before the upload is
    # read (issues #3907, #3922). A part with no ``filename=``
    # parameter never gets here: the form's validation answers it 422
    # ``validation_error``.
    form = uploaded_form(request, _ResourcePackUploadForm)
    filename = form.file.filename
    if not is_valid_upload_filename(filename):
        raise _unprocessable("invalid_filename")
    if not filename.lower().endswith(".zip"):
        raise _unprocessable("filename_not_zip")
    stored_name = checked_display_name(form.display_name)
    if stored_name is None:
        raise _unprocessable("invalid_display_name")

    try:
        with admission.slot():
            pack = await use_case(
                filename=filename,
                display_name=stored_name,
                content=form.file.file,
                uploaded_by=user.id.value,
            )
    except UploadBusyError as exc:
        raise _service_unavailable("upload_busy") from exc
    except InvalidResourcePackError as exc:
        raise _unprocessable("invalid_resource_pack") from exc
    except FileTooLargeError as exc:
        raise _too_large() from exc
    except ResourcePackStorageUnavailableError as exc:
        # The store failed the blob, which is written before the row: no pack was
        # created, and a retry uploads under a fresh id, so sending the upload
        # again is safe and 503 says so, where a generic 500 would not (issue
        # #2458). The failed attempt may leave an unreferenced blob, which the
        # resource-pack GC reclaims (issue #3277).
        raise _service_unavailable("storage_unavailable") from exc

    await recorder.record(
        AuditEvent(
            operation=ops.RESOURCE_PACK_UPLOAD,
            outcome=Outcome.SUCCESS,
            actor_id=user.id.value,
            target_type=ops.TARGET_RESOURCE_PACK,
            target_id=pack.id.value,
        )
    )
    return ResourcePackResponse.from_pack(pack, base_url=base_url)


@router.get("/resource-packs")
async def list_resource_packs(
    _user: Annotated[User, Depends(get_current_user)],
    use_case: Annotated[ListResourcePacks, Depends(get_list_resource_packs)],
    base_url: Annotated[str, Depends(_public_base_url)],
) -> ResourcePackListResponse:
    """List all resource packs (authenticated, issue #1176)."""

    packs = await use_case()
    return ResourcePackListResponse(
        resource_packs=[
            ResourcePackResponse.from_pack(p, base_url=base_url) for p in packs
        ]
    )


@router.delete(
    "/resource-packs/{resource_pack_id}",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def delete_resource_pack(
    resource_pack_id: uuid.UUID,
    user: Annotated[User, Depends(get_current_user)],
    use_case: Annotated[DeleteResourcePack, Depends(get_delete_resource_pack)],
    recorder: Annotated[AuditRecorder, Depends(get_audit_recorder)],
) -> None:
    """Delete a resource pack (uploader or platform admin, issue #1176).

    A store outage does not fail this route (issue #2458): the pack row is deleted
    and committed before the blob is touched, so the pack is gone either way and
    the blob cleanup is best-effort. A 503 here would ask for a retry that could
    only be answered 404.
    """

    try:
        await use_case(
            resource_pack_id=ResourcePackId(resource_pack_id),
            caller_id=user.id.value,
            is_platform_admin=user.is_platform_admin,
        )
    except ResourcePackNotFoundError as exc:
        raise _not_found() from exc
    except PermissionDeniedError as exc:
        raise _forbidden() from exc
    except ResourcePackInUseError as exc:
        raise _conflict("resource_pack_in_use") from exc

    await recorder.record(
        AuditEvent(
            operation=ops.RESOURCE_PACK_DELETE,
            outcome=Outcome.SUCCESS,
            actor_id=user.id.value,
            target_type=ops.TARGET_RESOURCE_PACK,
            target_id=resource_pack_id,
        )
    )


# Named once because two decorators register it: Starlette does not synthesize
# HEAD from a GET route, so the probe has to be declared (issue #2560). Both
# registrations point at the same endpoint function, so the gate, the headers and
# the error mapping cannot drift apart between the two methods.
_DOWNLOAD_PATH = "/resource-packs/{resource_pack_id}/download"


@router.get(
    _DOWNLOAD_PATH,
    response_class=StreamingResponse,
    responses={status.HTTP_200_OK: binary_openapi_response(_PACK_MEDIA_TYPE)},
)
@router.head(
    _DOWNLOAD_PATH,
    response_class=StreamingResponse,
    responses={status.HTTP_200_OK: binary_openapi_response(_PACK_MEDIA_TYPE)},
)
async def download_resource_pack(
    request: Request,
    resource_pack_id: uuid.UUID,
    user: Annotated[User, Depends(get_current_user)],
    use_case: Annotated[DownloadResourcePack, Depends(get_download_resource_pack)],
    recorder: Annotated[AuditRecorder, Depends(get_audit_recorder)],
) -> StreamingResponse:
    """Download a resource pack (authenticated, issue #1176).

    The response declares the pack's exact size as ``Content-Length``, so a client
    can show download progress and refuse an over-cap pack up front.

    **Probe** (issue #2560): a ``HEAD`` answers with the ``GET``'s status and
    headers and no body, so a client learns the size — from the store's size probe
    below — without starting a transfer. The route offers no ``Accept-Ranges``, so
    the probe reports the size but not resumption.
    """

    try:
        stream, pack, size_bytes = await use_case(
            resource_pack_id=ResourcePackId(resource_pack_id),
        )
        if request.method == "HEAD":
            # The size is already answered by the store's size probe inside the use
            # case; the probe returns before ``started()`` performs the body GET
            # (issue #2560), so a caller that asked for no bytes never opens the
            # blob. No download is recorded either: a metadata probe is not a
            # download, and auditing one would inflate the resource_pack:download
            # count.
            return head_response(
                media_type=_PACK_MEDIA_TYPE,
                headers=_download_headers(pack, size_bytes=size_bytes),
            )
        # Begin the stream here, so the blob is located while the status can still
        # be chosen (issue #2455). The size probe and the stream resolve the blob
        # independently, and the stream resolves it on its FIRST iteration — the
        # store's ``open`` does no I/O itself, so a stream that is never consumed
        # costs no request — while Starlette writes the status and Content-Length
        # before it touches the body iterator. A delete landing after the probe was
        # therefore answered as a 200 declaring a length the body could never
        # deliver. Beginning the stream makes it the plain 404 it is.
        stream = await started(stream)
    except ResourcePackNotFoundError as exc:
        raise _not_found() from exc
    except ResourcePackStorageUnavailableError as exc:
        # Both the probe and the open reach the store, and both now run before any
        # byte is on the wire, so an outage on either can still choose a status:
        # 503 the client retries rather than a generic 500 (issue #2455).
        raise _service_unavailable("storage_unavailable") from exc

    try:
        await recorder.record(
            AuditEvent(
                operation=ops.RESOURCE_PACK_DOWNLOAD,
                outcome=Outcome.SUCCESS,
                actor_id=user.id.value,
                target_type=ops.TARGET_RESOURCE_PACK,
                target_id=resource_pack_id,
            )
        )
    except BaseException:
        # No response will consume the stream now, and a begun stream holds the
        # store client it opened. Close it here rather than leave it to be
        # collected (issue #4263).
        await aclose_stream(stream)
        raise
    # Fail the response if the body ends below the declared length (issue #2337).
    # The blob store is object storage only: the length comes from a HEAD and the
    # bytes from a separate GET, so a store serving fewer bytes than it reported
    # ends the body cleanly short, with no exception to notice it by. Counting the
    # streamed bytes names that with both numbers, rather than leaving it to
    # whichever HTTP layer is underneath. The delete #2337 named no longer reaches
    # here: started() above resolved the GET while a status was still choosable.
    # The closing response closes the stream, and the client it holds, on every
    # way out, a client that goes away mid-download included (issue #3318).
    return ClosingStreamingResponse(
        counted(stream, size_bytes),
        media_type=_PACK_MEDIA_TYPE,
        headers=_download_headers(pack, size_bytes=size_bytes),
    )


def _download_headers(pack: ResourcePack, *, size_bytes: int) -> dict[str, str]:
    """The authenticated download's headers, shared by the GET and its HEAD probe.

    One source for both, so a probe cannot answer with a different header set than
    the download it is probing (issue #2560).

    Starlette populates no ``Content-Length`` for a streaming body, so without the
    explicit header the response is chunked (issue #2317). The declared value comes
    from the pack store, so it equals the streamed byte count — a length that
    disagrees corrupts or hangs the response over HTTP/2.
    """

    return {
        "Content-Disposition": content_disposition(pack.filename),
        "Content-Length": str(size_bytes),
        # Every authenticated download declares no-store (issue #2491). Here that
        # is a consistency call rather than a leak fix, and the distinction is
        # worth recording: the body is the same global library object for every
        # caller, and the public route below serves those same bytes to the world
        # unauthenticated (issue #2519).
        "Cache-Control": "no-store",
    }


# The route below declares its own caching policy, and the 200 and the 404
# declare different ones (issue #2562). Undeclared, neither was the origin's
# choice: this URL ends in the stored filename and so usually in ``.zip``, which
# hands the response to Cloudflare's extension heuristic — measured against the
# dev deployment, that cached even the 404 and injected a ``max-age=14400`` the
# origin never sent. Every other download URL here lacks an extension and is left
# alone, which is why this is the only route where the accident was observable.
#
# ``no-store`` is not the answer here, unlike on the authenticated route above
# (issue #2519): this one is unauthenticated by design (issue #1176) and serves
# immutable content — a pack has create and delete, no update — to the Minecraft
# game client, which caches it locally and verifies it against the
# ``resource-pack-sha1`` written beside the URL in ``server.properties``.
# ``no-store`` would defeat that cache and re-fetch a multi-MB pack on every
# player join.
#
# Named once because two decorators register it: Starlette does not synthesize
# HEAD from a GET route, so the probe has to be declared (issue #2632). Both
# registrations point at the same endpoint function, so the gate, the headers and
# the error mapping cannot drift apart between the two methods.
#
# ``filename`` takes the rest of the path, slashes included (issue #3922): a pack
# stored before the upload refused ``/`` in a name keeps it, and its URL, written
# to server.properties, ends in that name. The segment is only ever compared with
# the stored name, and the blob is located from the row, so a path shaped like a
# traversal names nothing.
_PUBLIC_DOWNLOAD_PATH = (
    "/public/resource-packs/{resource_pack_id}/{filename:rest_of_path}"
)


class _RestOfPathConvertor(Convertor[str]):
    """The rest of the path, newlines included, and at least one character.

    Starlette's own ``path`` matches ``.*``, which stops at a newline, and a pack
    stored before the upload refused control characters may have one in its name
    (issue #3907). This matches every name the plain segment did, and a ``/`` too.
    """

    regex = "(?s:.+)"

    def convert(self, value: str) -> str:
        return value

    def to_string(self, value: str) -> str:
        return value


register_url_convertor("rest_of_path", _RestOfPathConvertor())


@public_router.get(
    _PUBLIC_DOWNLOAD_PATH,
    response_class=StreamingResponse,
    responses={status.HTTP_200_OK: binary_openapi_response(_PACK_MEDIA_TYPE)},
)
@public_router.head(
    _PUBLIC_DOWNLOAD_PATH,
    response_class=StreamingResponse,
    responses={status.HTTP_200_OK: binary_openapi_response(_PACK_MEDIA_TYPE)},
)
async def public_download_resource_pack(
    request: Request,
    resource_pack_id: uuid.UUID,
    filename: str,
    use_case: Annotated[DownloadResourcePack, Depends(get_download_resource_pack)],
) -> StreamingResponse:
    """Public download endpoint for Minecraft clients (no auth, issue #1176).

    Validates that ``filename`` matches the stored filename (404 otherwise). It is
    the rest of the path, so a stored name with a ``/`` matches too, escaped or not
    (issue #3922). The response declares the pack's exact size as
    ``Content-Length``, which the game client shows as download progress.

    **Probe** (issue #2632): a ``HEAD`` answers with the ``GET``'s status and
    headers and no body, so a resumable-download client — this is the
    unauthenticated URL a Minecraft client fetches at join time, and it declares a
    ``Content-Length``, so it has a real reason to probe first — learns the size,
    from the store's size probe below, without starting a transfer. The route
    offers no ``Accept-Ranges``, so the probe reports the size but not resumption.
    The ``200`` carries the same ``public, max-age=3600, immutable`` the ``GET``
    declares, and the size-probe ``404`` its ``no-store``, so an edge (the one URL
    a shared cache demonstrably stores, issues #2588 / #2589) does not cache a
    probe differently from the download.
    """

    # Starlette populates no Content-Length for a streaming body, so the header is
    # explicit (issue #2317). The declared value comes from the pack store, so it
    # equals the streamed byte count.
    #
    # The filename goes into the use case rather than being compared afterwards:
    # the mismatch is then decided off the pack row alone, so a wrong filename on
    # this unauthenticated route costs no storage request (issue #2322).
    try:
        stream, pack, size_bytes = await use_case(
            resource_pack_id=ResourcePackId(resource_pack_id),
            expected_filename=filename,
        )
        if request.method == "HEAD":
            # The probe returns before ``started()`` performs the body GET (issue
            # #2632), so a caller that asked for no bytes never opens the blob. The
            # size is already answered by the store's size probe inside the use
            # case. This route records no audit event on the GET either, so the
            # probe has none to skip.
            return head_response(
                media_type=_PACK_MEDIA_TYPE,
                headers=_public_download_headers(pack, size_bytes=size_bytes),
            )
        # Same window as on the authenticated route (issue #2455): begin the stream
        # while a status can still be chosen, so a blob deleted after the size probe
        # is the 404 it is rather than a 200 declaring a length nothing will
        # deliver. A game client shown that 200 records a truncated pack.
        stream = await started(stream)
    except ResourcePackNotFoundError as exc:
        # This 404 is never stored, unlike the 200 below (issue #2562): a pack's id
        # is minted at creation and its filename is fixed at the same moment, so a
        # URL that 404s can never later become a 200. There is no staleness for a
        # cache to protect against and nothing to gain by storing it — and the
        # absence of a directive here is exactly how the four-hour negative cache
        # appeared. Declared at the raise rather than in ``_not_found``, which the
        # authenticated routes share.
        raise problem(
            status.HTTP_404_NOT_FOUND,
            "not_found",
            headers={"Cache-Control": "no-store"},
        ) from exc
    except ResourcePackStorageUnavailableError as exc:
        # 503, not 404: the pack is there and the fetch is worth retrying, which is
        # not what a client told "not found" would do (issue #2455).
        #
        # A 503 is a transient storage outage and must never be edge-cached (issues
        # #2562 / #2588 / #2589): this URL ends in the stored filename and so
        # usually in ``.zip``, the one URL a shared cache demonstrably stores, so a
        # cached 503 would amplify a brief outage into a multi-hour one for every
        # joining player. ``no-store``, mirroring the 404's raise above; declared
        # here rather than in ``_service_unavailable``, which the authenticated
        # route shares (its URL carries no cacheable extension).
        raise problem(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "storage_unavailable",
            headers={"Cache-Control": "no-store"},
        ) from exc

    # Same short-body guard as on the authenticated route (issue #2337), on the
    # route every joining Minecraft client hits: a body ending below the HEAD's
    # length fails here rather than passing for a complete pack. Closed on every
    # way out, as on the authenticated route (issue #3318).
    return ClosingStreamingResponse(
        counted(stream, size_bytes),
        media_type=_PACK_MEDIA_TYPE,
        headers=_public_download_headers(pack, size_bytes=size_bytes),
    )


def _public_download_headers(pack: ResourcePack, *, size_bytes: int) -> dict[str, str]:
    """The public download's headers, shared by the GET and its HEAD probe.

    One source for both, so a probe cannot answer with a different header set than
    the download it is probing (issue #2632).
    """

    return {
        "Content-Disposition": content_disposition(pack.filename),
        "Content-Length": str(size_bytes),
        # Public and long-lived, because the body is immutable and the client
        # verifies it by SHA-1 anyway (issue #2562): the max-age bounds only
        # how long a deleted pack stays fetchable from an edge. An hour is 4x
        # tighter than the value Cloudflare injects unasked, and still covers
        # the join storm that makes edge caching worth having.
        "Cache-Control": "public, max-age=3600, immutable",
    }


def _not_found() -> ProblemException:
    return problem(status.HTTP_404_NOT_FOUND, "not_found")


def _forbidden() -> ProblemException:
    return problem(status.HTTP_403_FORBIDDEN, "forbidden")


def _too_large() -> ProblemException:
    return problem(status.HTTP_413_CONTENT_TOO_LARGE, "too_large")


def _properties_too_large() -> ProblemException:
    # A server.properties the change would leave past 4 MiB (issue #5125): the
    # reason the file editor and the server import answer for that file, not
    # the pack upload's ``too_large``.
    return problem(status.HTTP_413_CONTENT_TOO_LARGE, "file_too_large")


def _unprocessable(reason: str) -> ProblemException:
    return problem(status.HTTP_422_UNPROCESSABLE_CONTENT, reason)


def _platform_managed_key(exc: PlatformManagedKeyError) -> ProblemException:
    # A server.properties a Java the server may run on would read with another
    # pack, or with another platform key than before (issues #5120, #5128): the
    # reason and ``key`` member the files API answers for that file.
    return problem(
        status.HTTP_422_UNPROCESSABLE_CONTENT,
        "platform_managed_key",
        extensions={"key": exc.key},
    )


def _conflict(reason: str) -> ProblemException:
    return problem(status.HTTP_409_CONFLICT, reason)


def _service_unavailable(reason: str) -> ProblemException:
    return problem(status.HTTP_503_SERVICE_UNAVAILABLE, reason)


async def _record_denied(
    recorder: AuditRecorder,
    operation: str,
    auth_user: AuthUser,
    community_id: uuid.UUID,
    server_id: uuid.UUID,
) -> None:
    """Record an assignment change refused for the server's state (issue #5031)."""

    await recorder.record(
        AuditEvent(
            operation=operation,
            outcome=Outcome.DENIED,
            actor_id=auth_user.user_id.value,
            community_id=community_id,
            target_type=ops.TARGET_SERVER,
            target_id=server_id,
        )
    )


# ---------------------------------------------------------------------------
# Assignment routes (issue #1177)
# ---------------------------------------------------------------------------

_ASSIGNMENT_PATH = "/communities/{community_id}/servers/{server_id}/resource-pack"
_SERVER_RESOURCE_TYPE = "server"


class AssignResourcePackRequest(BaseModel):
    resource_pack_id: uuid.UUID
    require_resource_pack: bool = False
    resource_pack_prompt: str | None = None


class ResourcePackAssignmentResponse(BaseModel):
    resource_pack: ResourcePackResponse
    require_resource_pack: bool
    resource_pack_prompt: str | None
    assigned_by: uuid.UUID
    assigned_at: UtcDatetime


@assignment_router.post(_ASSIGNMENT_PATH)
async def assign_resource_pack(
    community_id: uuid.UUID,
    server_id: uuid.UUID,
    body: AssignResourcePackRequest,
    auth_user: Annotated[
        AuthUser,
        Depends(
            require_permission(
                Permission("server:update"),
                resource_type=_SERVER_RESOURCE_TYPE,
                resource_id_param="server_id",
            )
        ),
    ],
    use_case: Annotated[AssignResourcePack, Depends(get_assign_resource_pack)],
    recorder: Annotated[AuditRecorder, Depends(get_audit_recorder)],
    base_url: Annotated[str, Depends(_public_base_url)],
) -> ResourcePackAssignmentResponse:
    """Assign a resource pack to a server (server:update, issue #1177).

    A ``server.properties`` the pack keys would take past 4 MiB, the most the
    Worker reads at start, as written or once the server's next start writes
    its port and RCON settings over it, is 413 ``file_too_large``, before the
    assignment changes (issue #5125).

    A ``server.properties`` that a Java the server may run on would read, once
    its next start writes its port and RCON settings over it, with a pack key
    other than the one the assign writes, or with another platform-managed key
    otherwise than before, is 422 ``platform_managed_key`` naming the key,
    before the assignment changes (issues #5120, #5128). Java 7 and 8 read some
    crafted lines otherwise than later Javas do; the files API repairs such a
    file.
    """

    from mc_server_dashboard_api.servers.domain.value_objects import (
        CommunityId,
        ServerId,
    )

    try:
        assignment, pack = await use_case(
            community_id=CommunityId(community_id),
            server_id=ServerId(server_id),
            resource_pack_id=ResourcePackId(body.resource_pack_id),
            require_resource_pack=body.require_resource_pack,
            resource_pack_prompt=body.resource_pack_prompt,
            assigned_by=auth_user.user_id.value,
            public_base_url=base_url,
        )
    except ServerNotFoundError as exc:
        raise _not_found() from exc
    except ResourcePackNotFoundError as exc:
        raise _not_found() from exc
    except ServerFilesUnsettledError as exc:
        await _record_denied(
            recorder, ops.RESOURCE_PACK_ASSIGN, auth_user, community_id, server_id
        )
        raise _conflict("server_unsettled") from exc
    except ServerAssignedError as exc:
        # At rest, but a stop still holds its Worker for the final snapshot,
        # which would publish over the server.properties rewrite (issue #3998).
        await _record_denied(
            recorder, ops.RESOURCE_PACK_ASSIGN, auth_user, community_id, server_id
        )
        raise server_assigned() from exc
    except ServerPartlyDeletedError as exc:
        await _record_denied(
            recorder, ops.RESOURCE_PACK_ASSIGN, auth_user, community_id, server_id
        )
        raise _conflict("deletion_incomplete") from exc
    except ServerBusyError as exc:
        raise _conflict("server_busy") from exc
    except FileTooLargeError as exc:
        raise _properties_too_large() from exc
    except PlatformManagedKeyError as exc:
        raise _platform_managed_key(exc) from exc
    except WorkingSetSeedFailedError as exc:
        # Writing server.properties failed after the assignment committed (issue
        # #4496): a mapped 503, as for the other working-set writes, not an
        # unmapped 500 (issue #2458). The file may not carry the pack yet, and
        # assigning again writes it. The assignment stands, so it is audited as
        # the success path does, as a server update's seed_failed is (#3483).
        await recorder.record(
            AuditEvent(
                operation=ops.RESOURCE_PACK_ASSIGN,
                outcome=Outcome.SUCCESS,
                actor_id=auth_user.user_id.value,
                community_id=community_id,
                target_type=ops.TARGET_SERVER,
                target_id=server_id,
            )
        )
        raise _service_unavailable("seed_failed") from exc
    except ServerFileStorageUnavailableError as exc:
        # The server.properties READ hit a store outage (issue #3233). It runs
        # before the assignment is upserted, so nothing changed.
        raise _service_unavailable("storage_unavailable") from exc

    await recorder.record(
        AuditEvent(
            operation=ops.RESOURCE_PACK_ASSIGN,
            outcome=Outcome.SUCCESS,
            actor_id=auth_user.user_id.value,
            community_id=community_id,
            target_type=ops.TARGET_SERVER,
            target_id=server_id,
        )
    )

    return ResourcePackAssignmentResponse(
        resource_pack=ResourcePackResponse.from_pack(pack, base_url=base_url),
        require_resource_pack=assignment.require_resource_pack,
        resource_pack_prompt=assignment.resource_pack_prompt,
        assigned_by=assignment.assigned_by,
        assigned_at=assignment.created_at,
    )


@assignment_router.delete(
    _ASSIGNMENT_PATH,
    status_code=status.HTTP_204_NO_CONTENT,
)
async def unassign_resource_pack(
    community_id: uuid.UUID,
    server_id: uuid.UUID,
    auth_user: Annotated[
        AuthUser,
        Depends(
            require_permission(
                Permission("server:update"),
                resource_type=_SERVER_RESOURCE_TYPE,
                resource_id_param="server_id",
            )
        ),
    ],
    use_case: Annotated[UnassignResourcePack, Depends(get_unassign_resource_pack)],
    recorder: Annotated[AuditRecorder, Depends(get_audit_recorder)],
) -> None:
    """Unassign the resource pack from a server (server:update, issue #1177).

    A ``server.properties`` past 4 MiB once its pack keys are cleared, as written
    or once the server's next start writes its port and RCON settings over it,
    is 413 ``file_too_large``, before the file or the assignment changes (issue
    #5125). A file the server reads the same once cleared is not written, so
    the assignment is removed whatever the file's size.

    A ``server.properties`` that a Java the server may run on would still read
    a pack key from, once its next start writes its port and RCON settings over
    it, or would read another platform-managed key from otherwise than before,
    is 422 ``platform_managed_key`` naming the key, before the file or the
    assignment changes, whether or not the clear writes the file (issues
    #5120, #5128).
    """

    from mc_server_dashboard_api.servers.domain.value_objects import (
        CommunityId,
        ServerId,
    )

    try:
        await use_case(
            community_id=CommunityId(community_id),
            server_id=ServerId(server_id),
        )
    except ServerNotFoundError as exc:
        raise _not_found() from exc
    except ResourcePackNotFoundError as exc:
        raise _not_found() from exc
    except ServerFilesUnsettledError as exc:
        await _record_denied(
            recorder, ops.RESOURCE_PACK_UNASSIGN, auth_user, community_id, server_id
        )
        raise _conflict("server_unsettled") from exc
    except ServerAssignedError as exc:
        # At rest, but a stop still holds its Worker for the final snapshot,
        # which would publish over the server.properties rewrite (issue #3998).
        await _record_denied(
            recorder, ops.RESOURCE_PACK_UNASSIGN, auth_user, community_id, server_id
        )
        raise server_assigned() from exc
    except ServerPartlyDeletedError as exc:
        await _record_denied(
            recorder, ops.RESOURCE_PACK_UNASSIGN, auth_user, community_id, server_id
        )
        raise _conflict("deletion_incomplete") from exc
    except ServerBusyError as exc:
        raise _conflict("server_busy") from exc
    except FileTooLargeError as exc:
        raise _properties_too_large() from exc
    except PlatformManagedKeyError as exc:
        raise _platform_managed_key(exc) from exc
    except ServerFileStorageUnavailableError as exc:
        # Reading or rewriting server.properties hit a store outage (issue
        # #3233). Both precede the row's delete, so the assignment still stands
        # and unassigning again clears the same keys; the interrupted write may
        # already have replaced the file.
        raise _service_unavailable("storage_unavailable") from exc

    await recorder.record(
        AuditEvent(
            operation=ops.RESOURCE_PACK_UNASSIGN,
            outcome=Outcome.SUCCESS,
            actor_id=auth_user.user_id.value,
            community_id=community_id,
            target_type=ops.TARGET_SERVER,
            target_id=server_id,
        )
    )


@assignment_router.get(_ASSIGNMENT_PATH)
async def get_resource_pack_assignment(
    community_id: uuid.UUID,
    server_id: uuid.UUID,
    _auth_user: Annotated[
        AuthUser,
        Depends(
            require_permission(
                Permission("server:read"),
                resource_type=_SERVER_RESOURCE_TYPE,
                resource_id_param="server_id",
            )
        ),
    ],
    use_case: Annotated[
        GetResourcePackAssignment, Depends(get_get_resource_pack_assignment)
    ],
    base_url: Annotated[str, Depends(_public_base_url)],
) -> ResourcePackAssignmentResponse | None:
    """Get the resource pack assignment for a server (server:read, issue #1177).

    "No pack assigned" is a normal state of a valid server, so it returns 200
    with a null body rather than 404; 404 is reserved for an unknown or
    forbidden server (issue #2238).
    """

    from mc_server_dashboard_api.servers.domain.value_objects import (
        CommunityId,
        ServerId,
    )

    try:
        result = await use_case(
            community_id=CommunityId(community_id),
            server_id=ServerId(server_id),
        )
    except ServerNotFoundError as exc:
        raise _not_found() from exc

    if result is None:
        return None

    assignment, pack = result

    return ResourcePackAssignmentResponse(
        resource_pack=ResourcePackResponse.from_pack(pack, base_url=base_url),
        require_resource_pack=assignment.require_resource_pack,
        resource_pack_prompt=assignment.resource_pack_prompt,
        assigned_by=assignment.assigned_by,
        assigned_at=assignment.created_at,
    )

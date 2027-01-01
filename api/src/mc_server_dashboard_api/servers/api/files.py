"""HTTP edge for server file management (REQUIREMENTS.md Section 6.10).

Routes live under ``/communities/{community_id}/servers/{server_id}/files`` and
are *per-resource* gated (``resource_type='server'``,
``resource_id_param='server_id'``) like the server routes: a grant on one server
opens exactly that server's files (FR-AUTHZ-2). The catalog codes are ``file:read``
(browse + read), ``file:edit`` (write), ``file:history`` (versions), and
``file:rollback``.

File content for the JSON read/write routes is carried base64-encoded so they are
bytes-faithful (the proto fields are ``bytes``; no text/encoding mangling). Bulk
transfer takes a different shape: ``/files/upload`` is a multipart
upload (``file:edit``) and ``/files/download`` streams a file's bytes or a
directory as a zip (``file:read``); both are at-rest only (running -> 409
``server_unsettled``) and are audited. The router is thin: it resolves use cases
via DI, runs them, and maps the servers file errors to HTTP codes (404 keeps the
no-existence-signal posture; a traversal-unsafe path is 422; an oversized edit /
upload is 413; a transitional server is 409; a disconnected worker is 503).

A store outage is 503 ``storage_unavailable`` on every route (``_storage_unavailable``).
A write may have been applied, in part or in whole, before the store stopped answering;
a repeat finishes it, or answers a 404 or a 409 that shows what the failed attempt left.

Running-server file failures carry a refined reason: the Worker
emits one umbrella ``FILE_ACCESS_DENIED`` for several distinct conditions, so the
read/list/write routes surface an honest 422 ``reason`` instead of collapsing
every denial into ``invalid_path``. The file-API problem-reason catalog is:

- ``invalid_path`` (422) — a genuine path-syntax rejection (absolute, ``..``), or a
  Worker's denial with no refined reason.
- ``is_a_directory`` (422) — a read or write whose path is a directory.
- ``not_a_directory`` (422) — a directory listing whose path is a regular file.
- ``symlink_refused`` (422) — a path-component symlink was refused rather than
  followed (the FR-FILE-4 escape-vector defence). Both branches produce it: the
  Worker for a running server, and Storage for one at rest, so the
  same request gets the same reason in either state.
- ``name_too_long`` (422) — a mutation's DESTINATION has a component past 255
  bytes in UTF-8 (write / upload / make_dir / a rename destination), on either backend:
  the member-name rule refuses it before Storage is asked. An over-long SOURCE (delete,
  rename-from) is a 404 miss instead, matching a read of the same name.
- ``path_too_deep`` (422) — a mutation's destination is more than 128 directory
  levels deep, counted as the Worker counts them: the root is level 0 and only
  directories count, so a file may have 129 components. A
  directory rename also judges every name it would create below the destination.
- ``path_too_long`` (422) — a mutation's destination, or a name a directory
  rename would create below it, is past 847 bytes, a new directory past 842.
- ``invalid_name_character`` (422) — a mutation's destination carries, in any
  component, a character an uploaded file's name may not carry: a ``\\``, a C1
  control character, a line or paragraph separator, a lone surrogate or a
  Unicode noncharacter. C0 and DEL stay ``invalid_path``.
  A NUL in a request string never reaches that check: the request rule refuses
  it as ``validation_error``.
- ``platform_managed_path`` (422) — a mutation whose destination would leave a
  DIRECTORY at the root ``server.properties`` path. Every write door creates its
  destination's missing parents, so the make-dir and the directory rename that
  name it outright and the write / upload / file rename that land
  UNDER it all reach the same directory, and all five answer
  identically. The platform's own writes need a file there; the sibling
  ``platform_managed_key`` guards the file's contents.
- ``reserved_name`` (422) — a mutation whose destination is, or lies under, a
  root name starting ``.mcsd_generation``: the Worker's generation marker, which
  a snapshot leaves out and a hydrate stamps. Every creation door
  answers it, a running write included; reads, deletes and a rename away stay
  open, so such an entry can still be cleared. A mutation whose destination has a
  component named exactly ``.dir`` answers it too, at any depth and on either backend:
  the object store's directory marker, which its listing hides and a make-dir rewrites.
- ``destination_exists`` (409) — a non-directory occupies the target, or a
  component the mutation needs as a directory (make_dir / write / upload / rename /
  rollback, on either backend); the same
  never-clobber conflict a rename onto an existing destination returns.
- ``invalid_version_id`` (422) — a malformed ``version_id`` (outside the
  ``VersionId`` charset) on the rollback / version-preview routes.
- ``file_too_large`` (413) — a read result or an edit payload past the
  control-plane file cap (the edge ``MAX_EDIT_BYTES`` cap shares this reason). A
  read at rest and a version preview are held to the same cap.

A write (``PUT /files``) edits a file branching on server state (REQUIREMENTS.md Section
6.9) and **creates** the target when it does not exist yet — at rest or running alike
(create-through to the live working set). ``422 invalid_path`` means the path is
genuinely malformed (absolute, or contains ``..``); it never means "this file does not
exist yet", so creating a new file on a running server with a valid relative path
succeeds (204) rather than 422.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import uuid
from collections.abc import AsyncIterator, Coroutine
from contextlib import nullcontext
from pathlib import PurePosixPath
from typing import Annotated, Any
from urllib.parse import quote

from fastapi import (
    APIRouter,
    Depends,
    Query,
    Request,
    Response,
    status,
)
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, Field

from mc_server_dashboard_api.audit.domain import operations as ops
from mc_server_dashboard_api.audit.domain.events import AuditEvent, Outcome
from mc_server_dashboard_api.audit.domain.recorder import AuditRecorder
from mc_server_dashboard_api.community.domain.value_objects import AuthUser, Permission
from mc_server_dashboard_api.dependencies import (
    get_archive_upload_admission,
    get_audit_recorder,
    get_delete_file,
    get_download_file,
    get_list_dir,
    get_list_file_versions,
    get_make_dir,
    get_read_file,
    get_read_file_version,
    get_rename_file,
    get_rollback_file,
    get_search_files,
    get_token_service,
    get_upload_file,
    get_write_file,
    path_uuid,
    require_download_access,
    require_permission,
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
from mc_server_dashboard_api.http_problem import (
    INSUFFICIENT_STORAGE_REASON,
    ProblemException,
    problem,
)
from mc_server_dashboard_api.http_streaming import (
    ClosingStreamingResponse,
    aclose_stream,
    started,
)
from mc_server_dashboard_api.http_upload import (
    FormFile,
    upload_form_openapi,
    uploaded_form,
)
from mc_server_dashboard_api.identity.domain.token_service import TokenService
from mc_server_dashboard_api.identity.domain.value_objects import (
    UserId as IdentityUserId,
)
from mc_server_dashboard_api.servers.api.server_assigned import server_assigned
from mc_server_dashboard_api.servers.application.archive_validation import (
    ArchiveUploadAdmission,
)
from mc_server_dashboard_api.servers.application.files import (
    MAX_EDIT_BYTES,
    MAX_UPLOAD_BYTES,
    DeleteFile,
    DownloadFile,
    ListDir,
    ListedFileVersion,
    ListFileVersions,
    MakeDir,
    ReadFile,
    ReadFileVersion,
    RenameFile,
    RollbackFile,
    SearchFiles,
    SearchLimit,
    SearchResult,
    WriteFile,
    file_download_grant_resource,
)
from mc_server_dashboard_api.servers.application.files import (
    UploadFile as UploadFileUseCase,
)
from mc_server_dashboard_api.servers.domain.control_plane import (
    WorkerUnavailableError,
)
from mc_server_dashboard_api.servers.domain.errors import (
    ArchiveTooLargeError,
    CommandDispatchError,
    ContentDirProtectedError,
    FileAlreadyExistsError,
    FileOriginNotRecordedError,
    FileTooLargeError,
    InsufficientStorageError,
    InvalidFilePathError,
    InvalidVersionIdError,
    LifecycleLockLostError,
    PlatformManagedKeyError,
    ServerAssignedError,
    ServerBusyError,
    ServerFileNotFoundError,
    ServerFileStorageUnavailableError,
    ServerFilesUnsettledError,
    ServerNotFoundError,
    ServerNotStoppedError,
    ServerPartlyDeletedError,
    UnreadableArchiveError,
    UploadBusyError,
)
from mc_server_dashboard_api.servers.domain.file_store import FileEntry, FileEntryKind
from mc_server_dashboard_api.servers.domain.upload_filename import (
    is_valid_upload_filename,
)
from mc_server_dashboard_api.servers.domain.value_objects import CommunityId, ServerId
from mc_server_dashboard_api.storage.adapters.object_key import escape_key_name

router = APIRouter(route_class=RequestBodyLimitRoute)

_SERVER_RESOURCE_TYPE = "server"

# The longest ``content_base64`` an edit may carry: the base64 of a
# file at the edit cap, 4 characters per 3 bytes with the last group padded. The
# decoder is strict (no whitespace, canonical padding), so nothing longer decodes
# to a file within the cap, and a longer string is refused before it is decoded.
# A file one or two bytes past the cap still encodes to this length; the use case's byte
# check refuses those.
MAX_EDIT_BASE64_CHARS = 4 * ((MAX_EDIT_BYTES + 2) // 3)

# The most request body the edit route reads. Past it the body is refused while
# it is still streaming in, instead of being buffered, parsed and decoded first.
#
# It is sized for the JSON *serialization* of that string, which is the client's
# choice, not just the string. Every base64 character is one byte on the wire
# except ``/``, which an encoder may write as the two-byte ``\/`` (PHP's does by
# default); a file of all 0xFF bytes encodes to nothing but ``/``, so escaping
# can at most double the string. The 64 KiB on top covers the envelope — the
# key, the punctuation and insignificant whitespace. A body that spells
# characters as six-byte ``\uXXXX`` escapes is valid JSON too, but no mainstream
# encoder emits one for ASCII and it is not provided for: such a body is refused
# here once it passes this limit.
MAX_WRITE_BODY_BYTES = 2 * MAX_EDIT_BASE64_CHARS + 64 * 1024

# The ``?path=`` default shared by the download and its grant mint. The two must
# read the same value for an absent parameter, or a grant minted without a path
# would not redeem the URL it names.
_DEFAULT_DOWNLOAD_PATH = "."

# The download's two branches: a directory streams as a zip, a file as opaque
# bytes. The HEAD probe declares the same type as the body it stands for.
_ZIP_MEDIA_TYPE = "application/zip"
_FILE_MEDIA_TYPE = "application/octet-stream"

# Named once because two decorators register it: Starlette does not synthesize
# HEAD from a GET route, so the probe has to be declared. Both
# registrations point at the same endpoint function, so the gate, the headers and
# the error mapping cannot drift apart between the two methods.
_DOWNLOAD_PATH = "/communities/{community_id}/servers/{server_id}/files/download"


def _download_grant_resource(request: Request) -> str:
    """Bind a file download grant to the request's server and ``?path=``.

    The *same* callable runs at issuance and at redemption, so the two cannot
    build different strings for the same URL.
    """

    return file_download_grant_resource(
        path_uuid(request, "community_id"),
        path_uuid(request, "server_id"),
        request.query_params.get("path", _DEFAULT_DOWNLOAD_PATH),
    )


class FileContentResponse(BaseModel):
    """A file's bytes, base64-encoded for JSON transport."""

    path: str
    content_base64: str


class WriteFileRequest(BaseModel):
    # ``maxLength`` is documented, not enforced by the schema: the route refuses a
    # longer string itself, as the 413 ``file_too_large`` of any over-size edit rather
    # than a 422 validation error.
    content_base64: str = Field(
        default="", json_schema_extra={"maxLength": MAX_EDIT_BASE64_CHARS}
    )


class DirEntryResponse(BaseModel):
    name: str
    # What the entry itself is, never what a link points at: only a
    # ``file`` can be opened and only a ``directory`` listed. ``symlink`` and
    # ``other`` (FIFO, socket, device) appear in a running server's listing.
    kind: FileEntryKind
    size: int

    @classmethod
    def from_entry(cls, entry: FileEntry) -> "DirEntryResponse":
        # A name is bytes and JSON text must be UTF-8, so it is shown escaped as
        # an object key holds it: a byte that is not UTF-8 as DEL
        # and two hex digits, a DEL as DEL ``7f``. No request names it back: a
        # path holding DEL is refused.
        return cls(name=escape_key_name(entry.name), kind=entry.kind, size=entry.size)


class DirListingResponse(BaseModel):
    path: str
    entries: list[DirEntryResponse]
    truncated: bool = False


class FileVersionResponse(BaseModel):
    """One retained version: the content from before a change, with who made
    that change and how."""

    version_id: str
    size: int
    # The user who changed the file away from this version. ``changed_by``,
    # ``changed_by_username`` and ``operation`` are all null when no origin is
    # recorded: a version retained before origins were, or by a write that
    # records none.
    changed_by: uuid.UUID | None
    # Resolved at read time; null when the user no longer exists, and the client
    # then shows ``changed_by``.
    changed_by_username: str | None
    # The audit operation code of the change: ``file:write``, ``file:upload``,
    # ``file:delete`` or ``file:rollback``.
    operation: str | None

    @classmethod
    def from_listed(cls, listed: ListedFileVersion) -> "FileVersionResponse":
        origin = listed.version.origin
        return cls(
            version_id=listed.version.version_id,
            size=listed.version.size,
            changed_by=None if origin is None else origin.actor_id,
            changed_by_username=listed.changed_by_username,
            operation=None if origin is None else origin.operation,
        )


class FileVersionsResponse(BaseModel):
    path: str
    versions: list[FileVersionResponse]


class RollbackRequest(BaseModel):
    version_id: str = Field(min_length=1)


class RenameRequest(BaseModel):
    """Source and destination rel-paths for a rename."""

    # ``from`` is a Python keyword, so the model attribute is ``from_``.
    from_: str = Field(alias="from", min_length=1)
    to: str = Field(min_length=1)


class SearchRequest(BaseModel):
    """A name/content search query with a result cap."""

    query: str
    by: str = Field(default="name")
    max_results: int = Field(default=100, ge=1)


class SearchResponse(BaseModel):
    """``stopped_by`` names the limit that ended a ``truncated`` search, else null."""

    paths: list[str]
    truncated: bool
    stopped_by: SearchLimit | None


@router.get("/communities/{community_id}/servers/{server_id}/files")
async def read_or_list_files(
    community_id: uuid.UUID,
    server_id: uuid.UUID,
    _authorized: Annotated[
        object,
        Depends(
            require_permission(
                Permission("file:read"),
                resource_type=_SERVER_RESOURCE_TYPE,
                resource_id_param="server_id",
            )
        ),
    ],
    read_use_case: Annotated[ReadFile, Depends(get_read_file)],
    list_use_case: Annotated[ListDir, Depends(get_list_dir)],
    path: Annotated[str, Query()] = ".",
    list_dir: Annotated[bool, Query(alias="list")] = False,
) -> FileContentResponse | DirListingResponse:
    """Read a file (default) or browse a directory (``?list=true``).

    Both reads and browsing branch on server state (Section 6.9): a running
    server is served from the Worker's live working set, a server at rest from
    the authoritative copy.
    """

    if list_dir:
        try:
            listing = await list_use_case(
                community_id=CommunityId(community_id),
                server_id=ServerId(server_id),
                rel_path=path,
            )
        except ServerNotFoundError as exc:
            raise _not_found() from exc
        except ServerFileNotFoundError as exc:
            raise _not_found() from exc
        except InvalidFilePathError as exc:
            # exc.reason refines a file denial: a non-path condition
            # (not_a_directory / symlink_refused) surfaces honestly instead of a
            # blanket invalid_path. Running or at rest — Storage refuses a
            # path-component symlink with the same reason.
            raise _unprocessable(exc.reason) from exc
        except ServerFilesUnsettledError as exc:
            raise _conflict("server_unsettled") from exc
        except WorkerUnavailableError as exc:
            raise _service_unavailable("worker_unavailable") from exc
        except CommandDispatchError as exc:
            raise _conflict("command_failed") from exc
        except ServerFileStorageUnavailableError as exc:
            raise _storage_unavailable() from exc
        return DirListingResponse(
            path=path,
            entries=[DirEntryResponse.from_entry(e) for e in listing.entries],
            truncated=listing.truncated,
        )

    # This base64 JSON read stays whole-bytes by design (not streamed like the
    # file download): the bytes ARE the response payload (base64 in
    # the JSON body), so there is nothing to stream into — it is an interactive
    # small-file read, not a bulk download. A large file is downloaded via
    # /files/download (the streamed branch).
    try:
        content = await read_use_case(
            community_id=CommunityId(community_id),
            server_id=ServerId(server_id),
            rel_path=path,
        )
    except ServerNotFoundError as exc:
        raise _not_found() from exc
    except ServerFileNotFoundError as exc:
        raise _not_found() from exc
    except InvalidFilePathError as exc:
        # exc.reason refines a file denial: a non-path condition
        # (is_a_directory / symlink_refused) surfaces honestly instead of a blanket
        # invalid_path. Running or at rest — Storage refuses a path-component
        # symlink with the same reason.
        raise _unprocessable(exc.reason) from exc
    except FileTooLargeError as exc:
        # A read of a file past the control-plane cap: the Worker reports
        # payload_too_large for a running server, and Storage
        # refuses one at rest from its size, 413 like an edit cap.
        raise _too_large() from exc
    except ServerFilesUnsettledError as exc:
        raise _conflict("server_unsettled") from exc
    except WorkerUnavailableError as exc:
        raise _service_unavailable("worker_unavailable") from exc
    except CommandDispatchError as exc:
        raise _conflict("command_failed") from exc
    except ServerFileStorageUnavailableError as exc:
        raise _storage_unavailable() from exc
    return FileContentResponse(
        path=path, content_base64=base64.b64encode(content).decode("ascii")
    )


@router.put(
    "/communities/{community_id}/servers/{server_id}/files",
    status_code=status.HTTP_204_NO_CONTENT,
)
@request_body_limit(MAX_WRITE_BODY_BYTES, reason="file_too_large")
async def write_file(
    community_id: uuid.UUID,
    server_id: uuid.UUID,
    body: WriteFileRequest,
    authorized: Annotated[
        AuthUser,
        Depends(
            require_permission(
                Permission("file:edit"),
                resource_type=_SERVER_RESOURCE_TYPE,
                resource_id_param="server_id",
            )
        ),
    ],
    use_case: Annotated[WriteFile, Depends(get_write_file)],
    recorder: Annotated[AuditRecorder, Depends(get_audit_recorder)],
    path: Annotated[str, Query()] = ".",
) -> None:
    """Edit a file, branching on server state (Section 6.9).

    A successful write is audited (``file:write``); a write refused because the
    server is unsettled is recorded DENIED, matching the upload posture.

    **Platform-managed keys.** A write to the root-level ``server.properties`` may not
    change the keys the platform owns — ``server-port`` (tracks the DB ``game_port``),
    the RCON triple the control plane reaches the server with, and the resource-pack
    keys written from the assignment row. Such a write is 422 ``platform_managed_key``
    with the offending key in the ``key`` member. The comparison is against the file's
    current bytes, so leaving those keys untouched — the ordinary case for editing
    ``motd`` or ``max-players`` — passes; removing one, or appending a second line for
    one, counts as changing it. A resource-pack key that is absent on one side and the
    server's default on the other does not: the server reads both the same, and writes
    those lines itself at its first start.

    **Size.** For a server with a port, a write of the root ``server.properties`` that
    the server's next start would take past 4 MiB, the most the Worker reads, writing
    its port and RCON settings over it (before and after the file's other lines, with a
    43-character password), is 413 ``file_too_large``, as a file past 4 MiB is.

    **No directory may stand at that path.** A write to a path UNDER the root
    ``server.properties`` name creates the name as a directory on the way, which the key
    guard above cannot see (a directory carries no keys) and the platform's own writes
    cannot survive; it is 422 ``platform_managed_path``. Writing the file itself is
    unaffected.

    **The generation marker's name is reserved.** A write, at rest or running, to a root
    name starting ``.mcsd_generation`` — the Worker's generation marker — or under one
    is 422 ``reserved_name``. A same-named entry deeper in the tree is ordinary user
    data. A path with a component named exactly ``.dir``, at any depth, is 422
    ``reserved_name`` too: the object store's directory marker.

    **The member-name rule.** A path more than 128 directory levels deep is 422
    ``path_too_deep`` (the root is level 0 and only directories count, so a file path
    may have 129 components), one with a component past 255 bytes in UTF-8
    ``name_too_long`` and one past 847 bytes ``path_too_long``, on either storage
    backend. A path carrying a ``\\``, a C1 control character, a line or paragraph
    separator, a lone surrogate or a Unicode noncharacter in any component is 422
    ``invalid_name_character``; C0 and DEL stay ``invalid_path``. A NUL in a request
    string never reaches that check: the request rule refuses it as
    ``validation_error``. Running or at rest alike, before the Worker is asked.
    """

    if len(body.content_base64) > MAX_EDIT_BASE64_CHARS:
        raise _too_large()
    content = _decode(body.content_base64)
    try:
        await use_case(
            community_id=CommunityId(community_id),
            server_id=ServerId(server_id),
            rel_path=path,
            content=content,
            actor_id=authorized.user_id.value,
        )
    except ServerNotFoundError as exc:
        raise _not_found() from exc
    except ServerFileNotFoundError as exc:
        raise _not_found() from exc
    except InvalidFilePathError as exc:
        # exc.reason refines a file denial: a non-path condition
        # (is_a_directory / symlink_refused) surfaces honestly instead of a blanket
        # invalid_path. The member-name rule and the reserved names add theirs (the
        # module docstring lists them).
        raise _unprocessable(exc.reason) from exc
    except PlatformManagedKeyError as exc:
        raise _platform_managed_key(exc) from exc
    except FileTooLargeError as exc:
        # The edge cap (MAX_EDIT_BYTES), the Worker's payload_too_large reason and a
        # server.properties the next start would take past 4 MiB all surface here as
        # 413.
        raise _too_large() from exc
    except ContentDirProtectedError as exc:
        raise _conflict("content_dir_protected") from exc
    except FileAlreadyExistsError as exc:
        # A non-directory occupies a component the write needs as a directory:
        # the same never-clobber 409 a rename returns.
        raise _conflict("destination_exists") from exc
    except ServerFilesUnsettledError as exc:
        await _record_file_failure(
            recorder, ops.FILE_WRITE, authorized, community_id, server_id
        )
        raise _conflict("server_unsettled") from exc
    except ServerAssignedError as exc:
        # At rest, but a stop still holds its Worker for the final snapshot,
        # which would publish over the change.
        await _record_file_failure(
            recorder, ops.FILE_WRITE, authorized, community_id, server_id
        )
        raise server_assigned() from exc
    except ServerPartlyDeletedError as exc:
        await _record_file_failure(
            recorder, ops.FILE_WRITE, authorized, community_id, server_id
        )
        raise _conflict("deletion_incomplete") from exc
    except ServerBusyError as exc:
        await _record_file_failure(
            recorder, ops.FILE_WRITE, authorized, community_id, server_id
        )
        raise _conflict("server_busy") from exc
    except LifecycleLockLostError as exc:
        await _record_file_failure(
            recorder,
            ops.FILE_WRITE,
            authorized,
            community_id,
            server_id,
            outcome=Outcome.ERROR,
        )
        raise _service_unavailable("lifecycle_lock_lost") from exc
    except WorkerUnavailableError as exc:
        # The Worker writes before it answers, so the edit may stand.
        await _record_file_failure(
            recorder,
            ops.FILE_WRITE,
            authorized,
            community_id,
            server_id,
            outcome=Outcome.ERROR,
        )
        raise _service_unavailable("worker_unavailable") from exc
    except CommandDispatchError as exc:
        await _record_file_failure(
            recorder,
            ops.FILE_WRITE,
            authorized,
            community_id,
            server_id,
            outcome=Outcome.ERROR,
        )
        raise _conflict("command_failed") from exc
    except FileOriginNotRecordedError as exc:
        # The Worker applied the edit, then recording its user hit a store outage.
        # The edit stands, so it is audited as the success path
        # does, as a server update's seed_failed is.
        await _record_file(
            recorder, ops.FILE_WRITE, authorized, community_id, server_id
        )
        raise _storage_unavailable() from exc
    except ServerFileStorageUnavailableError as exc:
        raise _storage_unavailable() from exc
    await _record_file(recorder, ops.FILE_WRITE, authorized, community_id, server_id)


@router.get("/communities/{community_id}/servers/{server_id}/files/history")
async def list_file_history(
    community_id: uuid.UUID,
    server_id: uuid.UUID,
    _authorized: Annotated[
        object,
        Depends(
            require_permission(
                Permission("file:history"),
                resource_type=_SERVER_RESOURCE_TYPE,
                resource_id_param="server_id",
            )
        ),
    ],
    use_case: Annotated[ListFileVersions, Depends(get_list_file_versions)],
    path: Annotated[str, Query()],
) -> FileVersionsResponse:
    """List retained prior versions of a file, newest first (file:history).

    Each version is the content from before a change, with its size and the change that
    replaced it: the user who made it, their username, and its audit operation code. The
    three are null when nothing was recorded, and the username is null when the user no
    longer exists.
    """

    try:
        versions = await use_case(
            community_id=CommunityId(community_id),
            server_id=ServerId(server_id),
            rel_path=path,
        )
    except ServerNotFoundError as exc:
        raise _not_found() from exc
    except ServerFileNotFoundError as exc:
        raise _not_found() from exc
    except InvalidFilePathError as exc:
        raise _unprocessable("invalid_path") from exc
    except ServerFileStorageUnavailableError as exc:
        raise _storage_unavailable() from exc
    return FileVersionsResponse(
        path=path, versions=[FileVersionResponse.from_listed(v) for v in versions]
    )


@router.get("/communities/{community_id}/servers/{server_id}/files/version")
async def read_file_version(
    community_id: uuid.UUID,
    server_id: uuid.UUID,
    _authorized: Annotated[
        object,
        Depends(
            require_permission(
                Permission("file:read"),
                resource_type=_SERVER_RESOURCE_TYPE,
                resource_id_param="server_id",
            )
        ),
    ],
    use_case: Annotated[ReadFileVersion, Depends(get_read_file_version)],
    path: Annotated[str, Query()],
    version_id: Annotated[str, Query()],
) -> FileContentResponse:
    """Read a specific retained version's content (file:read, preview).

    Reached from the history drawer (``file:history``-gated to list versions), this
    previews a prior version's bytes read-only before a rollback. It returns file
    content, so it is gated by ``file:read`` like the current-file read route —
    ``file:history`` enumerates versions but does not grant content access.
    Authoritative-only like ``/history``; an unknown path/version is 404, a
    traversal-unsafe path is 422 ``invalid_path``, a malformed version id is 422
    ``invalid_version_id``, and a version past the read route's cap is 413
    ``file_too_large``. The bytes are base64-encoded for JSON transport, matching the
    read route.
    """

    try:
        content = await use_case(
            community_id=CommunityId(community_id),
            server_id=ServerId(server_id),
            rel_path=path,
            version_id=version_id,
        )
    except ServerNotFoundError as exc:
        raise _not_found() from exc
    except ServerFileNotFoundError as exc:
        raise _not_found() from exc
    except InvalidFilePathError as exc:
        raise _unprocessable("invalid_path") from exc
    except InvalidVersionIdError as exc:
        raise _unprocessable("invalid_version_id") from exc
    except FileTooLargeError as exc:
        raise _too_large() from exc
    except ServerFileStorageUnavailableError as exc:
        raise _storage_unavailable() from exc
    return FileContentResponse(
        path=path, content_base64=base64.b64encode(content).decode("ascii")
    )


@router.post(
    "/communities/{community_id}/servers/{server_id}/files/rollback",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def rollback_file(
    community_id: uuid.UUID,
    server_id: uuid.UUID,
    body: RollbackRequest,
    authorized: Annotated[
        AuthUser,
        Depends(
            require_permission(
                Permission("file:rollback"),
                resource_type=_SERVER_RESOURCE_TYPE,
                resource_id_param="server_id",
            )
        ),
    ],
    use_case: Annotated[RollbackFile, Depends(get_rollback_file)],
    recorder: Annotated[AuditRecorder, Depends(get_audit_recorder)],
    path: Annotated[str, Query()],
) -> None:
    """Roll a file back to a retained version (file:rollback).

    Requires the server at rest (Section 6.9): rollback republishes the
    authoritative copy, so it is 409 while running. A successful rollback is
    audited (``file:rollback``); a rollback refused because the server is not
    stopped is recorded DENIED.

    **Platform-managed keys.** Republishing a retained version of the root
    ``server.properties`` is a write of those bytes, so a version that differs from the
    file's current content in a platform-owned key — a stale ``server-port`` — is 422
    ``platform_managed_key`` with the offending key in the ``key`` member. A version
    differing only in the user's own keys rolls back normally. So does one differing in
    ``rcon.password``, which each start of a server with a port writes afresh, unless
    the Java 7, 8 or 11 of an older Minecraft would read the version's password over
    the fresh one.

    **Size.** For a server with a port, a version of the root
    ``server.properties`` that the server's next start would take past 4 MiB is
    413 ``file_too_large``, as a ``PUT`` of it is, with nothing changed.

    A path at a root name starting ``.mcsd_generation`` — the Worker's generation marker
    — or under one is 422 ``reserved_name``, even for a version retained before the name
    was reserved. So is a path with a component named exactly ``.dir``, the object
    store's directory marker.

    A rollback of a file that no longer exists creates its name again, so the
    member-name rule judges it first: 422 ``path_too_deep``, ``name_too_long`` or
    ``path_too_long``, as a write of that path answers. A file still there rolls back in
    place whatever its name.

    The content directory's own name, a managed jar in it -- a ``.jar`` or
    ``.jar.disabled`` at its top level -- or a path below such a name is 409
    ``content_dir_protected``, as a write of it is: the Plugin API alone manages it.

    **A store outage is 503 ``storage_unavailable``**. The file may already hold the
    restored bytes. A failed edit evicts no version, so the same rollback again restores
    it.
    """

    try:
        await use_case(
            community_id=CommunityId(community_id),
            server_id=ServerId(server_id),
            rel_path=path,
            version_id=body.version_id,
            actor_id=authorized.user_id.value,
        )
    except ServerNotFoundError as exc:
        raise _not_found() from exc
    except ServerFileNotFoundError as exc:
        raise _not_found() from exc
    except InvalidFilePathError as exc:
        # exc.reason, not a hardcoded invalid_path: a reserved root path is
        # reserved_name, the answer every other write door gives.
        raise _unprocessable(exc.reason) from exc
    except InvalidVersionIdError as exc:
        raise _unprocessable("invalid_version_id") from exc
    except PlatformManagedKeyError as exc:
        raise _platform_managed_key(exc) from exc
    except FileTooLargeError as exc:
        # The platform-key guard reads the retained version to compare it, and
        # that comparison is capped: an oversized version of the
        # root server.properties is a 413, matching the sibling routes, rather
        # than an escaped 500. So is one the next start would take past 4 MiB.
        raise _too_large() from exc
    except ContentDirProtectedError as exc:
        raise _conflict("content_dir_protected") from exc
    except FileAlreadyExistsError as exc:
        # A file now occupies a component the version's path needs as a
        # directory: the same never-clobber 409 a write returns.
        raise _conflict("destination_exists") from exc
    except ServerNotStoppedError as exc:
        await _record_file_failure(
            recorder, ops.FILE_ROLLBACK, authorized, community_id, server_id
        )
        raise _conflict("server_not_stopped") from exc
    except ServerAssignedError as exc:
        # At rest, but a stop still holds its Worker for the final snapshot,
        # which would publish over the change.
        await _record_file_failure(
            recorder, ops.FILE_ROLLBACK, authorized, community_id, server_id
        )
        raise server_assigned() from exc
    except ServerPartlyDeletedError as exc:
        await _record_file_failure(
            recorder, ops.FILE_ROLLBACK, authorized, community_id, server_id
        )
        raise _conflict("deletion_incomplete") from exc
    except ServerBusyError as exc:
        await _record_file_failure(
            recorder, ops.FILE_ROLLBACK, authorized, community_id, server_id
        )
        raise _conflict("server_busy") from exc
    except LifecycleLockLostError as exc:
        await _record_file_failure(
            recorder,
            ops.FILE_ROLLBACK,
            authorized,
            community_id,
            server_id,
            outcome=Outcome.ERROR,
        )
        raise _service_unavailable("lifecycle_lock_lost") from exc
    except ServerFileStorageUnavailableError as exc:
        raise _storage_unavailable() from exc
    await _record_file(recorder, ops.FILE_ROLLBACK, authorized, community_id, server_id)


# The upload's multipart form, under the component name FastAPI
# gave it. ``path`` and ``extract`` are query parameters.
class _FileUploadForm(BaseModel):
    model_config = ConfigDict(
        title=(
            "Body_upload_file_api_communities__community_id__servers__server_id__"
            "files_upload_post"
        )
    )

    file: FormFile


@router.post(
    "/communities/{community_id}/servers/{server_id}/files/upload",
    status_code=status.HTTP_204_NO_CONTENT,
    openapi_extra=upload_form_openapi(_FileUploadForm),
)
@request_body_limit(
    MAX_UPLOAD_BYTES + MULTIPART_OVERHEAD_BYTES, reason="file_too_large", upload=True
)
async def upload_file(
    community_id: uuid.UUID,
    server_id: uuid.UUID,
    request: Request,
    authorized: Annotated[
        AuthUser,
        Depends(
            require_permission(
                Permission("file:edit"),
                resource_type=_SERVER_RESOURCE_TYPE,
                resource_id_param="server_id",
            )
        ),
    ],
    use_case: Annotated[UploadFileUseCase, Depends(get_upload_file)],
    recorder: Annotated[AuditRecorder, Depends(get_audit_recorder)],
    admission: Annotated[ArchiveUploadAdmission, Depends(get_archive_upload_admission)],
    path: Annotated[str, Query()] = ".",
    extract: Annotated[bool, Query()] = False,
) -> None:
    """Upload a multipart file into ``path`` at rest (file:edit, FR-FILE-*).

    At rest only (Section 6.9): a running server is 409 ``server_unsettled``,
    reusing the unsettled posture other bulk at-rest ops take. With
    ``extract=true`` a zip / tar.gz is expanded under ``path`` with per-entry
    traversal validation (zip-slip defence) and a total-extracted-size cap.

    **An archive past a cap.** With ``extract=true``, an archive of more than 10,000
    entries, directories included, or whose members unpack to more than 512 MiB in all,
    is 413 ``archive_too_large``, however small the upload is, with nothing written. An
    upload over 512 MiB itself is 413 ``file_too_large``.

    **An archive that does not read.** With ``extract=true``, a body the zip / tar.gz
    reader fails on (not an archive at all, cut short, damage the reader detects, an
    encrypted member or an unsupported compression method) is 422 ``invalid_archive``.
    The whole archive is read before the first write, so nothing is written. A tar.gz is
    read to its gzip end, so these are ``invalid_archive`` too: a header past the first
    that does not read, no end-of-archive marker, anything but zeros past it, a gzip
    CRC32 or ISIZE that does not match, and bytes after the gzip stream that are neither
    another gzip member nor zero padding. So are more than 10,000 gzip members, and a
    gzip member header whose CRC does not match or that sets a reserved flag bit. So are
    a sparse member whose map reaches past its stored data, which would make the reader
    seek back, and a chain of extended headers too long for the reader. So is a sparse
    member whose map has more than 10,000 regions. So is a walk over the header limits,
    whose ``detail`` names the limit: more than 1 MiB of headers before a member,
    extended headers included, or members that hold more than 32 PAX records each,
    global ones included, or more than 8 Mi characters of names, link names and PAX
    records in all, or more than 1,000,000 GNU sparse regions in all. Every byte a
    tar.gz decompresses counts toward the extracted-size cap, headers, extended-header
    data and skipped member data included.

    **Platform-managed keys.** An upload landing on the root ``server.properties`` —
    directly, or as an archive member — may not change the keys the platform owns; such
    an upload is 422 ``platform_managed_key`` with the offending key in the ``key``
    member. An offending archive member is caught before any write, so the whole extract
    is refused with nothing written.

    **Size.** For a server with a port, an upload landing on the root
    ``server.properties``, directly or as an archive member, that the server's next
    start would take past 4 MiB is 413 ``file_too_large``, as a ``PUT`` of it is, caught
    before any write, so nothing is written.

    **No directory may stand at that path.** An upload landing UNDER the root
    ``server.properties`` name — ``path`` naming it, or an archive member named
    ``server.properties/…`` — creates the name as a directory, which the platform's own
    writes cannot survive; it is 422 ``platform_managed_path``, refused in the same
    pre-write scan (nothing written). The check is on the resulting path, so the same
    member extracted into a subdirectory is ordinary user data.

    **The generation marker's name is reserved.** An upload or archive member landing at
    a root name starting ``.mcsd_generation`` — the Worker's generation marker — or
    under one is 422 ``reserved_name``, refused in the same pre-write scan on the
    resulting path. So is one whose resulting path has a component named exactly
    ``.dir``, the object store's directory marker, with one exception on extract: an
    empty member whose last component is ``.dir`` is that marker, as a backup of the
    object store holds an empty folder. It makes its folder as a make-dir would, judged
    as one, and is not written as a file; a ``.dir`` member with content is refused.

    **The member-name rule.** A path more than 128 directory levels deep is 422
    ``path_too_deep`` (the root is level 0 and only directories count, so a file path
    may have 129 components), one with a component past 255 bytes in UTF-8
    ``name_too_long`` and one past 847 bytes ``path_too_long``, on either storage
    backend. A path carrying a ``\\``, a C1 control character, a line or paragraph
    separator, a lone surrogate or a Unicode noncharacter in any component is 422
    ``invalid_name_character``; C0 and DEL stay ``invalid_path``. A NUL in a request
    string never reaches that check: the request rule refuses it as
    ``validation_error``. Judged on the resulting path, of the upload and of each member
    once joined to ``path``, in the same pre-write scan, so one refused member refuses
    the whole extract with nothing written.

    **A member the store cannot hold.** With ``extract=true``, a member landing on the
    working-set root or a directory is 422 ``invalid_path``, and one landing below a
    file is 409 ``destination_exists``, whether the store holds that directory or file
    already or an earlier member creates it. Every member is judged before the first
    write, so one such member refuses the whole extract with nothing written. Duplicate
    members are admitted, and the last one wins.

    **The archive is read before the server is locked.** With ``extract=true`` the
    archive is read, and each member judged by its own path and against the members
    before it, before the server's lifecycle lock is taken, so no lifecycle operation on
    the server waits while it is read. A refusal from that read comes ahead of a 409
    ``server_unsettled``, ``server_assigned`` or ``server_busy``. The checks against the
    stored files (``platform_managed_key``, and a member landing on a directory or below
    a file that the store holds) still come after them.

    **Only a few archive uploads at a time.** With ``extract=true`` this route, the
    backup upload, the server import and the creation from a modpack validate on one
    small pool of two threads, and admit at most four archive uploads at a time between
    them. One past that is 503 ``upload_busy``, refused before its body is read, with
    nothing written; sending it again shortly is the remedy. An upload without
    ``extract`` is never refused this way.

    **A full temporary directory.** With ``extract=true`` the members are decompressed
    into the API's temporary directory before the first write. When that directory fills
    (``ENOSPC``, or ``EDQUOT`` for a quota), the upload is 507 ``insufficient_storage``,
    with nothing written, and the API logs a WARNING.

    **A name no file can carry.** The part's filename names the file written under
    ``path``, so one that is blank, carries a control character, a line or paragraph
    separator, a lone surrogate or a Unicode noncharacter, contains ``/`` or ``\\``, or
    is over 255 bytes in UTF-8 is 422 ``invalid_filename``, refused before a slot is
    taken or the upload is read (the API has spooled it by then). The path rules above
    still apply to the name that passes.
    """

    form = uploaded_form(request, _FileUploadForm)
    filename = form.file.filename
    if not is_valid_upload_filename(filename):
        raise _unprocessable("invalid_filename")
    try:
        with admission.slot() if extract else nullcontext():
            await use_case(
                community_id=CommunityId(community_id),
                server_id=ServerId(server_id),
                dir_path=path,
                filename=filename,
                content=form.file.file,
                extract=extract,
                actor_id=authorized.user_id.value,
            )
    except UploadBusyError as exc:
        raise _service_unavailable("upload_busy") from exc
    except ServerNotFoundError as exc:
        raise _not_found() from exc
    except InvalidFilePathError as exc:
        # exc.reason, not a hardcoded invalid_path: an upload landing under the
        # root server.properties name is platform_managed_path, the
        # same reason its make-dir and rename siblings carry. A genuine traversal
        # keeps the default invalid_path.
        raise _unprocessable(exc.reason) from exc
    except UnreadableArchiveError as exc:
        # The archive reader failed on the body's own bytes: the
        # reason a backup upload gives a body that does not read as its archive.
        # A named refusal rides as the ``detail``, as there.
        raise problem(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "invalid_archive",
            extensions=None if exc.refusal is None else {"detail": exc.refusal},
        ) from exc
    except PlatformManagedKeyError as exc:
        raise _platform_managed_key(exc) from exc
    except ArchiveTooLargeError as exc:
        raise problem(status.HTTP_413_CONTENT_TOO_LARGE, "archive_too_large") from exc
    except FileTooLargeError as exc:
        raise _too_large() from exc
    except InsufficientStorageError as exc:
        # The temporary directory filled before anything was stored; the use case
        # logged it.
        raise problem(
            status.HTTP_507_INSUFFICIENT_STORAGE, INSUFFICIENT_STORAGE_REASON
        ) from exc
    except ContentDirProtectedError as exc:
        raise _conflict("content_dir_protected") from exc
    except FileAlreadyExistsError as exc:
        # A non-directory occupies a component the upload needs as a directory:
        # the same never-clobber 409 a write returns.
        raise _conflict("destination_exists") from exc
    except ServerFilesUnsettledError as exc:
        await _record_file_failure(
            recorder, ops.FILE_UPLOAD, authorized, community_id, server_id
        )
        raise _conflict("server_unsettled") from exc
    except ServerAssignedError as exc:
        # At rest, but a stop still holds its Worker for the final snapshot,
        # which would publish over the change.
        await _record_file_failure(
            recorder, ops.FILE_UPLOAD, authorized, community_id, server_id
        )
        raise server_assigned() from exc
    except ServerPartlyDeletedError as exc:
        await _record_file_failure(
            recorder, ops.FILE_UPLOAD, authorized, community_id, server_id
        )
        raise _conflict("deletion_incomplete") from exc
    except ServerBusyError as exc:
        await _record_file_failure(
            recorder, ops.FILE_UPLOAD, authorized, community_id, server_id
        )
        raise _conflict("server_busy") from exc
    except LifecycleLockLostError as exc:
        await _record_file_failure(
            recorder,
            ops.FILE_UPLOAD,
            authorized,
            community_id,
            server_id,
            outcome=Outcome.ERROR,
        )
        raise _service_unavailable("lifecycle_lock_lost") from exc
    except ServerFileStorageUnavailableError as exc:
        raise _storage_unavailable() from exc
    await _record_file(recorder, ops.FILE_UPLOAD, authorized, community_id, server_id)


@router.get(
    _DOWNLOAD_PATH,
    response_class=StreamingResponse,
    responses={
        status.HTTP_200_OK: binary_openapi_response(_ZIP_MEDIA_TYPE, _FILE_MEDIA_TYPE)
    },
)
@router.head(
    _DOWNLOAD_PATH,
    response_class=StreamingResponse,
    responses={
        status.HTTP_200_OK: binary_openapi_response(_ZIP_MEDIA_TYPE, _FILE_MEDIA_TYPE)
    },
)
async def download_file(
    request: Request,
    community_id: uuid.UUID,
    server_id: uuid.UUID,
    authorized: Annotated[
        AuthUser,
        Depends(
            require_download_access(Permission("file:read"), _download_grant_resource)
        ),
    ],
    use_case: Annotated[DownloadFile, Depends(get_download_file)],
    recorder: Annotated[AuditRecorder, Depends(get_audit_recorder)],
    path: Annotated[str, Query()] = _DEFAULT_DOWNLOAD_PATH,
) -> Response:
    """Download a file (bytes) or a directory (streamed zip) at rest (file:read).

    At rest only (Section 6.9): a running server is 409 ``server_unsettled``. A
    directory streams as a zip built incrementally over the Storage read stream
    (bounded memory); a file streams its bytes with an attachment disposition.

    The directory zip is built incrementally, so it carries no ``Content-Length`` and a
    browser cannot cap it up front; a multi-GB ``world`` is therefore fetched as a plain
    navigation to a URL carrying a short-lived ``?grant=`` minted by ``POST
    .../files/download-grant`` instead of being buffered into a Blob to attach a Bearer
    header. Redeeming a grant also sets an httpOnly download cookie, which authenticates
    the browser's retry of an interrupted transfer once the grant's own window has
    closed. Every credential runs the same ``file:read`` gate, and the response is
    identical.

    **Probe**: a ``HEAD`` answers with the ``GET``'s status and headers and no body — a
    single file's ``Content-Length`` when it is known, and none at all for the
    incrementally built directory zip, exactly as the ``GET`` declares them. It is the
    same endpoint behind the same gate; only the bytes and the audit record are skipped.

    **Status before bytes**: the ``GET`` begins its stream before the response headers
    are written, so a path that went away after the file/directory dispatch is a 404 and
    a storage outage a 503 ``storage_unavailable``, not a 200 whose body never arrives.
    A failure once the body is flowing closes the connection with the body unfinished,
    so the client sees an incomplete transfer, never a complete file.
    """

    probing = request.method == "HEAD"
    # The begun download stream, kept so the one exit that can follow its opening
    # without a response to consume it — the audit write below — can close it.
    opened: AsyncIterator[bytes] | None = None
    try:
        is_dir = await use_case.is_dir(
            community_id=CommunityId(community_id),
            server_id=ServerId(server_id),
            rel_path=path,
        )
        if is_dir:
            # Named from the path as the store resolves it, so every spelling of
            # the root (no path, ``.``, ``./``) is ``root.zip``, not ``..zip``.
            name = PurePosixPath(path).name or "root"
            zip_headers = {
                "Content-Disposition": content_disposition(f"{name}.zip"),
                # A per-user body is never stored, whichever credential fetched
                # it: a cookie-authenticated request carries no
                # ``Authorization``, so RFC 9111 Section 3.5's default
                # protection from shared caches does not cover it.
                "Cache-Control": "no-store",
            }
            if probing:
                # The zip is built inside the stream ``dir_zip`` returns, so not
                # asking for it is the probe doing none of the download's work.
                response: Response = head_response(
                    media_type=_ZIP_MEDIA_TYPE, headers=zip_headers
                )
            else:
                # Begun here, like the file branch below: the zip
                # pins its snapshot and lists the requested directory on its first
                # iteration, so a directory that went away since the probe, or a
                # store that stopped answering, still chooses a status. A failure
                # deeper in the walk has none left to choose and aborts the body.
                opened = await use_case.dir_zip(
                    community_id=CommunityId(community_id),
                    server_id=ServerId(server_id),
                    rel_path=path,
                )
                body = await started(opened)
                response = ClosingStreamingResponse(
                    body,
                    media_type=_ZIP_MEDIA_TYPE,
                    headers=zip_headers,
                )
        else:
            # Stream the file's bytes so a large single-file download
            # never buffers the whole file in RAM. The size is resolved from the
            # cheap parent listing for a Content-Length header when known; absent
            # (e.g. the path has no listable parent), the response falls back to
            # chunked transfer.
            size = await use_case.file_size(
                community_id=CommunityId(community_id),
                server_id=ServerId(server_id),
                rel_path=path,
            )
            # Named from the path as the store resolves it, as the zip is above,
            # so ``world/level.dat/.`` is ``level.dat``.
            name = PurePosixPath(path).name or "download"
            headers = {
                "Content-Disposition": content_disposition(name),
                # Per-user body, same as the directory zip above.
                "Cache-Control": "no-store",
            }
            if size is not None:
                headers["Content-Length"] = str(size)
            if probing:
                # The size came from the cheap parent listing, so the probe
                # answers the length question without opening the download
                # stream. (``is_dir`` above still resolves the branch the way the
                # GET does, which for a file confirms readability by pulling one
                # chunk; the probe skips the download, not the dispatch.)
                response = head_response(media_type=_FILE_MEDIA_TYPE, headers=headers)
            else:
                # Begin the stream here, so the file is located while the status
                # can still be chosen, as the backup and resource
                # pack downloads do. ``is_dir`` above probed
                # the path through a stream of its own and closed it; this is a second,
                # independent open. A file deleted in between, or a store that stopped
                # answering, is the 404 / 503 the handlers below give rather than an
                # aborted 200.
                opened = await use_case.file_stream(
                    community_id=CommunityId(community_id),
                    server_id=ServerId(server_id),
                    rel_path=path,
                )
                body = await started(opened)
                response = ClosingStreamingResponse(
                    body,
                    media_type=_FILE_MEDIA_TYPE,
                    headers=headers,
                )
    except ServerNotFoundError as exc:
        raise _not_found() from exc
    except ServerFileNotFoundError as exc:
        raise _not_found() from exc
    except InvalidFilePathError as exc:
        # exc.reason, not a hardcoded invalid_path: a download is a READ, so it owes
        # the same answer the ``?path=`` read gives for the same path.
        # This route is at-rest only, so the reachable reasons are the escape's
        # invalid_path and Storage's symlink_refused.
        raise _unprocessable(exc.reason) from exc
    except ServerFilesUnsettledError as exc:
        if not probing:
            await _record_file_failure(
                recorder, ops.FILE_DOWNLOAD, authorized, community_id, server_id
            )
        raise _conflict("server_unsettled") from exc
    except ServerFileStorageUnavailableError as exc:
        # Reached before any byte is on the wire, whichever call it struck: the
        # probe, the size listing, or the stream begun above.
        raise _storage_unavailable() from exc
    if not probing:
        # Deliberately unrecorded for a HEAD, here and in the
        # refusal above: a metadata probe is not a download, and recording one
        # identically would inflate the file:download counts.
        try:
            await _record_file(
                recorder, ops.FILE_DOWNLOAD, authorized, community_id, server_id
            )
        except BaseException:
            # No response will consume the stream now, and a begun stream holds
            # what it opened — a descriptor, or the snapshot's reader lease.
            # Close it here rather than leave it to be collected;
            # the response, which closes it on every other way out, never ran.
            await aclose_stream(opened)
            raise
    return response


class FileDownloadGrantResponse(BaseModel):
    """A short-lived, self-authenticating file download URL.

    ``download_url`` is same-origin relative (WEBUI_SPEC.md Section 7.7) and
    already carries the path and the grant, so a client hands it straight to
    ``<a download>``. ``expires_at`` is when the grant stops verifying; after that
    the URL is 401.
    """

    download_url: str
    expires_at: UtcDatetime


@router.post("/communities/{community_id}/servers/{server_id}/files/download-grant")
async def issue_file_download_grant(
    request: Request,
    community_id: uuid.UUID,
    server_id: uuid.UUID,
    response: Response,
    authorized: Annotated[
        AuthUser,
        Depends(
            require_permission(
                Permission("file:read"),
                resource_type=_SERVER_RESOURCE_TYPE,
                resource_id_param="server_id",
            )
        ),
    ],
    use_case: Annotated[DownloadFile, Depends(get_download_file)],
    tokens: Annotated[TokenService, Depends(get_token_service)],
    recorder: Annotated[AuditRecorder, Depends(get_audit_recorder)],
    path: Annotated[str, Query()] = _DEFAULT_DOWNLOAD_PATH,
) -> FileDownloadGrantResponse:
    """Mint a self-authenticating download URL for one path (file:read).

    A multi-GB directory zip cannot be buffered into a Blob just to attach a
    Bearer header, so the browser needs a URL that authenticates itself. The grant
    is bound to this exact community/server/path triple and to the caller, expires
    in ``auth.token.download_grant_ttl_seconds``, and proves identity only — the
    download re-runs the full ``file:read`` gate on redemption.

    ``path`` is a **query** parameter on this POST rather than a JSON body so the
    same ``_download_grant_resource`` callable builds the bound resource string
    here and at the download: divergence between the two is structurally
    impossible. The binding compares the decoded value by exact string equality;
    see :func:`file_download_grant_resource` for why containment — not a privilege
    boundary — is the right bar here.

    The pre-flight reuses ``DownloadFile.is_dir``, so a missing path is 404, a
    traversal-unsafe one 422 ``invalid_path``, one with a path-component symlink 422
    ``symlink_refused``, and a running server 409 ``server_unsettled`` — exactly what
    the download returns. The 409 records the DENIED ``file:download`` row the download
    would have recorded; once the Web UI mints first the download is never reached, and
    the denial would otherwise vanish from the audit log.

    Nothing is audited on success: bytes leave the system at redemption, which
    records ``file:download`` with this same subject as actor.
    """

    try:
        await use_case.is_dir(
            community_id=CommunityId(community_id),
            server_id=ServerId(server_id),
            rel_path=path,
        )
    except ServerNotFoundError as exc:
        raise _not_found() from exc
    except ServerFileNotFoundError as exc:
        raise _not_found() from exc
    except InvalidFilePathError as exc:
        # The mint is where the Web UI meets a refused download path: it mints BEFORE
        # downloading, so this is the operator-visible answer. It therefore forwards
        # exc.reason, as the download does.
        raise _unprocessable(exc.reason) from exc
    except ServerFilesUnsettledError as exc:
        await _record_file_failure(
            recorder, ops.FILE_DOWNLOAD, authorized, community_id, server_id
        )
        raise _conflict("server_unsettled") from exc
    except ServerFileStorageUnavailableError as exc:
        raise _storage_unavailable() from exc

    grant = tokens.issue_download_grant(
        IdentityUserId(authorized.user_id.value), _download_grant_resource(request)
    )
    # The body hands back a credential-bearing URL, so no cache may keep it.
    response.headers["Cache-Control"] = "no-store"
    return FileDownloadGrantResponse(
        download_url=(
            f"/api/communities/{community_id}/servers/{server_id}/files/download"
            f"?path={quote(path, safe='')}&grant={quote(grant.token, safe='')}"
        ),
        expires_at=grant.expires_at,
    )


@router.post(
    "/communities/{community_id}/servers/{server_id}/files/rename",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def rename_file(
    community_id: uuid.UUID,
    server_id: uuid.UUID,
    body: RenameRequest,
    authorized: Annotated[
        AuthUser,
        Depends(
            require_permission(
                Permission("file:edit"),
                resource_type=_SERVER_RESOURCE_TYPE,
                resource_id_param="server_id",
            )
        ),
    ],
    use_case: Annotated[RenameFile, Depends(get_rename_file)],
    recorder: Annotated[AuditRecorder, Depends(get_audit_recorder)],
) -> None:
    """Rename/move a file at rest (file:edit, FR-FILE-*).

    At rest only (Section 6.9): a running server is 409 ``server_unsettled``. Both
    paths are traversal-validated (422 on a bad path); a missing source is 404 and
    an existing destination is 409 ``destination_exists`` (rename never clobbers).

    **Platform-managed keys.** Both ends are guarded: renaming the root
    ``server.properties`` away removes the keys the platform owns, and renaming another
    file onto that name publishes its bytes there — either is 422
    ``platform_managed_key`` with the offending key in the ``key`` member. A source
    larger than the edit cap is 413 rather than compared.

    **Size.** For a server with a port, renaming onto the root
    ``server.properties`` a file that the server's next start would take past
    4 MiB is 413 ``file_too_large``, as a ``PUT`` of it is, with nothing moved.

    **A directory may not land on that path.** Renaming a DIRECTORY onto the root
    ``server.properties`` name — or renaming anything, a FILE included, to a path under
    it, whose missing parents the rename creates — is 422 ``platform_managed_path``: the
    platform's writes need a file there. Moving a directory already standing at that
    name away is the cleanup path and still works.

    **The generation marker's name is reserved.** A destination at a root name starting
    ``.mcsd_generation`` — the Worker's generation marker — or under one is 422
    ``reserved_name``, and so is a destination with a component named exactly ``.dir``,
    the object store's directory marker. The source is not guarded, so an entry already
    there can be moved away.

    **The member-name rule.** A path more than 128 directory levels deep is 422
    ``path_too_deep`` (the root is level 0 and only directories count, so a file path
    may have 129 components), one with a component past 255 bytes in UTF-8
    ``name_too_long`` and one past 847 bytes ``path_too_long``, on either storage
    backend. A path carrying a ``\\``, a C1 control character, a line or paragraph
    separator, a lone surrogate or a Unicode noncharacter in any component is 422
    ``invalid_name_character``; C0 and DEL stay ``invalid_path``. A NUL in a request
    string never reaches that check: the request rule refuses it as
    ``validation_error``. A rename's destination is judged for depth and length only
    where the move grows them: the depth when it has more components than the source, a
    directory's destination counting as a level, the length when it has more bytes. A
    directory rename also judges the names the move creates below the destination the
    same way, so a subtree that would end up too deep or too long is refused with
    nothing moved. So a name already past a limit can still be renamed at its own level,
    to a longer name too, and the names below are not judged by their characters. The
    source is not judged, so a name the rule refuses can be renamed to one it admits.

    **A store outage is 503 ``storage_unavailable``**. The rename may have been applied,
    in part or in whole. On the object backend it copies the source, then deletes it, so
    both names can stand. For a directory, the destination can be complete while the
    source is partial, or the reverse, so check both before deleting either. A repeat
    finishes it, or answers 409 ``destination_exists`` while both names stand and 404
    once the source is gone.
    """

    try:
        await use_case(
            community_id=CommunityId(community_id),
            server_id=ServerId(server_id),
            from_path=body.from_,
            to_path=body.to,
        )
    except ServerNotFoundError as exc:
        raise _not_found() from exc
    except ServerFileNotFoundError as exc:
        raise _not_found() from exc
    except InvalidFilePathError as exc:
        # exc.reason, not a hardcoded invalid_path: an over-long destination name is
        # name_too_long and a symlink-component path is symlink_refused;
        # a genuine traversal keeps the default invalid_path.
        raise _unprocessable(exc.reason) from exc
    except PlatformManagedKeyError as exc:
        raise _platform_managed_key(exc) from exc
    except FileTooLargeError as exc:
        # The only oversized cases a rename has: the source the destination guard
        # would have to compare against the root server.properties,
        # or one the next start would take past 4 MiB there.
        raise _too_large() from exc
    except FileAlreadyExistsError as exc:
        raise _conflict("destination_exists") from exc
    except ContentDirProtectedError as exc:
        raise _conflict("content_dir_protected") from exc
    except ServerFilesUnsettledError as exc:
        await _record_file_failure(
            recorder, ops.FILE_RENAME, authorized, community_id, server_id
        )
        raise _conflict("server_unsettled") from exc
    except ServerAssignedError as exc:
        # At rest, but a stop still holds its Worker for the final snapshot,
        # which would publish over the change.
        await _record_file_failure(
            recorder, ops.FILE_RENAME, authorized, community_id, server_id
        )
        raise server_assigned() from exc
    except ServerPartlyDeletedError as exc:
        await _record_file_failure(
            recorder, ops.FILE_RENAME, authorized, community_id, server_id
        )
        raise _conflict("deletion_incomplete") from exc
    except ServerBusyError as exc:
        await _record_file_failure(
            recorder, ops.FILE_RENAME, authorized, community_id, server_id
        )
        raise _conflict("server_busy") from exc
    except LifecycleLockLostError as exc:
        await _record_file_failure(
            recorder,
            ops.FILE_RENAME,
            authorized,
            community_id,
            server_id,
            outcome=Outcome.ERROR,
        )
        raise _service_unavailable("lifecycle_lock_lost") from exc
    except ServerFileStorageUnavailableError as exc:
        raise _storage_unavailable() from exc
    await _record_file(recorder, ops.FILE_RENAME, authorized, community_id, server_id)


@router.delete(
    "/communities/{community_id}/servers/{server_id}/files",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def delete_file(
    community_id: uuid.UUID,
    server_id: uuid.UUID,
    authorized: Annotated[
        AuthUser,
        Depends(
            require_permission(
                Permission("file:edit"),
                resource_type=_SERVER_RESOURCE_TYPE,
                resource_id_param="server_id",
            )
        ),
    ],
    use_case: Annotated[DeleteFile, Depends(get_delete_file)],
    recorder: Annotated[AuditRecorder, Depends(get_audit_recorder)],
    path: Annotated[str, Query()],
) -> None:
    """Delete a file or directory (recursive) at rest (file:edit, FR-FILE-*).

    At rest only (Section 6.9): a running server is 409 ``server_unsettled``. The
    path is resolved to a file or directory; a missing path is 404 and a
    traversal-unsafe one is 422. A file delete retains the prior content (rollback
    can resurrect it); a directory delete does not (backups cover whole subtrees).

    **Platform-managed keys.** Deleting the root ``server.properties`` removes every key
    in it, so a delete that would change a platform-owned key, such as ``server-port``,
    is 422 ``platform_managed_key`` with that key in the ``key`` member.
    ``rcon.password`` does not count, as each start of a server with a port writes it
    afresh, unless the Java 7, 8 or 11 of an older Minecraft would read the file's
    password over the fresh one. A root ``server.properties`` carrying no other
    platform-owned key still deletes.

    **A store outage is 503 ``storage_unavailable``**. The delete may have been applied,
    in part or in whole: a directory goes entry by entry. A repeat deletes what is left,
    or answers 404 once nothing is.
    """

    try:
        await use_case(
            community_id=CommunityId(community_id),
            server_id=ServerId(server_id),
            rel_path=path,
            actor_id=authorized.user_id.value,
        )
    except ServerNotFoundError as exc:
        raise _not_found() from exc
    except ServerFileNotFoundError as exc:
        raise _not_found() from exc
    except InvalidFilePathError as exc:
        raise _unprocessable("invalid_path") from exc
    except PlatformManagedKeyError as exc:
        raise _platform_managed_key(exc) from exc
    except ContentDirProtectedError as exc:
        raise _conflict("content_dir_protected") from exc
    except ServerFilesUnsettledError as exc:
        await _record_file_failure(
            recorder, ops.FILE_DELETE, authorized, community_id, server_id
        )
        raise _conflict("server_unsettled") from exc
    except ServerAssignedError as exc:
        # At rest, but a stop still holds its Worker for the final snapshot,
        # which would publish over the change.
        await _record_file_failure(
            recorder, ops.FILE_DELETE, authorized, community_id, server_id
        )
        raise server_assigned() from exc
    except ServerPartlyDeletedError as exc:
        await _record_file_failure(
            recorder, ops.FILE_DELETE, authorized, community_id, server_id
        )
        raise _conflict("deletion_incomplete") from exc
    except ServerBusyError as exc:
        await _record_file_failure(
            recorder, ops.FILE_DELETE, authorized, community_id, server_id
        )
        raise _conflict("server_busy") from exc
    except LifecycleLockLostError as exc:
        await _record_file_failure(
            recorder,
            ops.FILE_DELETE,
            authorized,
            community_id,
            server_id,
            outcome=Outcome.ERROR,
        )
        raise _service_unavailable("lifecycle_lock_lost") from exc
    except ServerFileStorageUnavailableError as exc:
        raise _storage_unavailable() from exc
    await _record_file(recorder, ops.FILE_DELETE, authorized, community_id, server_id)


@router.post(
    "/communities/{community_id}/servers/{server_id}/files/directories",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def make_directory(
    community_id: uuid.UUID,
    server_id: uuid.UUID,
    authorized: Annotated[
        AuthUser,
        Depends(
            require_permission(
                Permission("file:edit"),
                resource_type=_SERVER_RESOURCE_TYPE,
                resource_id_param="server_id",
            )
        ),
    ],
    use_case: Annotated[MakeDir, Depends(get_make_dir)],
    recorder: Annotated[AuditRecorder, Depends(get_audit_recorder)],
    path: Annotated[str, Query()],
) -> None:
    """Create an (empty) directory at rest (file:edit, FR-FILE-*).

    At rest only (Section 6.9): a running server is 409 ``server_unsettled``. The path
    is traversal-validated (422); the root path is rejected since the root always
    exists. The root ``server.properties`` path — and anything under it, whose missing
    parents make_dir creates — is 422 ``platform_managed_path``: the platform's writes
    need a file there, not a directory. Both backends materialize the directory (fs:
    real empty directory; object storage: zero-byte ``.dir`` marker). A root name
    starting ``.mcsd_generation`` — the Worker's generation marker — or a path under one
    is 422 ``reserved_name``; a same-named directory deeper in the tree is ordinary user
    data. A path with a component named exactly ``.dir``, that marker's name, is 422
    ``reserved_name`` at any depth.

    The content directory's own name, a managed jar in it -- a ``.jar`` or
    ``.jar.disabled`` at its top level -- or a path below such a name is 409
    ``content_dir_protected``, as a write of it is: the Plugin API alone manages it.

    **The member-name rule.** A path more than 128 directory levels deep is 422
    ``path_too_deep`` (the root is level 0 and only directories count, so a file path
    may have 129 components), one with a component past 255 bytes in UTF-8
    ``name_too_long`` and one past 842 bytes, the path cap of 847 less the 5 bytes of
    the object store's ``.dir`` marker, ``path_too_long``, on either storage backend. A
    path carrying a ``\\``, a C1 control character, a line or paragraph separator, a
    lone surrogate or a Unicode noncharacter in any component is 422
    ``invalid_name_character``; C0 and DEL stay ``invalid_path``. A NUL in a request
    string never reaches that check: the request rule refuses it as
    ``validation_error``. The new directory counts as a level, so it may have 128
    components.
    """

    try:
        await use_case(
            community_id=CommunityId(community_id),
            server_id=ServerId(server_id),
            rel_path=path,
        )
    except ServerNotFoundError as exc:
        raise _not_found() from exc
    except ServerFileNotFoundError as exc:
        raise _not_found() from exc
    except InvalidFilePathError as exc:
        # exc.reason, not a hardcoded invalid_path: an over-long name is
        # name_too_long and a symlink-component path is symlink_refused;
        # the root/traversal rejection keeps the default invalid_path.
        raise _unprocessable(exc.reason) from exc
    except FileAlreadyExistsError as exc:
        # A file already occupies the target (or an ancestor of it) where a
        # directory is needed: the never-clobber 409.
        raise _conflict("destination_exists") from exc
    except ContentDirProtectedError as exc:
        raise _conflict("content_dir_protected") from exc
    except ServerFilesUnsettledError as exc:
        await _record_file_failure(
            recorder, ops.FILE_MKDIR, authorized, community_id, server_id
        )
        raise _conflict("server_unsettled") from exc
    except ServerAssignedError as exc:
        # At rest, but a stop still holds its Worker for the final snapshot,
        # which would publish over the change.
        await _record_file_failure(
            recorder, ops.FILE_MKDIR, authorized, community_id, server_id
        )
        raise server_assigned() from exc
    except ServerPartlyDeletedError as exc:
        await _record_file_failure(
            recorder, ops.FILE_MKDIR, authorized, community_id, server_id
        )
        raise _conflict("deletion_incomplete") from exc
    except ServerBusyError as exc:
        await _record_file_failure(
            recorder, ops.FILE_MKDIR, authorized, community_id, server_id
        )
        raise _conflict("server_busy") from exc
    except LifecycleLockLostError as exc:
        await _record_file_failure(
            recorder,
            ops.FILE_MKDIR,
            authorized,
            community_id,
            server_id,
            outcome=Outcome.ERROR,
        )
        raise _service_unavailable("lifecycle_lock_lost") from exc
    except ServerFileStorageUnavailableError as exc:
        raise _storage_unavailable() from exc
    await _record_file(recorder, ops.FILE_MKDIR, authorized, community_id, server_id)


async def _while_connected(
    request: Request, work: Coroutine[Any, Any, SearchResult]
) -> SearchResult:
    """The result of ``work``, which is cancelled when the client disconnects.

    A disconnect is no fault here, so it leaves as an answer that nobody reads, not
    as a ``ClientDisconnect``, which the server would log with its traceback.
    """

    async def disconnected() -> None:
        while (await request.receive())["type"] != "http.disconnect":
            pass

    task = asyncio.create_task(work)
    gone = asyncio.create_task(disconnected())
    try:
        await asyncio.wait({task, gone}, return_when=asyncio.FIRST_COMPLETED)
        if not task.done():
            raise problem(status.HTTP_400_BAD_REQUEST, "client_disconnected")
        return task.result()
    finally:
        gone.cancel()
        if not task.done():
            task.cancel()
            await asyncio.wait({task})


@router.post("/communities/{community_id}/servers/{server_id}/files/search")
async def search_files(
    community_id: uuid.UUID,
    server_id: uuid.UUID,
    body: SearchRequest,
    request: Request,
    authorized: Annotated[
        AuthUser,
        Depends(
            require_permission(
                Permission("file:read"),
                resource_type=_SERVER_RESOURCE_TYPE,
                resource_id_param="server_id",
            )
        ),
    ],
    use_case: Annotated[SearchFiles, Depends(get_search_files)],
    recorder: Annotated[AuditRecorder, Depends(get_audit_recorder)],
) -> SearchResponse:
    """Search the authoritative copy by name or content at rest (file:read).

    At rest only (Section 6.9): a running server is 409 ``server_unsettled``, as the
    search reads the authoritative Storage copy, which is only well-defined at rest.
    ``by`` must be ``name`` or ``content`` (else 422). Results, the files scanned and
    the time taken are bounded; ``truncated`` flags a clipped result, and
    ``stopped_by`` names the limit it met: ``results``, ``files`` or ``time``.
    """

    try:
        result = await _while_connected(
            request,
            use_case(
                community_id=CommunityId(community_id),
                server_id=ServerId(server_id),
                query=body.query,
                by=body.by,
                max_results=body.max_results,
            ),
        )
    except ServerNotFoundError as exc:
        raise _not_found() from exc
    except ServerFileNotFoundError as exc:
        raise _not_found() from exc
    except InvalidFilePathError as exc:
        raise _unprocessable("invalid_path") from exc
    except ServerFilesUnsettledError as exc:
        await _record_file_failure(
            recorder, ops.FILE_SEARCH, authorized, community_id, server_id
        )
        raise _conflict("server_unsettled") from exc
    except ServerFileStorageUnavailableError as exc:
        raise _storage_unavailable() from exc
    await _record_file(recorder, ops.FILE_SEARCH, authorized, community_id, server_id)
    # Each path is shown as the listing shows a name: escaped as an
    # object key holds it, since JSON text must be UTF-8. ``/`` is never escaped.
    return SearchResponse(
        paths=[escape_key_name(path) for path in result.paths],
        truncated=result.truncated,
        stopped_by=result.stopped_by,
    )


async def _record_file(
    recorder: AuditRecorder,
    operation: str,
    authorized: AuthUser,
    community_id: uuid.UUID,
    server_id: uuid.UUID,
) -> None:
    """Record a successful file upload/download (FR-AUD-1).

    A file has no UUID id of its own, so the event targets the owning server
    (``target_type=file``); the path lives off the audit row's UUID columns.
    """

    await recorder.record(
        AuditEvent(
            operation=operation,
            outcome=Outcome.SUCCESS,
            actor_id=authorized.user_id.value,
            community_id=community_id,
            target_type=ops.TARGET_FILE,
            target_id=server_id,
        )
    )


async def _record_file_failure(
    recorder: AuditRecorder,
    operation: str,
    authorized: AuthUser,
    community_id: uuid.UUID,
    server_id: uuid.UUID,
    *,
    outcome: Outcome = Outcome.DENIED,
) -> None:
    """Record a failed file op, targeting the server.

    A refusal (server unsettled or busy) is DENIED; a lifecycle lock lost before
    the write it guards, or a live edit the Worker failed or never answered, is an
    ERROR.
    """

    await recorder.record(
        AuditEvent(
            operation=operation,
            outcome=outcome,
            actor_id=authorized.user_id.value,
            community_id=community_id,
            target_type=ops.TARGET_FILE,
            target_id=server_id,
        )
    )


def _decode(content_base64: str) -> bytes:
    try:
        return base64.b64decode(content_base64, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise _unprocessable("invalid_base64") from exc


def _unprocessable(reason: str) -> ProblemException:
    return problem(status.HTTP_422_UNPROCESSABLE_CONTENT, reason)


def _platform_managed_key(exc: PlatformManagedKeyError) -> ProblemException:
    """422 for a write that would change a platform-owned ``server.properties`` key.

    The key is named in a ``key`` member (following the 403 ``permission``
    precedent) so the UI can say which one is off limits. Every route that can
    reach that file answers identically — the PUT and the delete /
    rename / upload / rollback siblings.
    """

    return problem(
        status.HTTP_422_UNPROCESSABLE_CONTENT,
        "platform_managed_key",
        extensions={"key": exc.key},
    )


def _too_large() -> ProblemException:
    return problem(status.HTTP_413_CONTENT_TOO_LARGE, "file_too_large")


def _service_unavailable(reason: str) -> ProblemException:
    return problem(status.HTTP_503_SERVICE_UNAVAILABLE, reason)


def _storage_unavailable() -> ProblemException:
    """503 for a store outage, on every file route.

    A read leaves nothing behind. A write may have been applied, in part or in
    whole, before the store stopped answering, and its repeat
    converges. A repeated file write, upload, make-dir or rollback finishes the
    change; the version a rollback restores is still there, as a failed edit
    evicts no version. A repeated delete or rename finishes it
    too, or answers what the failed attempt left: a 404 once the source is gone,
    a 409 ``destination_exists`` while the source and the destination both stand.
    """

    return _service_unavailable("storage_unavailable")


def _conflict(reason: str) -> ProblemException:
    return problem(status.HTTP_409_CONFLICT, reason)


def _not_found() -> ProblemException:
    # Keep the no-existence-signal posture (REQUIREMENTS.md Section 6.4): a server/file
    # outside this community 404s the same as a wholly unknown one.
    return problem(status.HTTP_404_NOT_FOUND, "not_found")

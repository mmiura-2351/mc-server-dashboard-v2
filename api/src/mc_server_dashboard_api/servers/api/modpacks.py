"""HTTP edge for creating a server from a Modrinth modpack.

``POST /communities/{community_id}/servers/modpack`` takes an uploaded
``.mrpack``, and ``POST …/servers/modpack/catalog`` a pack's version on
Modrinth, which ``GET /communities/{community_id}/modpacks/search`` and
``…/modpacks/projects/{project_id_or_slug}`` list. Both creations run
:class:`CreateServerFromModpack`. Every route is gated by the community-level
``server:create``, as create and import are, and a creation is recorded in the
audit log as ``server:create``.
"""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable
from typing import Annotated

from fastapi import APIRouter, Depends, Path, Query, Request, status
from pydantic import BaseModel, ConfigDict, Field

from mc_server_dashboard_api.audit.domain import operations as ops
from mc_server_dashboard_api.audit.domain.recorder import AuditRecorder
from mc_server_dashboard_api.community.domain.value_objects import (
    AuthUser,
    Permission,
)
from mc_server_dashboard_api.dependencies import (
    get_archive_upload_admission,
    get_audit_recorder,
    get_bedrock_joinability,
    get_create_server_from_modpack,
    get_get_modpack_project,
    get_search_modpacks,
    require_permission,
)
from mc_server_dashboard_api.http_body_limit import (
    MULTIPART_OVERHEAD_BYTES,
    RequestBodyLimitRoute,
    request_body_limit,
)
from mc_server_dashboard_api.http_problem import (
    INSUFFICIENT_STORAGE_REASON,
    ProblemException,
    problem,
)
from mc_server_dashboard_api.http_upload import (
    FormFile,
    upload_form_openapi,
    uploaded_form,
)
from mc_server_dashboard_api.servers.api.catalog import (
    MAX_QUERY_CHARS,
    CatalogProjectDetailResponse,
    CatalogProjectResponse,
    CatalogSearchListResponse,
    CatalogSearchResultResponse,
    CatalogVersionResponse,
)
from mc_server_dashboard_api.servers.api.servers import (
    JoinHostnameConfig,
    ServerResponse,
    _conflict,
    _has_enabled_geyser,
    _not_found,
    _record,
    _seed_failed_with_server,
    _service_unavailable,
    _too_large,
    _unprocessable,
    get_join_hostname_config,
)
from mc_server_dashboard_api.servers.application.archive_validation import (
    ArchiveUploadAdmission,
)
from mc_server_dashboard_api.servers.application.files import MAX_UPLOAD_BYTES
from mc_server_dashboard_api.servers.application.manage_server import (
    BedrockJoinability,
)
from mc_server_dashboard_api.servers.application.modpack import (
    CreateServerFromModpack,
    GetModpackProject,
    ModpackCreation,
    SearchModpacks,
)
from mc_server_dashboard_api.servers.domain.catalog_provider import (
    MAX_PROJECT_ID_CHARS,
)
from mc_server_dashboard_api.servers.domain.errors import (
    CatalogChecksumMismatchError,
    CatalogProjectNotFoundError,
    CatalogUpstreamFailedError,
    CommunityNotFoundError,
    FileTooLargeError,
    InsufficientStorageError,
    InvalidFilePathError,
    InvalidMemoryLimitError,
    InvalidModpackIndexError,
    InvalidServerNameError,
    ModpackHostNotAllowedError,
    ModpackTooLargeError,
    PluginCacheStorageUnavailableError,
    PortAlreadyTakenError,
    PortRangeExhaustedError,
    ServerNameAlreadyExistsError,
    SlugAlreadyTakenError,
    SlugExhaustedError,
    UnnamableImportMemberError,
    UnreadableArchiveError,
    UnsupportedModpackLoaderError,
    UploadBusyError,
    WorkingSetSeedFailedError,
)
from mc_server_dashboard_api.servers.domain.value_objects import (
    CommunityId,
    ServerName,
)
from mc_server_dashboard_api.servers.domain.version_validator import (
    CatalogUnavailableError,
    UnsupportedServerTypeError,
)
from mc_server_dashboard_api.servers.domain.version_validator import (
    UnknownVersionError as CatalogUnknownVersionError,
)

router = APIRouter(route_class=RequestBodyLimitRoute)


class ModpackSummary(BaseModel):
    """What a creation from a modpack did.

    ``loader`` and ``loader_version`` are what the pack asked for; the server
    runs the loader build the platform resolves. ``mods`` counts the plugin rows
    made, ``client_only`` those of them not deployed, ``files`` the other files
    written and ``skipped`` the client-only files not fetched.
    """

    name: str
    version_id: str
    loader: str
    loader_version: str
    mods: int
    client_only: int
    files: int
    skipped: int


class ModpackServerResponse(BaseModel):
    server: ServerResponse
    modpack: ModpackSummary


class ModpackCatalogCreateRequest(BaseModel):
    """A pack's version on Modrinth to create a server from.

    ``project_id`` is the project's id or slug.
    """

    name: str = Field(min_length=1)
    project_id: str = Field(min_length=1, max_length=MAX_PROJECT_ID_CHARS)
    version_id: str = Field(min_length=1, max_length=MAX_PROJECT_ID_CHARS)
    accept_eula: bool = False
    memory_limit_mb: int | None = None


# The upload's multipart form, under the component name FastAPI
# gave it.
class _ModpackUploadForm(BaseModel):
    model_config = ConfigDict(
        title=(
            "Body_create_server_from_modpack_api_communities__community_id__"
            "servers_modpack_post"
        )
    )

    file: FormFile
    name: str = Field(min_length=1)
    accept_eula: bool = False
    memory_limit_mb: int | None = None


@router.post(
    "/communities/{community_id}/servers/modpack",
    status_code=status.HTTP_201_CREATED,
    openapi_extra=upload_form_openapi(_ModpackUploadForm),
)
@request_body_limit(
    MAX_UPLOAD_BYTES + MULTIPART_OVERHEAD_BYTES, reason="file_too_large", upload=True
)
async def create_server_from_modpack(
    community_id: uuid.UUID,
    request: Request,
    authorized: Annotated[
        AuthUser, Depends(require_permission(Permission("server:create")))
    ],
    use_case: Annotated[
        CreateServerFromModpack, Depends(get_create_server_from_modpack)
    ],
    recorder: Annotated[AuditRecorder, Depends(get_audit_recorder)],
    join_config: Annotated[JoinHostnameConfig, Depends(get_join_hostname_config)],
    bedrock: Annotated[BedrockJoinability, Depends(get_bedrock_joinability)],
    admission: Annotated[ArchiveUploadAdmission, Depends(get_archive_upload_admission)],
) -> ModpackServerResponse:
    """Create a server from an uploaded Modrinth modpack (server:create).

    Multipart: ``file`` is the ``.mrpack``; ``name``, ``accept_eula`` and
    ``memory_limit_mb`` are create's. The server's type and version are the
    pack's: ``fabric-loader`` is ``fabric`` and ``forge`` is ``forge``, and any
    other loader, none, or two is 422 ``unsupported_modpack_loader``, whose
    ``loaders`` member lists the pack's. The server runs the loader build the
    platform resolves, not the one the pack names, which the answer's
    ``modpack.loader_version`` shows.

    Each file of the pack is downloaded from ``cdn.modrinth.com``, over HTTPS,
    and checked against its SHA-512 (502 ``checksum_mismatch``); a file with no
    such URL is 422 ``modpack_host_not_allowed``, whose ``host`` member names
    its host, before any download. A jar directly in ``mods/`` becomes a plugin
    row, ``modrinth`` when the catalog knows its SHA-512 and ``unknown`` when
    not; one the pack's ``env`` or its Modrinth project marks unsupported on a
    server is a row with ``side`` ``client``, cached and not deployed, and any
    other such file is not downloaded. ``overrides/`` and then
    ``server-overrides/`` are copied over the files; ``client-overrides/`` is
    not used. The pack's ``server.properties`` has its ``server-port``,
    ``enable-rcon`` and ``rcon.port`` replaced with the server's and its
    resource-pack keys cleared; an ``rcon.password`` it sets stays in the file
    until the server's first start writes a fresh one. Its ``eula.txt`` is not
    written: ``accept_eula`` decides.

    Every refusal below comes before the server is created, so it leaves none:
    422 ``invalid_server_name`` before a slot is taken; 422
    ``invalid_memory_limit`` and 409 ``server_name_exists`` before any download;
    503 ``upload_busy`` when four archive uploads are admitted, the limit the
    import shares; 503 ``plugin_cache_store_unavailable`` on a storage backend
    with no plugin cache; 413 ``file_too_large`` for a body over 512 MiB, more
    than 10,000 archive members or a zip directory larger than 10,000 members'
    (2 KiB each), more than 1 GiB unpacked, a jar of the
    overrides over 512 MiB, or a root ``server.properties`` over 4 MiB; 413
    ``modpack_too_large`` for an index over 2 MiB, more than 2,000 files or more
    than 2 GiB to download; 422 ``invalid_archive`` for a body the zip reader
    fails on; ``invalid_modpack_index`` for a missing or malformed index;
    ``unknown_version`` and 503 ``catalog_unavailable`` as create; 422
    ``modpack_host_not_allowed`` before any download; 422 ``invalid_path``,
    ``platform_managed_path``, ``reserved_name``, ``path_too_deep``,
    ``name_too_long``, ``path_too_long`` or ``invalid_filename`` for a path the
    working set cannot hold; 502 ``catalog_upstream_failed`` when Modrinth or a
    download fails or the fetch passes 45 minutes; 503 ``storage_unavailable``
    when the plugin cache fails; 507 ``insufficient_storage`` when the API's
    temporary directory fills; and the import's 409 ``port_taken`` /
    ``slug_taken`` and 503 ``port_range_exhausted`` / ``slug_exhausted``. A
    failure after the row is created is 503 ``seed_failed``, or
    ``bedrock_port_range_exhausted`` when its Geyser finds no free Bedrock port, as
    for an import.
    """

    form = uploaded_form(request, _ModpackUploadForm)
    return await _create(
        lambda: use_case(
            community_id=CommunityId(community_id),
            name=form.name,
            content=form.file.file,
            accept_eula=form.accept_eula,
            memory_limit_mb=form.memory_limit_mb,
            installed_by=authorized.user_id.value,
        ),
        name=form.name,
        community_id=community_id,
        authorized=authorized,
        recorder=recorder,
        join_config=join_config,
        bedrock=bedrock,
        admission=admission,
    )


@router.post(
    "/communities/{community_id}/servers/modpack/catalog",
    status_code=status.HTTP_201_CREATED,
)
async def create_server_from_catalog_modpack(
    community_id: uuid.UUID,
    body: ModpackCatalogCreateRequest,
    authorized: Annotated[
        AuthUser, Depends(require_permission(Permission("server:create")))
    ],
    use_case: Annotated[
        CreateServerFromModpack, Depends(get_create_server_from_modpack)
    ],
    recorder: Annotated[AuditRecorder, Depends(get_audit_recorder)],
    join_config: Annotated[JoinHostnameConfig, Depends(get_join_hostname_config)],
    bedrock: Annotated[BedrockJoinability, Depends(get_bedrock_joinability)],
    admission: Annotated[ArchiveUploadAdmission, Depends(get_archive_upload_admission)],
) -> ModpackServerResponse:
    """Create a server from a pack's version on Modrinth (server:create).

    JSON: ``project_id`` (the id or slug) and ``version_id`` name the version,
    as the two read routes list them; ``name``, ``accept_eula`` and
    ``memory_limit_mb`` are create's. The API fetches the version's
    ``.mrpack``, its primary file or else its first, from ``cdn.modrinth.com``
    as it fetches a pack's files, and checks it against the SHA-512 Modrinth
    gives (502 ``checksum_mismatch``). The pack is then created from as the
    upload route creates from an uploaded one, with the same answer and every
    refusal of that route, each leaving no server. Beside them: 404
    ``catalog_project_not_found`` when the project, the version or a
    ``.mrpack`` in it is not on Modrinth, after the name and memory-limit
    checks; 413 ``file_too_large`` when the ``.mrpack`` is over 512 MiB, the
    download stopped there; and 502 ``catalog_upstream_failed`` when Modrinth
    or the download fails. The download counts toward the archive-upload slot
    the creation holds.
    """

    return await _create(
        lambda: use_case.from_catalog(
            community_id=CommunityId(community_id),
            name=body.name,
            project_id=body.project_id,
            version_id=body.version_id,
            accept_eula=body.accept_eula,
            memory_limit_mb=body.memory_limit_mb,
            installed_by=authorized.user_id.value,
        ),
        name=body.name,
        community_id=community_id,
        authorized=authorized,
        recorder=recorder,
        join_config=join_config,
        bedrock=bedrock,
        admission=admission,
    )


@router.get("/communities/{community_id}/modpacks/search")
async def search_modpacks(
    community_id: uuid.UUID,
    _authorized: Annotated[
        AuthUser, Depends(require_permission(Permission("server:create")))
    ],
    use_case: Annotated[SearchModpacks, Depends(get_search_modpacks)],
    q: Annotated[str, Query(max_length=MAX_QUERY_CHARS)] = "",
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> CatalogSearchListResponse:
    """Search Modrinth for modpacks to create a server from (server:create).

    The hits are modpack projects with a version for Fabric or Forge, the
    loaders a pack can make a server of. A ``q`` over 256 characters is a 422
    before Modrinth is asked. 502 ``catalog_upstream_failed`` when Modrinth
    fails.
    """

    try:
        result = await use_case(query=q, limit=limit, offset=offset)
    except CatalogUpstreamFailedError as exc:
        raise problem(status.HTTP_502_BAD_GATEWAY, "catalog_upstream_failed") from exc
    return CatalogSearchListResponse(
        hits=[CatalogSearchResultResponse.from_domain(h) for h in result.hits],
        total_hits=result.total_hits,
        offset=result.offset,
        limit=result.limit,
    )


@router.get("/communities/{community_id}/modpacks/projects/{project_id_or_slug}")
async def get_modpack_project(
    community_id: uuid.UUID,
    project_id_or_slug: Annotated[
        str, Path(min_length=1, max_length=MAX_PROJECT_ID_CHARS)
    ],
    _authorized: Annotated[
        AuthUser, Depends(require_permission(Permission("server:create")))
    ],
    use_case: Annotated[GetModpackProject, Depends(get_get_modpack_project)],
) -> CatalogProjectDetailResponse:
    """A modpack project on Modrinth and every version of it (server:create).

    Each version carries its ``loaders`` and ``game_versions``. A version none
    of whose loaders is Fabric or Forge, the loaders a pack can make a server
    of, is listed too; a creation from it is 422
    ``unsupported_modpack_loader``. An id over 64 characters is a 422 before
    Modrinth is asked. 404 ``catalog_project_not_found`` when
    Modrinth has no such project, 502 ``catalog_upstream_failed`` when it fails.
    """

    try:
        project, versions = await use_case(project_id_or_slug=project_id_or_slug)
    except CatalogProjectNotFoundError as exc:
        raise _catalog_not_found() from exc
    except CatalogUpstreamFailedError as exc:
        raise problem(status.HTTP_502_BAD_GATEWAY, "catalog_upstream_failed") from exc
    return CatalogProjectDetailResponse(
        project=CatalogProjectResponse.from_domain(project),
        versions=[CatalogVersionResponse.from_domain(v) for v in versions],
    )


async def _create(
    run: Callable[[], Awaitable[ModpackCreation]],
    *,
    name: str,
    community_id: uuid.UUID,
    authorized: AuthUser,
    recorder: AuditRecorder,
    join_config: JoinHostnameConfig,
    bedrock: BedrockJoinability,
    admission: ArchiveUploadAdmission,
) -> ModpackServerResponse:
    """Run a creation in an archive-upload slot, and answer it or its refusal.

    The name is checked before the slot is taken, as create checks it.
    """

    try:
        ServerName(name)
        with admission.slot():
            created = await run()
    except UploadBusyError as exc:
        raise _service_unavailable("upload_busy") from exc
    except InvalidServerNameError as exc:
        raise _unprocessable("invalid_server_name") from exc
    except InvalidMemoryLimitError as exc:
        raise _unprocessable("invalid_memory_limit") from exc
    except ServerNameAlreadyExistsError as exc:
        raise _conflict("server_name_exists") from exc
    except FileTooLargeError as exc:
        raise _too_large() from exc
    except InsufficientStorageError as exc:
        # The temporary directory filled before the row; the use case logged it.
        raise problem(
            status.HTTP_507_INSUFFICIENT_STORAGE, INSUFFICIENT_STORAGE_REASON
        ) from exc
    except ModpackTooLargeError as exc:
        raise problem(status.HTTP_413_CONTENT_TOO_LARGE, "modpack_too_large") from exc
    except UnreadableArchiveError as exc:
        raise _unprocessable("invalid_archive") from exc
    except InvalidModpackIndexError as exc:
        raise _unprocessable("invalid_modpack_index") from exc
    except UnsupportedModpackLoaderError as exc:
        raise problem(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "unsupported_modpack_loader",
            extensions={"loaders": exc.loaders},
        ) from exc
    except ModpackHostNotAllowedError as exc:
        raise problem(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "modpack_host_not_allowed",
            extensions={"host": exc.host},
        ) from exc
    except CatalogUnknownVersionError as exc:
        raise _unprocessable("unknown_version") from exc
    except UnsupportedServerTypeError as exc:
        raise _unprocessable("unsupported_server_type") from exc
    except CatalogUnavailableError as exc:
        raise _service_unavailable("catalog_unavailable") from exc
    except InvalidFilePathError as exc:
        raise _unprocessable(exc.reason) from exc
    except UnnamableImportMemberError as exc:
        # A path no write can name, or one below a path another file is at: the
        # pack's paths come from its index too, not only from archive members.
        raise _unprocessable("invalid_path") from exc
    except CatalogProjectNotFoundError as exc:
        raise _catalog_not_found() from exc
    except CatalogUpstreamFailedError as exc:
        raise problem(status.HTTP_502_BAD_GATEWAY, "catalog_upstream_failed") from exc
    except CatalogChecksumMismatchError as exc:
        raise problem(status.HTTP_502_BAD_GATEWAY, "checksum_mismatch") from exc
    except PluginCacheStorageUnavailableError as exc:
        raise _service_unavailable("storage_unavailable") from exc
    except PortAlreadyTakenError as exc:
        raise _conflict("port_taken") from exc
    except PortRangeExhaustedError as exc:
        raise _service_unavailable("port_range_exhausted") from exc
    except SlugAlreadyTakenError as exc:
        raise _conflict("slug_taken") from exc
    except SlugExhaustedError as exc:
        raise _service_unavailable("slug_exhausted") from exc
    except CommunityNotFoundError as exc:
        raise _not_found() from exc
    except WorkingSetSeedFailedError as exc:
        # The row committed, so it is audited as a success is.
        await _record(
            recorder,
            ops.SERVER_CREATE,
            authorized,
            community_id,
            uuid.UUID(exc.server_id),
        )
        raise _seed_failed_with_server(exc) from exc
    server = created.server
    await _record(
        recorder, ops.SERVER_CREATE, authorized, community_id, server.id.value
    )
    return ModpackServerResponse(
        server=ServerResponse.from_entity(
            server,
            join_config,
            has_enabled_geyser=await _has_enabled_geyser(server, join_config, bedrock),
            # A server just created has no schedule.
            has_enabled_backup_schedule=False,
        ),
        modpack=_summary(created),
    )


def _catalog_not_found() -> ProblemException:
    return problem(status.HTTP_404_NOT_FOUND, "catalog_project_not_found")


def _summary(created: ModpackCreation) -> ModpackSummary:
    return ModpackSummary(
        name=created.name,
        version_id=created.version_id,
        loader=created.loader,
        loader_version=created.loader_version,
        mods=created.mods,
        client_only=created.client_only,
        files=created.files,
        skipped=created.skipped,
    )

"""HTTP edge for server plugin/mod content management.

Routes live under ``/communities/{community_id}/servers/{server_id}/plugins``
and are *per-resource* gated (``resource_type='server'``,
``resource_id_param='server_id'``) like the server, file, and backup routes: a
grant on one server opens exactly that server's plugins (FR-AUTHZ-2). The
catalog codes are ``plugin:read`` (list) and ``plugin:manage`` (install, remove,
enable, disable).

All mutations require the server at rest (REQUIREMENTS.md Section 6.9); a transitional
server is 409 ``server_unsettled``. Install accepts a multipart jar upload capped at 512
MiB (the same cap as file uploads).
"""

from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Request, status
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict

from mc_server_dashboard_api.audit.domain import operations as ops
from mc_server_dashboard_api.audit.domain.events import AuditEvent, Outcome
from mc_server_dashboard_api.audit.domain.recorder import AuditRecorder
from mc_server_dashboard_api.community.domain.value_objects import AuthUser, Permission
from mc_server_dashboard_api.dependencies import (
    get_apply_plugin_resolution,
    get_audit_recorder,
    get_check_plugin_update,
    get_check_updates,
    get_download_client_modpack,
    get_download_client_mrpack,
    get_get_plugin,
    get_install_plugin,
    get_list_client_mods,
    get_list_plugin_dependencies,
    get_list_plugins,
    get_plugin_and_pack_upload_admission,
    get_remove_plugin,
    get_resolve_plugin_dependencies,
    get_set_plugin_side,
    get_toggle_plugin,
    get_update_plugin,
    get_validate_plugin_set,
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
from mc_server_dashboard_api.http_problem import ProblemException, problem
from mc_server_dashboard_api.http_streaming import (
    ClosingStreamingResponse,
    started,
)
from mc_server_dashboard_api.http_upload import (
    FormFile,
    upload_form_openapi,
    uploaded_form,
)
from mc_server_dashboard_api.servers.api.server_assigned import server_assigned
from mc_server_dashboard_api.servers.application.archive_validation import (
    ArchiveUploadAdmission,
)
from mc_server_dashboard_api.servers.application.catalog import (
    CheckPluginUpdate,
    CheckUpdates,
    ListPluginDependencies,
    UpdatePlugin,
)
from mc_server_dashboard_api.servers.application.client_modpack import (
    DownloadClientModpack,
    DownloadClientMrpack,
    ListClientMods,
)
from mc_server_dashboard_api.servers.application.mrpack import (
    MEDIA_TYPE as MRPACK_MEDIA_TYPE,
)
from mc_server_dashboard_api.servers.application.plugin_java import (
    PluginJavaIncompatibleError,
)
from mc_server_dashboard_api.servers.application.plugin_resolution import (
    ApplyPluginResolution,
    ResolutionPlan,
    ResolvePluginDependencies,
)
from mc_server_dashboard_api.servers.application.plugin_validation import (
    PluginValidation,
)
from mc_server_dashboard_api.servers.application.plugins import (
    MAX_PLUGIN_BYTES,
    GetPlugin,
    InstallPlugin,
    ListPlugins,
    RemovePlugin,
    SetPluginSide,
    TogglePlugin,
    ValidatePluginSet,
)
from mc_server_dashboard_api.servers.domain.catalog_provider import (
    CatalogVersion as CatalogVersionDomain,
)
from mc_server_dashboard_api.servers.domain.display_name import (
    checked_display_name,
)
from mc_server_dashboard_api.servers.domain.errors import (
    CatalogChecksumMismatchError,
    CatalogProjectNotFoundError,
    CatalogUpstreamFailedError,
    FileAlreadyExistsError,
    FileTooLargeError,
    InvalidFilePathError,
    InvalidPluginSideError,
    LifecycleLockLostError,
    PluginAlreadyExistsError,
    PluginCacheBlobNotFoundError,
    PluginCacheStorageUnavailableError,
    PluginJarsMissingError,
    PluginNotFoundError,
    PortAlreadyTakenError,
    PortRangeExhaustedError,
    ServerAssignedError,
    ServerBusyError,
    ServerFileStorageUnavailableError,
    ServerFilesUnsettledError,
    ServerNotFoundError,
    ServerPartlyDeletedError,
    UnsupportedPluginServerTypeError,
    UploadBusyError,
    WorkingSetSeedFailedError,
)
from mc_server_dashboard_api.servers.domain.plugin import (
    PluginId,
    ServerPlugin,
    is_valid_plugin_filename,
)
from mc_server_dashboard_api.servers.domain.value_objects import CommunityId, ServerId
from mc_server_dashboard_api.servers.domain.version_validator import (
    CatalogUnavailableError,
)

router = APIRouter(route_class=RequestBodyLimitRoute)

_SERVER_RESOURCE_TYPE = "server"


class PluginResponse(BaseModel):
    """One plugin's metadata."""

    id: uuid.UUID
    server_id: uuid.UUID
    rel_path: str
    filename: str
    display_name: str
    description: str | None
    loader_type: str
    source: str
    source_project_id: str | None
    source_version_id: str | None
    version_number: str | None
    checksum_sha512: str | None
    size_bytes: int | None
    enabled: bool
    installed_by: uuid.UUID | None
    created_at: UtcDatetime
    updated_at: UtcDatetime
    # The jar manifest's declared id, or None when the jar carried
    # no recognized manifest. Surfaced so the validation checklist can map a
    # finding's mod_id back to a human-friendly plugin name.
    mod_identifier: str | None
    # Where the content is needed: server / client / both.
    # Auto-detected at ingest and manually overridable; a client-only plugin is
    # tracked but never deployed to the running server.
    side: str

    @classmethod
    def from_plugin(cls, plugin: ServerPlugin) -> "PluginResponse":
        return cls(
            id=plugin.id.value,
            server_id=plugin.server_id.value,
            rel_path=plugin.rel_path,
            filename=plugin.filename,
            display_name=plugin.display_name,
            description=plugin.description,
            loader_type=plugin.loader_type.value,
            source=plugin.source.value,
            source_project_id=plugin.source_project_id,
            source_version_id=plugin.source_version_id,
            version_number=plugin.version_number,
            checksum_sha512=plugin.checksum_sha512,
            size_bytes=plugin.size_bytes,
            enabled=plugin.enabled,
            installed_by=plugin.installed_by,
            created_at=plugin.created_at,
            updated_at=plugin.updated_at,
            mod_identifier=plugin.mod_identifier,
            side=plugin.side,
        )


class PluginListResponse(BaseModel):
    plugins: list[PluginResponse]


class CatalogFileItem(BaseModel):
    url: str
    filename: str
    size: int
    sha512: str
    primary: bool


class CatalogDependencyItem(BaseModel):
    version_id: str | None
    project_id: str
    dependency_type: str


class CatalogVersionItem(BaseModel):
    """Inline catalog version response to avoid circular import with catalog.py."""

    version_id: str
    version_number: str
    name: str
    game_versions: list[str]
    loaders: list[str]
    files: list[CatalogFileItem]
    date_published: str
    dependencies: list[CatalogDependencyItem]

    @classmethod
    def from_domain(cls, v: CatalogVersionDomain) -> CatalogVersionItem:
        return cls(
            version_id=v.version_id,
            version_number=v.version_number,
            name=v.name,
            game_versions=v.game_versions,
            loaders=v.loaders,
            files=[
                CatalogFileItem(
                    url=f.url,
                    filename=f.filename,
                    size=f.size,
                    sha512=f.sha512,
                    primary=f.primary,
                )
                for f in v.files
            ],
            date_published=v.date_published,
            dependencies=[
                CatalogDependencyItem(
                    version_id=d.version_id,
                    project_id=d.project_id,
                    dependency_type=d.dependency_type,
                )
                for d in v.dependencies
            ],
        )


class PluginUpdateInfoResponse(BaseModel):
    plugin: PluginResponse
    latest_version: CatalogVersionItem | None


class PluginUpdatesResponse(BaseModel):
    updates: list[PluginUpdateInfoResponse]


class UpdatePluginRequest(BaseModel):
    version_id: str


class SetPluginSideRequest(BaseModel):
    """Manual side override for an installed plugin."""

    side: str


class ClientModsResponse(BaseModel):
    """A server's enabled client-relevant plugins."""

    plugins: list[PluginResponse]


class PluginDependencyResponse(BaseModel):
    project_id: str
    version_id: str | None
    dependency_type: str
    project_title: str | None
    project_slug: str | None
    installed: bool


class PluginDependenciesResponse(BaseModel):
    dependencies: list[PluginDependencyResponse]


class MissingDependencyResponse(BaseModel):
    mod_id: str
    depends_on: str
    version_range: str
    disabled: bool


class MissingCatalogDependencyResponse(BaseModel):
    """A required Modrinth catalog dep no installed project covers."""

    mod_id: str
    project_id: str
    slug: str | None
    title: str | None
    disabled: bool


class VersionUnsatisfiedResponse(BaseModel):
    mod_id: str
    depends_on: str
    version_range: str
    present_version: str
    exclusive_ranges: bool


class ConflictResponse(BaseModel):
    mod_id: str
    conflicts_with: str


class McMismatchResponse(BaseModel):
    mod_id: str
    mod_mc_versions: list[str]
    server_mc_version: str


class PluginValidationResponse(BaseModel):
    """The dependency/compatibility checklist for a server's plugin set."""

    missing_deps: list[MissingDependencyResponse]
    missing_catalog_deps: list[MissingCatalogDependencyResponse]
    version_unsatisfied: list[VersionUnsatisfiedResponse]
    conflicts: list[ConflictResponse]
    mc_mismatch: list[McMismatchResponse]

    @classmethod
    def from_validation(cls, v: PluginValidation) -> "PluginValidationResponse":
        return cls(
            missing_deps=[
                MissingDependencyResponse(
                    mod_id=f.mod_id,
                    depends_on=f.depends_on,
                    version_range=f.version_range,
                    disabled=f.disabled,
                )
                for f in v.missing_deps
            ],
            missing_catalog_deps=[
                MissingCatalogDependencyResponse(
                    mod_id=f.mod_id,
                    project_id=f.project_id,
                    slug=f.slug,
                    title=f.title,
                    disabled=f.disabled,
                )
                for f in v.missing_catalog_deps
            ],
            version_unsatisfied=[
                VersionUnsatisfiedResponse(
                    mod_id=f.mod_id,
                    depends_on=f.depends_on,
                    version_range=f.version_range,
                    present_version=f.present_version,
                    exclusive_ranges=f.exclusive_ranges,
                )
                for f in v.version_unsatisfied
            ],
            conflicts=[
                ConflictResponse(mod_id=f.mod_id, conflicts_with=f.conflicts_with)
                for f in v.conflicts
            ],
            mc_mismatch=[
                McMismatchResponse(
                    mod_id=f.mod_id,
                    mod_mc_versions=f.mod_mc_versions,
                    server_mc_version=f.server_mc_version,
                )
                for f in v.mc_mismatch
            ],
        )


class WillImportResponse(BaseModel):
    """The Modrinth project@version a ``needs_import`` dep resolves to."""

    project_id: str
    version_id: str
    slug: str
    version_number: str


class ResolutionEntryResponse(BaseModel):
    """One required dependency and how it resolves in the plan."""

    dep_identifier: str
    kind: str
    required_range: str
    status: str
    will_import: WillImportResponse | None
    depth: int
    required_by: str | None
    blocked: bool
    conflicting: bool
    disabled_providers: list[str]
    client_providers: list[str]
    server_providers: list[str]
    out_of_range_providers: list[str]
    exclusive_ranges: bool


class ResolutionPlanResponse(BaseModel):
    """The dependency-resolution plan plus the validation checklist."""

    entries: list[ResolutionEntryResponse]
    validation: PluginValidationResponse

    @classmethod
    def from_plan(cls, plan: ResolutionPlan) -> "ResolutionPlanResponse":
        return cls(
            entries=[
                ResolutionEntryResponse(
                    dep_identifier=e.dep_identifier,
                    kind=e.kind,
                    required_range=e.required_range,
                    status=e.status,
                    will_import=(
                        WillImportResponse(
                            project_id=e.will_import.project_id,
                            version_id=e.will_import.version_id,
                            slug=e.will_import.slug,
                            version_number=e.will_import.version_number,
                        )
                        if e.will_import is not None
                        else None
                    ),
                    depth=e.depth,
                    required_by=e.required_by,
                    blocked=e.blocked,
                    conflicting=e.conflicting,
                    disabled_providers=list(e.disabled_providers),
                    client_providers=list(e.client_providers),
                    server_providers=list(e.server_providers),
                    out_of_range_providers=list(e.out_of_range_providers),
                    exclusive_ranges=e.exclusive_ranges,
                )
                for e in plan.entries
            ],
            validation=PluginValidationResponse.from_validation(plan.validation),
        )


class ApplyResolutionResponse(BaseModel):
    """The result of applying a resolution: the re-plan, installs, and failures.

    ``installed`` are the plugins newly installed from Modrinth; ``failed`` are
    the dep identifiers whose Modrinth lookup/install failed (isolated per dep);
    ``plan`` is the re-computed plan after the installs.
    """

    plan: ResolutionPlanResponse
    installed: list[PluginResponse]
    failed: list[str]


@router.get("/communities/{community_id}/servers/{server_id}/plugins")
async def list_plugins(
    community_id: uuid.UUID,
    server_id: uuid.UUID,
    _authorized: Annotated[
        object,
        Depends(
            require_permission(
                Permission("plugin:read"),
                resource_type=_SERVER_RESOURCE_TYPE,
                resource_id_param="server_id",
            )
        ),
    ],
    use_case: Annotated[ListPlugins, Depends(get_list_plugins)],
) -> PluginListResponse:
    """List installed plugins for a server (plugin:read)."""

    try:
        plugins = await use_case(
            community_id=CommunityId(community_id),
            server_id=ServerId(server_id),
        )
    except ServerNotFoundError as exc:
        raise _not_found() from exc
    except UnsupportedPluginServerTypeError as exc:
        raise _unprocessable("unsupported_server_type") from exc
    return PluginListResponse(plugins=[PluginResponse.from_plugin(p) for p in plugins])


# The upload's multipart form, under the component name FastAPI
# gave it.
class _PluginUploadForm(BaseModel):
    model_config = ConfigDict(
        title=(
            "Body_install_plugin_api_communities__community_id__servers__server_id__"
            "plugins_post"
        )
    )

    file: FormFile
    display_name: str


@router.post(
    "/communities/{community_id}/servers/{server_id}/plugins",
    status_code=status.HTTP_201_CREATED,
    openapi_extra=upload_form_openapi(_PluginUploadForm),
)
@request_body_limit(
    MAX_PLUGIN_BYTES + MULTIPART_OVERHEAD_BYTES, reason="file_too_large", upload=True
)
async def install_plugin(
    community_id: uuid.UUID,
    server_id: uuid.UUID,
    request: Request,
    authorized: Annotated[
        AuthUser,
        Depends(
            require_permission(
                Permission("plugin:manage"),
                resource_type=_SERVER_RESOURCE_TYPE,
                resource_id_param="server_id",
            )
        ),
    ],
    use_case: Annotated[InstallPlugin, Depends(get_install_plugin)],
    recorder: Annotated[AuditRecorder, Depends(get_audit_recorder)],
    admission: Annotated[
        ArchiveUploadAdmission, Depends(get_plugin_and_pack_upload_admission)
    ],
) -> PluginResponse:
    """Install a plugin jar via multipart upload (plugin:manage).

    The jar's filename names its file in the server's content directory, so a name no
    file can carry is 422 ``invalid_filename``: one that is blank, carries a control
    character, a line or paragraph separator, a lone surrogate or a Unicode
    noncharacter, contains ``/`` or ``\\``, or is over 246 bytes in UTF-8, which leaves
    room for the ``.disabled`` a disabled plugin's file carries. The display name is
    stored stripped, under the resource-pack upload's rule. Stripped, one that is empty
    or shows as empty (no character outside Unicode ``Cf``, ``Zs``, ``Zl`` and ``Zp``),
    over 200 characters, or carries a control character, a line or paragraph separator
    or a lone surrogate is 422 ``invalid_display_name``. Both are refused before the
    upload is read (the API has spooled it by then), the filename first.

    On a Paper server, a jar whose descriptor names a class compiled for a newer Java
    than every Java the platform may run the server's Minecraft version on is 422
    ``plugin_java_incompatible``, with ``required_java`` and ``server_java``.

    **Only a few at a time.** The jar's manifest is read on the small pool the archive
    uploads validate on. This route and the resource-pack upload admit at most four
    uploads at a time between them, apart from the archive uploads' four. One past that
    is 503 ``upload_busy``, refused after the two names are checked and before the
    upload is read, with nothing installed; sending it again shortly is the remedy.

    The steps an interrupted backup restore or plugin change left are finished first.
    When they cannot be, the answer is 503 ``seed_failed``, or 503
    ``bedrock_port_range_exhausted`` when a restored Geyser finds no free Bedrock port.
    """

    form = uploaded_form(request, _PluginUploadForm)
    filename = form.file.filename
    if not is_valid_plugin_filename(filename):
        raise _unprocessable("invalid_filename")
    stored_name = checked_display_name(form.display_name)
    if stored_name is None:
        raise _unprocessable("invalid_display_name")
    try:
        with admission.slot():
            plugin = await use_case(
                community_id=CommunityId(community_id),
                server_id=ServerId(server_id),
                filename=filename,
                display_name=stored_name,
                content=form.file.file,
                installed_by=authorized.user_id.value,
            )
    except UploadBusyError as exc:
        raise _service_unavailable("upload_busy") from exc
    except ServerNotFoundError as exc:
        raise _not_found() from exc
    except UnsupportedPluginServerTypeError as exc:
        raise _unprocessable("unsupported_server_type") from exc
    except InvalidFilePathError as exc:
        # A path the store refuses keeps the store's reason, such as
        # name_too_long; the install is taken back by then.
        raise _unprocessable(exc.reason) from exc
    except FileTooLargeError as exc:
        raise _too_large() from exc
    except PluginJavaIncompatibleError as exc:
        raise java_incompatible(exc) from exc
    except PluginAlreadyExistsError as exc:
        raise _conflict("plugin_already_exists") from exc
    except FileAlreadyExistsError as exc:
        # The server's content directory is a regular file, or
        # something that is not the jar has its name: the files
        # routes' answer to the same conflict.
        raise _conflict("destination_exists") from exc
    except PortRangeExhaustedError as exc:
        # A Geyser install found no free port in the Bedrock UDP window:
        # transient capacity, like game-port exhaustion at create.
        raise _service_unavailable("bedrock_port_range_exhausted") from exc
    except PortAlreadyTakenError as exc:
        # The UNIQUE(bedrock_port) backstop fired on a concurrent allocation
        # racer, translated by the adapter; a retry re-picks a
        # free port.
        raise _conflict("bedrock_port_taken") from exc
    except ServerFilesUnsettledError as exc:
        await _record_plugin_failure(
            recorder,
            ops.PLUGIN_INSTALL,
            authorized,
            community_id,
            server_id,
            target_type=ops.TARGET_SERVER,
        )
        raise _conflict("server_unsettled") from exc
    except ServerAssignedError as exc:
        # At rest, but a stop still holds its Worker for the final snapshot,
        # which would publish over the change.
        await _record_plugin_failure(
            recorder,
            ops.PLUGIN_INSTALL,
            authorized,
            community_id,
            server_id,
            target_type=ops.TARGET_SERVER,
        )
        raise server_assigned() from exc
    except ServerPartlyDeletedError as exc:
        await _record_plugin_failure(
            recorder,
            ops.PLUGIN_INSTALL,
            authorized,
            community_id,
            server_id,
            target_type=ops.TARGET_SERVER,
        )
        raise _conflict("deletion_incomplete") from exc
    except WorkingSetSeedFailedError as exc:
        # The steps an interrupted restore or plugin change left could not be run.
        raise _service_unavailable("seed_failed") from exc
    except ServerBusyError as exc:
        await _record_plugin_failure(
            recorder,
            ops.PLUGIN_INSTALL,
            authorized,
            community_id,
            server_id,
            target_type=ops.TARGET_SERVER,
        )
        raise _conflict("server_busy") from exc
    except LifecycleLockLostError as exc:
        await _record_plugin_failure(
            recorder,
            ops.PLUGIN_INSTALL,
            authorized,
            community_id,
            server_id,
            target_type=ops.TARGET_SERVER,
            outcome=Outcome.ERROR,
        )
        raise _service_unavailable("lifecycle_lock_lost") from exc
    except (
        PluginCacheStorageUnavailableError,
        ServerFileStorageUnavailableError,
    ) as exc:
        # The jar cache is reached before the plugin row is committed, and it is
        # content-addressed, so nothing is left for a retry to trip over.
        # An outage on the working-set write that follows the commit
        # reaches here only once the use case has taken the row back out,
        # so a retry installs anew.
        raise _service_unavailable("storage_unavailable") from exc
    await _record_plugin(
        recorder, ops.PLUGIN_INSTALL, authorized, community_id, plugin.id.value
    )
    return PluginResponse.from_plugin(plugin)


@router.get("/communities/{community_id}/servers/{server_id}/plugins/updates")
async def check_updates(
    community_id: uuid.UUID,
    server_id: uuid.UUID,
    _authorized: Annotated[
        object,
        Depends(
            require_permission(
                Permission("plugin:read"),
                resource_type=_SERVER_RESOURCE_TYPE,
                resource_id_param="server_id",
            )
        ),
    ],
    use_case: Annotated[CheckUpdates, Depends(get_check_updates)],
) -> PluginUpdatesResponse:
    """Batch check for plugin updates (plugin:read)."""

    try:
        results = await use_case(
            community_id=CommunityId(community_id),
            server_id=ServerId(server_id),
        )
    except ServerNotFoundError as exc:
        raise _not_found() from exc
    except UnsupportedPluginServerTypeError as exc:
        raise _unprocessable("unsupported_server_type") from exc
    except CatalogUpstreamFailedError as exc:
        raise _bad_gateway("catalog_upstream_failed") from exc
    return PluginUpdatesResponse(
        updates=[
            PluginUpdateInfoResponse(
                plugin=PluginResponse.from_plugin(r.plugin),
                latest_version=(
                    CatalogVersionItem.from_domain(r.latest_version)
                    if r.latest_version
                    else None
                ),
            )
            for r in results
        ]
    )


@router.get("/communities/{community_id}/servers/{server_id}/plugins/validate")
async def validate_plugins(
    community_id: uuid.UUID,
    server_id: uuid.UUID,
    _authorized: Annotated[
        object,
        Depends(
            require_permission(
                Permission("plugin:read"),
                resource_type=_SERVER_RESOURCE_TYPE,
                resource_id_param="server_id",
            )
        ),
    ],
    use_case: Annotated[ValidatePluginSet, Depends(get_validate_plugin_set)],
) -> PluginValidationResponse:
    """Validate the server's installed plugin set (plugin:read).

    Returns the dependency/compatibility checklist (missing required deps,
    version-unsatisfied deps, conflicts, MC-version mismatch). Read-only: it never
    mutates the set.
    """

    try:
        result = await use_case(
            community_id=CommunityId(community_id),
            server_id=ServerId(server_id),
        )
    except ServerNotFoundError as exc:
        raise _not_found() from exc
    except UnsupportedPluginServerTypeError as exc:
        raise _unprocessable("unsupported_server_type") from exc
    return PluginValidationResponse.from_validation(result)


@router.post("/communities/{community_id}/servers/{server_id}/plugins/resolve")
async def resolve_plugin_dependencies(
    community_id: uuid.UUID,
    server_id: uuid.UUID,
    _authorized: Annotated[
        object,
        Depends(
            require_permission(
                Permission("plugin:read"),
                resource_type=_SERVER_RESOURCE_TYPE,
                resource_id_param="server_id",
            )
        ),
    ],
    use_case: Annotated[
        ResolvePluginDependencies, Depends(get_resolve_plugin_dependencies)
    ],
) -> ResolutionPlanResponse:
    """Plan dependency auto-resolution (plugin:read).

    Computes the transitive closure of the server's required deps. Each entry's
    ``status`` is one of:

    * ``already_satisfied`` -- present in range.
    * ``needs_enable`` -- an enabled plugin or an import requires it, and only
      disabled plugins provide it, or provide it in range; ``disabled_providers``
      names the ones to enable.
    * ``needs_server_side`` -- a plugin on the server or an import requires it, and
      the copy to use is a ``client`` plugin, which is not on the server;
      ``client_providers`` names each. Nothing is imported beside it.
    * ``needs_client_side`` -- the same for a requirer that players load and a
      ``server`` plugin, which the client modpack leaves out; ``server_providers``
      names each.
    * ``needs_other_version`` -- the mod is installed, but only at versions outside
      the range; ``out_of_range_providers`` names each. Nothing is imported beside it.
    * ``needs_import`` -- a Modrinth project@version to install
      (``will_import``).
    * ``unresolvable`` -- no Modrinth match, or the project is installed and its jar
      does not provide the dep, or the plugins that require it need different
      versions and no one copy meets them all (``exclusive_ranges``).
    * ``depth_exceeded`` -- missing at ``depth`` 10 or deeper, so it is
      reported rather than looked up.

    A dep is blocked when it is conflicting (it conflicts with another plugin)
    or only blocked imports require it. Read-only: nothing is downloaded or
    installed.
    """

    try:
        plan = await use_case(
            community_id=CommunityId(community_id),
            server_id=ServerId(server_id),
        )
    except ServerNotFoundError as exc:
        raise _not_found() from exc
    except UnsupportedPluginServerTypeError as exc:
        raise _unprocessable("unsupported_server_type") from exc
    except CatalogUpstreamFailedError as exc:
        raise _bad_gateway("catalog_upstream_failed") from exc
    return ResolutionPlanResponse.from_plan(plan)


@router.post("/communities/{community_id}/servers/{server_id}/plugins/resolve/apply")
async def apply_plugin_resolution(
    community_id: uuid.UUID,
    server_id: uuid.UUID,
    authorized: Annotated[
        AuthUser,
        Depends(
            require_permission(
                Permission("plugin:manage"),
                resource_type=_SERVER_RESOURCE_TYPE,
                resource_id_param="server_id",
            )
        ),
    ],
    use_case: Annotated[ApplyPluginResolution, Depends(get_apply_plugin_resolution)],
    recorder: Annotated[AuditRecorder, Depends(get_audit_recorder)],
) -> ApplyResolutionResponse:
    """Apply dependency auto-resolution (plugin:manage).

    Installs each non-blocked needs-import dep from Modrinth onto the server via the
    catalog install path, then re-plans. At-rest gated (409 ``server_unsettled`` while
    the server is running); a per-dep install failure is isolated and reported in
    ``failed``; a blocked dep (conflicting, or required only by blocked imports) is
    never installed. A store outage stops the apply with ``503``
    ``storage_unavailable``: each dep it reached is installed whole or taken back, so a
    repeat plans again from what stands and installs the rest.

    The steps an interrupted backup restore or plugin change left are finished first.
    When they cannot be, the answer is 503 ``seed_failed``, or 503
    ``bedrock_port_range_exhausted`` when a restored Geyser finds no free Bedrock port.
    """

    committed: list[ServerPlugin] = []

    async def record_success() -> None:
        await _record_plugin(
            recorder,
            ops.PLUGIN_RESOLVE,
            authorized,
            community_id,
            server_id,
            target_type=ops.TARGET_SERVER,
        )

    async def record_refusal(outcome: Outcome = Outcome.DENIED) -> None:
        # Not where a dep was installed before the apply stopped: that is a success.
        if not committed:
            await _record_plugin_failure(
                recorder,
                ops.PLUGIN_RESOLVE,
                authorized,
                community_id,
                server_id,
                target_type=ops.TARGET_SERVER,
                outcome=outcome,
            )

    try:
        try:
            plan, installed, failed = await use_case(
                community_id=CommunityId(community_id),
                server_id=ServerId(server_id),
                applied_by=authorized.user_id.value,
                on_installed=committed.append,
            )
        except Exception:
            # Each dep installed before the apply stopped stays installed.
            if committed:
                await record_success()
            raise
    except ServerNotFoundError as exc:
        raise _not_found() from exc
    except UnsupportedPluginServerTypeError as exc:
        raise _unprocessable("unsupported_server_type") from exc
    except CatalogUpstreamFailedError as exc:
        raise _bad_gateway("catalog_upstream_failed") from exc
    except FileAlreadyExistsError as exc:
        # The server's content directory is a regular file: the
        # files routes' answer to the same conflict.
        raise _conflict("destination_exists") from exc
    except ServerFilesUnsettledError as exc:
        await record_refusal()
        raise _conflict("server_unsettled") from exc
    except ServerAssignedError as exc:
        # At rest, but a stop still holds its Worker for the final snapshot,
        # which would publish over the change.
        await record_refusal()
        raise server_assigned() from exc
    except ServerPartlyDeletedError as exc:
        await record_refusal()
        raise _conflict("deletion_incomplete") from exc
    except WorkingSetSeedFailedError as exc:
        # The steps an interrupted restore or plugin change left could not be run.
        raise _service_unavailable("seed_failed") from exc
    except PortRangeExhaustedError as exc:
        # One of those steps: a restored Geyser finds no free Bedrock port.
        raise _service_unavailable("bedrock_port_range_exhausted") from exc
    except ServerBusyError as exc:
        await record_refusal()
        raise _conflict("server_busy") from exc
    except LifecycleLockLostError as exc:
        await record_refusal(Outcome.ERROR)
        raise _service_unavailable("lifecycle_lock_lost") from exc
    except (
        PluginCacheStorageUnavailableError,
        ServerFileStorageUnavailableError,
    ) as exc:
        raise _service_unavailable("storage_unavailable") from exc
    await record_success()
    return ApplyResolutionResponse(
        plan=ResolutionPlanResponse.from_plan(plan),
        installed=[PluginResponse.from_plugin(p) for p in installed],
        failed=failed,
    )


@router.get(
    "/communities/{community_id}/servers/{server_id}/plugins/{plugin_id}/updates",
)
async def check_plugin_update(
    community_id: uuid.UUID,
    server_id: uuid.UUID,
    plugin_id: uuid.UUID,
    _authorized: Annotated[
        object,
        Depends(
            require_permission(
                Permission("plugin:read"),
                resource_type=_SERVER_RESOURCE_TYPE,
                resource_id_param="server_id",
            )
        ),
    ],
    use_case: Annotated[CheckPluginUpdate, Depends(get_check_plugin_update)],
) -> PluginUpdateInfoResponse:
    """Check for a single plugin update (plugin:read)."""

    try:
        result = await use_case(
            community_id=CommunityId(community_id),
            server_id=ServerId(server_id),
            plugin_id=PluginId(plugin_id),
        )
    except ServerNotFoundError as exc:
        raise _not_found() from exc
    except PluginNotFoundError as exc:
        raise _not_found() from exc
    except CatalogUpstreamFailedError as exc:
        raise _bad_gateway("catalog_upstream_failed") from exc
    return PluginUpdateInfoResponse(
        plugin=PluginResponse.from_plugin(result.plugin),
        latest_version=(
            CatalogVersionItem.from_domain(result.latest_version)
            if result.latest_version
            else None
        ),
    )


@router.get(
    "/communities/{community_id}/servers/{server_id}/plugins/{plugin_id}",
)
async def get_plugin(
    community_id: uuid.UUID,
    server_id: uuid.UUID,
    plugin_id: uuid.UUID,
    _authorized: Annotated[
        object,
        Depends(
            require_permission(
                Permission("plugin:read"),
                resource_type=_SERVER_RESOURCE_TYPE,
                resource_id_param="server_id",
            )
        ),
    ],
    use_case: Annotated[GetPlugin, Depends(get_get_plugin)],
) -> PluginResponse:
    """Get a single installed plugin by id (plugin:read)."""

    try:
        plugin = await use_case(
            community_id=CommunityId(community_id),
            server_id=ServerId(server_id),
            plugin_id=PluginId(plugin_id),
        )
    except ServerNotFoundError as exc:
        raise _not_found() from exc
    except PluginNotFoundError as exc:
        raise _not_found() from exc
    return PluginResponse.from_plugin(plugin)


@router.post(
    "/communities/{community_id}/servers/{server_id}/plugins/{plugin_id}/update",
)
async def update_plugin(
    community_id: uuid.UUID,
    server_id: uuid.UUID,
    plugin_id: uuid.UUID,
    body: UpdatePluginRequest,
    authorized: Annotated[
        AuthUser,
        Depends(
            require_permission(
                Permission("plugin:manage"),
                resource_type=_SERVER_RESOURCE_TYPE,
                resource_id_param="server_id",
            )
        ),
    ],
    use_case: Annotated[UpdatePlugin, Depends(get_update_plugin)],
    recorder: Annotated[AuditRecorder, Depends(get_audit_recorder)],
) -> PluginResponse:
    """Execute a plugin update to a specific version (plugin:manage).

    On a Paper server, a jar that needs a newer Java than the server may run on is
    422 ``plugin_java_incompatible``, as on the upload.

    The steps an interrupted backup restore or plugin change left are finished first.
    When they cannot be, the answer is 503 ``seed_failed``, or 503
    ``bedrock_port_range_exhausted`` when a restored Geyser finds no free Bedrock port.
    A plugin that the finished restore does not hold is 404 ``not_found``.
    """

    try:
        plugin = await use_case(
            community_id=CommunityId(community_id),
            server_id=ServerId(server_id),
            plugin_id=PluginId(plugin_id),
            version_id=body.version_id,
        )
    except ServerNotFoundError as exc:
        raise _not_found() from exc
    except PluginNotFoundError as exc:
        raise _not_found() from exc
    except CatalogProjectNotFoundError as exc:
        raise _not_found_catalog() from exc
    except CatalogUpstreamFailedError as exc:
        raise _bad_gateway("catalog_upstream_failed") from exc
    except CatalogChecksumMismatchError as exc:
        raise _bad_gateway("checksum_mismatch") from exc
    except InvalidFilePathError as exc:
        # A catalog file name the upload rule refuses even sanitized keeps its
        # own reason, and a path the store refuses keeps the
        # store's, the update taken back by then.
        raise _unprocessable(exc.reason) from exc
    except FileTooLargeError as exc:
        raise _too_large() from exc
    except PluginJavaIncompatibleError as exc:
        raise java_incompatible(exc) from exc
    except PluginAlreadyExistsError as exc:
        raise _conflict("plugin_already_exists") from exc
    except FileAlreadyExistsError as exc:
        # The server's content directory is a regular file,
        # something that is not the new jar has its new file name,
        # or a folder or a symlink has the file name it keeps:
        # the files routes' answer to the same conflict.
        raise _conflict("destination_exists") from exc
    except ServerFilesUnsettledError as exc:
        await _record_plugin_failure(
            recorder, ops.PLUGIN_UPDATE, authorized, community_id, plugin_id
        )
        raise _conflict("server_unsettled") from exc
    except ServerAssignedError as exc:
        # At rest, but a stop still holds its Worker for the final snapshot,
        # which would publish over the change.
        await _record_plugin_failure(
            recorder, ops.PLUGIN_UPDATE, authorized, community_id, plugin_id
        )
        raise server_assigned() from exc
    except ServerPartlyDeletedError as exc:
        await _record_plugin_failure(
            recorder, ops.PLUGIN_UPDATE, authorized, community_id, plugin_id
        )
        raise _conflict("deletion_incomplete") from exc
    except WorkingSetSeedFailedError as exc:
        # The steps an interrupted restore or plugin change left could not be run.
        raise _service_unavailable("seed_failed") from exc
    except PortRangeExhaustedError as exc:
        # One of those steps: a restored Geyser finds no free Bedrock port.
        raise _service_unavailable("bedrock_port_range_exhausted") from exc
    except ServerBusyError as exc:
        await _record_plugin_failure(
            recorder, ops.PLUGIN_UPDATE, authorized, community_id, plugin_id
        )
        raise _conflict("server_busy") from exc
    except LifecycleLockLostError as exc:
        await _record_plugin_failure(
            recorder,
            ops.PLUGIN_UPDATE,
            authorized,
            community_id,
            plugin_id,
            outcome=Outcome.ERROR,
        )
        raise _service_unavailable("lifecycle_lock_lost") from exc
    except (
        PluginCacheStorageUnavailableError,
        ServerFileStorageUnavailableError,
    ) as exc:
        # Resolving the new jar reaches the cache before the row is updated, so
        # the plugin is still on its old version and a retry starts over.
        # An outage on the working-set write or on the old file's delete
        # after the commit reaches here only once the row is back on its old
        # version, so a retry finishes the update.
        raise _service_unavailable("storage_unavailable") from exc
    await _record_plugin(
        recorder, ops.PLUGIN_UPDATE, authorized, community_id, plugin.id.value
    )
    return PluginResponse.from_plugin(plugin)


@router.get(
    "/communities/{community_id}/servers/{server_id}/plugins/{plugin_id}/dependencies",
)
async def list_plugin_dependencies(
    community_id: uuid.UUID,
    server_id: uuid.UUID,
    plugin_id: uuid.UUID,
    _authorized: Annotated[
        object,
        Depends(
            require_permission(
                Permission("plugin:read"),
                resource_type=_SERVER_RESOURCE_TYPE,
                resource_id_param="server_id",
            )
        ),
    ],
    use_case: Annotated[ListPluginDependencies, Depends(get_list_plugin_dependencies)],
) -> PluginDependenciesResponse:
    """List dependencies for an installed plugin (plugin:read)."""

    try:
        deps = await use_case(
            community_id=CommunityId(community_id),
            server_id=ServerId(server_id),
            plugin_id=PluginId(plugin_id),
        )
    except ServerNotFoundError as exc:
        raise _not_found() from exc
    except PluginNotFoundError as exc:
        raise _not_found() from exc
    except CatalogUpstreamFailedError as exc:
        raise _bad_gateway("catalog_upstream_failed") from exc
    return PluginDependenciesResponse(
        dependencies=[
            PluginDependencyResponse(
                project_id=d.project_id,
                version_id=d.version_id,
                dependency_type=d.dependency_type,
                project_title=d.project_title,
                project_slug=d.project_slug,
                installed=d.installed,
            )
            for d in deps
        ]
    )


@router.delete(
    "/communities/{community_id}/servers/{server_id}/plugins/{plugin_id}",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def remove_plugin(
    community_id: uuid.UUID,
    server_id: uuid.UUID,
    plugin_id: uuid.UUID,
    authorized: Annotated[
        AuthUser,
        Depends(
            require_permission(
                Permission("plugin:manage"),
                resource_type=_SERVER_RESOURCE_TYPE,
                resource_id_param="server_id",
            )
        ),
    ],
    use_case: Annotated[RemovePlugin, Depends(get_remove_plugin)],
    recorder: Annotated[AuditRecorder, Depends(get_audit_recorder)],
) -> None:
    """Remove an installed plugin (plugin:manage).

    The jar is deleted before the plugin's record. A store outage on that delete is read
    back: when the read-back finds the jar gone the removal finishes and the route
    answers ``204``; otherwise it answers ``503`` ``storage_unavailable`` with the
    plugin still listed and its jar in place, or already gone when the delete landed and
    the read-back failed too, so the request is safe to send again.

    The steps an interrupted backup restore or plugin change left are finished first.
    When they cannot be, the answer is 503 ``seed_failed``, or 503
    ``bedrock_port_range_exhausted`` when a restored Geyser finds no free Bedrock port.
    A plugin that the finished restore does not hold is 404 ``not_found``.
    """

    try:
        await use_case(
            community_id=CommunityId(community_id),
            server_id=ServerId(server_id),
            plugin_id=PluginId(plugin_id),
        )
    except ServerNotFoundError as exc:
        raise _not_found() from exc
    except PluginNotFoundError as exc:
        raise _not_found() from exc
    except ServerFilesUnsettledError as exc:
        await _record_plugin_failure(
            recorder, ops.PLUGIN_REMOVE, authorized, community_id, plugin_id
        )
        raise _conflict("server_unsettled") from exc
    except ServerAssignedError as exc:
        # At rest, but a stop still holds its Worker for the final snapshot,
        # which would publish over the change.
        await _record_plugin_failure(
            recorder, ops.PLUGIN_REMOVE, authorized, community_id, plugin_id
        )
        raise server_assigned() from exc
    except ServerPartlyDeletedError as exc:
        await _record_plugin_failure(
            recorder, ops.PLUGIN_REMOVE, authorized, community_id, plugin_id
        )
        raise _conflict("deletion_incomplete") from exc
    except WorkingSetSeedFailedError as exc:
        # The steps an interrupted restore or plugin change left could not be run.
        raise _service_unavailable("seed_failed") from exc
    except PortRangeExhaustedError as exc:
        # One of those steps: a restored Geyser finds no free Bedrock port.
        raise _service_unavailable("bedrock_port_range_exhausted") from exc
    except ServerBusyError as exc:
        await _record_plugin_failure(
            recorder, ops.PLUGIN_REMOVE, authorized, community_id, plugin_id
        )
        raise _conflict("server_busy") from exc
    except LifecycleLockLostError as exc:
        await _record_plugin_failure(
            recorder,
            ops.PLUGIN_REMOVE,
            authorized,
            community_id,
            plugin_id,
            outcome=Outcome.ERROR,
        )
        raise _service_unavailable("lifecycle_lock_lost") from exc
    except ServerFileStorageUnavailableError as exc:
        raise _service_unavailable("storage_unavailable") from exc
    await _record_plugin(
        recorder, ops.PLUGIN_REMOVE, authorized, community_id, plugin_id
    )


@router.post(
    "/communities/{community_id}/servers/{server_id}/plugins/{plugin_id}/enable",
)
async def enable_plugin(
    community_id: uuid.UUID,
    server_id: uuid.UUID,
    plugin_id: uuid.UUID,
    authorized: Annotated[
        AuthUser,
        Depends(
            require_permission(
                Permission("plugin:manage"),
                resource_type=_SERVER_RESOURCE_TYPE,
                resource_id_param="server_id",
            )
        ),
    ],
    use_case: Annotated[TogglePlugin, Depends(get_toggle_plugin)],
    recorder: Annotated[AuditRecorder, Depends(get_audit_recorder)],
) -> PluginResponse:
    """Enable a disabled plugin (plugin:manage).

    The new state is committed before the working set is reconciled, and taken back when
    that step fails, so the plugin list stays as it was, unless a store outage struck
    after the step landed: then the state stands and the route answers as on success. A
    store outage otherwise answers ``503`` ``storage_unavailable``, and the request is
    safe to send again, unless it struck the check of the name the jar goes to: the name
    is checked again, and an entry it refuses as in the way is a ``409``
    ``destination_exists``. A path the store or the member-name rule refuses is a 422
    that names it, such as ``name_too_long``. When that step needs the plugin's jar --
    the working-set file is gone -- and the jar is missing from the content-addressed
    cache too, the route answers ``409`` ``plugin_jar_missing`` over the committed
    state: the plugin list shows it, the working set holds no file for the plugin, and
    repeating the request is a no-op. Removing the plugin and installing it again
    restores its jar.

    Enabling Geyser allocates the server's Bedrock port when the
    deployment's Bedrock gate is on, as an install does. With none free the answer is
    503 ``bedrock_port_range_exhausted``, or 409 ``bedrock_port_taken`` for a concurrent
    allocation, and nothing is changed.

    The steps an interrupted backup restore or plugin change left are finished first.
    When they cannot be, the answer is 503 ``seed_failed``, or 503
    ``bedrock_port_range_exhausted`` when a restored Geyser finds no free Bedrock port.
    A plugin that the finished restore does not hold is 404 ``not_found``.
    """

    try:
        plugin = await use_case(
            community_id=CommunityId(community_id),
            server_id=ServerId(server_id),
            plugin_id=PluginId(plugin_id),
            enable=True,
        )
    except ServerNotFoundError as exc:
        raise _not_found() from exc
    except PluginNotFoundError as exc:
        raise _not_found() from exc
    except InvalidFilePathError as exc:
        raise _unprocessable(exc.reason) from exc
    except PluginAlreadyExistsError as exc:
        raise _conflict("plugin_already_exists") from exc
    except FileAlreadyExistsError as exc:
        # The server's content directory is a regular file, or a
        # directory, a file or a symlink has the
        # name the jar moves to: the files routes' answer to the same conflict.
        raise _conflict("destination_exists") from exc
    except ServerFilesUnsettledError as exc:
        await _record_plugin_failure(
            recorder, ops.PLUGIN_ENABLE, authorized, community_id, plugin_id
        )
        raise _conflict("server_unsettled") from exc
    except ServerAssignedError as exc:
        # At rest, but a stop still holds its Worker for the final snapshot,
        # which would publish over the change.
        await _record_plugin_failure(
            recorder, ops.PLUGIN_ENABLE, authorized, community_id, plugin_id
        )
        raise server_assigned() from exc
    except ServerPartlyDeletedError as exc:
        await _record_plugin_failure(
            recorder, ops.PLUGIN_ENABLE, authorized, community_id, plugin_id
        )
        raise _conflict("deletion_incomplete") from exc
    except WorkingSetSeedFailedError as exc:
        # The steps an interrupted restore or plugin change left could not be run.
        raise _service_unavailable("seed_failed") from exc
    except PortRangeExhaustedError as exc:
        # The Geyser finds no free Bedrock port, or one of those steps does for a
        # restored one.
        raise _service_unavailable("bedrock_port_range_exhausted") from exc
    except PortAlreadyTakenError as exc:
        # As for an install: a concurrent allocation took the port first.
        raise _conflict("bedrock_port_taken") from exc
    except ServerBusyError as exc:
        await _record_plugin_failure(
            recorder, ops.PLUGIN_ENABLE, authorized, community_id, plugin_id
        )
        raise _conflict("server_busy") from exc
    except LifecycleLockLostError as exc:
        await _record_plugin_failure(
            recorder,
            ops.PLUGIN_ENABLE,
            authorized,
            community_id,
            plugin_id,
            outcome=Outcome.ERROR,
        )
        raise _service_unavailable("lifecycle_lock_lost") from exc
    except PluginCacheBlobNotFoundError as exc:
        # The change is committed before the miss: audit it as the
        # success path does, since it stands. The audit row has no detail column
        # to mark the unreconciled working set; the 409 tells the caller.
        await _record_plugin(
            recorder, ops.PLUGIN_ENABLE, authorized, community_id, plugin_id
        )
        raise _jar_missing() from exc
    except (
        PluginCacheStorageUnavailableError,
        ServerFileStorageUnavailableError,
    ) as exc:
        # The reconcile reads the cache and changes the working set inside
        # the step that takes the state back.
        raise _service_unavailable("storage_unavailable") from exc
    await _record_plugin(
        recorder, ops.PLUGIN_ENABLE, authorized, community_id, plugin_id
    )
    return PluginResponse.from_plugin(plugin)


@router.post(
    "/communities/{community_id}/servers/{server_id}/plugins/{plugin_id}/disable",
)
async def disable_plugin(
    community_id: uuid.UUID,
    server_id: uuid.UUID,
    plugin_id: uuid.UUID,
    authorized: Annotated[
        AuthUser,
        Depends(
            require_permission(
                Permission("plugin:manage"),
                resource_type=_SERVER_RESOURCE_TYPE,
                resource_id_param="server_id",
            )
        ),
    ],
    use_case: Annotated[TogglePlugin, Depends(get_toggle_plugin)],
    recorder: Annotated[AuditRecorder, Depends(get_audit_recorder)],
) -> PluginResponse:
    """Disable an enabled plugin (plugin:manage).

    The new state is committed before the working set is reconciled, and taken back when
    that step fails, so the plugin list stays as it was, unless a store outage struck
    after the step landed: then the state stands and the route answers as on success. A
    store outage otherwise answers ``503`` ``storage_unavailable``, and the request is
    safe to send again, unless it struck the check of the name the jar goes to: the name
    is checked again, and an entry it refuses as in the way is a ``409``
    ``destination_exists``. A path the store or the member-name rule refuses is a 422
    that names it, such as ``name_too_long``. When that step needs the plugin's jar --
    the working-set file is gone -- and the jar is missing from the content-addressed
    cache too, the route answers ``409`` ``plugin_jar_missing`` over the committed
    state: the plugin list shows it, the working set holds no file for the plugin, and
    repeating the request is a no-op. Removing the plugin and installing it again
    restores its jar.

    The steps an interrupted backup restore or plugin change left are finished first.
    When they cannot be, the answer is 503 ``seed_failed``, or 503
    ``bedrock_port_range_exhausted`` when a restored Geyser finds no free Bedrock port.
    A plugin that the finished restore does not hold is 404 ``not_found``.
    """

    try:
        plugin = await use_case(
            community_id=CommunityId(community_id),
            server_id=ServerId(server_id),
            plugin_id=PluginId(plugin_id),
            enable=False,
        )
    except ServerNotFoundError as exc:
        raise _not_found() from exc
    except PluginNotFoundError as exc:
        raise _not_found() from exc
    except InvalidFilePathError as exc:
        raise _unprocessable(exc.reason) from exc
    except PluginAlreadyExistsError as exc:
        raise _conflict("plugin_already_exists") from exc
    except FileAlreadyExistsError as exc:
        # The server's content directory is a regular file, or a
        # directory, a file or a symlink has the
        # name the jar moves to: the files routes' answer to the same conflict.
        raise _conflict("destination_exists") from exc
    except ServerFilesUnsettledError as exc:
        await _record_plugin_failure(
            recorder, ops.PLUGIN_DISABLE, authorized, community_id, plugin_id
        )
        raise _conflict("server_unsettled") from exc
    except ServerAssignedError as exc:
        # At rest, but a stop still holds its Worker for the final snapshot,
        # which would publish over the change.
        await _record_plugin_failure(
            recorder, ops.PLUGIN_DISABLE, authorized, community_id, plugin_id
        )
        raise server_assigned() from exc
    except ServerPartlyDeletedError as exc:
        await _record_plugin_failure(
            recorder, ops.PLUGIN_DISABLE, authorized, community_id, plugin_id
        )
        raise _conflict("deletion_incomplete") from exc
    except WorkingSetSeedFailedError as exc:
        # The steps an interrupted restore or plugin change left could not be run.
        raise _service_unavailable("seed_failed") from exc
    except PortRangeExhaustedError as exc:
        # One of those steps: a restored Geyser finds no free Bedrock port.
        raise _service_unavailable("bedrock_port_range_exhausted") from exc
    except ServerBusyError as exc:
        await _record_plugin_failure(
            recorder, ops.PLUGIN_DISABLE, authorized, community_id, plugin_id
        )
        raise _conflict("server_busy") from exc
    except LifecycleLockLostError as exc:
        await _record_plugin_failure(
            recorder,
            ops.PLUGIN_DISABLE,
            authorized,
            community_id,
            plugin_id,
            outcome=Outcome.ERROR,
        )
        raise _service_unavailable("lifecycle_lock_lost") from exc
    except PluginCacheBlobNotFoundError as exc:
        # The change is committed before the miss: audit it as the
        # success path does, since it stands. The audit row has no detail column
        # to mark the unreconciled working set; the 409 tells the caller.
        await _record_plugin(
            recorder, ops.PLUGIN_DISABLE, authorized, community_id, plugin_id
        )
        raise _jar_missing() from exc
    except (
        PluginCacheStorageUnavailableError,
        ServerFileStorageUnavailableError,
    ) as exc:
        # As on enable.
        raise _service_unavailable("storage_unavailable") from exc
    await _record_plugin(
        recorder, ops.PLUGIN_DISABLE, authorized, community_id, plugin_id
    )
    return PluginResponse.from_plugin(plugin)


@router.post(
    "/communities/{community_id}/servers/{server_id}/plugins/{plugin_id}/side",
)
async def set_plugin_side(
    community_id: uuid.UUID,
    server_id: uuid.UUID,
    plugin_id: uuid.UUID,
    body: SetPluginSideRequest,
    authorized: Annotated[
        AuthUser,
        Depends(
            require_permission(
                Permission("plugin:manage"),
                resource_type=_SERVER_RESOURCE_TYPE,
                resource_id_param="server_id",
            )
        ),
    ],
    use_case: Annotated[SetPluginSide, Depends(get_set_plugin_side)],
    recorder: Annotated[AuditRecorder, Depends(get_audit_recorder)],
) -> PluginResponse:
    """Override an installed plugin's side (plugin:manage).

    Changing the side re-materializes the working set: a jar made client-only is removed
    from it, and a server-relevant jar is materialized from the content-addressed cache.
    At-rest gated (409 ``server_unsettled``).

    The new side is committed before the working set is reconciled, and taken back when
    that step fails, so the plugin list stays as it was, unless a store outage struck
    after the step landed: then the side stands and the route answers as on success. A
    store outage otherwise answers ``503`` ``storage_unavailable``, and the request is
    safe to send again, unless it struck the check of the name the jar goes to: the name
    is checked again, and an entry it refuses as in the way is a ``409``
    ``destination_exists``. A path the store or the member-name rule refuses is a 422
    that names it, such as ``name_too_long``. When the jar to materialize is missing
    from the cache, the route answers ``409`` ``plugin_jar_missing`` over the committed
    side: the plugin list shows it, the working set holds no file for the plugin, and
    repeating the request is a no-op. Removing the plugin and installing it again
    restores its jar.

    A side that makes the server load Geyser allocates the server's Bedrock port when
    the deployment's Bedrock gate is on, as an install does. With none free the answer
    is 503 ``bedrock_port_range_exhausted``, or 409 ``bedrock_port_taken`` for a
    concurrent allocation, and nothing is changed.

    The steps an interrupted backup restore or plugin change left are finished first.
    When they cannot be, the answer is 503 ``seed_failed``, or 503
    ``bedrock_port_range_exhausted`` when a restored Geyser finds no free Bedrock port.
    A plugin that the finished restore does not hold is 404 ``not_found``.
    """

    try:
        plugin = await use_case(
            community_id=CommunityId(community_id),
            server_id=ServerId(server_id),
            plugin_id=PluginId(plugin_id),
            side=body.side,
        )
    except ServerNotFoundError as exc:
        raise _not_found() from exc
    except PluginNotFoundError as exc:
        raise _not_found() from exc
    except InvalidPluginSideError as exc:
        raise _unprocessable("invalid_side") from exc
    except InvalidFilePathError as exc:
        raise _unprocessable(exc.reason) from exc
    except PluginAlreadyExistsError as exc:
        raise _conflict("plugin_already_exists") from exc
    except FileAlreadyExistsError as exc:
        # The server's content directory is a regular file, or
        # something that is not the jar has the name it is written to:
        # the files routes' answer to the same conflict.
        raise _conflict("destination_exists") from exc
    except ServerFilesUnsettledError as exc:
        await _record_plugin_failure(
            recorder, ops.PLUGIN_SET_SIDE, authorized, community_id, plugin_id
        )
        raise _conflict("server_unsettled") from exc
    except ServerAssignedError as exc:
        # At rest, but a stop still holds its Worker for the final snapshot,
        # which would publish over the change.
        await _record_plugin_failure(
            recorder, ops.PLUGIN_SET_SIDE, authorized, community_id, plugin_id
        )
        raise server_assigned() from exc
    except ServerPartlyDeletedError as exc:
        await _record_plugin_failure(
            recorder, ops.PLUGIN_SET_SIDE, authorized, community_id, plugin_id
        )
        raise _conflict("deletion_incomplete") from exc
    except WorkingSetSeedFailedError as exc:
        # The steps an interrupted restore or plugin change left could not be run.
        raise _service_unavailable("seed_failed") from exc
    except PortRangeExhaustedError as exc:
        # The Geyser finds no free Bedrock port, or one of those steps does for a
        # restored one.
        raise _service_unavailable("bedrock_port_range_exhausted") from exc
    except PortAlreadyTakenError as exc:
        # As for an install: a concurrent allocation took the port first.
        raise _conflict("bedrock_port_taken") from exc
    except ServerBusyError as exc:
        await _record_plugin_failure(
            recorder, ops.PLUGIN_SET_SIDE, authorized, community_id, plugin_id
        )
        raise _conflict("server_busy") from exc
    except LifecycleLockLostError as exc:
        await _record_plugin_failure(
            recorder,
            ops.PLUGIN_SET_SIDE,
            authorized,
            community_id,
            plugin_id,
            outcome=Outcome.ERROR,
        )
        raise _service_unavailable("lifecycle_lock_lost") from exc
    except PluginCacheBlobNotFoundError as exc:
        # The change is committed before the miss: audit it as the
        # success path does, since it stands. The audit row has no detail column
        # to mark the unreconciled working set; the 409 tells the caller.
        await _record_plugin(
            recorder, ops.PLUGIN_SET_SIDE, authorized, community_id, plugin_id
        )
        raise _jar_missing() from exc
    except (
        PluginCacheStorageUnavailableError,
        ServerFileStorageUnavailableError,
    ) as exc:
        # As on enable.
        raise _service_unavailable("storage_unavailable") from exc
    await _record_plugin(
        recorder, ops.PLUGIN_SET_SIDE, authorized, community_id, plugin_id
    )
    return PluginResponse.from_plugin(plugin)


@router.get("/communities/{community_id}/servers/{server_id}/client-mods")
async def list_client_mods(
    community_id: uuid.UUID,
    server_id: uuid.UUID,
    _authorized: Annotated[
        object,
        Depends(
            require_permission(
                Permission("plugin:read"),
                resource_type=_SERVER_RESOURCE_TYPE,
                resource_id_param="server_id",
            )
        ),
    ],
    use_case: Annotated[ListClientMods, Depends(get_list_client_mods)],
) -> ClientModsResponse:
    """List a server's enabled client-relevant plugins (plugin:read)."""

    try:
        plugins = await use_case(
            community_id=CommunityId(community_id),
            server_id=ServerId(server_id),
        )
    except ServerNotFoundError as exc:
        raise _not_found() from exc
    except UnsupportedPluginServerTypeError as exc:
        raise _unprocessable("unsupported_server_type") from exc
    return ClientModsResponse(plugins=[PluginResponse.from_plugin(p) for p in plugins])


# Named once because two decorators register it: Starlette does not synthesize
# HEAD from a GET route, so the probe has to be declared. Both
# registrations point at the same endpoint function, so the gate, the headers and
# the error mapping cannot drift apart between the two methods.
_CLIENT_MODS_DOWNLOAD_PATH = (
    "/communities/{community_id}/servers/{server_id}/client-mods/download"
)


@router.get(
    _CLIENT_MODS_DOWNLOAD_PATH,
    response_class=StreamingResponse,
    responses={status.HTTP_200_OK: binary_openapi_response("application/zip")},
)
@router.head(
    _CLIENT_MODS_DOWNLOAD_PATH,
    response_class=StreamingResponse,
    responses={status.HTTP_200_OK: binary_openapi_response("application/zip")},
)
async def download_client_modpack(
    request: Request,
    community_id: uuid.UUID,
    server_id: uuid.UUID,
    _authorized: Annotated[
        object,
        Depends(
            require_permission(
                Permission("plugin:read"),
                resource_type=_SERVER_RESOURCE_TYPE,
                resource_id_param="server_id",
            )
        ),
    ],
    use_case: Annotated[DownloadClientModpack, Depends(get_download_client_modpack)],
) -> StreamingResponse:
    """Download a server's client mods as a zip (plugin:read).

    **Probe**: a ``HEAD`` answers with the ``GET``'s status and headers and no body, so
    a client learns the modpack is available under the same ``plugin:read`` gate without
    building it. The zip is assembled on the fly from a variable jar set, so its size is
    not known ahead of the stream: neither the ``GET`` nor the probe declares a
    ``Content-Length``, and the probe learns existence rather than size.

    Jars the modpack needs that are missing from the content-addressed cache answer
    ``409`` ``plugin_jar_missing``, whose ``plugins`` member holds the ``id`` and
    ``display_name`` of each plugin whose jar is missing, and a cache outage ``503``
    ``storage_unavailable`` -- both before the headers: the ``GET`` looks for every
    jar first. Nothing changes either way; removing the plugin and installing it again
    restores its jar. The probe looks for no jar, so it answers neither.

    While the server owes the steps of a restore or a plugin change, its plugin rows
    can still name the mods from before it: the ``GET`` and the probe answer ``503``
    ``seed_failed``. A start of the server, or a repeat of the restore, runs them.

    A jar that goes missing or unreachable later is met with the body flowing: the
    connection closes before the zip's final chunk, so the client sees an
    incomplete transfer rather than a complete ``mods.zip``.
    """

    try:
        stream = await use_case(
            community_id=CommunityId(community_id),
            server_id=ServerId(server_id),
        )
    except ServerNotFoundError as exc:
        raise _not_found() from exc
    except UnsupportedPluginServerTypeError as exc:
        raise _unprocessable("unsupported_server_type") from exc
    except WorkingSetSeedFailedError as exc:
        # The rows wait for the steps of a restore or a plugin change.
        raise _service_unavailable("seed_failed") from exc
    if request.method != "HEAD":
        # Begin the zip while a status can still be chosen: every jar is looked for,
        # and the first is opened, on the stream's first iteration. An outage on a
        # later jar aborts the download — the status is committed by then.
        try:
            stream = await started(stream)
        except PluginJarsMissingError as exc:
            raise _jars_missing(exc) from exc
        except PluginCacheStorageUnavailableError as exc:
            raise _service_unavailable("storage_unavailable") from exc
    if request.method == "HEAD":
        # Returning before the stream is iterated is what the probe is for:
        # the generator above is obtained to decide the status but never
        # opened, so no jar is pulled from the content-addressed cache for a caller
        # that asked for no bytes. No audit record is skipped here because the
        # ``GET`` records none either — the client-modpack download is unaudited.
        return head_response(
            media_type="application/zip", headers=_client_modpack_headers()
        )
    # Closes the stream — and the cache blob it has open — on every way out,
    # a client that disconnects mid-download included.
    return ClosingStreamingResponse(
        stream,
        media_type="application/zip",
        headers=_client_modpack_headers(),
    )


def _client_modpack_headers() -> dict[str, str]:
    """The client-modpack download's headers, shared by the GET and its HEAD probe.

    One source for both, so a probe cannot answer with a different header set than
    the download it is probing.
    """

    return {
        "Content-Disposition": 'attachment; filename="mods.zip"',
        # A per-server body declares no-store regardless of credential.
        # This route is Bearer-only, so RFC 9111 Section 3.5 already bars
        # a conforming shared cache — no-store guards the residue: a cache that
        # ignores Section 3.5, or a credential carried outside ``Authorization``
        # (the grant/cookie transports ``require_download_access`` routes accept, not
        # this one).
        "Cache-Control": "no-store",
    }


_CLIENT_MODS_MRPACK_PATH = (
    "/communities/{community_id}/servers/{server_id}/client-mods/mrpack"
)


@router.get(
    _CLIENT_MODS_MRPACK_PATH,
    response_class=StreamingResponse,
    responses={status.HTTP_200_OK: binary_openapi_response(MRPACK_MEDIA_TYPE)},
)
@router.head(
    _CLIENT_MODS_MRPACK_PATH,
    response_class=StreamingResponse,
    responses={status.HTTP_200_OK: binary_openapi_response(MRPACK_MEDIA_TYPE)},
)
async def download_client_mrpack(
    request: Request,
    community_id: uuid.UUID,
    server_id: uuid.UUID,
    _authorized: Annotated[
        object,
        Depends(
            require_permission(
                Permission("plugin:read"),
                resource_type=_SERVER_RESOURCE_TYPE,
                resource_id_param="server_id",
            )
        ),
    ],
    use_case: Annotated[DownloadClientMrpack, Depends(get_download_client_mrpack)],
) -> StreamingResponse:
    """Download a server's client mods as a Modrinth modpack (plugin:read).

    The mods of ``mods.zip``, as ``<server name>.mrpack``: an index naming the
    Minecraft version and the loader build a start resolves, which lists each
    jar Modrinth hosts for the launcher to download, and embeds the others. A
    Paper, NeoForge or vanilla server is ``422`` ``unsupported_server_type``.

    The ``GET`` begins the pack before the headers, as the ``mods.zip`` download
    does, so these answer a status and no pack: ``502``
    ``catalog_upstream_failed`` when the Modrinth lookup fails, ``503``
    ``catalog_unavailable`` when the loader version cannot be resolved, ``409``
    ``plugin_jar_missing`` when the cache lacks an embedded jar, with the
    ``plugins`` of the ``mods.zip`` download's, and ``503``
    ``storage_unavailable`` when it is down. An embedded jar that goes missing or
    unreachable later closes the connection before the pack's final chunk.

    While the server owes the steps of a restore or a plugin change, the ``GET`` and
    the probe answer ``503`` ``seed_failed``, as for ``mods.zip``.

    **Probe**: a ``HEAD`` answers with the ``GET``'s headers and no body. It
    resolves no loader, looks nothing up and opens no jar. Neither declares a
    ``Content-Length``, and neither is audited, as for ``mods.zip``.
    """

    try:
        pack = await use_case(
            community_id=CommunityId(community_id),
            server_id=ServerId(server_id),
        )
    except ServerNotFoundError as exc:
        raise _not_found() from exc
    except UnsupportedPluginServerTypeError as exc:
        raise _unprocessable("unsupported_server_type") from exc
    except WorkingSetSeedFailedError as exc:
        # As for ``mods.zip``.
        raise _service_unavailable("seed_failed") from exc
    headers = {
        "Content-Disposition": content_disposition(f"{pack.server_name}.mrpack"),
        # As for ``mods.zip``.
        "Cache-Control": "no-store",
    }
    if request.method == "HEAD":
        # The pack's stream is never begun.
        return head_response(media_type=MRPACK_MEDIA_TYPE, headers=headers)
    try:
        stream = await started(pack.stream)
    except CatalogUpstreamFailedError as exc:
        raise _bad_gateway("catalog_upstream_failed") from exc
    except CatalogUnavailableError as exc:
        raise _service_unavailable("catalog_unavailable") from exc
    except PluginJarsMissingError as exc:
        raise _jars_missing(exc) from exc
    except PluginCacheStorageUnavailableError as exc:
        raise _service_unavailable("storage_unavailable") from exc
    return ClosingStreamingResponse(
        stream, media_type=MRPACK_MEDIA_TYPE, headers=headers
    )


async def _record_plugin(
    recorder: AuditRecorder,
    operation: str,
    authorized: AuthUser,
    community_id: uuid.UUID,
    target_id: uuid.UUID,
    target_type: str = ops.TARGET_PLUGIN,
) -> None:
    await recorder.record(
        AuditEvent(
            operation=operation,
            outcome=Outcome.SUCCESS,
            actor_id=authorized.user_id.value,
            community_id=community_id,
            target_type=target_type,
            target_id=target_id,
        )
    )


async def _record_plugin_failure(
    recorder: AuditRecorder,
    operation: str,
    authorized: AuthUser,
    community_id: uuid.UUID,
    target_id: uuid.UUID,
    target_type: str = ops.TARGET_PLUGIN,
    *,
    outcome: Outcome = Outcome.DENIED,
) -> None:
    # A refusal (server unsettled or busy) is DENIED; a lifecycle lock lost
    # before the write it guards is an ERROR.
    await recorder.record(
        AuditEvent(
            operation=operation,
            outcome=outcome,
            actor_id=authorized.user_id.value,
            community_id=community_id,
            target_type=target_type,
            target_id=target_id,
        )
    )


def _unprocessable(reason: str) -> ProblemException:
    return problem(status.HTTP_422_UNPROCESSABLE_CONTENT, reason)


def java_incompatible(exc: PluginJavaIncompatibleError) -> ProblemException:
    """The 422 for a jar that needs a newer Java than the server may run on."""

    return problem(
        status.HTTP_422_UNPROCESSABLE_CONTENT,
        "plugin_java_incompatible",
        extensions={
            "required_java": exc.required_java,
            "server_java": exc.server_java,
        },
    )


def _too_large() -> ProblemException:
    return problem(status.HTTP_413_CONTENT_TOO_LARGE, "file_too_large")


def _service_unavailable(reason: str) -> ProblemException:
    return problem(status.HTTP_503_SERVICE_UNAVAILABLE, reason)


def _conflict(reason: str) -> ProblemException:
    return problem(status.HTTP_409_CONFLICT, reason)


def _jar_missing() -> ProblemException:
    """A plugin row whose jar is missing from the content-addressed cache.

    Stored state that is not what the platform expects, so the same 409 posture as
    ``server_properties_missing`` -- not a 404, which would deny a plugin that
    exists and whose enable / disable / side change may already be committed, and
    not a 503, since repeating the request cannot bring the jar back.
    """

    return _conflict("plugin_jar_missing")


def _jars_missing(exc: PluginJarsMissingError) -> ProblemException:
    """:func:`_jar_missing` for a client-modpack download, which names no plugin in
    its request: ``plugins`` names each one whose jar is missing."""

    return problem(
        status.HTTP_409_CONFLICT,
        "plugin_jar_missing",
        extensions={
            "plugins": [
                {"id": str(plugin.id.value), "display_name": plugin.display_name}
                for plugin in exc.plugins
            ]
        },
    )


def _not_found() -> ProblemException:
    return problem(status.HTTP_404_NOT_FOUND, "not_found")


def _not_found_catalog() -> ProblemException:
    return problem(status.HTTP_404_NOT_FOUND, "catalog_project_not_found")


def _bad_gateway(reason: str) -> ProblemException:
    return problem(status.HTTP_502_BAD_GATEWAY, reason)

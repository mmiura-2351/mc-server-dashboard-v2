import { useQuery } from "@tanstack/react-query";
import { useEffect, useRef, useState } from "react";
import {
  ApiError,
  api,
  isUploadAbortError,
  postFormWithProgress,
  type UploadProgress as UploadProgressCallback,
} from "../api/client.ts";
import { MAX_NAME_LENGTH, nameFits, serverNameBlank } from "../api/limits.ts";
import { apiPath } from "../api/path.ts";
import type { components } from "../api/schema.ts";
import { ActionButton } from "../components/ActionControl.tsx";
import { FieldError, fieldErrorProps } from "../components/FieldError.tsx";
import { FilePicker } from "../components/FilePicker.tsx";
import { QueryStatus } from "../components/QueryStatus.tsx";
import { useToast } from "../components/Toast.tsx";
import { UploadProgressList } from "../components/UploadProgress.tsx";
import { startUpload } from "../components/useUploadProgress.ts";
import { t } from "../i18n/index.ts";
import { useOnForbidden } from "../permissions/useOnForbidden.ts";
import { classifyQueryResult } from "../queryState.ts";
import { MemoryLimitField, useMemoryLimit } from "./CreateMemoryLimitField.tsx";
import { loaderName } from "./modpackLoader.ts";
import {
  incompleteServerId,
  serverModpackErrorPresentation,
  surfaceFieldValidationError,
} from "./serverCreateErrorPresentation.ts";
import { watchBody } from "./unanswered.ts";
import { useCreateOutcome } from "./useCreateOutcome.ts";

// The Modpack tab of the server create wizard (WEBUI_SPEC.md 6.3): create a
// server from a Modrinth modpack, picked from a search of Modrinth (`POST
// …/servers/modpack/catalog`) or uploaded as a `.mrpack` (`POST
// …/servers/modpack`, multipart). The server takes the pack's type and version,
// so the form asks only for a name, a memory limit and the EULA.
//
// A creation is one request that runs until every file of the pack is
// downloaded and written, minutes for a large pack, so a proxy can give up on
// it first. The API still finishes it, so a request with no answer says the
// server may still appear, and an upload cut short says it stopped
// (serverModpackErrorPresentation).

type CatalogSearchResultResponse =
  components["schemas"]["CatalogSearchResultResponse"];
type CatalogVersionResponse = components["schemas"]["CatalogVersionResponse"];
type ModpackCatalogCreateRequest =
  components["schemas"]["ModpackCatalogCreateRequest"];
type ModpackServerResponse = components["schemas"]["ModpackServerResponse"];

// The Modrinth loaders a pack can make a server of. The API's
// LOADER_SERVER_TYPES (servers/application/mrpack.py) maps a pack's Fabric and
// Forge loaders to the `fabric` and `forge` server types and refuses any other
// with 422 `unsupported_modpack_loader`.
const SUPPORTED_LOADERS: ReadonlySet<string> = new Set(["fabric", "forge"]);

// A version can be picked when one of its loaders is one a pack can make a
// server of. A version may list another loader beside it, as a Fabric pack
// lists Quilt, which loads Fabric mods; the pack's own index decides, and the
// API refuses a pack it cannot make a server of.
function versionPickable(version: CatalogVersionResponse): boolean {
  return version.loaders.some((loader) => SUPPORTED_LOADERS.has(loader));
}

// The search route refuses a longer `q` with a 422.
const MAX_QUERY_LENGTH = 256;

type Source = "search" | "upload";

// The pack to create from, once one is chosen.
type Pick =
  | { source: "search"; projectId: string; versionId: string }
  | { source: "upload"; file: File };

export function ModpackForm({ communityId }: { communityId: string }) {
  const { openServer, fieldError } = useCreateOutcome(communityId);
  const { showToast } = useToast();
  const onForbidden = useOnForbidden();
  const [source, setSource] = useState<Source>("search");
  const [searchInput, setSearchInput] = useState("");
  const [projectId, setProjectId] = useState<string | null>(null);
  const [versionId, setVersionId] = useState<string | null>(null);
  const [file, setFile] = useState<File | null>(null);
  const [name, setName] = useState("");
  const memoryLimit = useMemoryLimit();
  const [acceptEula, setAcceptEula] = useState(false);
  const [submitting, setSubmitting] = useState(false);
  const [nameError, setNameError] = useState<string | undefined>();
  const nameOk = nameFits(name);

  // A search result goes as soon as it is picked, and Back to search as soon as
  // it is pressed. What shows the search or the pack's versions takes the focus
  // from them, and stays.
  const packRef = useRef<HTMLFieldSetElement>(null);
  const showProject = (next: string | null) => {
    packRef.current?.focus();
    setProjectId(next);
  };

  const pick: Pick | null =
    source === "search"
      ? projectId !== null && versionId !== null
        ? { source, projectId, versionId }
        : null
      : file !== null
        ? { source, file }
        : null;

  function send(
    chosen: Pick,
    onProgress: UploadProgressCallback,
    signal: AbortSignal | undefined,
  ): Promise<ModpackServerResponse> {
    const memoryLimitMb =
      memoryLimit.value.trim() === "" ? null : Number(memoryLimit.value);
    if (chosen.source === "search") {
      const body: ModpackCatalogCreateRequest = {
        name,
        project_id: chosen.projectId,
        version_id: chosen.versionId,
        accept_eula: acceptEula,
        memory_limit_mb: memoryLimitMb,
      };
      return api.post(
        apiPath("/api/communities/{community_id}/servers/modpack/catalog", {
          community_id: communityId,
        }),
        { body: JSON.stringify(body) },
      );
    }
    const form = new FormData();
    form.append("file", chosen.file);
    form.append("name", name);
    form.append("accept_eula", String(acceptEula));
    if (memoryLimitMb !== null) {
      form.append("memory_limit_mb", String(memoryLimitMb));
    }
    return postFormWithProgress(
      apiPath("/api/communities/{community_id}/servers/modpack", {
        community_id: communityId,
      }),
      form,
      onProgress,
      signal,
    );
  }

  async function onCreate() {
    if (pick === null) {
      return;
    }
    setSubmitting(true);
    setNameError(undefined);
    const packBody = watchBody(pick.source === "upload" ? pick.file.size : 0);
    const upload =
      pick.source === "upload"
        ? startUpload(pick.file.name, pick.file.size)
        : undefined;
    try {
      const created = await send(
        pick,
        packBody.watch((sent, size) => upload?.onProgress(sent, size)),
        upload?.signal,
      ).finally(() => upload?.end());
      showToast(
        t("serverCreate.modpack.created", {
          mods: created.modpack.mods,
          clientOnly: created.modpack.client_only,
          loader: loaderName(created.modpack.loader),
          loaderVersion: created.modpack.loader_version,
        }),
        "success",
      );
      openServer(created.server.id);
    } catch (err) {
      const showNameError = fieldError(setNameError);
      if (isUploadAbortError(err)) {
        setSubmitting(false);
        return;
      }
      if (onForbidden(err)) {
        setSubmitting(false);
        return;
      }
      if (!surfaceFieldValidationError(err, showNameError)) {
        const problem = err instanceof ApiError ? err : undefined;
        const { target, key, params } = serverModpackErrorPresentation(
          problem?.status,
          problem?.reason,
          problem?.body,
          // The catalog door's body is a few bytes of JSON, so it counts as sent.
          pick.source === "search" || packBody.sent,
        );
        if (target === "name") {
          showNameError(t(key, params));
        } else {
          showToast(t(key, params), "error");
        }
      }
      const created = incompleteServerId(err);
      if (created !== undefined) {
        openServer(created);
        return;
      }
      setSubmitting(false);
    }
  }

  return (
    <div className="card">
      <h2>{t("serverCreate.modpack.heading")}</h2>
      <p>{t("serverCreate.modpack.lead")}</p>
      <ul>
        <li>{t("serverCreate.modpack.clientOnly")}</li>
        <li>{t("serverCreate.modpack.loaderBuild")}</li>
      </ul>
      <div className="field" role="radiogroup" aria-labelledby="modpack-source">
        <span className="group-label" id="modpack-source">
          {t("serverCreate.modpack.source")}
        </span>
        <label className="checkbox">
          <input
            type="radio"
            name="modpack-source"
            checked={source === "search"}
            onChange={() => setSource("search")}
          />
          {t("serverCreate.modpack.sourceSearch")}
        </label>
        <label className="checkbox">
          <input
            type="radio"
            name="modpack-source"
            checked={source === "upload"}
            onChange={() => setSource("upload")}
          />
          {t("serverCreate.modpack.sourceUpload")}
        </label>
      </div>

      {source === "search" ? (
        <fieldset
          ref={packRef}
          aria-label={t("serverCreate.tab.modpack")}
          tabIndex={-1}
          className="focus-group modpack-pick"
        >
          {projectId === null ? (
            <ModpackSearch
              communityId={communityId}
              input={searchInput}
              setInput={setSearchInput}
              onSelect={showProject}
            />
          ) : (
            <ModpackVersions
              communityId={communityId}
              projectId={projectId}
              versionId={versionId}
              onPick={setVersionId}
              onBack={() => {
                showProject(null);
                setVersionId(null);
              }}
            />
          )}
        </fieldset>
      ) : (
        <div className="field">
          <label htmlFor="modpack-file">
            {t("serverCreate.modpack.fileLabel")}
          </label>
          <FilePicker
            id="modpack-file"
            accept=".mrpack"
            file={file}
            onSelect={setFile}
          />
        </div>
      )}

      <div className="field">
        <label htmlFor="modpack-name">{t("serverCreate.nameLabel")}</label>
        <input
          id="modpack-name"
          type="text"
          aria-required
          {...fieldErrorProps(
            (!nameOk || nameError !== undefined) && "modpack-name-error",
          )}
          value={name}
          placeholder={t("serverCreate.namePlaceholder")}
          onChange={(e) => setName(e.target.value)}
        />
        {!nameOk ? (
          <FieldError id="modpack-name-error" as="div" className="error">
            {t("serverCreate.nameTooLong", { max: MAX_NAME_LENGTH })}
          </FieldError>
        ) : (
          nameError !== undefined && (
            <FieldError id="modpack-name-error" as="div" className="error">
              {nameError}
            </FieldError>
          )
        )}
      </div>

      <MemoryLimitField id="modpack-memory-limit" limit={memoryLimit} />

      <div className="field">
        <label className="checkbox">
          <input
            type="checkbox"
            checked={acceptEula}
            onChange={(e) => setAcceptEula(e.target.checked)}
          />
          {t("serverCreate.eulaLabel")}
        </label>
        {!acceptEula && (
          <div className="hint warn" role="status">
            {t("serverCreate.eulaWarning")}
          </div>
        )}
      </div>

      <UploadProgressList />
      {submitting && (
        <p className="hint" role="status">
          {t("serverCreate.modpack.running")}
        </p>
      )}

      <div className="wizard-foot">
        <ActionButton
          type="button"
          className="btn primary"
          disabled={
            submitting ||
            pick === null ||
            serverNameBlank(name) ||
            !nameOk ||
            !memoryLimit.ok
          }
          onClick={onCreate}
        >
          {submitting ? t("serverCreate.creating") : t("serverCreate.create")}
        </ActionButton>
      </div>
    </div>
  );
}

// The search of Modrinth's modpacks, in the catalog browser's pattern
// (ServerPluginsTab.tsx): the query runs 400 ms after the last keystroke. The
// titles, authors and descriptions are Modrinth's text, so each is a text
// node, and a name sits in a <bdi> so a bidi control in it cannot reorder the
// text around it. The form holds the typed text, so Back from a pack's
// versions shows the same search again.
function ModpackSearch({
  communityId,
  input,
  setInput,
  onSelect,
}: {
  communityId: string;
  input: string;
  setInput: (value: string) => void;
  onSelect: (projectId: string) => void;
}) {
  const [query, setQuery] = useState(input.trim());
  const timerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const onChange = (value: string) => {
    setInput(value);
    if (timerRef.current !== null) clearTimeout(timerRef.current);
    timerRef.current = setTimeout(() => setQuery(value.trim()), 400);
  };
  useEffect(() => {
    return () => {
      if (timerRef.current !== null) clearTimeout(timerRef.current);
    };
  }, []);

  const searchQuery = useQuery({
    queryKey: ["modpacks", communityId, "search", query],
    queryFn: ({ signal }) => {
      const basePath = apiPath(
        "/api/communities/{community_id}/modpacks/search",
        { community_id: communityId },
      );
      const params = query.length > 0 ? `q=${encodeURIComponent(query)}&` : "";
      return api.get(`${basePath}?${params}limit=20` as typeof basePath, {
        signal,
      });
    },
  });
  const searchState = classifyQueryResult(searchQuery);
  const hits = searchState.kind === "data" ? searchState.data.hits : undefined;

  return (
    <div className="field">
      <input
        type="search"
        className="plugins-search-input"
        aria-label={t("serverCreate.modpack.searchLabel")}
        placeholder={t("serverCreate.modpack.searchPlaceholder")}
        maxLength={MAX_QUERY_LENGTH}
        value={input}
        onChange={(e) => onChange(e.target.value)}
      />
      {searchState.kind === "error" ? (
        <p className="field-error" role="alert">
          {t("serverCreate.modpack.searchError")}
        </p>
      ) : (
        <QueryStatus of={query} hidden={hits !== undefined && hits.length > 0}>
          {hits === undefined
            ? t("serverCreate.modpack.searchLoading")
            : hits.length === 0
              ? t("plugins.search.empty")
              : t("plugins.search.count", { count: hits.length })}
        </QueryStatus>
      )}
      {hits !== undefined && hits.length > 0 && (
        <div className="plugins-search-results">
          {hits.map((hit: CatalogSearchResultResponse) => (
            <button
              key={hit.project_id}
              type="button"
              className="plugins-search-hit"
              onClick={() => onSelect(hit.project_id)}
            >
              {hit.icon_url !== null && (
                <img
                  src={hit.icon_url}
                  alt=""
                  className="plugins-search-icon"
                  width={40}
                  height={40}
                />
              )}
              <div className="plugins-search-hit-info">
                <strong>
                  <bdi>{hit.title}</bdi>
                </strong>
                <span className="sub">
                  {t("plugins.search.by")} <bdi>{hit.author}</bdi> ·{" "}
                  {hit.downloads.toLocaleString()}{" "}
                  {t("plugins.search.downloads", { count: hit.downloads })}
                </span>
                <span className="sub">{hit.description}</span>
              </div>
            </button>
          ))}
        </div>
      )}
    </div>
  );
}

// A picked pack's versions, each with its loaders and Minecraft versions. A
// version none of whose loaders a pack can make a server of is listed and
// cannot be picked.
function ModpackVersions({
  communityId,
  projectId,
  versionId,
  onPick,
  onBack,
}: {
  communityId: string;
  projectId: string;
  versionId: string | null;
  onPick: (versionId: string) => void;
  onBack: () => void;
}) {
  const detailQuery = useQuery({
    queryKey: ["modpacks", communityId, "project", projectId],
    queryFn: ({ signal }) =>
      api.get(
        apiPath(
          "/api/communities/{community_id}/modpacks/projects/{project_id_or_slug}",
          { community_id: communityId, project_id_or_slug: projectId },
        ),
        { signal },
      ),
  });
  const detailState = classifyQueryResult(detailQuery);

  return (
    <div className="field">
      <div>
        <button type="button" className="btn sm ghost" onClick={onBack}>
          {t("plugins.search.back")}
        </button>
      </div>
      {detailState.kind === "error" ? (
        <p className="field-error" role="alert">
          {t("serverCreate.modpack.versionsError")}
        </p>
      ) : (
        <QueryStatus hidden={detailState.kind === "data"}>
          {detailState.kind === "pending"
            ? t("serverCreate.modpack.versionsLoading")
            : t("plugins.search.versionCount", {
                count: detailState.data.versions.length,
              })}
        </QueryStatus>
      )}
      {detailState.kind === "data" && (
        <div role="radiogroup" aria-labelledby="modpack-versions">
          <span className="group-label" id="modpack-versions">
            <bdi>{detailState.data.project.title}</bdi> ·{" "}
            {t("plugins.search.versions")}
          </span>
          <div className="plugins-versions">
            {detailState.data.versions.map(
              (version: CatalogVersionResponse) => {
                const pickable = versionPickable(version);
                const loaders = version.loaders.map(loaderName).join(", ");
                return (
                  <label
                    key={version.version_id}
                    className="plugins-version-row"
                  >
                    <span>
                      <input
                        type="radio"
                        name="modpack-version"
                        checked={version.version_id === versionId}
                        disabled={!pickable}
                        onChange={() => onPick(version.version_id)}
                      />{" "}
                      <strong>
                        <bdi>{version.version_number}</bdi>
                      </strong>{" "}
                      <span className="sub">
                        {t("serverCreate.modpack.versionMeta", {
                          loaders,
                          versions: version.game_versions.join(", "),
                        })}
                      </span>
                    </span>
                    {!pickable && (
                      <span className="sub">
                        {t("serverCreate.modpack.loaderUnsupported")}
                      </span>
                    )}
                  </label>
                );
              },
            )}
          </div>
        </div>
      )}
    </div>
  );
}

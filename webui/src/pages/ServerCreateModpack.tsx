import { useQuery } from "@tanstack/react-query";
import { useEffect, useRef, useState } from "react";
import { useNavigate } from "react-router";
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
import { FilePicker } from "../components/FilePicker.tsx";
import { useToast } from "../components/Toast.tsx";
import { UploadProgress } from "../components/UploadProgress.tsx";
import { useUploadProgress } from "../components/useUploadProgress.ts";
import { t } from "../i18n/index.ts";
import { classifyQueryResult } from "../queryState.ts";
import { dashboardPath } from "../routes.ts";
import { MemoryLimitField, useMemoryLimit } from "./CreateMemoryLimitField.tsx";
import {
  incompleteServerId,
  serverModpackErrorPresentation,
  surfaceFieldValidationError,
} from "./serverCreateErrorPresentation.ts";

// The Modpack tab of the server create wizard (WEBUI_SPEC.md 6.3, issue
// #4987): create a server from a Modrinth modpack, picked from a search of
// Modrinth (`POST …/servers/modpack/catalog`) or uploaded as a `.mrpack`
// (`POST …/servers/modpack`, multipart). The server takes the pack's type and
// version, so the form asks only for a name, a memory limit and the EULA.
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

// A version can be picked when one of its loaders is one a server runs. A
// version may list another loader beside it, as a Fabric pack lists Quilt,
// which loads Fabric mods; the pack's own index decides, and the API refuses a
// pack it cannot run.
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
  const navigate = useNavigate();
  const { showToast } = useToast();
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
  const progress = useUploadProgress();
  const nameOk = nameFits(name);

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
    const signal = progress.start(chosen.file.size);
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
    // Whether the whole body went out: only a whole body can start a
    // creation. The catalog door's body is a few bytes of JSON, so it counts
    // as sent; an upload counts once a progress event reports every byte,
    // counted as the progress bar counts them.
    let bodySent = pick.source === "search";
    let total = pick.source === "upload" ? pick.file.size : 0;
    try {
      const created = await send(pick, (sent, size) => {
        total = size > 0 ? size : total;
        bodySent = sent >= total;
        progress.onProgress(sent, size);
      });
      if (pick.source === "upload") {
        progress.reset();
      }
      showToast(
        t("serverCreate.modpack.created", {
          mods: created.modpack.mods,
          clientOnly: created.modpack.client_only,
          loader: created.modpack.loader,
          loaderVersion: created.modpack.loader_version,
        }),
        "success",
      );
      navigate(`${dashboardPath(communityId)}/servers/${created.server.id}`);
    } catch (err) {
      if (pick.source === "upload") {
        progress.reset();
      }
      if (isUploadAbortError(err)) {
        setSubmitting(false);
        return;
      }
      if (!surfaceFieldValidationError(err, setNameError)) {
        const problem = err instanceof ApiError ? err : undefined;
        const { target, key, params } = serverModpackErrorPresentation(
          problem?.status,
          problem?.reason,
          problem?.body,
          bodySent,
        );
        if (target === "name") {
          setNameError(t(key, params));
        } else {
          showToast(t(key, params), "error");
        }
      }
      const created = incompleteServerId(err);
      if (created !== undefined) {
        navigate(`${dashboardPath(communityId)}/servers/${created}`);
        return;
      }
      setSubmitting(false);
    }
  }

  return (
    <div className="card">
      <h2>{t("serverCreate.modpack.heading")}</h2>
      <p className="hint">{t("serverCreate.modpack.hint")}</p>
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
        projectId === null ? (
          <ModpackSearch
            communityId={communityId}
            input={searchInput}
            setInput={setSearchInput}
            onSelect={setProjectId}
          />
        ) : (
          <ModpackVersions
            communityId={communityId}
            projectId={projectId}
            versionId={versionId}
            onPick={setVersionId}
            onBack={() => {
              setProjectId(null);
              setVersionId(null);
            }}
          />
        )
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
          value={name}
          placeholder={t("serverCreate.namePlaceholder")}
          onChange={(e) => setName(e.target.value)}
        />
        {!nameOk ? (
          <div className="error" role="alert">
            {t("serverCreate.nameTooLong", { max: MAX_NAME_LENGTH })}
          </div>
        ) : (
          nameError !== undefined && (
            <div className="error" role="alert">
              {nameError}
            </div>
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

      {progress.active && (
        <UploadProgress
          loaded={progress.loaded}
          total={progress.total}
          percent={progress.percent}
          elapsedMs={progress.elapsedMs}
          onCancel={progress.cancel}
        />
      )}
      {submitting && (
        <p className="hint" role="status">
          {t("serverCreate.modpack.running")}
        </p>
      )}

      <div className="wizard-foot">
        <button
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
        </button>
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
      {searchState.kind === "pending" ? (
        <p className="sub">{t("serverCreate.modpack.searchLoading")}</p>
      ) : searchState.kind === "error" ? (
        <p className="field-error">{t("serverCreate.modpack.searchError")}</p>
      ) : searchState.data.hits.length === 0 ? (
        <p className="sub">{t("plugins.search.empty")}</p>
      ) : (
        <div className="plugins-search-results">
          {searchState.data.hits.map((hit: CatalogSearchResultResponse) => (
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
                  {t("plugins.search.downloads")}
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
// version for a loader no server runs is listed and cannot be picked.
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
      {detailState.kind === "pending" ? (
        <p className="sub">{t("serverCreate.modpack.versionsLoading")}</p>
      ) : detailState.kind === "error" ? (
        <p className="field-error">{t("serverCreate.modpack.versionsError")}</p>
      ) : (
        <div role="radiogroup" aria-labelledby="modpack-versions">
          <span className="group-label" id="modpack-versions">
            <bdi>{detailState.data.project.title}</bdi> ·{" "}
            {t("plugins.search.versions")}
          </span>
          <div className="plugins-versions">
            {detailState.data.versions.map(
              (version: CatalogVersionResponse) => {
                const pickable = versionPickable(version);
                const loaders = version.loaders.join(", ");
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
                        {t("serverCreate.modpack.loaderUnsupported", {
                          loaders,
                        })}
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

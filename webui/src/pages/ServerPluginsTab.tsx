/**
 * Server detail — Plugins tab.
 *
 * Installed plugins list with enable/disable, remove, update and side actions.
 * Local jar upload. Modrinth catalog search and install with version selector.
 * Dependency viewer per plugin. Every change needs the server at rest and
 * released, and plugin:manage; reading needs plugin:read.
 */

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  type RefObject,
  useEffect,
  useId,
  useLayoutEffect,
  useRef,
  useState,
} from "react";
import {
  ApiError,
  api,
  isUploadAbortError,
  postFormWithProgress,
} from "../api/client.ts";
import { DownloadTooLargeError, downloadFile } from "../api/download.ts";
import { apiPath } from "../api/path.ts";
import {
  catalogProjectKey,
  catalogSearchKey,
  pluginsKey,
  pluginUpdatesKey,
  pluginValidationKey,
} from "../api/pluginQueryKeys.ts";
import type { components } from "../api/schema";
import { ActionButton, ActionSelect } from "../components/ActionControl.tsx";
import { Modal } from "../components/Modal.tsx";
import { QueryStatus } from "../components/QueryStatus.tsx";
import { SimpleConfirmDialog } from "../components/SimpleConfirmDialog.tsx";
import { useToast } from "../components/Toast.tsx";
import { UploadProgressList } from "../components/UploadProgress.tsx";
import { trackUpload } from "../components/useUploadProgress.ts";
import { formatRange, humanizeBytes } from "../format.ts";
import { type TranslationKey, t } from "../i18n/index.ts";
import type { Can } from "../permissions/useCan.ts";
import { useOnForbidden } from "../permissions/useOnForbidden.ts";
import { classifyQueryResult } from "../queryState.ts";
import { serverKey } from "./serverKey.ts";
import {
  type PluginJarOperation,
  pluginErrorParams,
  pluginErrorPresentation,
} from "./serverPluginsErrorPresentation.ts";
import {
  atRestWriteRefusal,
  finalSnapshotRefusal,
  normalizeState,
  serverAssignedKey,
} from "./serverState.ts";
import { isModLoader } from "./serverType.ts";

type ServerResponse = components["schemas"]["ServerResponse"];
type PluginResponse = components["schemas"]["PluginResponse"];
type PluginListResponse = components["schemas"]["PluginListResponse"];
type PluginUpdateInfoResponse =
  components["schemas"]["PluginUpdateInfoResponse"];
type CatalogSearchResultResponse =
  components["schemas"]["CatalogSearchResultResponse"];
type CatalogVersionResponse = components["schemas"]["CatalogVersionResponse"];
type PluginValidationResponse =
  components["schemas"]["PluginValidationResponse"];
type ResolutionPlanResponse = components["schemas"]["ResolutionPlanResponse"];
type ResolutionEntryResponse = components["schemas"]["ResolutionEntryResponse"];
type ApplyResolutionResponse = components["schemas"]["ApplyResolutionResponse"];

/** Server types that support plugins/mods. Vanilla does not. */
function supportsPlugins(serverType: string): boolean {
  return serverType !== "vanilla";
}

// The backend's is_geyser_plugin (servers/domain/plugin.py), narrowed to the
// Paper build: the case-insensitive manifest identifier, OR the Modrinth Geyser
// project id/slug. The backend also knows the Fabric and NeoForge builds'
// identifiers; the hint this decides shows on a Paper server only.
const GEYSER_MOD_IDENTIFIERS = new Set(["geyser-spigot"]);
const GEYSER_MODRINTH_PROJECT_IDS = new Set(["wKkoqHrH", "geyser"]);

/** Whether a plugin is the Geyser Bedrock translator (mirrors backend). */
function isGeyserPlugin(p: PluginResponse): boolean {
  return (
    GEYSER_MOD_IDENTIFIERS.has((p.mod_identifier ?? "").toLowerCase()) ||
    GEYSER_MODRINTH_PROJECT_IDS.has(p.source_project_id ?? "")
  );
}

/** The loader-aware content noun in its three grammatical forms. */
interface ContentNoun {
  plural: string;
  singular: string;
  singularCap: string;
}

function contentNoun(serverType: string): ContentNoun {
  const kind = isModLoader(serverType) ? "mods" : "plugins";
  return {
    plural: t(`plugins.contentNoun.plural.${kind}`),
    singular: t(`plugins.contentNoun.singular.${kind}`),
    singularCap: t(`plugins.contentNoun.singularCap.${kind}`),
  };
}

/** Substitute the `{nouns}` / `{noun}` / `{Noun}` placeholders in a string. */
function applyNoun(text: string, noun: ContentNoun): string {
  return text
    .replace(/\{nouns\}/g, noun.plural)
    .replace(/\{noun\}/g, noun.singular)
    .replace(/\{Noun\}/g, noun.singularCap);
}

/** The inline text of a read that failed, worded as the tab's toasts are. */
function readErrorText(
  error: unknown,
  noun: ContentNoun,
  operation: PluginJarOperation,
): string {
  return applyNoun(t(pluginErrorPresentation(error, operation)), noun);
}

/** Map a manifest mod id to a friendly plugin name, falling back to the id. */
function nameOfPlugin(plugins: PluginResponse[], modId: string): string {
  const match = plugins.find((p) => p.mod_identifier === modId);
  return match?.display_name ?? modId;
}

/** Human label for a plugin side. */
function sideLabel(side: string): string {
  if (side === "server") return t("plugins.side.server");
  if (side === "client") return t("plugins.side.client");
  return t("plugins.side.both");
}

/** Human label for a plugin's provenance. */
function sourceLabel(source: string): string {
  if (source === "modrinth") return t("plugins.source.modrinth");
  if (source === "geyser") return t("plugins.source.geyser");
  // Provenance lost in a backup restore: labelled distinctly so it never reads
  // as a manual Local upload it is not.
  if (source === "unknown") return t("plugins.source.unknown");
  return t("plugins.source.local");
}

export function ServerPluginsTab({
  server,
  communityId,
  can,
}: {
  server: ServerResponse;
  communityId: string;
  can: Can;
}) {
  const serverId = server.id;
  // Loader-aware content noun (Plugins vs Mods) for this server.
  const noun = contentNoun(server.server_type);
  const tn = (key: TranslationKey, params?: Record<string, string | number>) =>
    applyNoun(t(key, params), noun);
  const { showToast } = useToast();
  const onForbidden = useOnForbidden();
  const queryClient = useQueryClient();
  const fileInput = useRef<HTMLInputElement>(null);
  const [removeTarget, setRemoveTarget] = useState<PluginResponse | null>(null);
  // Where the focus goes from a removed row. Taken here, once the commit that
  // removed the row has also enabled the control again.
  const focusNextRef = useRef<HTMLElement | null>(null);
  useLayoutEffect(() => {
    focusNextRef.current?.focus();
    focusNextRef.current = null;
  });
  const [browseOpen, setBrowseOpen] = useState(false);
  const [resolveOpen, setResolveOpen] = useState(false);
  // The rows whose jars the last client-mods download found missing. A row
  // installed again has a new id, so only an update takes one out.
  const [missingJars, setMissingJars] = useState<ReadonlySet<string>>(
    new Set(),
  );

  const canRead = can("plugin:read", { serverId });
  const canManage = can("plugin:manage", { serverId });

  const state = normalizeState(server.observed_state);
  const desired = normalizeState(server.desired_state);
  // Every change needs the server at rest and released: a stop holds its Worker
  // until the final snapshot settles (409 server_assigned).
  const writeRefusal = atRestWriteRefusal(
    state,
    desired,
    server.assigned_worker_id !== null,
  );
  const serverAtRest = writeRefusal === null;

  const showError = (error: unknown, operation: PluginJarOperation) => {
    if (onForbidden(error)) return;
    // An enable / disable / side change is committed before the jar miss:
    // refetch so the row shows the state that stands. A plugin the API no
    // longer has leaves the list the same way.
    if (
      error instanceof ApiError &&
      (error.reason === "plugin_jar_missing" || error.reason === "not_found")
    ) {
      refresh();
    }
    showToast(
      tn(pluginErrorPresentation(error, operation), pluginErrorParams(error)),
      "error",
    );
  };
  // Every operation but the upload, enable, disable and the client-mods
  // downloads installs a catalog's jar or none.
  const onError = (error: unknown) => showError(error, "catalog");
  const onToggleError = (error: unknown) => showError(error, "toggle");

  // The server read's Bedrock address follows the enabled Geyser copies, and
  // the page header renders it.
  const refreshServer = () =>
    queryClient.invalidateQueries({
      queryKey: serverKey(communityId, serverId),
    });
  const refresh = () => {
    // The list's key is a prefix of the updates', the validation's and the
    // dependencies' keys, so this reads each of them again.
    queryClient.invalidateQueries({
      queryKey: pluginsKey(communityId, serverId),
    });
    refreshServer();
  };
  // An enable, a disable and a side change answer with the plugin as the list
  // holds it, so the row shows the change before the list is read again.
  const storeInList = (answered: PluginResponse) =>
    queryClient.setQueryData<PluginListResponse>(
      pluginsKey(communityId, serverId),
      (list) =>
        list && {
          ...list,
          plugins: list.plugins.map((p) =>
            p.id === answered.id ? answered : p,
          ),
        },
    );
  // The updates and the dependencies are the same for an enabled and a disabled
  // plugin, and reading them asks the catalog, so they are not read again.
  const showToggled = (toggled: PluginResponse) => {
    storeInList(toggled);
    queryClient.invalidateQueries({
      queryKey: pluginsKey(communityId, serverId),
      exact: true,
    });
    queryClient.invalidateQueries({
      queryKey: pluginValidationKey(communityId, serverId),
    });
    refreshServer();
  };

  const listQuery = useQuery({
    queryKey: pluginsKey(communityId, serverId),
    enabled: canRead,
    queryFn: ({ signal }) =>
      api.get(
        apiPath("/api/communities/{community_id}/servers/{server_id}/plugins", {
          community_id: communityId,
          server_id: serverId,
        }),
        { signal },
      ),
  });

  // The deployment's Bedrock discovery flag. The meta query is shared with the
  // create/detail pages via react-query's cache.
  const metaQuery = useQuery({
    queryKey: ["meta"],
    queryFn: ({ signal }) => api.get("/api/meta", { signal }),
  });

  const updatesQuery = useQuery({
    queryKey: pluginUpdatesKey(communityId, serverId),
    enabled: canRead,
    queryFn: ({ signal }) =>
      api.get(
        apiPath(
          "/api/communities/{community_id}/servers/{server_id}/plugins/updates",
          { community_id: communityId, server_id: serverId },
        ),
        { signal },
      ),
  });

  const validationQuery = useQuery({
    queryKey: pluginValidationKey(communityId, serverId),
    enabled: canRead,
    queryFn: ({ signal }) =>
      api.get(
        apiPath(
          "/api/communities/{community_id}/servers/{server_id}/plugins/validate",
          { community_id: communityId, server_id: serverId },
        ),
        { signal },
      ),
  });

  const enableMutation = useMutation({
    mutationFn: (plugin: PluginResponse) =>
      api.post(
        apiPath(
          "/api/communities/{community_id}/servers/{server_id}/plugins/{plugin_id}/enable",
          {
            community_id: communityId,
            server_id: serverId,
            plugin_id: plugin.id,
          },
        ),
      ),
    onSuccess: (toggled) => {
      showToast(tn("plugins.enabled"), "success");
      showToggled(toggled);
    },
    onError: onToggleError,
  });

  const disableMutation = useMutation({
    mutationFn: (plugin: PluginResponse) =>
      api.post(
        apiPath(
          "/api/communities/{community_id}/servers/{server_id}/plugins/{plugin_id}/disable",
          {
            community_id: communityId,
            server_id: serverId,
            plugin_id: plugin.id,
          },
        ),
      ),
    onSuccess: (toggled) => {
      showToast(tn("plugins.disabled"), "success");
      showToggled(toggled);
    },
    onError: onToggleError,
  });

  const removeMutation = useMutation({
    mutationFn: (plugin: PluginResponse) =>
      api.delete(
        apiPath(
          "/api/communities/{community_id}/servers/{server_id}/plugins/{plugin_id}",
          {
            community_id: communityId,
            server_id: serverId,
            plugin_id: plugin.id,
          },
        ),
      ),
    onSuccess: () => {
      showToast(tn("plugins.removed"), "success");
      refresh();
    },
    onError,
  });

  const updateMutation = useMutation({
    mutationFn: ({
      plugin,
      versionId,
    }: {
      plugin: PluginResponse;
      versionId: string;
    }) =>
      api.post(
        apiPath(
          "/api/communities/{community_id}/servers/{server_id}/plugins/{plugin_id}/update",
          {
            community_id: communityId,
            server_id: serverId,
            plugin_id: plugin.id,
          },
        ),
        { body: JSON.stringify({ version_id: versionId }) },
      ),
    onSuccess: (_data, { plugin }) => {
      setMissingJars(
        (ids) => new Set([...ids].filter((id) => id !== plugin.id)),
      );
      showToast(tn("plugins.updated"), "success");
      refresh();
    },
    onError,
  });

  const sideMutation = useMutation({
    mutationFn: ({ plugin, side }: { plugin: PluginResponse; side: string }) =>
      api.post(
        apiPath(
          "/api/communities/{community_id}/servers/{server_id}/plugins/{plugin_id}/side",
          {
            community_id: communityId,
            server_id: serverId,
            plugin_id: plugin.id,
          },
        ),
        { body: JSON.stringify({ side }) },
      ),
    onSuccess: (updated) => {
      showToast(tn("plugins.sideUpdated"), "success");
      // The pick equals the saved side from here on, so Apply goes at once and
      // a second click on it sends nothing.
      storeInList(updated);
      refresh();
    },
    onError,
  });

  // The ZIP is built incrementally with no Content-Length, so an oversize mod
  // set trips the download cap mid-stream. That is not an ApiError, so it needs
  // its own size-bearing message.
  const onModpackError = (error: unknown) => {
    if (error instanceof DownloadTooLargeError) {
      showToast(
        t("plugins.error.downloadTooLarge", {
          size: humanizeBytes(error.size),
        }),
        "error",
      );
      return;
    }
    if (error instanceof ApiError && error.plugins !== undefined) {
      const { plugins } = error;
      setMissingJars(new Set(plugins.map((plugin) => plugin.id)));
      showToast(
        // The nouns first, and the names through a function: a name may hold a
        // placeholder or a `$` pattern.
        tn("plugins.error.jarsMissing").replace("{names}", () =>
          plugins.map((plugin) => plugin.display_name).join(", "),
        ),
        "error",
      );
      return;
    }
    showError(error, "download");
  };
  const onModpackMutate = () => setMissingJars(new Set());

  const downloadModpackMutation = useMutation({
    mutationFn: () =>
      downloadFile(
        apiPath(
          "/api/communities/{community_id}/servers/{server_id}/client-mods/download",
          { community_id: communityId, server_id: serverId },
        ),
        "mods.zip",
      ),
    onMutate: onModpackMutate,
    onError: onModpackError,
  });

  // The same mods as a Modrinth modpack, streamed the same way.
  const downloadMrpackMutation = useMutation({
    mutationFn: () =>
      downloadFile(
        apiPath(
          "/api/communities/{community_id}/servers/{server_id}/client-mods/mrpack",
          { community_id: communityId, server_id: serverId },
        ),
        `${server.name}.mrpack`,
      ),
    onMutate: onModpackMutate,
    onError: onModpackError,
  });

  const uploadMutation = useMutation({
    mutationFn: (file: File) => {
      const form = new FormData();
      form.append("file", file);
      form.append("display_name", file.name.replace(/\.jar$/i, ""));
      return trackUpload(file, (onProgress, signal) =>
        postFormWithProgress(
          apiPath(
            "/api/communities/{community_id}/servers/{server_id}/plugins",
            { community_id: communityId, server_id: serverId },
          ),
          form,
          onProgress,
          signal,
        ),
      );
    },
    onSuccess: () => {
      showToast(tn("plugins.installed"), "success");
      refresh();
    },
    onError: (error) => {
      if (isUploadAbortError(error)) return;
      showError(error, "upload");
    },
  });

  if (!supportsPlugins(server.server_type)) {
    return <p className="sub">{t("plugins.unsupported")}</p>;
  }
  if (!canRead) {
    return <p className="sub">{tn("plugins.noRead")}</p>;
  }
  const listState = classifyQueryResult(listQuery);
  if (listState.kind === "pending") {
    return <QueryStatus>{tn("plugins.loading")}</QueryStatus>;
  }
  // Error only when there is nothing to show (initial load failed). A failed
  // background refetch retains `data`, so the cached list keeps rendering
  // through transient API blips.
  if (listState.kind === "error") {
    return (
      <p className="field-error" role="alert">
        {tn("plugins.loadError")}
      </p>
    );
  }

  const plugins = listState.data.plugins;
  const updates = updatesQuery.data?.updates ?? [];
  const updateMap = new Map(
    updates.map((u: PluginUpdateInfoResponse) => [u.plugin.id, u]),
  );
  const busy =
    enableMutation.isPending ||
    disableMutation.isPending ||
    removeMutation.isPending ||
    updateMutation.isPending ||
    sideMutation.isPending ||
    uploadMutation.isPending;
  // Client modpack = enabled plugins whose side is client-relevant.
  const hasClientMods = plugins.some(
    (p) => p.enabled && (p.side === "client" || p.side === "both"),
  );
  // Side column + client modpack download are mod-loader features.
  const showSide = isModLoader(server.server_type);
  // The `.mrpack` route names a loader for these types only (`LOADER_IDS` in
  // servers/application/mrpack.py) and answers 422 for any other.
  const showMrpack =
    hasClientMods &&
    (server.server_type === "fabric" || server.server_type === "forge");

  return (
    <section className="plugins">
      {writeRefusal !== null && (
        <p className="field-hint plugins-notice">
          {writeRefusal === "server_assigned"
            ? t(
                serverAssignedKey(
                  finalSnapshotRefusal(server.final_snapshot_refusal),
                ),
              )
            : tn("plugins.serverNotStopped")}
        </p>
      )}

      {server.server_type === "paper" &&
        metaQuery.data?.bedrock_enabled === true &&
        plugins.some(isGeyserPlugin) && (
          <p className="field-hint plugins-notice">
            {t("plugins.bedrockHint.text")}{" "}
            <a
              href="https://geysermc.org/download#floodgate"
              target="_blank"
              rel="noopener noreferrer"
            >
              {t("plugins.bedrockHint.link")}
            </a>
          </p>
        )}

      {(canManage || (hasClientMods && showSide)) && (
        <div className="plugins-toolbar">
          {canManage && (
            <>
              <ActionButton
                type="button"
                className="btn primary"
                disabled={busy || !serverAtRest}
                onClick={() => fileInput.current?.click()}
              >
                {t("plugins.install")}
              </ActionButton>
              <input
                ref={fileInput}
                type="file"
                accept=".jar"
                hidden
                aria-label={t("plugins.install")}
                onChange={(e) => {
                  const file = e.target.files?.[0];
                  if (file !== undefined) uploadMutation.mutate(file);
                  e.target.value = "";
                }}
              />
              <ActionButton
                type="button"
                className="btn"
                disabled={busy || !serverAtRest}
                onClick={() => setBrowseOpen(true)}
              >
                {t("plugins.browse")}
              </ActionButton>
              <ActionButton
                type="button"
                className="btn"
                disabled={busy || !serverAtRest}
                onClick={() => setResolveOpen(true)}
              >
                {t("plugins.resolve.action")}
              </ActionButton>
            </>
          )}
          {hasClientMods && showSide && (
            <ActionButton
              type="button"
              className="btn"
              style={{ marginLeft: "auto" }}
              disabled={downloadModpackMutation.isPending}
              onClick={() => downloadModpackMutation.mutate()}
            >
              {t("plugins.downloadClientModpack")}
            </ActionButton>
          )}
          {showMrpack && (
            <ActionButton
              type="button"
              className="btn"
              disabled={downloadMrpackMutation.isPending}
              onClick={() => downloadMrpackMutation.mutate()}
            >
              {t("plugins.downloadMrpack")}
            </ActionButton>
          )}
        </div>
      )}

      <UploadProgressList />

      <div className="card plugins-table">
        <table className="data">
          <thead>
            <tr>
              <th>{t("plugins.col.name")}</th>
              <th>{t("plugins.col.version")}</th>
              <th>{t("plugins.col.source")}</th>
              {showSide && <th>{t("plugins.col.side")}</th>}
              <th>{t("plugins.col.status")}</th>
              <th>{t("plugins.col.size")}</th>
              {canManage && <th aria-label={t("plugins.col.actions")} />}
            </tr>
          </thead>
          <tbody>
            {plugins.length === 0 ? (
              <tr>
                <td
                  colSpan={(showSide ? 6 : 5) + (canManage ? 1 : 0)}
                  className="sub"
                >
                  {tn("plugins.empty")}
                </td>
              </tr>
            ) : (
              plugins.map((plugin) => {
                const update = updateMap.get(plugin.id);
                const hasUpdate =
                  update?.latest_version !== null &&
                  update?.latest_version !== undefined;
                return (
                  <PluginRow
                    key={plugin.id}
                    plugin={plugin}
                    jarMissing={missingJars.has(plugin.id)}
                    hasUpdate={hasUpdate}
                    updateVersion={update?.latest_version ?? null}
                    canManage={canManage}
                    showSide={showSide}
                    serverAtRest={serverAtRest}
                    busy={busy}
                    communityId={communityId}
                    serverId={serverId}
                    noun={noun}
                    focusNextRef={focusNextRef}
                    onEnable={() => enableMutation.mutate(plugin)}
                    onDisable={() => disableMutation.mutate(plugin)}
                    onRemove={() => setRemoveTarget(plugin)}
                    onUpdate={(versionId) =>
                      updateMutation.mutate({ plugin, versionId })
                    }
                    onSetSide={(side) => sideMutation.mutate({ plugin, side })}
                  />
                );
              })
            )}
          </tbody>
        </table>
      </div>

      {validationQuery.data !== undefined && plugins.length > 0 && (
        <PluginValidationChecklist
          validation={validationQuery.data}
          nameOf={(modId) => nameOfPlugin(plugins, modId)}
        />
      )}

      <SimpleConfirmDialog
        open={removeTarget !== null}
        title={
          removeTarget !== null
            ? t("plugins.removeDialog.title").replace(
                "{name}",
                () => removeTarget.display_name,
              )
            : ""
        }
        body={tn("plugins.removeDialog.body")}
        confirmLabel={t("plugins.removeDialog.confirm")}
        onConfirm={() => {
          const target = removeTarget;
          setRemoveTarget(null);
          if (target !== null) removeMutation.mutate(target);
        }}
        onClose={() => setRemoveTarget(null)}
      />

      {browseOpen && (
        <ModrinthBrowser
          communityId={communityId}
          serverId={serverId}
          serverAtRest={serverAtRest}
          noun={noun}
          plugins={plugins}
          onInstalled={refresh}
          onUpdate={(plugin, versionId) =>
            updateMutation.mutate({ plugin, versionId })
          }
          updating={updateMutation.isPending}
          onClose={() => setBrowseOpen(false)}
          onError={onError}
        />
      )}

      {resolveOpen && (
        <PluginResolveModal
          communityId={communityId}
          serverId={serverId}
          serverAtRest={serverAtRest}
          noun={noun}
          nameOf={(modId) => nameOfPlugin(plugins, modId)}
          onApplied={refresh}
          onClose={() => setResolveOpen(false)}
          // An apply that stopped partway keeps the deps it installed: refetch
          // so they show.
          onError={(error) => {
            showError(error, "browse");
            refresh();
          }}
        />
      )}
    </section>
  );
}

function PluginRow({
  plugin,
  jarMissing,
  hasUpdate,
  updateVersion,
  canManage,
  showSide,
  serverAtRest,
  busy,
  communityId,
  serverId,
  noun,
  focusNextRef,
  onEnable,
  onDisable,
  onRemove,
  onUpdate,
  onSetSide,
}: {
  plugin: PluginResponse;
  jarMissing: boolean;
  hasUpdate: boolean;
  updateVersion: components["schemas"]["CatalogVersionItem"] | null;
  canManage: boolean;
  showSide: boolean;
  serverAtRest: boolean;
  busy: boolean;
  communityId: string;
  serverId: string;
  noun: ContentNoun;
  focusNextRef: RefObject<HTMLElement | null>;
  onEnable: () => void;
  onDisable: () => void;
  onRemove: () => void;
  onUpdate: (versionId: string) => void;
  onSetSide: (side: string) => void;
}) {
  const [depsOpen, setDepsOpen] = useState(false);
  const depsId = useId();
  // The side picked and not applied yet. An arrow key on the closed select
  // changes its value at every press, so a change alone sends nothing.
  const [sideChoice, setSideChoice] = useState<string | null>(null);
  const side = sideChoice ?? plugin.side;
  const sideRef = useRef<HTMLSelectElement>(null);
  // biome-ignore lint/correctness/useExhaustiveDependencies: a new saved side, applied here or elsewhere, ends the choice.
  useEffect(() => {
    setSideChoice(null);
  }, [plugin.side]);
  const rowRef = useRef<HTMLTableRowElement>(null);

  // A removed row that holds the focus, as after its own Remove, names where it
  // goes: the next row's Remove, else the one before, else the toolbar. A layout
  // effect's cleanup runs while the row is still in the document.
  useLayoutEffect(() => {
    const row = rowRef.current;
    return () => {
      if (!row?.contains(document.activeElement)) {
        return;
      }
      const rows = [...(row.parentElement?.children ?? [])];
      const removeIn = (candidates: Element[]) =>
        candidates
          .map((tr) =>
            tr.querySelector<HTMLElement>(".row-actions .btn.danger"),
          )
          .find((button) => button !== null);
      const at = rows.indexOf(row);
      focusNextRef.current =
        removeIn(rows.slice(at + 1)) ??
        removeIn(rows.slice(0, at).reverse()) ??
        row
          .closest("section")
          ?.querySelector<HTMLElement>(".plugins-toolbar button") ??
        null;
    };
  }, [focusNextRef]);

  return (
    <>
      <tr ref={rowRef}>
        <td>
          <strong>{plugin.display_name}</strong>
          {jarMissing && (
            <span className="pill crashed plugins-update-badge">
              {t("plugins.jarMissing")}
            </span>
          )}
          {hasUpdate && updateVersion !== null && (
            <span className="pill plugins-update-badge">
              {t("plugins.updateAvailable")}
              {updateVersion.version_number}
            </span>
          )}
        </td>
        <td>{plugin.version_number ?? "—"}</td>
        <td>
          <span className="badge">{sourceLabel(plugin.source)}</span>
        </td>
        {showSide && (
          <td>
            {canManage ? (
              <div className="plugins-side">
                <ActionSelect
                  ref={sideRef}
                  className="plugins-side-select"
                  aria-label={t("plugins.side.label")}
                  value={side}
                  disabled={busy || !serverAtRest}
                  onChange={(e) => setSideChoice(e.target.value)}
                >
                  <option value="both">{t("plugins.side.both")}</option>
                  <option value="server">{t("plugins.side.server")}</option>
                  <option value="client">{t("plugins.side.client")}</option>
                </ActionSelect>
                {side !== plugin.side && (
                  <ActionButton
                    type="button"
                    className="btn sm primary"
                    disabled={busy || !serverAtRest}
                    onClick={() => {
                      // This button goes once the side is saved.
                      sideRef.current?.focus();
                      onSetSide(side);
                    }}
                  >
                    {t("plugins.side.apply")}
                  </ActionButton>
                )}
              </div>
            ) : (
              <span className="badge">{sideLabel(plugin.side)}</span>
            )}
          </td>
        )}
        <td>
          <span className={`pill ${plugin.enabled ? "running" : "stopped"}`}>
            {plugin.enabled
              ? t("plugins.status.enabled")
              : t("plugins.status.disabled")}
          </span>
        </td>
        <td className="num">
          {plugin.size_bytes !== null ? humanizeBytes(plugin.size_bytes) : "—"}
        </td>
        {canManage && (
          <td className="row-actions">
            <ActionButton
              type="button"
              className="btn sm"
              disabled={busy || !serverAtRest}
              onClick={plugin.enabled ? onDisable : onEnable}
            >
              {plugin.enabled ? t("plugins.disable") : t("plugins.enable")}
            </ActionButton>
            {/* The Update button only renders when an update is available. Render
                an inert, hidden placeholder of the same width otherwise so the
                following actions stay column-aligned across rows. */}
            {hasUpdate && updateVersion !== null ? (
              <ActionButton
                type="button"
                className="btn sm"
                disabled={busy || !serverAtRest}
                onClick={() => onUpdate(updateVersion.version_id)}
              >
                {t("plugins.update")}
              </ActionButton>
            ) : (
              <span className="btn sm row-actions-spacer" aria-hidden>
                {t("plugins.update")}
              </span>
            )}
            <ActionButton
              type="button"
              className="btn sm danger"
              disabled={busy || !serverAtRest}
              onClick={onRemove}
            >
              {t("plugins.remove")}
            </ActionButton>
            {/* The Dependencies button only applies to Modrinth plugins. Render
                an inert, hidden placeholder of the same width otherwise so the
                Disable/Remove buttons stay column-aligned across rows. */}
            {plugin.source === "modrinth" ? (
              <button
                type="button"
                className={`btn sm ghost${depsOpen ? " active" : ""}`}
                aria-expanded={depsOpen}
                aria-controls={depsOpen ? depsId : undefined}
                onClick={() => setDepsOpen((v) => !v)}
              >
                {t("plugins.dependencies")}
              </button>
            ) : (
              <span className="btn sm ghost row-actions-spacer" aria-hidden>
                {t("plugins.dependencies")}
              </span>
            )}
          </td>
        )}
      </tr>
      {depsOpen && (
        <tr id={depsId}>
          <td colSpan={(showSide ? 6 : 5) + (canManage ? 1 : 0)}>
            <DependenciesView
              communityId={communityId}
              serverId={serverId}
              pluginId={plugin.id}
              noun={noun}
            />
          </td>
        </tr>
      )}
    </>
  );
}

function DependenciesView({
  communityId,
  serverId,
  pluginId,
  noun,
}: {
  communityId: string;
  serverId: string;
  pluginId: string;
  noun: ContentNoun;
}) {
  const query = useQuery({
    queryKey: ["plugins", communityId, serverId, pluginId, "dependencies"],
    queryFn: ({ signal }) =>
      api.get(
        apiPath(
          "/api/communities/{community_id}/servers/{server_id}/plugins/{plugin_id}/dependencies",
          {
            community_id: communityId,
            server_id: serverId,
            plugin_id: pluginId,
          },
        ),
        { signal },
      ),
  });

  const queryState = classifyQueryResult(query);

  // Error only when there is nothing to show (initial load failed). A failed
  // background refetch retains `data`, so the cached list keeps rendering
  // through transient API blips.
  if (queryState.kind === "error") {
    return (
      <p className="field-error" role="alert">
        {readErrorText(query.error, noun, "catalog")}
      </p>
    );
  }
  const deps =
    queryState.kind === "data" ? queryState.data.dependencies : undefined;
  return (
    <>
      <QueryStatus hidden={deps !== undefined && deps.length > 0}>
        {deps === undefined
          ? t("plugins.dependencies.loading")
          : deps.length === 0
            ? t("plugins.dependencies.empty")
            : t("plugins.dependencies.count", { count: deps.length })}
      </QueryStatus>
      {deps !== undefined && deps.length > 0 && (
        <ul className="plugins-deps">
          {deps.map((dep) => (
            <li key={dep.project_id}>
              <strong>
                {dep.project_title ?? dep.project_slug ?? dep.project_id}
              </strong>{" "}
              <span className="badge">
                {dep.dependency_type === "required"
                  ? t("plugins.dependencies.required")
                  : dep.dependency_type === "incompatible"
                    ? t("plugins.dependencies.incompatible")
                    : dep.dependency_type === "embedded"
                      ? t("plugins.dependencies.embedded")
                      : t("plugins.dependencies.optional")}
              </span>{" "}
              {dep.dependency_type !== "embedded" && (
                <DependencyPresence
                  installed={dep.installed}
                  incompatible={dep.dependency_type === "incompatible"}
                />
              )}
            </li>
          ))}
        </ul>
      )}
    </>
  );
}

// An incompatible project is a problem when it is there, any other when it is not.
function DependencyPresence({
  installed,
  incompatible,
}: {
  installed: boolean;
  incompatible: boolean;
}) {
  if (installed) {
    return (
      <span className={`pill ${incompatible ? "crashed" : "running"}`}>
        {t("plugins.dependencies.installed")}
      </span>
    );
  }
  return incompatible ? (
    <span className="pill stopped">
      {t("plugins.dependencies.notInstalled")}
    </span>
  ) : (
    <span className="pill crashed">{t("plugins.dependencies.missing")}</span>
  );
}

function PluginValidationChecklist({
  validation,
  nameOf,
}: {
  validation: PluginValidationResponse;
  nameOf: (modId: string) => string;
}) {
  const total =
    validation.missing_deps.length +
    validation.missing_catalog_deps.length +
    validation.version_unsatisfied.length +
    validation.conflicts.length +
    validation.mc_mismatch.length;

  return (
    <div className="plugins-validation card">
      <h3>{t("plugins.validation.heading")}</h3>
      {total === 0 ? (
        <p className="field-hint">{t("plugins.validation.ok")}</p>
      ) : (
        <ul>
          {validation.missing_deps.map((finding) => (
            <li
              key={`dep-${finding.mod_id}-${finding.depends_on}`}
              className="field-error"
            >
              {t(
                finding.disabled
                  ? "plugins.validation.missingDepDisabled"
                  : "plugins.validation.missingDep",
              )
                .replace("{mod}", () => nameOf(finding.mod_id))
                .replace("{dependency}", () => finding.depends_on)
                .replace("{range}", () => formatRange(finding.version_range))
                .replace(" ()", "")
                .replace("（）", "")}
            </li>
          ))}
          {validation.missing_catalog_deps.map((finding) => (
            <li
              key={`catdep-${finding.mod_id}-${finding.project_id}`}
              className="field-error"
            >
              {t(
                finding.disabled
                  ? "plugins.validation.missingCatalogDepDisabled"
                  : "plugins.validation.missingCatalogDep",
              )
                .replace("{mod}", () => nameOf(finding.mod_id))
                .replace(
                  "{dependency}",
                  () => finding.title ?? finding.slug ?? finding.project_id,
                )}
            </li>
          ))}
          {validation.version_unsatisfied.map((finding) => (
            <li
              key={`version-${finding.mod_id}-${finding.depends_on}`}
              className="field-error"
            >
              {t(
                finding.exclusive_ranges
                  ? "plugins.validation.exclusiveRanges"
                  : "plugins.validation.versionUnsatisfied",
              )
                .replace("{mod}", () => nameOf(finding.mod_id))
                .replaceAll("{dependency}", () => finding.depends_on)
                .replace("{range}", () => formatRange(finding.version_range))
                .replace(" ()", "")
                .replace("（）", "")
                .replace("{present}", () => finding.present_version)}
            </li>
          ))}
          {validation.conflicts.map((finding) => (
            <li
              key={`conflict-${finding.mod_id}-${finding.conflicts_with}`}
              className="field-error"
            >
              {t("plugins.validation.conflict")
                .replace("{mod}", () => nameOf(finding.mod_id))
                .replace("{other}", () => finding.conflicts_with)}
            </li>
          ))}
          {validation.mc_mismatch.map((finding) => (
            <li key={`mc-${finding.mod_id}`} className="field-hint warn">
              {t("plugins.validation.mcMismatch")
                .replace("{mod}", () => nameOf(finding.mod_id))
                .replace("{serverVersion}", () => finding.server_mc_version)
                .replace("{modVersions}", () =>
                  finding.mod_mc_versions.join(", "),
                )}
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}

/**
 * A plan row's dependency label. A manifest and a catalog dependency can share
 * an id: where the plan holds both, each row for that id, in whichever section,
 * says which kind it is.
 */
function dependencyLabel(
  sharedIds: Set<string>,
  entry: ResolutionEntryResponse,
  label: string,
): string {
  if (!sharedIds.has(entry.dep_identifier)) {
    return label;
  }
  return t(
    entry.kind === "catalog"
      ? "plugins.resolve.catalogDependency"
      : "plugins.resolve.manifestDependency",
  ).replace("{dependency}", () => label);
}

function PluginResolveModal({
  communityId,
  serverId,
  serverAtRest,
  noun,
  nameOf,
  onApplied,
  onClose,
  onError,
}: {
  communityId: string;
  serverId: string;
  serverAtRest: boolean;
  noun: ContentNoun;
  nameOf: (modId: string) => string;
  /** The apply succeeded, whether or not this dialog is still open. */
  onApplied: () => void;
  onClose: () => void;
  onError: (error: unknown) => void;
}) {
  const { showToast } = useToast();

  // The plan is a POST (it queries Modrinth), so it is a mutation triggered on
  // open rather than a cached query. Read-only on the backend: nothing installs.
  const planMutation = useMutation({
    mutationFn: (): Promise<ResolutionPlanResponse> =>
      api.post(
        apiPath(
          "/api/communities/{community_id}/servers/{server_id}/plugins/resolve",
          { community_id: communityId, server_id: serverId },
        ),
      ),
    onError,
  });

  const runPlan = planMutation.mutate;
  // Retry goes as soon as it is pressed. What shows the plan takes the focus
  // from it, and stays.
  const planRef = useRef<HTMLFieldSetElement>(null);
  const retryPlan = () => {
    planRef.current?.focus();
    runPlan();
  };
  useEffect(() => {
    runPlan();
  }, [runPlan]);

  const applyMutation = useMutation({
    mutationFn: (): Promise<ApplyResolutionResponse> =>
      api.post(
        apiPath(
          "/api/communities/{community_id}/servers/{server_id}/plugins/resolve/apply",
          { community_id: communityId, server_id: serverId },
        ),
      ),
    onSuccess: (result) => {
      if (result.failed.length > 0) {
        showToast(t("plugins.resolve.appliedWithFailures"), "error");
      } else {
        showToast(t("plugins.resolve.applied"), "success");
      }
      onApplied();
    },
    onError,
  });

  const plan = planMutation.data;
  const entries = plan?.entries ?? [];
  // The ids the plan holds both a manifest and a catalog entry for.
  const catalogIds = new Set(
    entries.filter((e) => e.kind === "catalog").map((e) => e.dep_identifier),
  );
  const sharedIds = new Set(
    entries
      .filter((e) => e.kind === "manifest" && catalogIds.has(e.dep_identifier))
      .map((e) => e.dep_identifier),
  );
  const imports = entries.filter(
    (e) => e.status === "needs_import" && !e.blocked && e.will_import !== null,
  );
  // An entry blocked only because blocked imports require it shows in no list:
  // only a conflict of its own lists a blocked entry.
  const satisfied = entries.filter(
    (e) => e.status === "already_satisfied" && !e.blocked,
  );
  const conflicts = entries.filter((e) => e.conflicting);
  const unresolvable = entries.filter(
    (e) => e.status === "unresolvable" && !e.blocked,
  );
  // Installed, but only on disabled plugins: each line names a disabled plugin
  // to enable, once, however many deps it provides.
  const toEnable = [
    ...new Set(
      entries
        .filter((e) => e.status === "needs_enable" && !e.blocked)
        .flatMap((e) => e.disabled_providers),
    ),
  ];
  // Installed, but only for the client: likewise once each.
  const toServerSide = [
    ...new Set(
      entries
        .filter((e) => e.status === "needs_server_side" && !e.blocked)
        .flatMap((e) => e.client_providers),
    ),
  ];
  // Installed, but left out of the client modpack: likewise once each.
  const toClientSide = [
    ...new Set(
      entries
        .filter((e) => e.status === "needs_client_side" && !e.blocked)
        .flatMap((e) => e.server_providers),
    ),
  ];
  const wrongVersion = entries.filter(
    (e) => e.status === "needs_other_version" && !e.blocked,
  );
  const busy = applyMutation.isPending;
  // How many lines each section of the plan shows, for the status line.
  const summary = (
    [
      ["plugins.resolve.importsHeading", imports.length],
      ["plugins.resolve.conflictsHeading", conflicts.length],
      ["plugins.resolve.unresolvableHeading", unresolvable.length],
      ["plugins.resolve.needsEnableHeading", toEnable.length],
      ["plugins.resolve.needsServerSideHeading", toServerSide.length],
      ["plugins.resolve.needsClientSideHeading", toClientSide.length],
      ["plugins.resolve.needsOtherVersionHeading", wrongVersion.length],
    ] as const
  ).filter(([, count]) => count > 0);

  return (
    <Modal open={true} title={t("plugins.resolve.title")} onClose={onClose}>
      <fieldset
        ref={planRef}
        aria-label={t("plugins.resolve.plan")}
        tabIndex={-1}
        className="focus-group plugins-resolve-plan"
      >
        {/* A failed plan is announced by its toast. */}
        {!planMutation.isError && (
          <QueryStatus hidden={plan !== undefined && summary.length > 0}>
            {plan === undefined
              ? t("plugins.resolve.loading")
              : summary.length === 0
                ? t("plugins.resolve.nothing")
                : summary
                    .map(([heading, count]) => `${t(heading)}: ${count}`)
                    .join(", ")}
          </QueryStatus>
        )}
        {!planMutation.isPending && (
          <div className="plugins-resolve">
            {/* A plan request that failed left no plan: say so, and keep the
              all-clear for a plan that found nothing to do. */}
            {planMutation.isError && (
              <p className="field-error">
                {readErrorText(planMutation.error, noun, "browse")}
              </p>
            )}

            {imports.length > 0 && (
              <section>
                <h4>{t("plugins.resolve.importsHeading")}</h4>
                <ul>
                  {imports.map((e) => (
                    <li key={`import-${e.kind}-${e.dep_identifier}`}>
                      {t("plugins.resolve.importItem")
                        .replace("{dependency}", () =>
                          dependencyLabel(sharedIds, e, e.dep_identifier),
                        )
                        .replace("{project}", () => e.will_import?.slug ?? "")
                        .replace(
                          "{version}",
                          () => e.will_import?.version_number ?? "",
                        )}
                    </li>
                  ))}
                </ul>
              </section>
            )}

            {conflicts.length > 0 && (
              <section>
                <h4>{t("plugins.resolve.conflictsHeading")}</h4>
                <ul>
                  {conflicts.map((e) => (
                    <li
                      key={`conflict-${e.kind}-${e.dep_identifier}`}
                      className="field-error"
                    >
                      {applyNoun(
                        t("plugins.resolve.conflictItem"),
                        noun,
                      ).replace("{dependency}", () =>
                        dependencyLabel(
                          sharedIds,
                          e,
                          e.will_import?.slug ?? e.dep_identifier,
                        ),
                      )}
                    </li>
                  ))}
                </ul>
              </section>
            )}

            {unresolvable.length > 0 && (
              <section>
                <h4>{t("plugins.resolve.unresolvableHeading")}</h4>
                <ul>
                  {unresolvable.map((e) => (
                    <li
                      key={`unresolvable-${e.kind}-${e.dep_identifier}`}
                      className="field-hint warn"
                    >
                      {t(
                        e.required_range === ""
                          ? "plugins.resolve.unresolvableItem"
                          : e.exclusive_ranges
                            ? "plugins.resolve.exclusiveRangesItem"
                            : "plugins.resolve.unresolvableRangeItem",
                      )
                        .replace("{dependency}", () =>
                          dependencyLabel(sharedIds, e, e.dep_identifier),
                        )
                        .replace("{range}", () => e.required_range)}
                    </li>
                  ))}
                </ul>
              </section>
            )}

            {toEnable.length > 0 && (
              <section>
                <h4>{t("plugins.resolve.needsEnableHeading")}</h4>
                <ul>
                  {toEnable.map((label) => (
                    <li key={`enable-${label}`} className="field-hint warn">
                      {t("plugins.resolve.needsEnableItem").replace(
                        "{plugin}",
                        () => label,
                      )}
                    </li>
                  ))}
                </ul>
              </section>
            )}

            {toServerSide.length > 0 && (
              <section>
                <h4>{t("plugins.resolve.needsServerSideHeading")}</h4>
                <ul>
                  {toServerSide.map((label) => (
                    <li
                      key={`server-side-${label}`}
                      className="field-hint warn"
                    >
                      {t("plugins.resolve.needsServerSideItem").replace(
                        "{plugin}",
                        () => label,
                      )}
                    </li>
                  ))}
                </ul>
              </section>
            )}

            {toClientSide.length > 0 && (
              <section>
                <h4>{t("plugins.resolve.needsClientSideHeading")}</h4>
                <ul>
                  {toClientSide.map((label) => (
                    <li
                      key={`client-side-${label}`}
                      className="field-hint warn"
                    >
                      {t("plugins.resolve.needsServerSideItem").replace(
                        "{plugin}",
                        () => label,
                      )}
                    </li>
                  ))}
                </ul>
              </section>
            )}

            {wrongVersion.length > 0 && (
              <section>
                <h4>{t("plugins.resolve.needsOtherVersionHeading")}</h4>
                <ul>
                  {wrongVersion.map((e) => (
                    <li
                      key={`version-${e.kind}-${e.dep_identifier}`}
                      className="field-hint warn"
                    >
                      {t("plugins.resolve.needsOtherVersionItem")
                        .replace("{plugin}", () =>
                          e.out_of_range_providers.join(", "),
                        )
                        .replace("{dependency}", () =>
                          dependencyLabel(sharedIds, e, e.dep_identifier),
                        )
                        .replace("{range}", () => e.required_range)}
                    </li>
                  ))}
                </ul>
              </section>
            )}

            {satisfied.length > 0 && (
              <section>
                <h4>{t("plugins.resolve.satisfiedHeading")}</h4>
                <ul>
                  {satisfied.map((e) => (
                    <li
                      key={`satisfied-${e.kind}-${e.dep_identifier}`}
                      className="sub"
                    >
                      {t("plugins.resolve.satisfiedItem").replace(
                        "{dependency}",
                        () =>
                          dependencyLabel(
                            sharedIds,
                            e,
                            nameOf(e.dep_identifier),
                          ),
                      )}
                    </li>
                  ))}
                </ul>
              </section>
            )}

            <div className="plugins-resolve-actions">
              <button type="button" className="btn" onClick={onClose}>
                {t("plugins.resolve.cancel")}
              </button>
              {planMutation.isError && (
                <button type="button" className="btn" onClick={retryPlan}>
                  {t("plugins.resolve.retry")}
                </button>
              )}
              <button
                type="button"
                className="btn primary"
                disabled={busy || !serverAtRest || imports.length === 0}
                // The callbacks of a `mutate` call do not run once this dialog
                // has closed, so an answer leaves the one opened since alone.
                onClick={() =>
                  applyMutation.mutate(undefined, { onSuccess: onClose })
                }
              >
                {t("plugins.resolve.apply")}
              </button>
            </div>
          </div>
        )}
      </fieldset>
    </Modal>
  );
}

function ModrinthBrowser({
  communityId,
  serverId,
  serverAtRest,
  noun,
  plugins,
  onInstalled,
  onUpdate,
  updating,
  onClose,
  onError,
}: {
  communityId: string;
  serverId: string;
  serverAtRest: boolean;
  noun: ContentNoun;
  plugins: PluginResponse[];
  /** An install succeeded, whether or not this browser is still open. */
  onInstalled: () => void;
  onUpdate: (plugin: PluginResponse, versionId: string) => void;
  updating: boolean;
  onClose: () => void;
  onError: (error: unknown) => void;
}) {
  const [searchInput, setSearchInput] = useState("");
  const [query, setQuery] = useState("");
  const [selectedProject, setSelectedProject] = useState<string | null>(null);

  const timerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const handleSearchChange = (value: string) => {
    setSearchInput(value);
    if (timerRef.current !== null) clearTimeout(timerRef.current);
    timerRef.current = setTimeout(() => setQuery(value.trim()), 400);
  };

  useEffect(() => {
    return () => {
      if (timerRef.current !== null) clearTimeout(timerRef.current);
    };
  }, []);

  if (selectedProject !== null) {
    return (
      <ProjectDetailModal
        communityId={communityId}
        serverId={serverId}
        projectIdOrSlug={selectedProject}
        serverAtRest={serverAtRest}
        noun={noun}
        plugins={plugins}
        onBack={() => setSelectedProject(null)}
        onInstalled={onInstalled}
        onUpdate={onUpdate}
        updating={updating}
        onClose={onClose}
        onError={onError}
      />
    );
  }

  return (
    <Modal open={true} title={t("plugins.search.title")} onClose={onClose}>
      <input
        type="text"
        className="plugins-search-input"
        placeholder={t("plugins.search.placeholder")}
        aria-label={t("plugins.search.placeholder")}
        value={searchInput}
        onChange={(e) => handleSearchChange(e.target.value)}
      />
      <SearchResults
        communityId={communityId}
        serverId={serverId}
        query={query}
        noun={noun}
        onSelect={(projectId) => setSelectedProject(projectId)}
      />
    </Modal>
  );
}

function SearchResults({
  communityId,
  serverId,
  query,
  noun,
  onSelect,
}: {
  communityId: string;
  serverId: string;
  query: string;
  noun: ContentNoun;
  onSelect: (projectId: string) => void;
}) {
  const searchQuery = useQuery({
    queryKey: catalogSearchKey(communityId, serverId, query),
    queryFn: async ({ signal }) => {
      const basePath = apiPath(
        "/api/communities/{community_id}/servers/{server_id}/catalog/search",
        { community_id: communityId, server_id: serverId },
      );
      const params = query.length > 0 ? `q=${encodeURIComponent(query)}&` : "";
      const url = `${basePath}?${params}limit=20`;
      return api.get(url as typeof basePath, { signal });
    },
  });

  const searchState = classifyQueryResult(searchQuery);

  // Error only when there is nothing to show (initial load failed). A failed
  // background refetch retains `data`, so the cached list keeps rendering
  // through transient API blips.
  if (searchState.kind === "error") {
    return (
      <p className="field-error" role="alert">
        {readErrorText(searchQuery.error, noun, "browse")}
      </p>
    );
  }
  const hits = searchState.kind === "data" ? searchState.data.hits : undefined;
  return (
    <>
      <QueryStatus of={query} hidden={hits !== undefined && hits.length > 0}>
        {hits === undefined
          ? applyNoun(t("plugins.loading"), noun)
          : hits.length === 0
            ? t("plugins.search.empty")
            : t("plugins.search.count", { count: hits.length })}
      </QueryStatus>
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
                <strong>{hit.title}</strong>
                <span className="sub">
                  {t("plugins.search.by")} {hit.author} ·{" "}
                  {hit.downloads.toLocaleString()}{" "}
                  {t("plugins.search.downloads", { count: hit.downloads })}
                </span>
                <span className="sub">{hit.description}</span>
              </div>
            </button>
          ))}
        </div>
      )}
    </>
  );
}

function ProjectDetailModal({
  communityId,
  serverId,
  projectIdOrSlug,
  serverAtRest,
  noun,
  plugins,
  onBack,
  onInstalled,
  onUpdate,
  updating,
  onClose,
  onError,
}: {
  communityId: string;
  serverId: string;
  projectIdOrSlug: string;
  serverAtRest: boolean;
  noun: ContentNoun;
  plugins: PluginResponse[];
  onBack: () => void;
  onInstalled: () => void;
  onUpdate: (plugin: PluginResponse, versionId: string) => void;
  updating: boolean;
  onClose: () => void;
  onError: (error: unknown) => void;
}) {
  const { showToast } = useToast();
  const onForbidden = useOnForbidden();

  const detailQuery = useQuery({
    queryKey: catalogProjectKey(communityId, serverId, projectIdOrSlug),
    queryFn: ({ signal }) =>
      api.get(
        apiPath(
          "/api/communities/{community_id}/servers/{server_id}/catalog/projects/{project_id_or_slug}",
          {
            community_id: communityId,
            server_id: serverId,
            project_id_or_slug: projectIdOrSlug,
          },
        ),
        { signal },
      ),
  });

  const installMutation = useMutation({
    mutationFn: (versionId: string) =>
      api.post(
        apiPath(
          "/api/communities/{community_id}/servers/{server_id}/catalog/install",
          { community_id: communityId, server_id: serverId },
        ),
        {
          body: JSON.stringify({
            project_id: projectIdOrSlug,
            version_id: versionId,
          }),
        },
      ),
    onSuccess: () => {
      showToast(applyNoun(t("plugins.catalogInstalled"), noun), "success");
      onInstalled();
    },
    onError: (error) => {
      if (onForbidden(error)) return;
      onError(error);
    },
  });

  const projectId = detailQuery.data?.project.project_id ?? null;
  const installedPlugin =
    projectId !== null
      ? plugins.find((p) => p.source_project_id === projectId)
      : undefined;
  const installedVersionId = installedPlugin?.source_version_id ?? null;

  return (
    <Modal
      open={true}
      title={detailQuery.data?.project.title ?? t("plugins.search.versions")}
      onClose={onClose}
      footer={
        <button type="button" className="btn ghost" onClick={onBack}>
          {t("plugins.search.back")}
        </button>
      }
    >
      {(detailQuery.isPending || detailQuery.data !== undefined) && (
        <QueryStatus hidden={detailQuery.data !== undefined}>
          {detailQuery.data === undefined
            ? applyNoun(t("plugins.loading"), noun)
            : t("plugins.search.versionCount", {
                count: detailQuery.data.versions.length,
              })}
        </QueryStatus>
      )}
      {detailQuery.isError && (
        <p className="field-error" role="alert">
          {readErrorText(detailQuery.error, noun, "browse")}
        </p>
      )}
      {detailQuery.data !== undefined && (
        <>
          <p className="sub">{detailQuery.data.project.description}</p>
          <h3>{t("plugins.search.versions")}</h3>
          <div className="plugins-versions">
            {detailQuery.data.versions.map(
              (version: CatalogVersionResponse) => {
                const isInstalled = version.version_id === installedVersionId;
                const isOtherVersion =
                  !isInstalled && installedPlugin !== undefined;
                return (
                  <div key={version.version_id} className="plugins-version-row">
                    <div>
                      <strong>{version.version_number}</strong>
                      <span className="sub">
                        {" "}
                        {version.game_versions.join(", ")}
                      </span>
                    </div>
                    {isInstalled ? (
                      <span className="badge">
                        {t("plugins.search.installed")}
                      </span>
                    ) : (
                      <button
                        type="button"
                        className="btn sm primary"
                        disabled={
                          installMutation.isPending || updating || !serverAtRest
                        }
                        // The catalog install refuses a second version of an
                        // installed project, so the row's update moves it to
                        // this one. The callbacks of a `mutate` call do not run
                        // once this view has closed, by Back too, so an answer
                        // leaves the view opened since alone.
                        onClick={() =>
                          installedPlugin !== undefined
                            ? onUpdate(installedPlugin, version.version_id)
                            : installMutation.mutate(version.version_id, {
                                onSuccess: onClose,
                              })
                        }
                      >
                        {installMutation.isPending
                          ? t("plugins.search.installing")
                          : isOtherVersion
                            ? t("plugins.search.update")
                            : t("plugins.search.install")}
                      </button>
                    )}
                  </div>
                );
              },
            )}
          </div>
        </>
      )}
    </Modal>
  );
}

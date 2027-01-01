/**
 * Server detail — Resource pack assignment section.
 *
 * A card rendered in the Settings tab showing the current resource pack
 * assignment (or "none"), with assign/change/remove actions gated on
 * server:update and on the server at rest and released. The assign dialog
 * fetches the library list and lets the user pick a pack with optional
 * require/prompt fields.
 */

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useCallback, useEffect, useRef, useState } from "react";
import { ApiError, api } from "../api/client.ts";
import { apiPath } from "../api/path.ts";
import type { components } from "../api/schema";
import { copyToClipboard } from "../clipboard.ts";
import { Modal } from "../components/Modal.tsx";
import { useToast } from "../components/Toast.tsx";
import { humanizeBytes } from "../format.ts";
import { type TranslationKey, t } from "../i18n/index.ts";
import { supportsResourcePackOptions } from "../mcVersion.ts";
import type { Can } from "../permissions/useCan.ts";
import { useOnForbidden } from "../permissions/useOnForbidden.ts";
import { serverKey } from "./serverKey.ts";
import {
  atRestWriteRefusal,
  finalSnapshotRefusal,
  normalizeState,
  serverAssignedKey,
} from "./serverState.ts";

type ServerResponse = components["schemas"]["ServerResponse"];
type ResourcePackAssignmentResponse =
  components["schemas"]["ResourcePackAssignmentResponse"];
type ResourcePackResponse = components["schemas"]["ResourcePackResponse"];

function assignmentKey(communityId: string, serverId: string) {
  return ["resource-pack-assignment", communityId, serverId] as const;
}

function resourcePackErrorMessage(
  error: unknown,
  fallback: TranslationKey,
): TranslationKey {
  if (error instanceof ApiError) {
    if (error.reason === "server_unsettled")
      return "serverDetail.error.unsettled";
    if (error.reason === "server_not_stopped")
      return "serverDetail.error.notStopped";
    // A change the stop's Worker still holds the server for.
    if (error.reason === "server_assigned") return "common.serverAssigned";
    if (error.reason === "server_busy") return "serverDetail.error.serverBusy";
    if (error.reason === "deletion_incomplete")
      return "common.deletionIncomplete";
    if (error.reason === "not_found") return "serverDetail.resourcePack.gone";
    // Writing or reading server.properties failed, and the same action is safe
    // to retry: seed_failed for the assign's write, after the assignment
    // committed, storage_unavailable for the reads and the unassign's write,
    // before the assignment changed.
    if (
      error.reason === "seed_failed" ||
      error.reason === "storage_unavailable"
    )
      return "serverDetail.resourcePack.storageUnavailable";
    // The change would take server.properties past 4 MiB.
    if (error.reason === "file_too_large")
      return "serverDetail.error.propertiesTooLarge";
    // A Java the server may run on would misread a pack or another
    // platform-managed key in server.properties after the change.
    if (error.reason === "platform_managed_key")
      return "serverDetail.error.platformManagedKey";
  }
  return fallback;
}

// On a 404 the pack, its assignment or the server is gone: reads all three
// again. The server page then says so if it is the server.
function useRefreshIfGone(communityId: string, serverId: string) {
  const queryClient = useQueryClient();
  return (error: unknown) => {
    if (!(error instanceof ApiError) || error.reason !== "not_found") return;
    for (const queryKey of [
      ["resource-packs"],
      assignmentKey(communityId, serverId),
      serverKey(communityId, serverId),
    ]) {
      void queryClient.invalidateQueries({ queryKey });
    }
  };
}

export function ServerResourcePackSection({
  server,
  communityId,
  can,
}: {
  server: ServerResponse;
  communityId: string;
  can: Can;
}) {
  const serverId = server.id;
  const { showToast } = useToast();
  const onForbidden = useOnForbidden();
  const refreshIfGone = useRefreshIfGone(communityId, serverId);
  const queryClient = useQueryClient();

  const [assignOpen, setAssignOpen] = useState(false);
  // The assignment pending removal. An answer closes the dialog that sent it,
  // and no other opened since: each opening sets a copy of its own.
  const [removing, setRemoving] =
    useState<ResourcePackAssignmentResponse | null>(null);
  const closeRemove = (opened: ResourcePackAssignmentResponse) =>
    setRemoving((open) => (open === opened ? null : open));

  const canUpdate = can("server:update", { serverId });
  const supportsRequirePrompt = supportsResourcePackOptions(server.mc_version);
  // A change needs the server at rest and released: a stop holds its Worker
  // until the final snapshot settles (409 server_assigned).
  const writeRefusal = atRestWriteRefusal(
    normalizeState(server.observed_state),
    normalizeState(server.desired_state),
    server.assigned_worker_id !== null,
  );
  const serverAtRest = writeRefusal === null;
  const holdReason: TranslationKey =
    writeRefusal === "server_assigned"
      ? serverAssignedKey(finalSnapshotRefusal(server.final_snapshot_refusal))
      : "serverDetail.resourcePack.notAtRest";

  const assignmentQuery = useQuery({
    queryKey: assignmentKey(communityId, serverId),
    queryFn: async ({
      signal,
    }): Promise<ResourcePackAssignmentResponse | null> => {
      // "No pack assigned" is a normal state of a valid server: the API returns
      // 200 with a null body, not a 404.
      return await api.get(
        apiPath(
          "/api/communities/{community_id}/servers/{server_id}/resource-pack",
          { community_id: communityId, server_id: serverId },
        ),
        { signal },
      );
    },
  });

  const refresh = () => {
    queryClient.invalidateQueries({
      queryKey: assignmentKey(communityId, serverId),
    });
  };

  const unassign = useMutation({
    mutationFn: (_opened: ResourcePackAssignmentResponse) =>
      api.delete(
        apiPath(
          "/api/communities/{community_id}/servers/{server_id}/resource-pack",
          { community_id: communityId, server_id: serverId },
        ),
      ),
    onSuccess: (_data, opened) => {
      showToast(t("serverDetail.resourcePack.unassigned"), "success");
      closeRemove(opened);
      refresh();
    },
    onError: (error, opened) => {
      closeRemove(opened);
      if (onForbidden(error)) {
        return;
      }
      refreshIfGone(error);
      showToast(
        t(
          resourcePackErrorMessage(
            error,
            "serverDetail.resourcePack.unassignError",
          ),
        ),
        "error",
      );
    },
  });

  if (assignmentQuery.isPending) {
    return null;
  }

  // Error only when there is nothing to show (the initial load failed). A
  // failed background refetch retains `data`, so the cached assignment keeps
  // rendering through transient API blips.
  if (assignmentQuery.data === undefined) {
    return (
      <div className="card form-card">
        <h2>{t("serverDetail.resourcePack.heading")}</h2>
        <p className="field-error">
          {t("serverDetail.resourcePack.loadError")}
        </p>
      </div>
    );
  }

  const assignment = assignmentQuery.data ?? null;

  return (
    <div className="card form-card">
      <h2>{t("serverDetail.resourcePack.heading")}</h2>
      {assignment === null ? (
        <UnassignedView
          canUpdate={canUpdate}
          serverAtRest={serverAtRest}
          holdReason={holdReason}
          onAssign={() => setAssignOpen(true)}
        />
      ) : (
        <AssignedView
          assignment={assignment}
          canUpdate={canUpdate}
          serverAtRest={serverAtRest}
          holdReason={holdReason}
          supportsRequirePrompt={supportsRequirePrompt}
          onChange={() => setAssignOpen(true)}
          onRemove={() => setRemoving({ ...assignment })}
        />
      )}
      {assignOpen && (
        <AssignDialog
          communityId={communityId}
          serverId={serverId}
          initialPackId={assignment?.resource_pack.id}
          initialRequire={assignment?.require_resource_pack}
          initialPrompt={assignment?.resource_pack_prompt ?? undefined}
          supportsRequirePrompt={supportsRequirePrompt}
          onSuccess={() => {
            showToast(t("serverDetail.resourcePack.assigned"), "success");
            refresh();
          }}
          onClose={() => setAssignOpen(false)}
        />
      )}
      <Modal
        open={removing !== null}
        title={t("serverDetail.resourcePack.removeDialog.title")}
        onClose={() => setRemoving(null)}
        footer={
          <>
            <button
              type="button"
              className="btn ghost"
              onClick={() => setRemoving(null)}
            >
              {t("common.cancel")}
            </button>
            <button
              type="button"
              className="btn danger"
              disabled={unassign.isPending}
              onClick={() => {
                if (removing !== null) {
                  unassign.mutate(removing);
                }
              }}
            >
              {t("serverDetail.resourcePack.removeDialog.confirm")}
            </button>
          </>
        }
      >
        <p>{t("serverDetail.resourcePack.removeDialog.body")}</p>
      </Modal>
    </div>
  );
}

function UnassignedView({
  canUpdate,
  serverAtRest,
  holdReason,
  onAssign,
}: {
  canUpdate: boolean;
  serverAtRest: boolean;
  holdReason: TranslationKey;
  onAssign: () => void;
}) {
  return (
    <>
      <p className="sub">{t("serverDetail.resourcePack.none")}</p>
      {canUpdate && (
        <>
          <button
            type="button"
            className="btn primary"
            disabled={!serverAtRest}
            onClick={onAssign}
          >
            {t("serverDetail.resourcePack.assign")}
          </button>
          {!serverAtRest && <p className="field-hint">{t(holdReason)}</p>}
        </>
      )}
    </>
  );
}

function AssignedView({
  assignment,
  canUpdate,
  serverAtRest,
  holdReason,
  supportsRequirePrompt,
  onChange,
  onRemove,
}: {
  assignment: ResourcePackAssignmentResponse;
  canUpdate: boolean;
  serverAtRest: boolean;
  holdReason: TranslationKey;
  supportsRequirePrompt: boolean;
  onChange: () => void;
  onRemove: () => void;
}) {
  const pack = assignment.resource_pack;

  const [copied, setCopied] = useState(false);
  const copyTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  useEffect(() => {
    return () => {
      if (copyTimerRef.current !== null) clearTimeout(copyTimerRef.current);
    };
  }, []);
  const handleCopy = useCallback(() => {
    if (copyTimerRef.current !== null) clearTimeout(copyTimerRef.current);
    copyToClipboard(pack.download_url).then(
      () => {
        setCopied(true);
        copyTimerRef.current = setTimeout(() => setCopied(false), 1500);
      },
      () => {
        setCopied(false);
      },
    );
  }, [pack.download_url]);

  return (
    <>
      <dl className="kv">
        <dt>{t("serverDetail.resourcePack.name")}</dt>
        <dd>{pack.display_name}</dd>
        <dt>{t("serverDetail.resourcePack.filename")}</dt>
        <dd>{pack.filename}</dd>
        <dt>{t("serverDetail.resourcePack.size")}</dt>
        <dd>{humanizeBytes(pack.size_bytes)}</dd>
        <dt>{t("serverDetail.resourcePack.sha1")}</dt>
        <dd title={pack.sha1_hash}>{pack.sha1_hash}</dd>
        <dt>{t("serverDetail.resourcePack.url")}</dt>
        <dd>
          <button
            type="button"
            className="badge copyable"
            title={pack.download_url}
            onClick={handleCopy}
          >
            {copied
              ? t("serverDetail.resourcePack.urlCopied")
              : pack.download_url}
          </button>
        </dd>
        {supportsRequirePrompt && (
          <>
            <dt>{t("serverDetail.resourcePack.required")}</dt>
            <dd>
              {t(
                assignment.require_resource_pack
                  ? "serverDetail.resourcePack.required"
                  : "serverDetail.resourcePack.notRequired",
              )}
            </dd>
            <dt>{t("serverDetail.resourcePack.prompt")}</dt>
            <dd>
              {assignment.resource_pack_prompt ??
                t("serverDetail.resourcePack.promptNone")}
            </dd>
          </>
        )}
      </dl>
      {canUpdate && (
        <div className="actions">
          <button
            type="button"
            className="btn"
            disabled={!serverAtRest}
            onClick={onChange}
          >
            {t("serverDetail.resourcePack.change")}
          </button>
          <button
            type="button"
            className="btn danger"
            disabled={!serverAtRest}
            onClick={onRemove}
          >
            {t("serverDetail.resourcePack.remove")}
          </button>
          {!serverAtRest && <p className="field-hint">{t(holdReason)}</p>}
        </div>
      )}
    </>
  );
}

function AssignDialog({
  communityId,
  serverId,
  initialPackId,
  initialRequire,
  initialPrompt,
  supportsRequirePrompt,
  onSuccess,
  onClose,
}: {
  communityId: string;
  serverId: string;
  initialPackId?: string;
  initialRequire?: boolean;
  initialPrompt?: string;
  supportsRequirePrompt: boolean;
  /** The pack was assigned, whether or not this dialog is still open. */
  onSuccess: () => void;
  onClose: () => void;
}) {
  const { showToast } = useToast();
  const onForbidden = useOnForbidden();
  const refreshIfGone = useRefreshIfGone(communityId, serverId);
  const queryClient = useQueryClient();
  const [selectedId, setSelectedId] = useState(initialPackId ?? "");
  const [requirePack, setRequirePack] = useState(initialRequire ?? false);
  const [prompt, setPrompt] = useState(initialPrompt ?? "");

  const packsQuery = useQuery({
    queryKey: ["resource-packs"],
    queryFn: ({ signal }) => api.get("/api/resource-packs", { signal }),
  });

  const assign = useMutation({
    mutationFn: () =>
      api.post(
        apiPath(
          "/api/communities/{community_id}/servers/{server_id}/resource-pack",
          { community_id: communityId, server_id: serverId },
        ),
        {
          body: JSON.stringify({
            resource_pack_id: selectedId,
            require_resource_pack: supportsRequirePrompt ? requirePack : false,
            resource_pack_prompt: supportsRequirePrompt
              ? prompt.trim() || null
              : null,
          }),
        },
      ),
    onSuccess,
    onError: (error) => {
      if (onForbidden(error)) {
        return;
      }
      if (error instanceof ApiError && error.reason === "seed_failed") {
        // The assignment committed before the write failed: show it.
        queryClient.invalidateQueries({
          queryKey: assignmentKey(communityId, serverId),
        });
      }
      refreshIfGone(error);
      showToast(
        t(
          resourcePackErrorMessage(
            error,
            "serverDetail.resourcePack.assignError",
          ),
        ),
        "error",
      );
    },
  });

  const packs: ResourcePackResponse[] = packsQuery.data?.resource_packs ?? [];
  // A pack that has left the library has no option to show as selected.
  const selectable = packs.some((pack) => pack.id === selectedId);

  return (
    <Modal
      open={true}
      title={t("serverDetail.resourcePack.assignDialog.title")}
      onClose={onClose}
      footer={
        <>
          <button type="button" className="btn ghost" onClick={onClose}>
            {t("common.cancel")}
          </button>
          <button
            type="button"
            className="btn primary"
            disabled={!selectable || assign.isPending}
            // The callbacks of a `mutate` call do not run once this dialog has
            // closed, so an answer leaves the one opened since alone.
            onClick={() =>
              assign.mutate(undefined, {
                onSuccess: onClose,
                onError: (error) => {
                  if (error instanceof ApiError && error.status === 403) {
                    onClose();
                  }
                },
              })
            }
          >
            {t("serverDetail.resourcePack.assignDialog.submit")}
          </button>
        </>
      }
    >
      {packsQuery.isPending ? (
        <p className="sub">
          {t("serverDetail.resourcePack.assignDialog.loading")}
        </p>
      ) : packsQuery.data === undefined ? (
        <p className="field-error" role="alert">
          {t("resourcePacks.loadError")}
        </p>
      ) : packs.length === 0 ? (
        <p className="sub">
          {t("serverDetail.resourcePack.assignDialog.empty")}
        </p>
      ) : (
        <>
          <label className="field">
            {t("serverDetail.resourcePack.assignDialog.select")}
            <select
              value={selectedId}
              onChange={(e) => setSelectedId(e.target.value)}
            >
              <option value="">
                {t("serverDetail.resourcePack.assignDialog.selectPlaceholder")}
              </option>
              {packs.map((pack) => (
                <option key={pack.id} value={pack.id}>
                  {pack.display_name} ({humanizeBytes(pack.size_bytes)})
                </option>
              ))}
            </select>
          </label>
          {supportsRequirePrompt && (
            <>
              <label className="field">
                <span className="field-inline">
                  <input
                    type="checkbox"
                    checked={requirePack}
                    onChange={(e) => setRequirePack(e.target.checked)}
                  />
                  {t("serverDetail.resourcePack.assignDialog.require")}
                </span>
              </label>
              <label className="field">
                {t("serverDetail.resourcePack.assignDialog.prompt")}
                <input
                  type="text"
                  value={prompt}
                  onChange={(e) => setPrompt(e.target.value)}
                />
              </label>
            </>
          )}
        </>
      )}
    </Modal>
  );
}

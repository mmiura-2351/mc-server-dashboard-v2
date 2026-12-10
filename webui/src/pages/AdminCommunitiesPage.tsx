import {
  keepPreviousData,
  useMutation,
  useQuery,
  useQueryClient,
} from "@tanstack/react-query";
import { useId, useState } from "react";
import {
  ADMIN_COMMUNITIES_KEY,
  adminCommunitiesListKey,
  adminCommunityServersKey,
} from "../api/adminQueryKeys.ts";
import { ApiError, api } from "../api/client.ts";
import { MAX_NAME_LENGTH, nameFits } from "../api/limits.ts";
import { apiPath } from "../api/path.ts";
import type { components } from "../api/schema";
import { ConfirmDialog } from "../components/ConfirmDialog.tsx";
import { Modal } from "../components/Modal.tsx";
import { ResizableTable } from "../components/ResizableColumns.tsx";
import { useToast } from "../components/Toast.tsx";
import { useServerToast } from "../components/useServerToast.ts";
import { type TranslationKey, t } from "../i18n/index.ts";
import { classifyQueryResult } from "../queryState.ts";
import { lifecycleErrorMessage } from "./lifecycleErrors.ts";
import { serverSettingsErrorPresentation } from "./serverSettingsErrorPresentation.ts";
import {
  actionApplies,
  atRestWriteRefusal,
  type FinalSnapshotRefusal,
  finalSnapshotRefusal,
  normalizeState,
  statePill,
} from "./serverState.ts";
import { useOffsetParam } from "./urlState.ts";
import { transitionalState } from "./useLifecycleMutation.ts";

// Platform admin Communities page (WEBUI_SPEC.md 6.12): list ALL communities and
// provision new ones (name + initial owner). The listing reads the platform-axis
// endpoint GET /admin/communities (#489) — admin sees every community with its
// member/server counts, regardless of membership — paginated like
// GET /admin/users.
// Provision (and delete) invalidate both this admin list and the membership-
// scoped ["communities"] query the community switcher reuses.
//
// A community that still has servers cannot be deleted (409
// community_has_servers, #3218), so its Delete is held and it offers its
// servers instead (#3275): the admin routes under
// /admin/communities/{cid}/servers list them with their name and state only,
// and stop or delete one, member or not (SECURITY.md Section 7).

type AdminCommunityResponse = components["schemas"]["AdminCommunityResponse"];
type AdminServerResponse = components["schemas"]["AdminServerResponse"];
type AdminUserResponse = components["schemas"]["AdminUserResponse"];

// The API caps a single page at 100 and defaults to 50 (admin_communities.py).
const PAGE_SIZE = 50;

function communitiesUrl(offset: number): "/api/admin/communities" {
  const params = new URLSearchParams({
    limit: String(PAGE_SIZE),
    offset: String(offset),
  });
  return `/api/admin/communities?${params.toString()}` as "/api/admin/communities";
}

export function AdminCommunitiesPage() {
  const queryClient = useQueryClient();
  const { showToast } = useToast();
  const [provisionOpen, setProvisionOpen] = useState(false);
  // Page offset lives in `?offset=N` (#514) so Back restores the prior page.
  const [offset, setOffset] = useOffsetParam();
  const [deleteTarget, setDeleteTarget] =
    useState<AdminCommunityResponse | null>(null);
  const [serversTarget, setServersTarget] =
    useState<AdminCommunityResponse | null>(null);

  const communities = useQuery({
    queryKey: adminCommunitiesListKey(PAGE_SIZE, offset),
    queryFn: ({ signal }) => api.get(communitiesUrl(offset), { signal }),
    placeholderData: keepPreviousData,
  });
  const communitiesState = classifyQueryResult(communities);

  const invalidate = () => {
    queryClient.invalidateQueries({ queryKey: ADMIN_COMMUNITIES_KEY });
    // The membership-scoped switcher list shares this key.
    queryClient.invalidateQueries({ queryKey: ["communities"] });
  };

  const remove = useMutation({
    mutationFn: (id: string) =>
      api.delete(
        apiPath("/api/communities/{community_id}", { community_id: id }),
      ),
    onSuccess: () => {
      showToast(t("admin.communities.deleted"), "success");
      invalidate();
    },
    onError: (err) => {
      const reason = err instanceof ApiError ? err.reason : undefined;
      if (reason === "not_found") {
        showToast(t("admin.communities.deleted"), "success");
        invalidate();
        return;
      }
      // 409 community_has_servers: the API never deletes a community that still
      // holds servers (#3218), so say what has to happen first. Delete is held
      // while the listed count is above zero; this is a count read before a
      // server was created.
      showToast(
        t(
          reason === "community_has_servers"
            ? "admin.communities.deleteHasServers"
            : "admin.communities.deleteError",
        ),
        "error",
      );
    },
  });

  const onConfirmDelete = () => {
    if (deleteTarget === null) {
      return;
    }
    const target = deleteTarget;
    setDeleteTarget(null);
    remove.mutate(target.id);
  };

  const total = communities.data?.total ?? 0;
  const rows = communities.data?.communities ?? [];
  const hasNext = offset + PAGE_SIZE < total;
  const rangeFrom = total === 0 ? 0 : offset + 1;
  const rangeTo = offset + rows.length;

  return (
    <div className="admin-communities">
      <div className="page-head">
        <div>
          <h1>{t("page.adminCommunities")}</h1>
          <div className="sub">{t("admin.communities.subtitle")}</div>
        </div>
        <div className="actions">
          <button
            type="button"
            className="btn primary"
            onClick={() => setProvisionOpen(true)}
          >
            {t("admin.communities.provision")}
          </button>
        </div>
      </div>

      {communitiesState.kind === "pending" ? (
        <p className="sub" role="status">
          {t("admin.communities.loading")}
        </p>
      ) : /* Error only when there is nothing to show (initial load failed).
           A failed background refetch retains `data`, so the cached page
           keeps rendering through transient API blips (#1805). */
      communitiesState.kind === "error" ? (
        <p className="field-error" role="alert">
          {t("admin.communities.loadError")}
        </p>
      ) : (
        <CommunityTable
          communities={rows}
          pending={remove.isPending}
          onDelete={setDeleteTarget}
          onServers={setServersTarget}
        />
      )}

      <div className="users-paging">
        <button
          type="button"
          className="btn sm ghost"
          disabled={offset === 0 || communities.isFetching}
          onClick={() => setOffset(Math.max(0, offset - PAGE_SIZE))}
        >
          {t("admin.communities.prev")}
        </button>
        <span className="sub">
          {t("admin.communities.range", {
            from: rangeFrom,
            to: rangeTo,
            total,
          })}
        </span>
        <button
          type="button"
          className="btn sm ghost"
          disabled={!hasNext || communities.isFetching}
          onClick={() => setOffset(offset + PAGE_SIZE)}
        >
          {t("admin.communities.next")}
        </button>
      </div>

      <ProvisionDialog
        open={provisionOpen}
        onClose={() => setProvisionOpen(false)}
        onProvisioned={() => {
          setProvisionOpen(false);
          showToast(t("admin.communities.provisioned"), "success");
          invalidate();
        }}
      />

      <ConfirmDialog
        open={deleteTarget !== null}
        title={t("admin.communities.deleteTitle")}
        body={t("admin.communities.deleteBody")}
        confirmPhrase={deleteTarget?.name ?? ""}
        confirmLabel={t("admin.communities.deleteConfirm")}
        promptLabel={t("admin.communities.deletePrompt")}
        onConfirm={onConfirmDelete}
        onClose={() => setDeleteTarget(null)}
      />

      <CommunityServersDialog
        community={serversTarget}
        onClose={() => setServersTarget(null)}
      />
    </div>
  );
}

function CommunityTable({
  communities,
  pending,
  onDelete,
  onServers,
}: {
  communities: AdminCommunityResponse[];
  pending: boolean;
  onDelete: (community: AdminCommunityResponse) => void;
  onServers: (community: AdminCommunityResponse) => void;
}) {
  if (communities.length === 0) {
    return <p className="sub">{t("admin.communities.empty")}</p>;
  }
  return (
    <div className="card" style={{ padding: 0 }}>
      <ResizableTable storageKey="mcsd.colw.admin-communities" className="data">
        <thead>
          <tr>
            <th>{t("admin.communities.colName")}</th>
            <th>{t("admin.communities.colId")}</th>
            <th className="num">{t("admin.communities.colMembers")}</th>
            <th className="num">{t("admin.communities.colServers")}</th>
            <th>{t("admin.communities.colActions")}</th>
          </tr>
        </thead>
        <tbody>
          {communities.map((c) => (
            <tr key={c.id}>
              <td>
                <strong>{c.name}</strong>
              </td>
              <td className="mono" title={c.id}>
                {c.id}
              </td>
              <td className="num">{c.member_count}</td>
              <td className="num">{c.server_count}</td>
              <td className="row-actions">
                {c.server_count > 0 && (
                  <button
                    type="button"
                    className="btn sm"
                    onClick={() => onServers(c)}
                  >
                    {t("admin.communities.servers")}
                  </button>
                )}
                <button
                  type="button"
                  className="btn sm danger"
                  disabled={pending || c.server_count > 0}
                  aria-describedby={
                    c.server_count > 0 ? deleteHeldId(c.id) : undefined
                  }
                  onClick={() => onDelete(c)}
                >
                  {t("admin.communities.delete")}
                </button>
                {c.server_count > 0 && (
                  <div className="field-hint" id={deleteHeldId(c.id)}>
                    {t("admin.communities.deleteNeedsEmpty")}
                  </div>
                )}
              </td>
            </tr>
          ))}
        </tbody>
      </ResizableTable>
    </div>
  );
}

function deleteHeldId(communityId: string): string {
  return `admin-community-delete-held-${communityId}`;
}

// The servers of one community, for a platform admin who need not be a member
// (#3275): name and state only, with Stop and Delete offered where the member
// controls offer them. No live stream: the community stream is
// membership-scoped, so each stop and delete refetches instead.
function CommunityServersDialog({
  community,
  onClose,
}: {
  community: AdminCommunityResponse | null;
  onClose: () => void;
}) {
  const queryClient = useQueryClient();
  const { showToast } = useToast();
  const communityId = community?.id ?? "";
  const [deleteTarget, setDeleteTarget] = useState<AdminServerResponse | null>(
    null,
  );

  const servers = useQuery({
    queryKey: adminCommunityServersKey(communityId),
    queryFn: ({ signal }) =>
      api.get(
        apiPath("/api/admin/communities/{community_id}/servers", {
          community_id: communityId,
        }),
        { signal },
      ),
    enabled: community !== null,
  });
  const serversState = classifyQueryResult(servers);

  const remove = useMutation({
    mutationFn: (serverId: string) =>
      api.delete(
        apiPath("/api/admin/communities/{community_id}/servers/{server_id}", {
          community_id: communityId,
          server_id: serverId,
        }),
      ),
    onSuccess: () => showToast(t("serverDetail.deleted"), "success"),
    onError: (error) =>
      showToast(
        t(
          serverSettingsErrorPresentation(
            error instanceof ApiError ? error.reason : undefined,
          ).key,
        ),
        "error",
      ),
    // The prefix covers this listing and the page's counts.
    onSettled: () =>
      queryClient.invalidateQueries({ queryKey: ADMIN_COMMUNITIES_KEY }),
  });

  const onConfirmDelete = () => {
    if (deleteTarget === null) {
      return;
    }
    const target = deleteTarget;
    setDeleteTarget(null);
    remove.mutate(target.id);
  };

  return (
    <>
      <Modal
        open={community !== null}
        title={t("admin.communities.serversTitle", {
          name: community?.name ?? "",
        })}
        onClose={onClose}
        footer={
          <button type="button" className="btn ghost" onClick={onClose}>
            {t("common.close")}
          </button>
        }
      >
        <p className="sub">{t("admin.communities.serversHint")}</p>
        {serversState.kind === "pending" ? (
          <p className="sub" role="status">
            {t("admin.communities.serversLoading")}
          </p>
        ) : serversState.kind === "error" ? (
          <p className="field-error" role="alert">
            {t("admin.communities.serversLoadError")}
          </p>
        ) : serversState.data.length === 0 ? (
          <p className="sub">{t("admin.communities.serversEmpty")}</p>
        ) : (
          <table className="data">
            <thead>
              <tr>
                <th>{t("admin.communities.colName")}</th>
                <th>{t("admin.communities.colState")}</th>
                <th>{t("admin.communities.colActions")}</th>
              </tr>
            </thead>
            <tbody>
              {serversState.data.map((server) => (
                <AdminServerRow
                  key={server.id}
                  communityId={communityId}
                  server={server}
                  deletePending={remove.isPending}
                  onDelete={setDeleteTarget}
                />
              ))}
            </tbody>
          </table>
        )}
      </Modal>

      <ConfirmDialog
        open={deleteTarget !== null}
        title={t("serverDetail.delete.dialogTitle")}
        body={t("serverDetail.delete.dialogBody")}
        confirmPhrase={deleteTarget?.name ?? ""}
        confirmLabel={t("serverDetail.delete.confirm")}
        promptLabel={t("serverDetail.delete.prompt")}
        onConfirm={onConfirmDelete}
        onClose={() => setDeleteTarget(null)}
      />
    </>
  );
}

// The members' stop messages, except the one that sends the reader to the
// server's page, which a non-member admin cannot open (#4282). The refusal
// words a held server's stop apart, as on the member pages (#4344).
function adminStopErrorMessage(
  error: unknown,
  refusal: FinalSnapshotRefusal | null,
): TranslationKey {
  const key = lifecycleErrorMessage(error, "stop", refusal);
  return key === "dashboard.lifecycle.finalSnapshotRefused"
    ? "admin.communities.stopFinalSnapshotRefused"
    : key;
}

function AdminServerRow({
  communityId,
  server,
  deletePending,
  onDelete,
}: {
  communityId: string;
  server: AdminServerResponse;
  deletePending: boolean;
  onDelete: (server: AdminServerResponse) => void;
}) {
  const queryClient = useQueryClient();
  const { showToast } = useToast();
  const showServerToast = useServerToast();
  const deleteHeldReasonId = useId();

  // One stop per server, as the member route runs it; it can take minutes, so
  // the row reads stopping until the stop answers and the refetch lands.
  const stop = useMutation({
    mutationFn: () =>
      api.post(
        apiPath(
          "/api/admin/communities/{community_id}/servers/{server_id}/stop",
          { community_id: communityId, server_id: server.id },
        ),
      ),
    onError: (error) =>
      showServerToast(
        server,
        t(
          adminStopErrorMessage(
            error,
            finalSnapshotRefusal(server.final_snapshot_refusal),
          ),
        ),
        "error",
      ),
    onSettled: () =>
      queryClient.invalidateQueries({
        queryKey: adminCommunityServersKey(communityId),
      }),
  });

  // The hold of a server whose world a host found damaged (#3204), cleared
  // once the world is recovered (STORAGE.md Section 4.7).
  const clearTorn = useMutation({
    mutationFn: () =>
      api.post(
        apiPath(
          "/api/admin/communities/{community_id}/servers/{server_id}/clear-torn-working-set",
          { community_id: communityId, server_id: server.id },
        ),
      ),
    onSuccess: () => showToast(t("admin.communities.tornCleared"), "success"),
    onError: () => showToast(t("admin.communities.tornClearError"), "error"),
    onSettled: () =>
      queryClient.invalidateQueries({
        queryKey: adminCommunityServersKey(communityId),
      }),
  });

  const tornWorker = server.working_set_torn_worker_id ?? null;
  const state = normalizeState(server.observed_state);
  const pill = statePill(stop.isPending ? transitionalState("stop") : state);
  const stopApplies = actionApplies(
    "stop",
    state,
    server.desired_state,
    server.worker_assigned,
  );
  // The API deletes a server only at rest with no Worker assigned, so Delete is
  // held wherever it refuses, with the reason, as on the server's own danger
  // zone: a stop holds its Worker until the final snapshot settles (409
  // server_assigned), and a running intent no Worker has taken is not at rest
  // (409 server_not_stopped, #4428).
  const deleteHeld =
    atRestWriteRefusal(state, server.desired_state, server.worker_assigned) !==
    null;

  return (
    <tr>
      <td>
        <strong>{server.name}</strong>
      </td>
      <td>
        <span className={`pill ${pill.className}${pill.blink ? " blink" : ""}`}>
          {t(pill.labelKey)}
        </span>
        {tornWorker !== null && (
          <div className="field-hint">
            {t("admin.communities.tornHeld", { worker: tornWorker })}
          </div>
        )}
      </td>
      <td className="row-actions">
        <button
          type="button"
          className="btn sm"
          disabled={stop.isPending || !stopApplies}
          onClick={() => stop.mutate()}
        >
          {t("dashboard.stop")}
        </button>
        <button
          type="button"
          className="btn sm danger"
          disabled={deletePending || stop.isPending || deleteHeld}
          aria-describedby={deleteHeld ? deleteHeldReasonId : undefined}
          onClick={() => onDelete(server)}
        >
          {t("serverDetail.delete")}
        </button>
        {tornWorker !== null && (
          <button
            type="button"
            className="btn sm"
            disabled={clearTorn.isPending}
            onClick={() => clearTorn.mutate()}
          >
            {t("admin.communities.tornClear")}
          </button>
        )}
        {deleteHeld && (
          <div className="field-hint" id={deleteHeldReasonId}>
            {t(
              server.worker_assigned
                ? "serverDetail.danger.deleteAwaitsRelease"
                : "serverDetail.danger.deleteNotAtRest",
            )}
          </div>
        )}
      </td>
    </tr>
  );
}

// Map a provision rejection to a specific inline message. The provision
// endpoint returns 409 name_taken, 422 invalid_name, 422 owner_not_found and
// 422 invalid_owner_user_id (communities.py). The owner picker only ever sends a
// known id, so invalid_owner_user_id falls through to the generic message.
function provisionErrorMessage(error: unknown): string {
  if (error instanceof ApiError) {
    if (error.reason === "name_taken") {
      return t("admin.communities.errNameTaken");
    }
    if (error.reason === "invalid_name") {
      return t("admin.communities.errInvalidName");
    }
    if (error.reason === "owner_not_found") {
      return t("admin.communities.errOwnerNotFound");
    }
  }
  return t("admin.communities.errGeneric");
}

function ProvisionDialog({
  open,
  onClose,
  onProvisioned,
}: {
  open: boolean;
  onClose: () => void;
  onProvisioned: () => void;
}) {
  const [name, setName] = useState("");
  const [ownerId, setOwnerId] = useState("");
  const [error, setError] = useState<string | null>(null);

  // Owner picker source: GET /admin/users is the only listing endpoint
  // (admin-only, paginated; max limit=100, default 50 — admin_users.py). The
  // provision API takes a user UUID, so the picker shows username/email and
  // submits the selected user's id. Request the max page so deployments with
  // >50 accounts are not silently truncated; when total exceeds it we surface a
  // hint below. Only fetched while open.
  const users = useQuery({
    queryKey: ["users"],
    queryFn: ({ signal }) =>
      api.get("/api/admin/users?limit=100&offset=0" as "/api/admin/users", {
        signal,
      }),
    enabled: open,
  });

  const close = () => {
    setName("");
    setOwnerId("");
    setError(null);
    onClose();
  };

  const provision = useMutation({
    mutationFn: (body: { name: string; owner_user_id: string }) =>
      api.post("/api/communities", { body: JSON.stringify(body) }),
    onSuccess: () => {
      setName("");
      setOwnerId("");
      setError(null);
      onProvisioned();
    },
    onError: (err) => {
      setError(provisionErrorMessage(err));
    },
  });

  const submit = () => {
    const trimmed = name.trim();
    if (trimmed.length === 0) {
      setError(t("admin.communities.errNameRequired"));
      return;
    }
    if (!nameFits(trimmed)) {
      setError(t("common.nameTooLong", { max: MAX_NAME_LENGTH }));
      return;
    }
    if (ownerId.length === 0) {
      setError(t("admin.communities.errOwnerRequired"));
      return;
    }
    setError(null);
    provision.mutate({ name: trimmed, owner_user_id: ownerId });
  };

  const userList: AdminUserResponse[] = users.data?.users ?? [];
  // The API caps the page at 100; if more accounts exist, the owner picker is
  // incomplete — say so rather than silently omitting the later users (#476).
  const userTotal = users.data?.total ?? 0;
  const usersTruncated = userTotal > userList.length;

  return (
    <Modal
      open={open}
      title={t("admin.communities.dialogTitle")}
      onClose={close}
      footer={
        <>
          <button type="button" className="btn ghost" onClick={close}>
            {t("common.cancel")}
          </button>
          <button
            type="button"
            className="btn primary"
            disabled={provision.isPending}
            onClick={submit}
          >
            {t("admin.communities.provisionSubmit")}
          </button>
        </>
      }
    >
      <label className="field">
        {t("admin.communities.nameLabel")}
        <input
          type="text"
          value={name}
          placeholder={t("admin.communities.namePlaceholder")}
          onChange={(e) => setName(e.target.value)}
        />
      </label>
      <label className="field">
        {t("admin.communities.ownerLabel")}
        <select
          value={ownerId}
          disabled={users.isPending || users.isError}
          onChange={(e) => setOwnerId(e.target.value)}
        >
          <option value="">{t("admin.communities.ownerPlaceholder")}</option>
          {userList.map((u) => (
            <option key={u.id} value={u.id}>
              {u.username} ({u.email})
            </option>
          ))}
        </select>
      </label>
      <div className="hint">{t("admin.communities.ownerHint")}</div>
      {usersTruncated && (
        <div className="hint">
          {t("admin.communities.usersTruncated", {
            n: userList.length,
            total: userTotal,
          })}
        </div>
      )}
      {users.isError && (
        <span className="field-error">
          {t("admin.communities.usersLoadError")}
        </span>
      )}
      {error !== null && <span className="field-error">{error}</span>}
    </Modal>
  );
}

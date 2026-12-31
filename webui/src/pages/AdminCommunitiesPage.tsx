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
import { ActionButton } from "../components/ActionControl.tsx";
import { ConfirmDialog } from "../components/ConfirmDialog.tsx";
import {
  FieldError,
  type FormError,
  fieldErrorProps,
} from "../components/FieldError.tsx";
import { Modal } from "../components/Modal.tsx";
import { PageTitle } from "../components/PageTitle.tsx";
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
import { useLastPageWithRows, useOffsetParam } from "./urlState.ts";
import { transitionalState } from "./useLifecycleMutation.ts";

// Platform admin Communities page (WEBUI_SPEC.md 6.12): list ALL communities,
// member or not, and provision and delete them.
//
// A community that still has servers cannot be deleted (409
// community_has_servers), so its Delete is held and it offers its servers
// instead: the admin routes under /admin/communities/{cid}/servers list them,
// with none of a server's content, and stop or delete one, member or not
// (SECURITY.md Section 7).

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
  // Page offset lives in `?offset=N` so Back restores the prior page.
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
  useLastPageWithRows(communities, PAGE_SIZE, [offset, setOffset]);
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
      // The API never deletes a community that still holds servers. Delete is
      // held while the listed count is above zero, so this is a count read
      // before a server was created.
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
          <PageTitle page={t("page.adminCommunities")} />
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
      ) : /* Error only when there is nothing to show: a failed background
           refetch keeps `data`, so the cached page keeps rendering. */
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
        <ActionButton
          type="button"
          className="btn sm ghost"
          disabled={offset === 0 || communities.isFetching}
          onClick={() => setOffset(Math.max(0, offset - PAGE_SIZE))}
        >
          {t("admin.communities.prev")}
        </ActionButton>
        <span className="sub">
          {t("admin.communities.range", {
            from: rangeFrom,
            to: rangeTo,
            total,
          })}
        </span>
        <ActionButton
          type="button"
          className="btn sm ghost"
          disabled={!hasNext || communities.isFetching}
          onClick={() => setOffset(offset + PAGE_SIZE)}
        >
          {t("admin.communities.next")}
        </ActionButton>
      </div>

      {provisionOpen && (
        <ProvisionDialog
          onClose={() => setProvisionOpen(false)}
          onProvisioned={() => {
            showToast(t("admin.communities.provisioned"), "success");
            invalidate();
          }}
        />
      )}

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
                <ActionButton
                  type="button"
                  className="btn sm danger"
                  disabled={pending || c.server_count > 0}
                  aria-describedby={
                    c.server_count > 0 ? deleteHeldId(c.id) : undefined
                  }
                  onClick={() => onDelete(c)}
                >
                  {t("admin.communities.delete")}
                </ActionButton>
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

// The servers of one community, for a platform admin who need not be a member:
// Stop and Delete are offered where the member controls offer them. No live
// stream: the community stream is membership-scoped, so each action refetches
// instead.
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
        <ol className="sub hint-list">
          <li>{t("admin.communities.serversStepStop")}</li>
          <li>{t("admin.communities.serversStepDelete")}</li>
          <li>{t("admin.communities.serversStepCommunity")}</li>
        </ol>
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
// server's page, which a non-member admin cannot open. The refusal words a held
// server's stop apart, as on the member pages.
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

  // The hold of a server whose world a host found damaged, cleared once the
  // world is recovered (STORAGE.md Section 4.7).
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
  // (409 server_not_stopped).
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
        <ActionButton
          type="button"
          className="btn sm"
          disabled={stop.isPending || !stopApplies}
          onClick={() => stop.mutate()}
        >
          {t("dashboard.stop")}
        </ActionButton>
        <ActionButton
          type="button"
          className="btn sm danger"
          disabled={deletePending || stop.isPending || deleteHeld}
          aria-describedby={deleteHeld ? deleteHeldReasonId : undefined}
          onClick={() => onDelete(server)}
        >
          {t("serverDetail.delete")}
        </ActionButton>
        {tornWorker !== null && (
          <ActionButton
            type="button"
            className="btn sm"
            disabled={clearTorn.isPending}
            onClick={() => clearTorn.mutate()}
          >
            {t("admin.communities.tornClear")}
          </ActionButton>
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

// Map a provision rejection to its inline message (communities.py). The owner
// picker only ever sends a known id, so invalid_owner_user_id falls through to
// the generic message.
function provisionError(error: unknown): FormError<"name" | "owner"> {
  if (error instanceof ApiError) {
    if (error.reason === "name_taken") {
      return { message: t("admin.communities.errNameTaken"), fields: ["name"] };
    }
    if (error.reason === "invalid_name") {
      return {
        message: t("admin.communities.errInvalidName"),
        fields: ["name"],
      };
    }
    if (error.reason === "owner_not_found") {
      return {
        message: t("admin.communities.errOwnerNotFound"),
        fields: ["owner"],
      };
    }
  }
  return { message: t("admin.communities.errGeneric"), fields: [] };
}

// Mounted for one opening: its state starts empty, and an answer that comes after
// it is closed leaves the dialog opened next alone.
function ProvisionDialog({
  onClose,
  onProvisioned,
}: {
  onClose: () => void;
  /** The community was created, whether or not this dialog is still open. */
  onProvisioned: () => void;
}) {
  const [name, setName] = useState("");
  const [ownerId, setOwnerId] = useState("");
  const [error, setError] = useState<FormError<"name" | "owner"> | null>(null);
  const errorId = useId();

  // The provision API takes a user UUID, so the picker shows username/email and
  // submits the id. It requests one page of the most the API serves at once
  // (admin_users.py); when more accounts exist, a hint below says so.
  const users = useQuery({
    queryKey: ["users"],
    queryFn: ({ signal }) =>
      api.get("/api/admin/users?limit=100&offset=0" as "/api/admin/users", {
        signal,
      }),
  });

  const provision = useMutation({
    mutationFn: (body: { name: string; owner_user_id: string }) =>
      api.post("/api/communities", { body: JSON.stringify(body) }),
    onSuccess: onProvisioned,
    onError: (err) => {
      setError(provisionError(err));
    },
  });

  const submit = () => {
    const trimmed = name.trim();
    if (trimmed.length === 0) {
      setError({
        message: t("admin.communities.errNameRequired"),
        fields: ["name"],
      });
      return;
    }
    if (!nameFits(trimmed)) {
      setError({
        message: t("common.nameTooLong", { max: MAX_NAME_LENGTH }),
        fields: ["name"],
      });
      return;
    }
    if (ownerId.length === 0) {
      setError({
        message: t("admin.communities.errOwnerRequired"),
        fields: ["owner"],
      });
      return;
    }
    setError(null);
    provision.mutate(
      { name: trimmed, owner_user_id: ownerId },
      // Called only while this dialog is open.
      { onSuccess: onClose },
    );
  };

  const userList: AdminUserResponse[] = users.data?.users ?? [];
  const userTotal = users.data?.total ?? 0;
  const usersTruncated = userTotal > userList.length;

  return (
    <Modal
      open
      title={t("admin.communities.dialogTitle")}
      onClose={onClose}
      footer={
        <>
          <button type="button" className="btn ghost" onClick={onClose}>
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
          aria-required
          {...fieldErrorProps(error?.fields.includes("name") && errorId)}
          value={name}
          placeholder={t("admin.communities.namePlaceholder")}
          onChange={(e) => setName(e.target.value)}
        />
      </label>
      <label className="field">
        {t("admin.communities.ownerLabel")}
        <select
          aria-required
          {...fieldErrorProps(error?.fields.includes("owner") && errorId)}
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
      {error !== null && <FieldError id={errorId}>{error.message}</FieldError>}
    </Modal>
  );
}

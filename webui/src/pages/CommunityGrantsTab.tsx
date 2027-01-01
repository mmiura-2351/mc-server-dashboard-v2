import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useId, useState } from "react";
import { ApiError, api } from "../api/client.ts";
import { membersKeys } from "../api/communityQueryKeys.ts";
import { labelQueryFn } from "../api/labelQuery.ts";
import { apiPath } from "../api/path.ts";
import type { components } from "../api/schema";
import {
  FieldError,
  type FormError,
  fieldErrorProps,
} from "../components/FieldError.tsx";
import { Modal } from "../components/Modal.tsx";
import { SimpleConfirmDialog } from "../components/SimpleConfirmDialog.tsx";
import { useToast } from "../components/Toast.tsx";
import { type TranslationKey, t } from "../i18n/index.ts";
import {
  COMMUNITY_PERMISSION_CODES,
  type CommunityPermissionCode,
} from "../permissions/catalog.ts";
import type { Can } from "../permissions/useCan.ts";
import {
  isPermissionCeiling,
  useOnForbidden,
  useOnForbiddenRead,
} from "../permissions/useOnForbidden.ts";
import { classifyQueryResult } from "../queryState.ts";
import { useOnItemGone } from "./useOnItemGone.ts";

type GrantResponse = components["schemas"]["GrantResponse"];
type MemberResponse = components["schemas"]["MemberResponse"];
type ServerResponse = components["schemas"]["ServerResponse"];

// A grant's resource_type is always `server` (WEBUI_SPEC.md 2.2), so the picker
// offers the permission families the API can grant on one
// (GRANT_PERMISSIONS_BY_RESOURCE_TYPE). The codes come from the typed catalog.
const GRANTABLE_FAMILIES = [
  "server",
  "file",
  "backup",
  "plugin",
  "schedule",
] as const;
const GRANTABLE_CODES: readonly CommunityPermissionCode[] =
  COMMUNITY_PERMISSION_CODES.filter((code) =>
    (GRANTABLE_FAMILIES as readonly string[]).includes(code.split(":")[0]),
  );

// A member holds at most one grant per server and a grant cannot be edited, so
// a duplicate (grants.py: 409 grant_exists) says to revoke the old one first.
function createErrorMessage(error: unknown): TranslationKey {
  if (error instanceof ApiError && error.reason === "grant_exists") {
    return "communitySettings.grants.errGrantExists";
  }
  return "communitySettings.grants.createError";
}

function grantsKey(communityId: string, userId: string) {
  return ["communities", communityId, "grants", userId] as const;
}

// Grants tab (WEBUI_SPEC.md 6.10): list per-server permission grants with a
// member filter, create a grant (member -> server -> codes), revoke behind a
// confirm. List is gated by `grant:read`, create/revoke by `grant:manage`; a
// create or revoke 403 goes through onForbidden.
export function CommunityGrantsTab({
  communityId,
  can,
}: {
  communityId: string;
  can: Can;
}) {
  const canManage = can("grant:manage");
  const [filterUserId, setFilterUserId] = useState("");
  const [createOpen, setCreateOpen] = useState(false);
  const [revoking, setRevoking] = useState<GrantResponse | null>(null);
  // An answer closes the dialog that sent it, and no other opened since: each
  // opening sets a copy of its own.
  const closeRevoke = (grant: GrantResponse) =>
    setRevoking((open) => (open === grant ? null : open));

  // Members and servers label the grant rows (the grant payload carries only
  // ids) and feed the create-flow pickers. They are read under other gates
  // (`member:read` / `server:read`) than the tab's `grant:read`, so a 403
  // degrades to an empty list (raw-id fallback) via `labelQueryFn` instead of
  // failing the whole tab.
  const members = useQuery({
    queryKey: membersKeys.list(communityId),
    queryFn: labelQueryFn(
      ({ signal }: { signal: AbortSignal }) =>
        api.get(
          apiPath("/api/communities/{community_id}/members", {
            community_id: communityId,
          }),
          { signal },
        ),
      [],
    ),
  });
  // A member who has left has no option in the filter, so it would show "All
  // members" over the list of their grants.
  if (
    filterUserId !== "" &&
    members.data?.some((m) => m.user_id === filterUserId) === false
  ) {
    setFilterUserId("");
  }
  const servers = useQuery({
    // A key of its own, so a 403→[] fallback does not land in the shared
    // ["communities", cid, "servers"] key that DashboardPage and
    // CommunityGroupsTab read.
    queryKey: ["communities", communityId, "servers", "grants-labels"] as const,
    queryFn: labelQueryFn(
      ({ signal }: { signal: AbortSignal }) =>
        api.get(
          apiPath("/api/communities/{community_id}/servers", {
            community_id: communityId,
          }),
          { signal },
        ),
      [],
    ),
  });

  const grants = useQuery({
    queryKey: grantsKey(communityId, filterUserId),
    queryFn: ({ signal }) => {
      const base = apiPath("/api/communities/{community_id}/grants", {
        community_id: communityId,
      });
      // `?user_id=` is a query param, not part of the path key, so append it
      // and keep the path-literal type.
      const url =
        filterUserId === ""
          ? base
          : (`${base}?user_id=${encodeURIComponent(filterUserId)}` as typeof base);
      return api.get(url, { signal });
    },
  });
  useOnForbiddenRead(grants);

  const { showToast } = useToast();
  const onForbidden = useOnForbidden();
  const onItemGone = useOnItemGone(communityId);
  const queryClient = useQueryClient();

  const revoke = useMutation({
    mutationFn: (grant: GrantResponse) =>
      api.delete(
        apiPath("/api/communities/{community_id}/grants/{grant_id}", {
          community_id: communityId,
          grant_id: grant.id,
        }),
      ),
    onSuccess: (_data, grant) => {
      showToast(t("communitySettings.grants.revoked"), "success");
      queryClient.invalidateQueries({
        queryKey: ["communities", communityId, "grants"],
      });
      closeRevoke(grant);
    },
    onError: (error, grant) => {
      closeRevoke(grant);
      if (
        onForbidden(error) ||
        onItemGone(error, "communitySettings.grants.gone", [
          ["communities", communityId, "grants"],
        ])
      ) {
        return;
      }
      showToast(t("communitySettings.grants.revokeError"), "error");
    },
  });

  const grantsState = classifyQueryResult(grants);
  const membersState = classifyQueryResult(members);
  const serversState = classifyQueryResult(servers);

  if (
    grantsState.kind === "pending" ||
    membersState.kind === "pending" ||
    serversState.kind === "pending"
  ) {
    return <p className="sub">{t("communitySettings.grants.loading")}</p>;
  }
  // Error only when there is nothing to show: a failed background refetch keeps
  // `data`, so the cached list keeps rendering.
  if (
    grantsState.kind === "error" ||
    membersState.kind === "error" ||
    serversState.kind === "error"
  ) {
    return (
      <p className="field-error">{t("communitySettings.grants.loadError")}</p>
    );
  }

  const usernameById = new Map(
    membersState.data.map((m) => [m.user_id, m.username]),
  );
  const serverNameById = new Map(serversState.data.map((s) => [s.id, s.name]));

  return (
    <section className="grants">
      <div className="page-head">
        <h2>{t("communitySettings.grants.heading")}</h2>
        {canManage && (
          <button
            type="button"
            className="btn primary"
            onClick={() => setCreateOpen(true)}
          >
            {t("communitySettings.grants.create")}
          </button>
        )}
      </div>

      <label className="field grants-filter">
        {t("communitySettings.grants.filterLabel")}
        <select
          value={filterUserId}
          onChange={(e) => setFilterUserId(e.target.value)}
        >
          <option value="">{t("communitySettings.grants.filterAll")}</option>
          {membersState.data.map((m) => (
            <option key={m.user_id} value={m.user_id}>
              {m.username ?? t("communitySettings.grants.unknownUser")}
            </option>
          ))}
        </select>
      </label>

      {grantsState.data.length === 0 ? (
        <p className="sub">{t("communitySettings.grants.empty")}</p>
      ) : (
        <table className="data">
          <thead>
            <tr>
              <th>{t("communitySettings.grants.colMember")}</th>
              <th>{t("communitySettings.grants.colServer")}</th>
              <th>{t("communitySettings.grants.colPermissions")}</th>
              <th />
            </tr>
          </thead>
          <tbody>
            {grantsState.data.map((grant) => (
              <tr key={grant.id}>
                <td>{usernameById.get(grant.user_id) ?? grant.user_id}</td>
                <td>
                  {serverNameById.get(grant.resource_id) ?? grant.resource_id}
                </td>
                <td>
                  <span className="chips">
                    {grant.permissions.map((code) => (
                      <span className="chip" key={code}>
                        {code}
                      </span>
                    ))}
                  </span>
                </td>
                <td>
                  {canManage && (
                    <button
                      type="button"
                      className="btn sm danger"
                      onClick={() => setRevoking({ ...grant })}
                    >
                      {t("communitySettings.grants.revoke")}
                    </button>
                  )}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      )}

      {canManage && createOpen && (
        <CreateGrantDialog
          communityId={communityId}
          members={membersState.data}
          servers={serversState.data}
          onClose={() => setCreateOpen(false)}
        />
      )}

      <SimpleConfirmDialog
        open={revoking !== null}
        title={t("communitySettings.grants.revokeDialogTitle")}
        body={t("communitySettings.grants.revokeDialogBody")}
        confirmLabel={t("communitySettings.grants.revokeConfirm")}
        busy={revoke.isPending}
        onConfirm={() => {
          if (revoking !== null) {
            revoke.mutate(revoking);
          }
        }}
        onClose={() => setRevoking(null)}
      />
    </section>
  );
}

// Mounted for one opening: its state starts empty, and an answer that comes after
// it is closed leaves the dialog opened next alone.
function CreateGrantDialog({
  communityId,
  members,
  servers,
  onClose,
}: {
  communityId: string;
  members: MemberResponse[];
  servers: ServerResponse[];
  onClose: () => void;
}) {
  const { showToast } = useToast();
  const onForbidden = useOnForbidden();
  const onItemGone = useOnItemGone(communityId);
  const queryClient = useQueryClient();
  const [userId, setUserId] = useState("");
  const [serverId, setServerId] = useState("");
  const [codes, setCodes] = useState<Set<string>>(new Set());
  const [error, setError] = useState<FormError<
    "member" | "server" | "codes"
  > | null>(null);
  const errorId = useId();

  const create = useMutation({
    mutationFn: () =>
      api.post(
        apiPath("/api/communities/{community_id}/grants", {
          community_id: communityId,
        }),
        {
          body: JSON.stringify({
            user_id: userId,
            resource_type: "server",
            resource_id: serverId,
            permissions: GRANTABLE_CODES.filter((c) => codes.has(c)),
          }),
        },
      ),
    onSuccess: () => {
      showToast(t("communitySettings.grants.created"), "success");
      queryClient.invalidateQueries({
        queryKey: ["communities", communityId, "grants"],
      });
    },
    onError: (err) => {
      if (onForbidden(err)) {
        return;
      }
      if (
        onItemGone(err, "communitySettings.grants.targetGone", [
          membersKeys.list(communityId),
          ["communities", communityId, "servers"],
          ["communities", communityId, "grants"],
        ])
      ) {
        return;
      }
      setError({
        message: t(createErrorMessage(err)),
        fields:
          err instanceof ApiError && err.reason === "grant_exists"
            ? ["member", "server"]
            : [],
      });
    },
  });

  const toggle = (code: string) =>
    setCodes((prev) => {
      const next = new Set(prev);
      if (next.has(code)) {
        next.delete(code);
      } else {
        next.add(code);
      }
      return next;
    });

  const submit = () => {
    const missing = [
      ...(userId === "" ? (["member"] as const) : []),
      ...(serverId === "" ? (["server"] as const) : []),
      ...(codes.size === 0 ? (["codes"] as const) : []),
    ];
    if (missing.length > 0) {
      setError({
        message: t("communitySettings.grants.createIncomplete"),
        fields: missing,
      });
      return;
    }
    setError(null);
    // Called only while this dialog is open.
    create.mutate(undefined, {
      onSuccess: onClose,
      onError: (err) => {
        // A refusal no retry can get past. A permission ceiling is not one:
        // the permissions it names can be taken out.
        if (
          err instanceof ApiError &&
          ((err.status === 403 && !isPermissionCeiling(err)) ||
            err.reason === "not_found")
        ) {
          onClose();
        }
      },
    });
  };

  return (
    <Modal
      open
      title={t("communitySettings.grants.createDialogTitle")}
      onClose={onClose}
      revealAlert={error}
      footer={
        <>
          <button type="button" className="btn ghost" onClick={onClose}>
            {t("common.cancel")}
          </button>
          <button
            type="button"
            className="btn primary"
            disabled={create.isPending}
            onClick={submit}
          >
            {t("communitySettings.grants.createSubmit")}
          </button>
        </>
      }
    >
      <p>{t("communitySettings.grants.createDialogBody")}</p>
      <label className="field">
        {t("communitySettings.grants.memberLabel")}
        <select
          aria-required
          {...fieldErrorProps(error?.fields.includes("member") && errorId)}
          value={userId}
          onChange={(e) => setUserId(e.target.value)}
        >
          <option value="">
            {t("communitySettings.grants.memberPlaceholder")}
          </option>
          {members.map((m) => (
            <option key={m.user_id} value={m.user_id}>
              {m.username ?? t("communitySettings.grants.unknownUser")}
            </option>
          ))}
        </select>
      </label>
      <label className="field">
        {t("communitySettings.grants.serverLabel")}
        <select
          aria-required
          {...fieldErrorProps(error?.fields.includes("server") && errorId)}
          value={serverId}
          onChange={(e) => setServerId(e.target.value)}
        >
          <option value="">
            {t("communitySettings.grants.serverPlaceholder")}
          </option>
          {servers.map((s) => (
            <option key={s.id} value={s.id}>
              {s.name}
            </option>
          ))}
        </select>
      </label>
      {/* Between the pickers and the permissions, the fields it is about. */}
      {error !== null && (
        <FieldError id={errorId} as="p">
          {error.message}
        </FieldError>
      )}
      <fieldset className="field grants-codes">
        <legend>{t("communitySettings.grants.permissionsLabel")}</legend>
        {GRANTABLE_CODES.map((code) => (
          <label className="checkbox" key={code}>
            <input
              type="checkbox"
              {...fieldErrorProps(error?.fields.includes("codes") && errorId)}
              checked={codes.has(code)}
              onChange={() => toggle(code)}
            />
            {code}
          </label>
        ))}
      </fieldset>
    </Modal>
  );
}

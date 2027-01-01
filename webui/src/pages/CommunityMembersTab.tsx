import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useId, useState } from "react";
import { ApiError, api } from "../api/client.ts";
import { membersKeys, rolesKeys } from "../api/communityQueryKeys.ts";
import { apiPath } from "../api/path.ts";
import type { components } from "../api/schema";
import { useCurrentUser } from "../auth/useCurrentUser.ts";
import { ActionButton } from "../components/ActionControl.tsx";
import {
  FieldError,
  type FormError,
  fieldErrorProps,
} from "../components/FieldError.tsx";
import { Modal } from "../components/Modal.tsx";
import { SimpleConfirmDialog } from "../components/SimpleConfirmDialog.tsx";
import { useToast } from "../components/Toast.tsx";
import { type TranslationKey, t } from "../i18n/index.ts";
import { refetchCapabilities } from "../permissions/capabilities.ts";
import type { Can } from "../permissions/useCan.ts";
import {
  useOnForbidden,
  useOnForbiddenRead,
} from "../permissions/useOnForbidden.ts";
import { classifyQueryResult } from "../queryState.ts";
import { useOnItemGone } from "./useOnItemGone.ts";

type MemberResponse = components["schemas"]["MemberResponse"];
type MemberRole = components["schemas"]["MemberRoleResponse"];
type RoleResponse = components["schemas"]["RoleResponse"];

// Removing the community's only Owner, or taking the Owner role from them, is
// refused with 409 last_owner (members.py); otherwise the action's generic copy.
function changeErrorMessage(
  error: unknown,
  fallback: TranslationKey,
): TranslationKey {
  if (error instanceof ApiError && error.reason === "last_owner") {
    return "communitySettings.members.errLastOwner";
  }
  return fallback;
}

// Members tab (WEBUI_SPEC.md 6.10): table of username + role chips, add by
// username, inline role changes, remove with a revocation confirm. Role changes
// are gated by `role:manage` (a role changes what a member can do), the choices
// come from `role:read`, and add/remove use `member:add`/`member:remove`.
export function CommunityMembersTab({
  communityId,
  can,
}: {
  communityId: string;
  can: Can;
}) {
  const canAdd = can("member:add");
  const canRemove = can("member:remove");
  const canManageRoles = can("role:manage");
  const canReadRoles = can("role:read");

  const members = useQuery({
    queryKey: membersKeys.list(communityId),
    queryFn: ({ signal }) =>
      api.get(
        apiPath("/api/communities/{community_id}/members", {
          community_id: communityId,
        }),
        { signal },
      ),
  });
  useOnForbiddenRead(members);

  // Role choices for the role picker, which only a caller who can both read and
  // manage roles sees.
  const roles = useQuery({
    queryKey: rolesKeys.list(communityId),
    queryFn: ({ signal }) =>
      api.get(
        apiPath("/api/communities/{community_id}/roles", {
          community_id: communityId,
        }),
        { signal },
      ),
    enabled: canReadRoles && canManageRoles,
  });
  useOnForbiddenRead(roles);

  const { showToast } = useToast();
  const onForbidden = useOnForbidden();
  const onItemGone = useOnItemGone(communityId);
  const queryClient = useQueryClient();
  const { data: me } = useCurrentUser();
  const [addOpen, setAddOpen] = useState(false);
  const [removing, setRemoving] = useState<MemberResponse | null>(null);
  // An answer closes the dialog that sent it, and no other opened since: each
  // opening sets a copy of its own.
  const closeRemove = (member: MemberResponse) =>
    setRemoving((open) => (open === member ? null : open));

  const remove = useMutation({
    mutationFn: (member: MemberResponse) =>
      api.delete(
        apiPath("/api/communities/{community_id}/members/{user_id}", {
          community_id: communityId,
          user_id: member.user_id,
        }),
      ),
    onSuccess: (_data, member) => {
      showToast(t("communitySettings.members.removed"), "success");
      // A user who removed themselves is out of the community, so the caller's
      // list, which the switcher shows, and all of this community are read again.
      queryClient.invalidateQueries({
        queryKey:
          member.user_id === me?.id
            ? ["communities"]
            : membersKeys.list(communityId),
      });
      closeRemove(member);
    },
    onError: (error, member) => {
      closeRemove(member);
      if (
        onForbidden(error) ||
        onItemGone(error, "communitySettings.members.gone", [
          membersKeys.list(communityId),
        ])
      ) {
        return;
      }
      showToast(
        t(changeErrorMessage(error, "communitySettings.members.removeError")),
        "error",
      );
    },
  });

  const membersState = classifyQueryResult(members);

  if (membersState.kind === "pending") {
    return <p className="sub">{t("communitySettings.members.loading")}</p>;
  }
  // Error only when there is nothing to show: a failed background refetch keeps
  // `data`, so the cached list keeps rendering.
  if (membersState.kind === "error") {
    return (
      <p className="field-error">{t("communitySettings.members.loadError")}</p>
    );
  }

  const roleList = roles.data ?? [];
  return (
    <section>
      <div className="page-head">
        <h2>{t("communitySettings.members.heading")}</h2>
        {canAdd && (
          <button
            type="button"
            className="btn primary"
            onClick={() => setAddOpen(true)}
          >
            {t("communitySettings.members.add")}
          </button>
        )}
      </div>

      {membersState.data.length === 0 ? (
        <p className="sub">{t("communitySettings.members.empty")}</p>
      ) : (
        <table className="data">
          <thead>
            <tr>
              <th>{t("communitySettings.members.colUsername")}</th>
              <th>{t("communitySettings.members.colRoles")}</th>
              <th />
            </tr>
          </thead>
          <tbody>
            {membersState.data.map((member) => (
              <MemberRow
                key={member.membership_id}
                communityId={communityId}
                member={member}
                roles={roleList}
                canManageRoles={canManageRoles && canReadRoles}
                canRemove={canRemove}
                onRemove={() => setRemoving({ ...member })}
              />
            ))}
          </tbody>
        </table>
      )}

      {canAdd && addOpen && (
        <AddMemberDialog
          communityId={communityId}
          onClose={() => setAddOpen(false)}
        />
      )}

      <SimpleConfirmDialog
        open={removing !== null}
        title={t("communitySettings.members.removeDialogTitle")}
        body={t("communitySettings.members.removeDialogBody")}
        confirmLabel={t("communitySettings.members.removeConfirm")}
        busy={remove.isPending}
        onConfirm={() => {
          if (removing !== null) {
            remove.mutate(removing);
          }
        }}
        onClose={() => setRemoving(null)}
      />
    </section>
  );
}

function MemberRow({
  communityId,
  member,
  roles,
  canManageRoles,
  canRemove,
  onRemove,
}: {
  communityId: string;
  member: MemberResponse;
  roles: RoleResponse[];
  canManageRoles: boolean;
  canRemove: boolean;
  onRemove: () => void;
}) {
  const { showToast } = useToast();
  const onForbidden = useOnForbidden();
  const onItemGone = useOnItemGone(communityId);
  const queryClient = useQueryClient();
  const { data: me } = useCurrentUser();
  // The picker's unapplied choices, by role id; null while it is closed. A role
  // it does not name is as the member holds it, so a list that refetches under
  // an open picker changes what it shows, and Apply starts from that.
  const [picks, setPicks] = useState<ReadonlyMap<string, boolean> | null>(null);

  const listKey = membersKeys.list(communityId);
  const showRoles = (shown: MemberRole[]) =>
    queryClient.setQueryData<MemberResponse[]>(listKey, (members) =>
      members?.map((m) =>
        m.membership_id === member.membership_id ? { ...m, roles: shown } : m,
      ),
    );

  // One request per change, with nothing read behind it: the row shows the new
  // roles at once, and on success they are the member's roles. The API refuses
  // the change when the member's roles are no longer `from`.
  const change = useMutation({
    mutationFn: ({ from, to }: { from: MemberRole[]; to: MemberRole[] }) =>
      api.put(
        apiPath("/api/communities/{community_id}/members/{user_id}/roles", {
          community_id: communityId,
          user_id: member.user_id,
        }),
        {
          body: JSON.stringify({
            role_ids: to.map((r) => r.id),
            expected_role_ids: from.map((r) => r.id),
          }),
        },
      ),
    onMutate: async ({ to }) => {
      // A list read in flight would put the old roles back.
      const reading = queryClient.isFetching({ queryKey: listKey }) > 0;
      await queryClient.cancelQueries({ queryKey: listKey });
      showRoles(to);
      return { reading };
    },
    onSuccess: () => {
      // The page's controls follow the caller's own roles.
      if (member.user_id === me?.id) {
        void refetchCapabilities(queryClient, communityId);
      }
    },
    onError: (error) => {
      // The members' list is read again below.
      if (
        onForbidden(error) ||
        onItemGone(error, "communitySettings.members.roleChangeGone", [
          rolesKeys.list(communityId),
        ])
      ) {
        return;
      }
      showToast(
        t(changeErrorMessage(error, "communitySettings.members.roleError")),
        "error",
      );
    },
    onSettled: (_data, error, { from, to }, result) => {
      // On success too: a list read since may have landed with the old roles.
      showRoles(error === null ? to : from);
      // Read the list again after a failure, and when a read was cancelled
      // above or is in flight now, which may be older than the change. Not
      // returned: the controls are free at the answer.
      if (
        error !== null ||
        result?.reading ||
        queryClient.isFetching({ queryKey: listKey }) > 0
      ) {
        void queryClient.invalidateQueries({ queryKey: listKey });
      }
    },
  });

  const held = new Set(member.roles.map((r) => r.id));
  const picked = (roleId: string) => picks?.get(roleId) ?? held.has(roleId);
  const busy = change.isPending;

  const apply = () => {
    const to = [
      ...member.roles.filter((r) => picked(r.id)),
      ...roles
        .filter((r) => !held.has(r.id) && picked(r.id))
        .map(({ id, name }) => ({ id, name })),
    ];
    setPicks(null);
    if (to.length !== held.size || to.some((r) => !held.has(r.id))) {
      change.mutate({ from: member.roles, to });
    }
  };

  return (
    <tr>
      <td>{member.username ?? t("communitySettings.members.unknownUser")}</td>
      <td>
        <span className="chips">
          {member.roles.map((role) => (
            <span className="chip" key={role.id}>
              {role.name}
              {canManageRoles && (
                <ActionButton
                  type="button"
                  className="chip-x"
                  aria-label={`${t("communitySettings.members.unassignRole")}: ${role.name}`}
                  disabled={busy}
                  onClick={() =>
                    change.mutate({
                      from: member.roles,
                      to: member.roles.filter((r) => r.id !== role.id),
                    })
                  }
                >
                  ×
                </ActionButton>
              )}
            </span>
          ))}
          {canManageRoles && (
            <span className="chip-assign">
              <ActionButton
                type="button"
                className="btn sm ghost"
                aria-label={t("communitySettings.members.assignRole")}
                disabled={busy}
                onClick={() => setPicks((p) => (p === null ? new Map() : null))}
              >
                +
              </ActionButton>
              {picks !== null && (
                <span className="chip-menu" role="menu">
                  {roles.map((role) => (
                    <ActionButton
                      key={role.id}
                      type="button"
                      role="menuitemcheckbox"
                      aria-checked={picked(role.id)}
                      className="btn sm"
                      disabled={busy}
                      onClick={() =>
                        setPicks(new Map(picks).set(role.id, !picked(role.id)))
                      }
                    >
                      {picked(role.id) && <span aria-hidden="true">✓ </span>}
                      {role.name}
                    </ActionButton>
                  ))}
                  <ActionButton
                    type="button"
                    role="menuitem"
                    className="btn sm primary"
                    disabled={busy}
                    onClick={apply}
                  >
                    {t("communitySettings.members.applyRoles")}
                  </ActionButton>
                </span>
              )}
            </span>
          )}
        </span>
      </td>
      <td>
        {canRemove && (
          <button type="button" className="btn sm danger" onClick={onRemove}>
            {t("communitySettings.members.remove")}
          </button>
        )}
      </td>
    </tr>
  );
}

// Map the add-member rejection to its inline message: a username no account has
// is 422 `user_not_found`; an existing membership is 409 `already_member`
// (members.py).
function addError(error: unknown): FormError<"username"> {
  if (error instanceof ApiError) {
    if (error.reason === "user_not_found") {
      return {
        message: t("communitySettings.members.errUserNotFound"),
        fields: ["username"],
      };
    }
    if (error.reason === "already_member") {
      return {
        message: t("communitySettings.members.errAlreadyMember"),
        fields: ["username"],
      };
    }
  }
  return { message: t("communitySettings.members.errGeneric"), fields: [] };
}

// Mounted for one opening: its state starts empty, and an answer that comes after
// it is closed leaves the dialog opened next alone.
function AddMemberDialog({
  communityId,
  onClose,
}: {
  communityId: string;
  onClose: () => void;
}) {
  const { showToast } = useToast();
  const onForbidden = useOnForbidden();
  const queryClient = useQueryClient();
  const [username, setUsername] = useState("");
  const [error, setError] = useState<FormError<"username"> | null>(null);
  const errorId = useId();

  const add = useMutation({
    mutationFn: (name: string) =>
      api.post(
        apiPath("/api/communities/{community_id}/members", {
          community_id: communityId,
        }),
        { body: JSON.stringify({ username: name }) },
      ),
    onSuccess: () => {
      showToast(t("communitySettings.members.added"), "success");
      queryClient.invalidateQueries({
        queryKey: membersKeys.list(communityId),
      });
    },
    onError: (err) => {
      if (onForbidden(err)) {
        return;
      }
      setError(addError(err));
    },
  });

  const submit = () => {
    const name = username.trim();
    if (name.length === 0) {
      setError({
        message: t("communitySettings.members.addEmpty"),
        fields: ["username"],
      });
      return;
    }
    setError(null);
    // Called only while this dialog is open.
    add.mutate(name, {
      onSuccess: onClose,
      onError: (err) => {
        if (err instanceof ApiError && err.status === 403) {
          onClose();
        }
      },
    });
  };

  return (
    <Modal
      open
      title={t("communitySettings.members.addDialogTitle")}
      onClose={onClose}
      footer={
        <>
          <button type="button" className="btn ghost" onClick={onClose}>
            {t("common.cancel")}
          </button>
          <button
            type="button"
            className="btn primary"
            disabled={add.isPending}
            onClick={submit}
          >
            {t("communitySettings.members.addSubmit")}
          </button>
        </>
      }
    >
      <p>{t("communitySettings.members.addDialogBody")}</p>
      <label className="field">
        {t("communitySettings.members.usernameLabel")}
        <input
          type="text"
          aria-required
          {...fieldErrorProps(error?.fields.includes("username") && errorId)}
          value={username}
          placeholder={t("communitySettings.members.usernamePlaceholder")}
          onChange={(e) => setUsername(e.target.value)}
        />
      </label>
      {error !== null && <FieldError id={errorId}>{error.message}</FieldError>}
    </Modal>
  );
}

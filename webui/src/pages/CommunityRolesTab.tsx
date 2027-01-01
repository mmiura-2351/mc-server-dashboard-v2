import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useId, useState } from "react";
import { ApiError, api } from "../api/client.ts";
import { membersKeys, rolesKeys } from "../api/communityQueryKeys.ts";
import { MAX_NAME_LENGTH, nameFits } from "../api/limits.ts";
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
import { refetchCapabilities } from "../permissions/capabilities.ts";
import {
  COMMUNITY_PERMISSION_FAMILIES,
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

type RoleResponse = components["schemas"]["RoleResponse"];

// Roles tab (WEBUI_SPEC.md 6.10 / 2.2): list with the preset Owner locked
// (`is_preset`: no edit/delete affordances); create / edit / delete custom
// roles in a permission matrix grouped by family, derived from the typed
// catalog (COMMUNITY_PERMISSION_FAMILIES). The list gates on `role:read` (the
// tab itself); create/edit/delete on `role:manage`.
export function CommunityRolesTab({
  communityId,
  can,
}: {
  communityId: string;
  can: Can;
}) {
  const canManage = can("role:manage");
  const { showToast } = useToast();
  const onForbidden = useOnForbidden();
  const onItemGone = useOnItemGone(communityId);
  const queryClient = useQueryClient();
  const [editing, setEditing] = useState<RoleResponse | "new" | null>(null);
  const [deleting, setDeleting] = useState<RoleResponse | null>(null);
  // An answer closes the dialog that sent it, and no other opened since: each
  // opening sets a copy of its own.
  const closeDelete = (role: RoleResponse) =>
    setDeleting((open) => (open === role ? null : open));

  // The Members tab's role chips come from the members list, so deleting or
  // renaming a role must refresh both lists.
  const invalidateRoles = () => {
    queryClient.invalidateQueries({ queryKey: rolesKeys.list(communityId) });
    queryClient.invalidateQueries({ queryKey: membersKeys.list(communityId) });
    // The caller may hold the role.
    void refetchCapabilities(queryClient, communityId);
  };

  const roles = useQuery({
    queryKey: rolesKeys.list(communityId),
    queryFn: ({ signal }) =>
      api.get(
        apiPath("/api/communities/{community_id}/roles", {
          community_id: communityId,
        }),
        { signal },
      ),
  });
  useOnForbiddenRead(roles);

  const remove = useMutation({
    mutationFn: (role: RoleResponse) =>
      api.delete(
        apiPath("/api/communities/{community_id}/roles/{role_id}", {
          community_id: communityId,
          role_id: role.id,
        }),
      ),
    onSuccess: (_data, role) => {
      showToast(t("communitySettings.roles.deleted"), "success");
      invalidateRoles();
      closeDelete(role);
    },
    onError: (error, role) => {
      closeDelete(role);
      if (
        onForbidden(error) ||
        onItemGone(error, "communitySettings.roles.gone", [
          rolesKeys.list(communityId),
          membersKeys.list(communityId),
        ])
      ) {
        return;
      }
      showToast(t("communitySettings.roles.deleteError"), "error");
    },
  });

  const rolesState = classifyQueryResult(roles);

  if (rolesState.kind === "pending") {
    return <p className="sub">{t("communitySettings.roles.loading")}</p>;
  }
  // Error only when there is nothing to show: a failed background refetch keeps
  // `data`, so the cached list keeps rendering.
  if (rolesState.kind === "error") {
    return (
      <p className="field-error">{t("communitySettings.roles.loadError")}</p>
    );
  }

  return (
    <section>
      <div className="page-head">
        <h2>{t("communitySettings.roles.heading")}</h2>
        {canManage && (
          <button
            type="button"
            className="btn primary"
            onClick={() => setEditing("new")}
          >
            {t("communitySettings.roles.create")}
          </button>
        )}
      </div>

      {rolesState.data.length === 0 ? (
        <p className="sub">{t("communitySettings.roles.empty")}</p>
      ) : (
        <table className="data">
          <tbody>
            {rolesState.data.map((role) => (
              <tr key={role.id}>
                <td>
                  {role.name}
                  {role.is_preset && (
                    <span className="badge">
                      {t("communitySettings.roles.preset")}
                    </span>
                  )}
                </td>
                <td className="roles-actions">
                  {canManage && !role.is_preset && (
                    <>
                      <button
                        type="button"
                        className="btn sm"
                        onClick={() => setEditing(role)}
                      >
                        {t("communitySettings.roles.edit")}
                      </button>
                      <button
                        type="button"
                        className="btn sm danger"
                        onClick={() => setDeleting({ ...role })}
                      >
                        {t("communitySettings.roles.delete")}
                      </button>
                    </>
                  )}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      )}

      {canManage && editing !== null && (
        <RoleEditor
          communityId={communityId}
          role={editing === "new" ? null : editing}
          onClose={() => setEditing(null)}
        />
      )}

      <SimpleConfirmDialog
        open={deleting !== null}
        title={t("communitySettings.roles.deleteDialogTitle")}
        body={t("communitySettings.roles.deleteDialogBody")}
        confirmLabel={t("communitySettings.roles.deleteConfirm")}
        busy={remove.isPending}
        onConfirm={() => {
          if (deleting !== null) {
            remove.mutate(deleting);
          }
        }}
        onClose={() => setDeleting(null)}
      />
    </section>
  );
}

// Map a create/update rejection to a specific message; otherwise the generic
// one.
function saveErrorMessage(error: unknown): TranslationKey {
  if (error instanceof ApiError) {
    if (error.reason === "name_taken") {
      return "communitySettings.roles.errNameTaken";
    }
    if (error.reason === "invalid_name") {
      return "communitySettings.roles.errInvalidName";
    }
    if (error.reason === "preset_role") {
      return "communitySettings.roles.errPreset";
    }
    if (error.reason === "permissions_changed") {
      return "communitySettings.roles.errChanged";
    }
  }
  return "communitySettings.roles.errGeneric";
}

function RoleEditor({
  communityId,
  role,
  onClose,
}: {
  communityId: string;
  role: RoleResponse | null;
  onClose: () => void;
}) {
  const { showToast } = useToast();
  const onForbidden = useOnForbidden();
  const onItemGone = useOnItemGone(communityId);
  const queryClient = useQueryClient();
  const [name, setName] = useState(role?.name ?? "");
  const [selected, setSelected] = useState<Set<string>>(
    () => new Set(role?.permissions ?? []),
  );
  const [error, setError] = useState<FormError<"name"> | null>(null);
  const errorId = useId();
  // A name error shows under the name; any other under the permissions.
  const nameError = error?.fields.includes("name") ? error : null;

  const save = useMutation({
    mutationFn: (body: {
      name?: string;
      permissions?: string[];
      expected_permissions?: string[];
    }) =>
      role === null
        ? api.post(
            apiPath("/api/communities/{community_id}/roles", {
              community_id: communityId,
            }),
            { body: JSON.stringify(body) },
          )
        : api.patch(
            apiPath("/api/communities/{community_id}/roles/{role_id}", {
              community_id: communityId,
              role_id: role.id,
            }),
            { body: JSON.stringify(body) },
          ),
    onSuccess: () => {
      showToast(
        role === null
          ? t("communitySettings.roles.created")
          : t("communitySettings.roles.updated"),
        "success",
      );
      // The Members tab's role chips show the name.
      queryClient.invalidateQueries({ queryKey: rolesKeys.list(communityId) });
      queryClient.invalidateQueries({
        queryKey: membersKeys.list(communityId),
      });
      // The caller may hold the role.
      void refetchCapabilities(queryClient, communityId);
    },
    onError: (err) => {
      if (onForbidden(err)) {
        return;
      }
      // The role being edited is gone, so no Save can succeed.
      if (
        role !== null &&
        onItemGone(err, "communitySettings.roles.gone", [
          rolesKeys.list(communityId),
          membersKeys.list(communityId),
        ])
      ) {
        return;
      }
      if (err instanceof ApiError && err.reason === "permissions_changed") {
        // Edit then opens on the role's permissions as they are now.
        queryClient.invalidateQueries({
          queryKey: rolesKeys.list(communityId),
        });
      }
      setError({
        message: t(saveErrorMessage(err)),
        fields:
          err instanceof ApiError &&
          (err.reason === "name_taken" || err.reason === "invalid_name")
            ? ["name"]
            : [],
      });
    },
  });

  const toggle = (code: string) => {
    setSelected((prev) => {
      const next = new Set(prev);
      if (next.has(code)) {
        next.delete(code);
      } else {
        next.add(code);
      }
      return next;
    });
  };

  const toggleFamily = (codes: readonly string[], allOn: boolean) => {
    setSelected((prev) => {
      const next = new Set(prev);
      for (const code of codes) {
        if (allOn) {
          next.delete(code);
        } else {
          next.add(code);
        }
      }
      return next;
    });
  };

  const submit = () => {
    const trimmed = name.trim();
    if (trimmed.length === 0) {
      setError({
        message: t("communitySettings.roles.nameEmpty"),
        fields: ["name"],
      });
      return;
    }
    // An edit sends only what it changed. A role stored with a name the rule
    // refuses can so still have its permissions edited, and a rename leaves the
    // permissions as they are by now, whatever this editor opened with.
    const sendName = role === null || trimmed !== role.name;
    const sendPermissions =
      role === null ||
      selected.size !== role.permissions.length ||
      role.permissions.some((code) => !selected.has(code));
    if (sendName && !nameFits(trimmed)) {
      setError({
        message: t("common.nameTooLong", { max: MAX_NAME_LENGTH }),
        fields: ["name"],
      });
      return;
    }
    if (!sendName && !sendPermissions) {
      onClose();
      return;
    }
    setError(null);
    // The callbacks of a `mutate` call do not run once this dialog has closed,
    // so an answer leaves the one opened since alone.
    save.mutate(
      {
        ...(sendName ? { name: trimmed } : {}),
        ...(sendPermissions ? { permissions: [...selected] } : {}),
        // The API refuses the edit when the role no longer holds this set.
        ...(sendPermissions && role !== null
          ? { expected_permissions: role.permissions }
          : {}),
      },
      {
        onSuccess: onClose,
        onError: (err) => {
          // A refusal no retry can get past. A permission ceiling is not one:
          // the permissions it names can be taken out.
          if (
            err instanceof ApiError &&
            ((err.status === 403 && !isPermissionCeiling(err)) ||
              (role !== null && err.reason === "not_found"))
          ) {
            onClose();
          }
        },
      },
    );
  };

  return (
    <Modal
      open
      title={t(
        role === null
          ? "communitySettings.roles.createDialogTitle"
          : "communitySettings.roles.editDialogTitle",
      )}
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
            disabled={save.isPending}
            onClick={submit}
          >
            {t("communitySettings.roles.save")}
          </button>
        </>
      }
    >
      <label className="field">
        {t("communitySettings.roles.nameLabel")}
        <input
          type="text"
          aria-label={t("communitySettings.roles.nameLabel")}
          aria-required
          {...fieldErrorProps(nameError !== null && errorId)}
          value={name}
          placeholder={t("communitySettings.roles.namePlaceholder")}
          onChange={(e) => setName(e.target.value)}
        />
        {nameError !== null && (
          <FieldError id={errorId}>{nameError.message}</FieldError>
        )}
      </label>

      <div className="roles-matrix">
        <span className="field-label">
          {t("communitySettings.roles.permissionsLabel")}
        </span>
        {COMMUNITY_PERMISSION_FAMILIES.map(({ family, codes }) => {
          const allOn = codes.every((code) => selected.has(code));
          return (
            <fieldset key={family} className="roles-family">
              <legend>
                <label>
                  <input
                    type="checkbox"
                    aria-label={`${t("communitySettings.roles.selectAll")}: ${t(`communitySettings.roles.family.${family}`)}`}
                    checked={allOn}
                    onChange={() => toggleFamily(codes, allOn)}
                  />
                  {t(`communitySettings.roles.family.${family}`)}
                </label>
              </legend>
              {codes.map((code) => (
                <label key={code} className="roles-perm">
                  <input
                    type="checkbox"
                    // The full code disambiguates the checkbox (several families
                    // share an action label such as "Read").
                    aria-label={code}
                    checked={selected.has(code)}
                    onChange={() => toggle(code)}
                  />
                  {t(permissionLabelKey(code))}
                </label>
              ))}
            </fieldset>
          );
        })}
      </div>

      {error !== null && nameError === null && (
        <FieldError id={errorId}>{error.message}</FieldError>
      )}
    </Modal>
  );
}

function permissionLabelKey(code: CommunityPermissionCode): TranslationKey {
  return `communitySettings.roles.code.${code}`;
}

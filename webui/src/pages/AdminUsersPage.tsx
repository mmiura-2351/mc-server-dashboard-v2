import {
  keepPreviousData,
  useMutation,
  useQuery,
  useQueryClient,
} from "@tanstack/react-query";
import { type FormEvent, useState } from "react";
import { ApiError, api } from "../api/client.ts";
import { trimAsApi } from "../api/limits.ts";
import { apiPath } from "../api/path.ts";
import type { components } from "../api/schema";
import { fieldErrorsFromValidation } from "../api/validationErrors.ts";
import { useCurrentUser } from "../auth/useCurrentUser.ts";
import { ActionButton } from "../components/ActionControl.tsx";
import { ConfirmDialog } from "../components/ConfirmDialog.tsx";
import { FieldError, fieldErrorProps } from "../components/FieldError.tsx";
import { Modal } from "../components/Modal.tsx";
import { PageTitle } from "../components/PageTitle.tsx";
import { PasswordInput } from "../components/PasswordInput.tsx";
import { ResizableTable } from "../components/ResizableColumns.tsx";
import { revealFocused } from "../components/revealFocused.ts";
import { useToast } from "../components/Toast.tsx";
import { type TranslationKey, t } from "../i18n/index.ts";
import { classifyQueryResult } from "../queryState.ts";
import { useLastPageWithRows, useOffsetParam } from "./urlState.ts";

// Platform admin Users page (WEBUI_SPEC.md 6.12 / 2.1): a paginated user table
// with the account lifecycle.
//
// On your own account the API (admin_users.py):
// - refuses deactivate and delete with 409 `self_target` (use the account page),
//   so the row hides them.
// - allows revoking your own admin flag, unless you are the last active admin.
//   We confirm first, since it locks you out of /admin.

type AdminUserResponse = components["schemas"]["AdminUserResponse"];

// The API caps a single page at 100 and defaults to 50 (admin_users.py).
const PAGE_SIZE = 50;

function usersUrl(offset: number): "/api/admin/users" {
  const params = new URLSearchParams({
    limit: String(PAGE_SIZE),
    offset: String(offset),
  });
  return `/api/admin/users?${params.toString()}` as "/api/admin/users";
}

// Map an admin-create problem `reason` to its message. The password policy's
// reasons (SECURITY.md Section 1) and the duplicate / invalid ones reuse the
// register copy.
const CREATE_REASON_KEY: Record<string, TranslationKey> = {
  too_short: "register.reason.too_short",
  too_long: "register.reason.too_long_for_bcrypt",
  too_long_for_bcrypt: "register.reason.too_long_for_bcrypt",
  insufficient_complexity: "register.reason.insufficient_complexity",
  common_password: "register.reason.common_password",
  contains_user_info: "register.reason.contains_user_info",
  simple_pattern: "register.reason.simple_pattern",
  username_taken: "register.reason.username_taken",
  email_taken: "register.reason.email_taken",
  invalid_username: "register.reason.invalid_username",
  invalid_email: "register.reason.invalid_email",
};

interface CreateFieldErrors {
  username?: string;
  email?: string;
  password?: string;
  // For an unmapped reason or a failure with none (network), so the dialog
  // never sits silent.
  general?: string;
}

// The request's fields, which a structural 422's `loc` names; they map 1:1 to
// the form's inputs.
const CREATE_VALIDATION_FIELDS = ["username", "email", "password"] as const;

function createFieldForReason(reason: string): keyof CreateFieldErrors {
  if (reason === "username_taken" || reason === "invalid_username") {
    return "username";
  }
  if (reason === "email_taken" || reason === "invalid_email") {
    return "email";
  }
  return "password";
}

// The lifecycle routes' reasons (admin_users.py) with a message of their own.
const LIFECYCLE_REASON_KEY: Record<string, TranslationKey> = {
  self_target: "admin.users.error.self_target",
  last_platform_admin: "admin.users.error.last_platform_admin",
  owns_community: "admin.users.error.owns_community",
  not_found: "admin.users.error.not_found",
};

function lifecycleErrorMessage(err: unknown): string {
  if (err instanceof ApiError && err.reason !== undefined) {
    const key = LIFECYCLE_REASON_KEY[err.reason];
    if (key !== undefined) {
      return t(key);
    }
  }
  return t("admin.users.error.generic");
}

export function AdminUsersPage() {
  const queryClient = useQueryClient();
  const { showToast } = useToast();
  const { data: me } = useCurrentUser();
  // Page offset lives in `?offset=N` so Back restores the prior page.
  const [offset, setOffset] = useOffsetParam();
  const [createOpen, setCreateOpen] = useState(false);
  const [deleteTarget, setDeleteTarget] = useState<AdminUserResponse | null>(
    null,
  );
  const [selfRevoke, setSelfRevoke] = useState(false);
  // The users whose lifecycle mutation is in flight; each one's row actions are
  // disabled until it settles so a second click can't double-fire.
  const [pendingUserIds, setPendingUserIds] = useState<ReadonlySet<string>>(
    new Set(),
  );

  const usersQuery = useQuery({
    queryKey: ["users", "list", offset],
    queryFn: ({ signal }) => api.get(usersUrl(offset), { signal }),
    placeholderData: keepPreviousData,
  });
  useLastPageWithRows(usersQuery, PAGE_SIZE, [offset, setOffset]);
  const usersState = classifyQueryResult(usersQuery);

  const invalidate = () => {
    queryClient.invalidateQueries({ queryKey: ["users", "list"] });
    // Revoking your own flag changes the current user.
    queryClient.invalidateQueries({ queryKey: ["users", "me"] });
  };

  const runLifecycle = async (
    userId: string,
    action: () => Promise<unknown>,
    successKey: TranslationKey,
  ) => {
    if (pendingUserIds.has(userId)) {
      return;
    }
    setPendingUserIds((ids) => new Set(ids).add(userId));
    try {
      await action();
      showToast(t(successKey), "success");
      invalidate();
    } catch (err) {
      showToast(lifecycleErrorMessage(err), "error");
    } finally {
      setPendingUserIds((ids) => new Set([...ids].filter((i) => i !== userId)));
    }
  };

  const setActive = (user: AdminUserResponse, active: boolean) => {
    const path = apiPath(
      active
        ? "/api/admin/users/{user_id}/reactivate"
        : "/api/admin/users/{user_id}/deactivate",
      { user_id: user.id },
    );
    runLifecycle(
      user.id,
      () => api.post(path),
      active ? "admin.users.reactivated" : "admin.users.deactivated",
    );
  };

  const setAdmin = (user: AdminUserResponse, grant: boolean) => {
    runLifecycle(
      user.id,
      () =>
        api.put(
          apiPath("/api/admin/users/{user_id}/platform-admin", {
            user_id: user.id,
          }),
          { body: JSON.stringify({ grant }) },
        ),
      grant ? "admin.users.adminGranted" : "admin.users.adminRevoked",
    );
  };

  const onToggleAdmin = (user: AdminUserResponse) => {
    // The API permits this, but it locks you out of the admin area.
    if (user.is_platform_admin && user.id === me?.id) {
      setSelfRevoke(true);
      return;
    }
    setAdmin(user, !user.is_platform_admin);
  };

  const onDelete = () => {
    if (deleteTarget === null) {
      return;
    }
    const target = deleteTarget;
    setDeleteTarget(null);
    runLifecycle(
      target.id,
      () =>
        api.delete(
          apiPath("/api/admin/users/{user_id}", { user_id: target.id }),
        ),
      "admin.users.deleted",
    );
  };

  const total = usersQuery.data?.total ?? 0;
  const users = usersQuery.data?.users ?? [];
  const hasNext = offset + PAGE_SIZE < total;
  const rangeFrom = total === 0 ? 0 : offset + 1;
  const rangeTo = offset + users.length;

  return (
    <div className="admin-users">
      <div className="page-head">
        <div>
          <PageTitle page={t("page.adminUsers")} />
          <h1>{t("page.adminUsers")}</h1>
          <div className="sub">
            {total} {t("admin.users.count", { count: total })}
          </div>
        </div>
        <button
          type="button"
          className="btn primary"
          onClick={() => setCreateOpen(true)}
        >
          {t("admin.users.create")}
        </button>
      </div>

      {usersState.kind === "pending" ? (
        <p className="sub" role="status">
          {t("admin.users.loading")}
        </p>
      ) : /* Error only when there is nothing to show: a failed background
           refetch keeps `data`, so the cached page keeps rendering. */
      usersState.kind === "error" ? (
        <p className="field-error" role="alert">
          {t("admin.users.loadError")}
        </p>
      ) : users.length === 0 ? (
        <p className="sub">{t("admin.users.empty")}</p>
      ) : (
        <div
          className="card users-table"
          style={{ padding: 0 }}
          ref={revealFocused}
        >
          <ResizableTable storageKey="mcsd.colw.admin-users" className="data">
            <thead>
              <tr>
                <th>{t("admin.users.colUsername")}</th>
                <th>{t("admin.users.colEmail")}</th>
                <th>{t("admin.users.colStatus")}</th>
                <th>{t("admin.users.colAdmin")}</th>
                <th>{t("admin.users.colCreated")}</th>
                <th />
              </tr>
            </thead>
            <tbody>
              {users.map((user) => (
                <UserRow
                  key={user.id}
                  user={user}
                  isSelf={user.id === me?.id}
                  pending={pendingUserIds.has(user.id)}
                  onToggleActive={() => setActive(user, !user.active)}
                  onToggleAdmin={() => onToggleAdmin(user)}
                  onDelete={() => setDeleteTarget(user)}
                />
              ))}
            </tbody>
          </ResizableTable>
        </div>
      )}

      <div className="users-paging">
        <ActionButton
          type="button"
          className="btn sm ghost"
          disabled={offset === 0 || usersQuery.isFetching}
          onClick={() => setOffset(Math.max(0, offset - PAGE_SIZE))}
        >
          {t("admin.users.prev")}
        </ActionButton>
        <span className="sub">
          {t("admin.users.range", {
            from: rangeFrom,
            to: rangeTo,
            total,
          })}
        </span>
        <ActionButton
          type="button"
          className="btn sm ghost"
          disabled={!hasNext || usersQuery.isFetching}
          onClick={() => setOffset(offset + PAGE_SIZE)}
        >
          {t("admin.users.next")}
        </ActionButton>
      </div>

      {createOpen && (
        <CreateUserDialog
          onClose={() => setCreateOpen(false)}
          onCreated={() => {
            showToast(t("admin.users.created"), "success");
            invalidate();
          }}
        />
      )}

      <ConfirmDialog
        open={deleteTarget !== null}
        title={t("admin.users.deleteTitle")}
        body={t("admin.users.deleteBody")}
        confirmPhrase={deleteTarget?.username ?? ""}
        confirmLabel={t("admin.users.deleteConfirm")}
        promptLabel={t("admin.users.deletePrompt")}
        onConfirm={onDelete}
        onClose={() => setDeleteTarget(null)}
      />

      <Modal
        open={selfRevoke}
        title={t("admin.users.selfRevokeTitle")}
        onClose={() => setSelfRevoke(false)}
        footer={
          <>
            <button
              type="button"
              className="btn ghost"
              onClick={() => setSelfRevoke(false)}
            >
              {t("common.cancel")}
            </button>
            <button
              type="button"
              className="btn danger"
              onClick={() => {
                setSelfRevoke(false);
                if (me !== undefined) {
                  setAdmin(me as AdminUserResponse, false);
                }
              }}
            >
              {t("admin.users.selfRevokeConfirm")}
            </button>
          </>
        }
      >
        <p>{t("admin.users.selfRevokeBody")}</p>
      </Modal>
    </div>
  );
}

function UserRow({
  user,
  isSelf,
  pending,
  onToggleActive,
  onToggleAdmin,
  onDelete,
}: {
  user: AdminUserResponse;
  isSelf: boolean;
  pending: boolean;
  onToggleActive: () => void;
  onToggleAdmin: () => void;
  onDelete: () => void;
}) {
  return (
    <tr style={user.active ? undefined : { opacity: 0.55 }}>
      <td>
        <strong>{user.username}</strong>
        {isSelf ? (
          <span className="badge admin"> {t("admin.users.you")}</span>
        ) : null}
      </td>
      <td className="dim" title={user.email}>
        {user.email}
      </td>
      <td>
        <span className={`pill ${user.active ? "running" : "stopped"}`}>
          {user.active
            ? t("admin.users.statusActive")
            : t("admin.users.statusDeactivated")}
        </span>
      </td>
      <td>
        {user.is_platform_admin ? (
          <span className="badge admin">{t("admin.users.adminYes")}</span>
        ) : (
          t("admin.users.adminNo")
        )}
      </td>
      <td className="num">{new Date(user.created_at).toLocaleDateString()}</td>
      <td className="row-actions">
        <ActionButton
          type="button"
          className="btn sm"
          disabled={pending}
          onClick={onToggleAdmin}
        >
          {user.is_platform_admin
            ? t("admin.users.revokeAdmin")
            : t("admin.users.makeAdmin")}
        </ActionButton>
        {/* The API refuses these for your own account (409 self_target); a
            signed-in account is active, so it has no reactivate either. */}
        {isSelf ? null : (
          <>
            <ActionButton
              type="button"
              className="btn sm"
              disabled={pending}
              onClick={onToggleActive}
            >
              {user.active
                ? t("admin.users.deactivate")
                : t("admin.users.reactivate")}
            </ActionButton>
            <ActionButton
              type="button"
              className="btn sm danger"
              disabled={pending}
              onClick={onDelete}
            >
              {t("admin.users.delete")}
            </ActionButton>
          </>
        )}
      </td>
    </tr>
  );
}

// Mounted for one opening: its state starts empty, and an answer that comes after
// it is closed leaves the dialog opened next alone.
function CreateUserDialog({
  onClose,
  onCreated,
}: {
  onClose: () => void;
  /** The user was created, whether or not this dialog is still open. */
  onCreated: () => void;
}) {
  const [username, setUsername] = useState("");
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [errors, setErrors] = useState<CreateFieldErrors>({});

  const mutation = useMutation({
    mutationFn: () =>
      api.post("/api/admin/users", {
        body: JSON.stringify({ username, email, password }),
      }),
    onSuccess: onCreated,
    onError: (err) => {
      // A structural 422 `validation_error` arrives for what onSubmit does not
      // check: a username over 64 characters, an email over 254 or a password
      // over 1024 (the request's max_length), or a NUL or lone surrogate in any
      // field. Its entries go under their fields, worded by validator type (an
      // over-length value as too long, a NUL or lone surrogate as invalid). One
      // that names none of these fields, an unmapped reason, and a failure with
      // none fall back to a generic inline error so the dialog never sits
      // silent.
      if (err instanceof ApiError && err.reason !== undefined) {
        const key = CREATE_REASON_KEY[err.reason];
        if (key !== undefined) {
          setErrors({ [createFieldForReason(err.reason)]: t(key) });
          return;
        }
        if (err.reason === "validation_error") {
          const fieldErrors = fieldErrorsFromValidation(
            err.body,
            CREATE_VALIDATION_FIELDS,
          );
          if (fieldErrors !== null) {
            setErrors(fieldErrors);
            return;
          }
        }
      }
      setErrors({ general: t("admin.users.error.generic") });
    },
  });

  const onSubmit = (event: FormEvent) => {
    event.preventDefault();
    // The API refuses an empty field; it trims the username and email first.
    const local: CreateFieldErrors = {};
    if (trimAsApi(username) === "") {
      local.username = t("common.fieldError.required");
    }
    if (trimAsApi(email) === "") {
      local.email = t("common.fieldError.required");
    }
    if (password === "") {
      local.password = t("common.fieldError.required");
    }
    if (Object.keys(local).length > 0) {
      setErrors(local);
      return;
    }
    setErrors({});
    // Called only while this dialog is open.
    mutation.mutate(undefined, { onSuccess: onClose });
  };

  return (
    <Modal
      open
      title={t("admin.users.createTitle")}
      onClose={onClose}
      footer={
        <>
          <button type="button" className="btn ghost" onClick={onClose}>
            {t("common.cancel")}
          </button>
          <button
            type="submit"
            form="admin-create-user"
            className="btn primary"
            disabled={mutation.isPending}
          >
            {mutation.isPending
              ? t("admin.users.createSubmitting")
              : t("admin.users.createSubmit")}
          </button>
        </>
      }
    >
      <form id="admin-create-user" method="post" onSubmit={onSubmit} noValidate>
        {errors.general !== undefined ? (
          <div className="error" role="alert">
            {errors.general}
          </div>
        ) : null}
        <div className="field">
          <label htmlFor="admin-create-username">
            {t("admin.users.usernameLabel")}
          </label>
          <input
            id="admin-create-username"
            type="text"
            autoComplete="username"
            value={username}
            onChange={(e) => setUsername(e.target.value)}
            required
            {...fieldErrorProps(
              errors.username !== undefined && "admin-create-username-error",
            )}
          />
          {errors.username !== undefined ? (
            <FieldError
              id="admin-create-username-error"
              as="div"
              className="error"
            >
              {errors.username}
            </FieldError>
          ) : null}
        </div>
        <div className="field">
          <label htmlFor="admin-create-email">
            {t("admin.users.emailLabel")}
          </label>
          <input
            id="admin-create-email"
            type="email"
            autoComplete="off"
            value={email}
            onChange={(e) => setEmail(e.target.value)}
            required
            {...fieldErrorProps(
              errors.email !== undefined && "admin-create-email-error",
            )}
          />
          {errors.email !== undefined ? (
            <FieldError
              id="admin-create-email-error"
              as="div"
              className="error"
            >
              {errors.email}
            </FieldError>
          ) : null}
        </div>
        <div className="field">
          <label htmlFor="admin-create-password">
            {t("admin.users.passwordLabel")}
          </label>
          <PasswordInput
            id="admin-create-password"
            name="new-password"
            autoComplete="new-password"
            value={password}
            onChange={(e) => setPassword(e.target.value)}
            required
            {...fieldErrorProps(
              errors.password !== undefined && "admin-create-password-error",
            )}
          />
          <div className="hint">{t("admin.users.passwordHint")}</div>
          {errors.password !== undefined ? (
            <FieldError
              id="admin-create-password-error"
              as="div"
              className="error"
            >
              {errors.password}
            </FieldError>
          ) : null}
        </div>
      </form>
    </Modal>
  );
}

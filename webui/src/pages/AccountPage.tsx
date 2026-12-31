import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { type FormEvent, useId, useState } from "react";
import { ApiError, api } from "../api/client.ts";
import { trimAsApi } from "../api/limits.ts";
import type { components } from "../api/schema";
import { useSession } from "../auth/SessionProvider.tsx";
import { useCurrentUser } from "../auth/useCurrentUser.ts";
import { ActionButton } from "../components/ActionControl.tsx";
import { ConfirmDialog } from "../components/ConfirmDialog.tsx";
import {
  FieldError,
  type FormError,
  fieldErrorProps,
} from "../components/FieldError.tsx";
import { PageTitle } from "../components/PageTitle.tsx";
import { PasswordInput } from "../components/PasswordInput.tsx";
import { useToast } from "../components/Toast.tsx";
import { type TranslationKey, t } from "../i18n/index.ts";
import { classifyQueryResult } from "../queryState.ts";

type UserResponse = components["schemas"]["UserResponse"];
type CommunityResponse = components["schemas"]["CommunityResponse"];

// Map a problem's `reason` (WEBUI_SPEC.md 7.4) to its message under the
// `account.error.` prefix; an unrecognised one gets the generic message.
function errorMessage(error: unknown): string {
  if (error instanceof ApiError && error.reason !== undefined) {
    const key = `account.error.${error.reason}` as TranslationKey;
    if (knownErrorKey(key)) {
      return t(key);
    }
  }
  return t("account.error.generic");
}

// The field a refusal is about. Any other refusal is about none.
const PROFILE_REASON_FIELD: Record<string, "username" | "email"> = {
  username_taken: "username",
  invalid_username: "username",
  email_taken: "email",
  invalid_email: "email",
};
const PASSWORD_REASON_FIELD: Record<string, "current" | "next"> = {
  invalid_credentials: "current",
  too_short: "next",
  too_long: "next",
  too_long_for_bcrypt: "next",
  insufficient_complexity: "next",
  common_password: "next",
  contains_user_info: "next",
  simple_pattern: "next",
};

function formError<Field extends string>(
  error: unknown,
  reasonField: Record<string, Field>,
): FormError<Field> {
  const field =
    error instanceof ApiError && error.reason !== undefined
      ? reasonField[error.reason]
      : undefined;
  return {
    message: errorMessage(error),
    fields: field === undefined ? [] : [field],
  };
}

const KNOWN_ERROR_REASONS = new Set<string>([
  "username_taken",
  "email_taken",
  "invalid_username",
  "invalid_email",
  "invalid_credentials",
  "too_short",
  "too_long",
  "too_long_for_bcrypt",
  "insufficient_complexity",
  "common_password",
  "contains_user_info",
  "simple_pattern",
  "owns_community",
  "last_platform_admin",
]);

function knownErrorKey(key: string): key is TranslationKey {
  return KNOWN_ERROR_REASONS.has(key.replace("account.error.", ""));
}

export function AccountPage() {
  const { showToast } = useToast();

  const userQuery = useCurrentUser();
  const communitiesQuery = useQuery({
    queryKey: ["communities"],
    queryFn: ({ signal }) => api.get("/api/communities", { signal }),
  });
  const userState = classifyQueryResult(userQuery);
  const communitiesState = classifyQueryResult(communitiesQuery);

  if (userState.kind === "pending") {
    return (
      <div className="account">
        <PageTitle page={t("page.account")} />
        <p className="sub">{t("account.loading")}</p>
      </div>
    );
  }
  // Error only when there is nothing to show: a failed background refetch keeps
  // `data`, so the cached page keeps rendering.
  if (userState.kind === "error") {
    return (
      <div className="account">
        <PageTitle page={t("page.account")} />
        <p className="sub">{t("account.loadError")}</p>
      </div>
    );
  }

  return (
    <Loaded
      user={userState.data}
      communities={
        communitiesState.kind === "data" ? communitiesState.data : []
      }
      communitiesError={communitiesState.kind === "error"}
      showToast={showToast}
    />
  );
}

interface LoadedProps {
  user: UserResponse;
  communities: CommunityResponse[];
  communitiesError: boolean;
  showToast: (message: string, variant: "success" | "error") => void;
}

function Loaded({
  user,
  communities,
  communitiesError,
  showToast,
}: LoadedProps) {
  const { logout } = useSession();
  const queryClient = useQueryClient();
  // The page goes when the session ends, so this is never taken back.
  const [signingOut, setSigningOut] = useState(false);

  return (
    <div className="account">
      <div className="page-head">
        <div>
          <PageTitle page={t("page.account")} />
          <h1>{t("page.account")}</h1>
          <div className="sub">{t("account.subtitle")}</div>
        </div>
        <div className="actions">
          <ActionButton
            type="button"
            className="btn"
            disabled={signingOut}
            onClick={() => {
              setSigningOut(true);
              void logout();
            }}
          >
            {t("account.signOut")}
          </ActionButton>
        </div>
      </div>

      <ProfileSection
        user={user}
        showToast={showToast}
        onSaved={() => {
          queryClient.invalidateQueries({ queryKey: ["users", "me"] });
        }}
      />
      <PasswordSection username={user.username} showToast={showToast} />
      <MembershipsSection
        communities={communities}
        isError={communitiesError}
      />
      <DangerZone user={user} showToast={showToast} onDeleted={logout} />
    </div>
  );
}

interface ProfileSectionProps {
  user: UserResponse;
  showToast: LoadedProps["showToast"];
  onSaved: () => void;
}

function ProfileSection({ user, showToast, onSaved }: ProfileSectionProps) {
  const [username, setUsername] = useState(user.username);
  const [email, setEmail] = useState(user.email);
  const [error, setError] = useState<FormError<"username" | "email"> | null>(
    null,
  );
  const errorId = useId();
  const usernameErrorId = useId();
  const emailErrorId = useId();
  const [required, setRequired] = useState<{
    username?: string;
    email?: string;
  }>({});

  const mutation = useMutation({
    mutationFn: () =>
      api.patch("/api/users/me", { body: JSON.stringify({ username, email }) }),
    onSuccess: () => {
      setError(null);
      showToast(t("account.profile.saved"), "success");
      onSaved();
    },
    onError: (err) => {
      setError(formError(err, PROFILE_REASON_FIELD));
    },
  });

  const onSubmit = (event: FormEvent) => {
    event.preventDefault();
    // The API refuses an empty field; it trims the username and email first.
    const local: typeof required = {};
    if (trimAsApi(username) === "") {
      local.username = t("common.fieldError.required");
    }
    if (trimAsApi(email) === "") {
      local.email = t("common.fieldError.required");
    }
    setRequired(local);
    setError(null);
    if (Object.keys(local).length > 0) {
      return;
    }
    mutation.mutate();
  };

  return (
    <form className="card" onSubmit={onSubmit}>
      <h2>{t("account.profile.heading")}</h2>
      <div className="form-row">
        <label className="field">
          {t("account.profile.username")}
          <input
            type="text"
            aria-label={t("account.profile.username")}
            aria-required
            {...fieldErrorProps(
              required.username !== undefined && usernameErrorId,
              error?.fields.includes("username") && errorId,
            )}
            value={username}
            onChange={(event) => setUsername(event.target.value)}
          />
          {required.username !== undefined && (
            <FieldError id={usernameErrorId}>{required.username}</FieldError>
          )}
        </label>
        <label className="field">
          {t("account.profile.email")}
          <input
            type="email"
            aria-label={t("account.profile.email")}
            aria-required
            {...fieldErrorProps(
              required.email !== undefined && emailErrorId,
              error?.fields.includes("email") && errorId,
            )}
            value={email}
            onChange={(event) => setEmail(event.target.value)}
          />
          {required.email !== undefined && (
            <FieldError id={emailErrorId}>{required.email}</FieldError>
          )}
        </label>
      </div>
      {error !== null && (
        <FieldError id={errorId} as="p">
          {error.message}
        </FieldError>
      )}
      <ActionButton
        type="submit"
        className="btn primary"
        disabled={mutation.isPending}
      >
        {t("account.profile.save")}
      </ActionButton>
    </form>
  );
}

function PasswordSection({
  username,
  showToast,
}: {
  username: string;
  showToast: LoadedProps["showToast"];
}) {
  const [current, setCurrent] = useState("");
  const [next, setNext] = useState("");
  const [confirm, setConfirm] = useState("");
  const [error, setError] = useState<FormError<
    "current" | "next" | "confirm"
  > | null>(null);
  const errorId = useId();
  const currentErrorId = useId();
  const nextErrorId = useId();
  const [required, setRequired] = useState<{
    current?: string;
    next?: string;
  }>({});

  const mutation = useMutation({
    mutationFn: () =>
      api.put("/api/users/me/password", {
        body: JSON.stringify({
          current_password: current,
          new_password: next,
        }),
      }),
    onSuccess: () => {
      setError(null);
      setCurrent("");
      setNext("");
      setConfirm("");
      showToast(t("account.password.changed"), "success");
    },
    onError: (err) => {
      setError(formError(err, PASSWORD_REASON_FIELD));
    },
  });

  const onSubmit = (event: FormEvent) => {
    event.preventDefault();
    // The API refuses an empty password.
    const local: typeof required = {};
    if (current === "") {
      local.current = t("common.fieldError.required");
    }
    if (next === "") {
      local.next = t("common.fieldError.required");
    }
    setRequired(local);
    setError(null);
    if (Object.keys(local).length > 0) {
      return;
    }
    // Client-side match check, as on the register form. The API enforces the
    // password policy.
    if (next !== confirm) {
      setError({
        message: t("account.password.mismatch"),
        fields: ["confirm"],
      });
      return;
    }
    mutation.mutate();
  };

  return (
    <form className="card" method="post" onSubmit={onSubmit}>
      <h2>{t("account.password.heading")}</h2>
      {/* The signed-in username, for password managers to match the saved
          credential and save a new one against. Visually hidden rather than
          type="hidden", which some managers ignore; out of the tab order and
          the accessibility tree. */}
      <input
        type="text"
        name="username"
        autoComplete="username"
        value={username}
        readOnly
        tabIndex={-1}
        aria-hidden="true"
        className="visually-hidden"
      />
      <label className="field" htmlFor="account-password-current">
        {t("account.password.current")}
        <PasswordInput
          id="account-password-current"
          name="current-password"
          aria-label={t("account.password.current")}
          aria-required
          {...fieldErrorProps(
            required.current !== undefined && currentErrorId,
            error?.fields.includes("current") && errorId,
          )}
          autoComplete="current-password"
          value={current}
          onChange={(event) => setCurrent(event.target.value)}
        />
        {required.current !== undefined && (
          <FieldError id={currentErrorId}>{required.current}</FieldError>
        )}
      </label>
      <div className="form-row">
        <label className="field" htmlFor="account-password-new">
          {t("account.password.new")}
          <PasswordInput
            id="account-password-new"
            name="new-password"
            aria-label={t("account.password.new")}
            aria-required
            {...fieldErrorProps(
              required.next !== undefined && nextErrorId,
              error?.fields.includes("next") && errorId,
            )}
            autoComplete="new-password"
            value={next}
            onChange={(event) => setNext(event.target.value)}
          />
          {required.next !== undefined && (
            <FieldError id={nextErrorId}>{required.next}</FieldError>
          )}
        </label>
        <label className="field" htmlFor="account-password-confirm">
          {t("account.password.confirm")}
          <PasswordInput
            id="account-password-confirm"
            name="confirm-password"
            aria-label={t("account.password.confirm")}
            aria-required
            {...fieldErrorProps(error?.fields.includes("confirm") && errorId)}
            autoComplete="new-password"
            value={confirm}
            onChange={(event) => setConfirm(event.target.value)}
          />
        </label>
      </div>
      <p className="field-hint">{t("account.password.hint")}</p>
      {error !== null && (
        <FieldError id={errorId} as="p">
          {error.message}
        </FieldError>
      )}
      <ActionButton
        type="submit"
        className="btn primary"
        disabled={mutation.isPending}
      >
        {t("account.password.change")}
      </ActionButton>
    </form>
  );
}

function MembershipsSection({
  communities,
  isError,
}: {
  communities: CommunityResponse[];
  isError: boolean;
}) {
  return (
    <div className="card">
      <h2>{t("account.memberships.heading")}</h2>
      {isError ? (
        <p className="field-error">{t("account.memberships.loadError")}</p>
      ) : communities.length === 0 ? (
        <p className="sub">{t("account.memberships.none")}</p>
      ) : (
        <table className="data">
          <thead>
            <tr>
              <th>{t("account.memberships.community")}</th>
            </tr>
          </thead>
          <tbody>
            {communities.map((community) => (
              <tr key={community.id}>
                <td>{community.name}</td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
    </div>
  );
}

interface DangerZoneProps {
  user: UserResponse;
  showToast: LoadedProps["showToast"];
  onDeleted: () => void;
}

function DangerZone({ user, showToast, onDeleted }: DangerZoneProps) {
  const [open, setOpen] = useState(false);

  const mutation = useMutation({
    // Re-auth: the API verifies the current password before deleting the account
    // (WEBUI_SPEC.md 6.11). A wrong password is a 401 invalid_credentials.
    mutationFn: (password: string) =>
      api.delete("/api/users/me", { body: JSON.stringify({ password }) }),
    onSuccess: () => {
      setOpen(false);
      // The account is gone, so drop the local session and go to /login
      // (WEBUI_SPEC.md 7.1).
      onDeleted();
    },
    onError: (error) => {
      setOpen(false);
      showToast(errorMessage(error), "error");
    },
  });

  return (
    <div className="card danger-zone">
      <h2>{t("account.delete.heading")}</h2>
      <div className="row">
        <div>
          <strong>{t("account.delete.label")}</strong>
          <div className="desc">{t("account.delete.desc")}</div>
        </div>
        <button
          type="button"
          className="btn danger"
          onClick={() => setOpen(true)}
        >
          {t("account.delete.open")}
        </button>
      </div>

      <ConfirmDialog
        open={open}
        title={t("account.delete.dialogTitle")}
        body={t("account.delete.dialogBody")}
        confirmPhrase={user.username}
        confirmLabel={t("account.delete.confirm")}
        promptLabel={t("account.delete.prompt")}
        passwordLabel={t("account.delete.password")}
        username={user.username}
        onConfirm={(password) => mutation.mutate(password)}
        onClose={() => setOpen(false)}
      />
    </div>
  );
}

import { type FormEvent, useState } from "react";
import { Link, useNavigate } from "react-router";
import { ApiError, api } from "../api/client.ts";
import { trimAsApi } from "../api/limits.ts";
import { fieldErrorsFromValidation } from "../api/validationErrors.ts";
import { useSession } from "../auth/SessionProvider.tsx";
import { accessTokenFromBody } from "../auth/session.ts";
import { ActionButton } from "../components/ActionControl.tsx";
import { FieldError, fieldErrorProps } from "../components/FieldError.tsx";
import { PageTitle } from "../components/PageTitle.tsx";
import { PasswordInput } from "../components/PasswordInput.tsx";
import { useToast } from "../components/Toast.tsx";
import { type TranslationKey, t } from "../i18n/index.ts";
import { LANDING_PATH } from "../routes.ts";

// Register page (WEBUI_SPEC.md 6.1). Posts to /users; on success it signs the
// new user in directly by logging in with the just-entered credentials,
// adopting the token through the session layer, and landing on the dashboard.
// If that auto-login step fails, it falls back to the
// route-to-login-with-notice path so the user can sign in manually with no
// scary error. The server is authoritative on password strength; the client
// only refuses a password that holds the username or email, which every policy
// refuses. The minimum length is the configured policy's, so the server says
// what is too short. The 409 and 422 reason codes surface inline against the relevant
// field; other failures (registration closed / throttled / unexpected) go to a
// toast.

interface FieldErrors {
  username?: string;
  email?: string;
  password?: string;
}

// Map a server problem+json reason to its inline message and field. Reasons the
// register endpoint emits are enumerated in users.py (register_user).
const REASON_KEY: Record<string, TranslationKey> = {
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

// The refusals that no field can mend, shown in a toast.
const FORM_REASON_KEY: Record<string, TranslationKey> = {
  registration_disabled: "register.registrationDisabled",
  registration_throttled: "register.registrationThrottled",
};

function fieldForReason(reason: string): keyof FieldErrors {
  if (reason === "username_taken" || reason === "invalid_username") {
    return "username";
  }
  if (reason === "email_taken" || reason === "invalid_email") {
    return "email";
  }
  return "password";
}

// The reachable structural-422 path here: a value past its Pydantic
// `max_length` clears localValidate and is rejected server-side. The fields map
// 1:1 to the form, so the shared `fieldErrorsFromValidation` util keys directly
// off them.
const VALIDATION_FIELDS = ["username", "email", "password"] as const;

// Client-side check of the required fields and the password's user-info rule; the
// server remains authoritative. A username or email the API trims to nothing is empty.
function localValidate(
  username: string,
  email: string,
  password: string,
  confirm: string,
): FieldErrors {
  const errors: FieldErrors = {};
  if (trimAsApi(username) === "") {
    errors.username = t("common.fieldError.required");
  }
  if (trimAsApi(email) === "") {
    errors.email = t("common.fieldError.required");
  }
  if (password === "") {
    errors.password = t("common.fieldError.required");
  } else if (
    (username !== "" &&
      password.toLowerCase().includes(username.toLowerCase())) ||
    (email !== "" && password.toLowerCase().includes(email.toLowerCase()))
  ) {
    errors.password = t("register.reason.contains_user_info");
  } else if (confirm !== password) {
    errors.password = t("register.errPasswordMismatch");
  }
  return errors;
}

export function RegisterPage() {
  const navigate = useNavigate();
  const { signIn } = useSession();
  const { showToast } = useToast();
  const [username, setUsername] = useState("");
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [confirm, setConfirm] = useState("");
  const [errors, setErrors] = useState<FieldErrors>({});
  const [submitting, setSubmitting] = useState(false);

  async function onSubmit(event: FormEvent) {
    event.preventDefault();
    const local = localValidate(username, email, password, confirm);
    if (Object.keys(local).length > 0) {
      setErrors(local);
      return;
    }
    setErrors({});
    setSubmitting(true);
    try {
      await api.post("/api/users", {
        body: JSON.stringify({ username, email, password }),
      });
      // Sign the new user in directly with the just-entered credentials,
      // reusing the same /auth/login + session-adopt path the login page takes.
      // If this step fails, fall back to the route-to-login-with-notice path so
      // the user can sign in manually.
      try {
        const accessToken = accessTokenFromBody(
          await api.post("/api/auth/login", {
            body: JSON.stringify({ username, password }),
          }),
        );
        if (accessToken === null) {
          // A 200 without a usable token takes the fallback below.
          throw new Error("login response carried no access token");
        }
        signIn(accessToken);
        navigate(LANDING_PATH, { replace: true });
      } catch {
        showToast(t("register.success"), "success");
        navigate("/login", { replace: true });
      }
    } catch (err) {
      if (err instanceof ApiError && err.reason !== undefined) {
        const messageKey = REASON_KEY[err.reason];
        if (messageKey !== undefined) {
          setErrors({ [fieldForReason(err.reason)]: t(messageKey) });
          setSubmitting(false);
          return;
        }
        if (err.reason === "validation_error") {
          const fieldErrors = fieldErrorsFromValidation(
            err.body,
            VALIDATION_FIELDS,
          );
          if (fieldErrors !== null) {
            setErrors(fieldErrors);
            setSubmitting(false);
            return;
          }
        }
      }
      const formKey =
        err instanceof ApiError && err.reason !== undefined
          ? FORM_REASON_KEY[err.reason]
          : undefined;
      showToast(t(formKey ?? "register.genericError"), "error");
      setSubmitting(false);
    }
  }

  return (
    <div className="auth-wrap">
      <form
        className="card auth-card"
        method="post"
        onSubmit={onSubmit}
        noValidate
      >
        <PageTitle page={t("register.submit")} />
        <h1 className="visually-hidden">{t("app.title")}</h1>
        <div className="brand">
          <span className="cube" aria-hidden="true" />
          {t("app.title")}
        </div>
        <div className="field">
          <label htmlFor="register-username">{t("auth.fieldUsername")}</label>
          <input
            id="register-username"
            type="text"
            autoComplete="username"
            placeholder={t("register.usernamePlaceholder")}
            value={username}
            onChange={(e) => setUsername(e.target.value)}
            required
            {...fieldErrorProps(
              errors.username !== undefined && "register-username-error",
            )}
          />
          {errors.username !== undefined ? (
            <FieldError id="register-username-error" as="div" className="error">
              {errors.username}
            </FieldError>
          ) : null}
        </div>
        <div className="field">
          <label htmlFor="register-email">{t("auth.fieldEmail")}</label>
          <input
            id="register-email"
            type="email"
            autoComplete="email"
            placeholder={t("register.emailPlaceholder")}
            value={email}
            onChange={(e) => setEmail(e.target.value)}
            required
            {...fieldErrorProps(
              errors.email !== undefined && "register-email-error",
            )}
          />
          {errors.email !== undefined ? (
            <FieldError id="register-email-error" as="div" className="error">
              {errors.email}
            </FieldError>
          ) : null}
        </div>
        <div className="field">
          <label htmlFor="register-password">{t("auth.fieldPassword")}</label>
          <PasswordInput
            id="register-password"
            name="new-password"
            autoComplete="new-password"
            value={password}
            onChange={(e) => setPassword(e.target.value)}
            required
            {...fieldErrorProps(
              errors.password !== undefined && "register-password-error",
            )}
          />
          <div className="hint">{t("register.passwordHint")}</div>
          {errors.password !== undefined ? (
            <FieldError id="register-password-error" as="div" className="error">
              {errors.password}
            </FieldError>
          ) : null}
        </div>
        <div className="field">
          <label htmlFor="register-confirm">
            {t("register.confirmPassword")}
          </label>
          <PasswordInput
            id="register-confirm"
            name="confirm-password"
            autoComplete="new-password"
            value={confirm}
            onChange={(e) => setConfirm(e.target.value)}
            required
          />
        </div>
        <ActionButton
          type="submit"
          className="btn primary auth-submit"
          disabled={submitting}
        >
          {submitting ? t("register.submitting") : t("register.submit")}
        </ActionButton>
        <div className="alt">
          <Link to="/login">{t("auth.toLogin")}</Link>
        </div>
      </form>
    </div>
  );
}

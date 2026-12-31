import { type FormEvent, useState } from "react";
import { Link, useLocation, useNavigate, useSearchParams } from "react-router";
import { ApiError, api } from "../api/client.ts";
import { useSession } from "../auth/SessionProvider.tsx";
import { accessTokenFromBody } from "../auth/session.ts";
import { ActionButton } from "../components/ActionControl.tsx";
import {
  FieldError,
  type FormError,
  fieldErrorProps,
} from "../components/FieldError.tsx";
import { PageTitle } from "../components/PageTitle.tsx";
import { PasswordInput } from "../components/PasswordInput.tsx";
import { t } from "../i18n/index.ts";
import { postLoginPath, safeNextPath } from "../routes.ts";

// Login page (WEBUI_SPEC.md 6.1). Posts credentials to /auth/login; the API
// returns the access token and sets the refresh cookie. We adopt the access
// token through the session layer and land on the page the caller was sent
// from, or on the dashboard. A 401 collapses every credential failure (unknown
// user / wrong password / lockout) to one generic inline message that does not
// say which it was (AUTH_API.md Section 1).
export function LoginPage() {
  const { signIn } = useSession();
  const navigate = useNavigate();
  const from = (useLocation().state as { from?: unknown } | null)?.from;
  const [searchParams] = useSearchParams();
  // The session-expiry flow carries the return-to target and the reason on the
  // URL so a refresh/bookmark of /login stays consistent. `next` is validated
  // against open redirects; `expired` drives the explanatory notice.
  const nextPath = safeNextPath(searchParams.get("next"));
  const expired = searchParams.get("reason") === "expired";
  const [username, setUsername] = useState("");
  const [password, setPassword] = useState("");
  const [error, setError] = useState<FormError<"credentials"> | null>(null);
  const [submitting, setSubmitting] = useState(false);

  async function onSubmit(event: FormEvent) {
    event.preventDefault();
    setError(null);
    setSubmitting(true);
    try {
      const accessToken = accessTokenFromBody(
        await api.post("/api/auth/login", {
          body: JSON.stringify({ username, password }),
        }),
      );
      if (accessToken === null) {
        // A 200 without a usable token is a generic fault below.
        throw new Error("login response carried no access token");
      }
      signIn(accessToken);
      // A validated `next` (session-expiry return-to) wins over the target the
      // route guard stashed; without either, the post-login landing.
      navigate(nextPath ?? postLoginPath(from), { replace: true });
    } catch (err) {
      // 401 is the only credential outcome; everything else is a generic fault.
      setError(
        err instanceof ApiError && err.status === 401
          ? {
              message: t("login.invalidCredentials"),
              fields: ["credentials"],
            }
          : { message: t("login.genericError"), fields: [] },
      );
      setSubmitting(false);
    }
  }

  // Either the username or the password is wrong; the API does not say which.
  const credentialsErrorProps = fieldErrorProps(
    error?.fields.includes("credentials") && "login-error",
  );

  return (
    <div className="auth-wrap">
      <form className="card auth-card" method="post" onSubmit={onSubmit}>
        <PageTitle page={t("login.submit")} />
        <h1 className="visually-hidden">{t("app.title")}</h1>
        <div className="brand">
          <span className="cube" aria-hidden="true" />
          {t("app.title")}
        </div>
        {expired ? (
          <div className="notice" role="status">
            {t("login.sessionExpired")}
          </div>
        ) : null}
        <div className="field">
          <label htmlFor="login-username">{t("auth.fieldUsername")}</label>
          <input
            id="login-username"
            type="text"
            name="username"
            autoComplete="username"
            placeholder={t("login.usernamePlaceholder")}
            value={username}
            onChange={(e) => setUsername(e.target.value)}
            required
            {...credentialsErrorProps}
          />
        </div>
        <div className="field">
          <label htmlFor="login-password">{t("auth.fieldPassword")}</label>
          <PasswordInput
            id="login-password"
            name="current-password"
            autoComplete="current-password"
            value={password}
            onChange={(e) => setPassword(e.target.value)}
            required
            {...credentialsErrorProps}
          />
          {error !== null ? (
            <FieldError id="login-error" as="div" className="error">
              {error.message}
            </FieldError>
          ) : null}
        </div>
        <ActionButton
          type="submit"
          className="btn primary auth-submit"
          disabled={submitting}
        >
          {submitting ? t("login.submitting") : t("login.submit")}
        </ActionButton>
        <div className="alt">
          <Link to="/register">{t("auth.toRegister")}</Link>
        </div>
      </form>
    </div>
  );
}

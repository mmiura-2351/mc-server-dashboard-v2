import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { MemoryRouter, Route, Routes, useLocation } from "react-router";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { SessionProvider } from "../auth/SessionProvider.tsx";
import { resetForTesting } from "../auth/session.ts";
import { clearAccessToken, getAccessToken } from "../auth/tokenStore.ts";
import { ToastProvider } from "../components/Toast.tsx";
import { setLanguage, t } from "../i18n/index.ts";
import { ja } from "../i18n/ja.ts";
import { RegisterPage } from "./RegisterPage.tsx";

function PathProbe() {
  return <span data-testid="path">{useLocation().pathname}</span>;
}

function renderRegister() {
  render(
    <QueryClientProvider client={new QueryClient()}>
      <ToastProvider>
        <MemoryRouter initialEntries={["/register"]}>
          <SessionProvider>
            <Routes>
              <Route path="/register" element={<RegisterPage />} />
              <Route path="*" element={<PathProbe />} />
            </Routes>
          </SessionProvider>
        </MemoryRouter>
      </ToastProvider>
    </QueryClientProvider>,
  );
}

// Fill the form with values that pass the client-side checks so submission
// reaches the network, where the test controls the response.
function fillValid() {
  fireEvent.change(screen.getByLabelText(t("auth.fieldUsername")), {
    target: { value: "alice" },
  });
  fireEvent.change(screen.getByLabelText(t("auth.fieldEmail")), {
    target: { value: "alice@example.com" },
  });
  fireEvent.change(screen.getByLabelText(t("auth.fieldPassword")), {
    target: { value: "longenoughpassword" },
  });
  fireEvent.change(screen.getByLabelText(t("register.confirmPassword")), {
    target: { value: "longenoughpassword" },
  });
}

// A successful POST /api/users 201 response body.
function registeredResponse(): Response {
  return new Response(
    JSON.stringify({
      id: "u1",
      username: "alice",
      email: "alice@example.com",
      is_platform_admin: false,
    }),
    { status: 201, headers: { "content-type": "application/json" } },
  );
}

// Route fetches by URL so the SessionProvider's bootstrap probe
// (POST /api/auth/session) does not consume the per-test register/login mocks.
// The bootstrap resolves signed-out; the register and login responses are queued
// per test.
const usersQueue: Response[] = [];
const loginQueue: Response[] = [];

function queueUsers(response: Response) {
  usersQueue.push(response);
}

function queueLogin(response: Response) {
  loginQueue.push(response);
}

const fetchMock = vi.fn((input: RequestInfo | URL) => {
  const url = typeof input === "string" ? input : input.toString();
  if (url.endsWith("/api/auth/session")) {
    // Bootstrap probe: resolve signed-out so it stays out of the way.
    return Promise.resolve(new Response(null, { status: 401 }));
  }
  if (url.endsWith("/api/users")) {
    const next = usersQueue.shift();
    if (next === undefined) throw new Error(`unqueued POST ${url}`);
    return Promise.resolve(next);
  }
  if (url.endsWith("/api/auth/login")) {
    const next = loginQueue.shift();
    if (next === undefined) throw new Error(`unqueued POST ${url}`);
    return Promise.resolve(next);
  }
  throw new Error(`unexpected fetch ${url}`);
});

beforeEach(() => {
  vi.stubGlobal("fetch", fetchMock);
  fetchMock.mockClear();
  usersQueue.length = 0;
  loginQueue.length = 0;
  clearAccessToken();
});

afterEach(() => {
  vi.unstubAllGlobals();
  resetForTesting();
});

function submit() {
  fireEvent.click(screen.getByRole("button", { name: t("register.submit") }));
}

describe("RegisterPage", () => {
  it("exposes a top-level heading naming the app (a11y; #678)", async () => {
    renderRegister();

    expect(
      await screen.findByRole("heading", { level: 1, name: t("app.title") }),
    ).toBeInTheDocument();
  });

  it("surfaces a server 422 weak-password reason inline", async () => {
    queueUsers(
      new Response(JSON.stringify({ reason: "simple_pattern", status: 422 }), {
        status: 422,
        headers: { "content-type": "application/problem+json" },
      }),
    );
    renderRegister();
    fillValid();
    submit();

    expect(
      await screen.findByText(t("register.reason.simple_pattern")),
    ).toBeInTheDocument();
  });

  it.each([
    [403, "registration_disabled", "register.registrationDisabled"],
    [429, "registration_throttled", "register.registrationThrottled"],
    [422, "too_long", "register.reason.too_long_for_bcrypt"],
  ] as const)(
    "says what is wrong on a %i %s (#5707)",
    async (status, reason, key) => {
      queueUsers(
        new Response(JSON.stringify({ reason, status }), {
          status,
          headers: { "content-type": "application/problem+json" },
        }),
      );
      renderRegister();
      fillValid();
      submit();

      expect(await screen.findByText(t(key))).toBeInTheDocument();
      expect(screen.queryByText(t("register.genericError"))).toBeNull();
    },
  );

  it("maps a structural 422 validation_error to inline field errors in the active language", async () => {
    // A value Pydantic rejects passes localValidate and submits, and comes back
    // as a structural validation_error carrying the per-field errors list
    // (loc/msg/type). The field error is chosen by `type`, never the English
    // `msg`.
    queueUsers(
      new Response(
        JSON.stringify({
          reason: "validation_error",
          status: 422,
          errors: [
            {
              loc: ["body", "username"],
              msg: "String should have at least 1 character",
              type: "string_too_short",
            },
            {
              loc: ["body", "email"],
              msg: "value is not a valid email address",
              type: "value_error",
            },
          ],
        }),
        {
          status: 422,
          headers: { "content-type": "application/problem+json" },
        },
      ),
    );
    setLanguage("ja");
    try {
      renderRegister();
      fillValid();
      submit();

      expect(
        await screen.findByText(ja["common.fieldError.tooShort"]),
      ).toBeInTheDocument();
      expect(
        screen.getByText(ja["common.fieldError.invalid"]),
      ).toBeInTheDocument();
      expect(
        screen.queryByText("String should have at least 1 character"),
      ).toBeNull();
      expect(
        screen.queryByText("value is not a valid email address"),
      ).toBeNull();
    } finally {
      setLanguage("en");
    }
  });

  it("shows the generic field message for an unknown validation type", async () => {
    queueUsers(
      new Response(
        JSON.stringify({
          reason: "validation_error",
          status: 422,
          errors: [
            {
              loc: ["body", "username"],
              msg: "Some future Pydantic message",
              type: "some_future_type",
            },
          ],
        }),
        {
          status: 422,
          headers: { "content-type": "application/problem+json" },
        },
      ),
    );
    renderRegister();
    fillValid();
    submit();

    expect(
      await screen.findByText(t("common.fieldError.invalid")),
    ).toBeInTheDocument();
    expect(screen.queryByText("Some future Pydantic message")).toBeNull();
  });

  it("falls back to the generic toast for an unmappable structural 422", async () => {
    queueUsers(
      new Response(
        JSON.stringify({
          reason: "validation_error",
          status: 422,
          errors: [
            {
              loc: ["body"],
              msg: "Input should be a valid dictionary",
              type: "model_type",
            },
          ],
        }),
        {
          status: 422,
          headers: { "content-type": "application/problem+json" },
        },
      ),
    );
    renderRegister();
    fillValid();
    submit();

    expect(
      await screen.findByText(t("register.genericError")),
    ).toBeInTheDocument();
  });

  it("surfaces a username-taken conflict against the username field", async () => {
    queueUsers(
      new Response(JSON.stringify({ reason: "username_taken", status: 409 }), {
        status: 409,
        headers: { "content-type": "application/problem+json" },
      }),
    );
    renderRegister();
    fillValid();
    submit();

    expect(
      await screen.findByText(t("register.reason.username_taken")),
    ).toBeInTheDocument();
  });

  it("leaves the password's length to the server (#5706)", async () => {
    // The configured policy sets the minimum, so only its answer can say that a
    // password is too short.
    queueUsers(
      new Response(JSON.stringify({ reason: "too_short", status: 422 }), {
        status: 422,
        headers: { "content-type": "application/problem+json" },
      }),
    );
    renderRegister();
    fillValid();
    for (const label of [
      t("auth.fieldPassword"),
      t("register.confirmPassword"),
    ]) {
      fireEvent.change(screen.getByLabelText(label), {
        target: { value: "Xy7#kq9!wz" },
      });
    }
    submit();

    expect(
      await screen.findByText(t("register.reason.too_short")),
    ).toBeInTheDocument();
    expect(
      fetchMock.mock.calls.filter(([url]) =>
        String(url).endsWith("/api/users"),
      ),
    ).toHaveLength(1);
  });

  it.each([
    ["username", "auth.fieldUsername"],
    ["email", "auth.fieldEmail"],
    ["password", "auth.fieldPassword"],
  ] as const)("blocks submission with an empty %s", (_field, labelKey) => {
    renderRegister();
    fillValid();
    const input = screen.getByLabelText(t(labelKey));
    fireEvent.change(input, { target: { value: "" } });
    submit();

    expect(
      within(input.closest(".field") as HTMLElement).getByText(
        t("common.fieldError.required"),
      ),
    ).toBeInTheDocument();
    expect(
      fetchMock.mock.calls.filter(([url]) =>
        String(url).endsWith("/api/users"),
      ),
    ).toEqual([]);
  });

  it("auto-logs in and lands on the dashboard after a 201 (#537)", async () => {
    queueUsers(registeredResponse());
    queueLogin(
      new Response(
        JSON.stringify({
          access_token: "tok",
          token_type: "bearer",
        }),
        { status: 200, headers: { "content-type": "application/json" } },
      ),
    );
    renderRegister();
    fillValid();
    submit();

    // Auto-login navigates to the landing path, not back to /login.
    await waitFor(() =>
      expect(screen.getByTestId("path")).toHaveTextContent("/"),
    );
    expect(screen.queryByTestId("path")).not.toHaveTextContent("/login");
    expect(getAccessToken()).toBe("tok");
    // The login was performed with the just-entered credentials.
    expect(fetchMock).toHaveBeenCalledWith(
      "/api/auth/login",
      expect.objectContaining({
        body: JSON.stringify({
          username: "alice",
          password: "longenoughpassword",
        }),
      }),
    );
  });

  it("falls back to /login with a notice when the auto-login fails (#537)", async () => {
    queueUsers(registeredResponse());
    // The login step fails; the user is routed to /login with the success
    // notice rather than shown a scary error.
    queueLogin(new Response(null, { status: 401 }));
    renderRegister();
    fillValid();
    submit();

    await waitFor(() =>
      expect(screen.getByTestId("path")).toHaveTextContent("/login"),
    );
    expect(screen.getByText(t("register.success"))).toBeInTheDocument();
  });

  // A 200 login whose body carries no usable access token is a failed
  // auto-login: nothing is stored and the user lands on /login with the notice.
  it.each([
    ["an empty object", "{}"],
    ["a numeric access_token", '{"access_token":123}'],
    ["an empty access_token", '{"access_token":""}'],
  ])("does not sign in on a 200 login with %s", async (_, body) => {
    queueUsers(registeredResponse());
    queueLogin(
      new Response(body, {
        status: 200,
        headers: { "content-type": "application/json" },
      }),
    );
    renderRegister();
    fillValid();
    submit();

    await waitFor(() =>
      expect(screen.getByTestId("path")).toHaveTextContent("/login"),
    );
    expect(screen.getByText(t("register.success"))).toBeInTheDocument();
    expect(getAccessToken()).toBeNull();
  });

  // Password managers offer their generator on a sign-up form's new-password
  // fields and save the result against its username field.
  it("marks the username and named new-password fields for password managers", () => {
    renderRegister();

    expect(screen.getByLabelText(t("auth.fieldUsername"))).toHaveAttribute(
      "autocomplete",
      "username",
    );
    const fields = [
      ["auth.fieldPassword", "new-password"],
      ["register.confirmPassword", "confirm-password"],
    ] as const;
    for (const [label, name] of fields) {
      const input = screen.getByLabelText(t(label));
      expect(input).toHaveAttribute("name", name);
      expect(input).toHaveAttribute("autocomplete", "new-password");
    }
  });

  // A script's form.submit() fires no submit event, so a GET form would put the
  // named credentials in the URL.
  it("posts the sign-up form", () => {
    renderRegister();

    const password = screen.getByLabelText(
      t("auth.fieldPassword"),
    ) as HTMLInputElement;
    expect(password.form).toHaveAttribute("method", "post");
  });

  it("keeps the password's name and autocomplete when the show/hide toggle reveals it", () => {
    renderRegister();

    const input = screen.getByLabelText(t("auth.fieldPassword"));
    fireEvent.click(
      within(input.parentElement as HTMLElement).getByRole("button"),
    );

    const revealed = screen.getByLabelText(t("auth.fieldPassword"));
    expect(revealed).toHaveAttribute("type", "text");
    expect(revealed).toHaveAttribute("name", "new-password");
    expect(revealed).toHaveAttribute("autocomplete", "new-password");
  });
});

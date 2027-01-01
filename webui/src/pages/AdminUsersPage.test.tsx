import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  act,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { MemoryRouter, useNavigate } from "react-router";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ApiError } from "../api/client.ts";
import { ToastProvider } from "../components/Toast.tsx";
import { t } from "../i18n/index.ts";
import { ja } from "../i18n/ja.ts";
import { AdminUsersPage } from "./AdminUsersPage.tsx";

// useCurrentUser is mocked so a test controls who "you" is.

const mockApi = vi.hoisted(() => ({
  get: vi.fn(),
  post: vi.fn(),
  put: vi.fn(),
  delete: vi.fn(),
}));

vi.mock("../api/client.ts", async () => {
  const actual =
    await vi.importActual<typeof import("../api/client.ts")>(
      "../api/client.ts",
    );
  return { ...actual, api: mockApi };
});

let mockMe: { id: string } = { id: "self" };
vi.mock("../auth/useCurrentUser.ts", () => ({
  useCurrentUser: () => ({ data: mockMe }),
}));

function user(over: Record<string, unknown> = {}) {
  return {
    id: "u1",
    username: "alice",
    email: "alice@example.com",
    is_platform_admin: false,
    active: true,
    created_at: "2024-01-02T00:00:00Z",
    ...over,
  };
}

function listResponse(over: Record<string, unknown> = {}) {
  return {
    users: [user()],
    total: 1,
    limit: 50,
    offset: 0,
    ...over,
  };
}

// Drives navigate(-1), so a test can press Back against the in-memory router.
function BackProbe() {
  const navigate = useNavigate();
  return (
    <button type="button" onClick={() => navigate(-1)}>
      router-back
    </button>
  );
}

function renderPage(path = "/admin/users") {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  const result = render(
    <QueryClientProvider client={queryClient}>
      <ToastProvider>
        <MemoryRouter initialEntries={[path]}>
          <BackProbe />
          <AdminUsersPage />
        </MemoryRouter>
      </ToastProvider>
    </QueryClientProvider>,
  );
  return { ...result, queryClient };
}

beforeEach(() => {
  mockMe = { id: "self" };
  mockApi.get.mockReset();
  mockApi.post.mockReset();
  mockApi.put.mockReset();
  mockApi.delete.mockReset();
  mockApi.get.mockResolvedValue(listResponse());
});

afterEach(() => {
  vi.clearAllMocks();
});

describe("AdminUsersPage", () => {
  it("lists users with count and request limit/offset", async () => {
    renderPage();
    expect(await screen.findByText("alice")).toBeInTheDocument();
    expect(screen.getByText("alice@example.com")).toBeInTheDocument();
    expect(mockApi.get).toHaveBeenCalledWith(
      "/api/admin/users?limit=50&offset=0",
      { signal: expect.any(AbortSignal) },
    );
  });

  it("exposes the full email via a title so the truncated cell stays discoverable (#638)", async () => {
    const longEmail = "webui409_21810@example.test";
    mockApi.get.mockResolvedValue(
      listResponse({ users: [user({ email: longEmail })] }),
    );
    renderPage();

    const cell = await screen.findByText(longEmail);
    expect(cell.closest("td")).toHaveAttribute("title", longEmail);
  });

  it("pages forward with a new offset when there are more users", async () => {
    mockApi.get.mockResolvedValue(
      listResponse({ total: 120, users: [user()] }),
    );
    renderPage();
    await screen.findByText("alice");

    fireEvent.click(
      screen.getByRole("button", { name: t("admin.users.next") }),
    );

    await waitFor(() => {
      expect(mockApi.get).toHaveBeenCalledWith(
        "/api/admin/users?limit=50&offset=50",
        { signal: expect.any(AbortSignal) },
      );
    });
  });

  it("reads the page offset from the URL (deep link)", async () => {
    mockApi.get.mockResolvedValue(listResponse({ total: 120 }));
    renderPage("/admin/users?offset=50");
    await screen.findByText("alice");

    expect(mockApi.get).toHaveBeenCalledWith(
      "/api/admin/users?limit=50&offset=50",
      { signal: expect.any(AbortSignal) },
    );
  });

  it("Back restores the prior page after paging forward (#514)", async () => {
    mockApi.get.mockResolvedValue(listResponse({ total: 120 }));
    renderPage();
    await screen.findByText("alice");

    fireEvent.click(
      screen.getByRole("button", { name: t("admin.users.next") }),
    );
    await waitFor(() =>
      expect(mockApi.get).toHaveBeenCalledWith(
        "/api/admin/users?limit=50&offset=50",
        { signal: expect.any(AbortSignal) },
      ),
    );

    mockApi.get.mockClear();
    fireEvent.click(screen.getByText("router-back"));
    await waitFor(() =>
      expect(mockApi.get).toHaveBeenCalledWith(
        "/api/admin/users?limit=50&offset=0",
        { signal: expect.any(AbortSignal) },
      ),
    );
  });

  it("moves to the last page with rows, past which Back does not stop (#5680)", async () => {
    let total = 101;
    mockApi.get.mockImplementation((path: string) => {
      const offset = Number(
        new URL(path, "http://x").searchParams.get("offset"),
      );
      const rows = Math.max(0, Math.min(50, total - offset));
      return Promise.resolve(
        listResponse({
          total,
          offset,
          users: Array.from({ length: rows }, (_, i) =>
            user({ id: `u${offset + i}`, username: `user${offset + i}` }),
          ),
        }),
      );
    });
    mockApi.delete.mockImplementation(() => {
      total = 100;
      return Promise.resolve(undefined);
    });
    renderPage();
    await screen.findByText("user0");
    for (const first of ["user50", "user100"]) {
      fireEvent.click(
        screen.getByRole("button", { name: t("admin.users.next") }),
      );
      await screen.findByText(first);
    }
    fireEvent.click(
      screen.getByRole("button", { name: t("admin.users.delete") }),
    );
    const dialog = await screen.findByRole("dialog");
    fireEvent.change(within(dialog).getByRole("textbox"), {
      target: { value: "user100" },
    });
    fireEvent.click(
      within(dialog).getByRole("button", {
        name: t("admin.users.deleteConfirm"),
      }),
    );

    expect(
      await screen.findByText(
        t("admin.users.range", { from: 51, to: 100, total: 100 }),
      ),
    ).toBeInTheDocument();
    // The entry of the page that is gone was replaced.
    fireEvent.click(screen.getByText("router-back"));
    fireEvent.click(screen.getByText("router-back"));
    expect(await screen.findByText("user0")).toBeInTheDocument();
  });

  it("opens the page that was gone once it has a row again (#5680)", async () => {
    let total = 51;
    mockApi.get.mockImplementation((path: string) => {
      const offset = Number(
        new URL(path, "http://x").searchParams.get("offset"),
      );
      const rows = Math.max(0, Math.min(50, total - offset));
      return Promise.resolve(
        listResponse({
          total,
          offset,
          users: Array.from({ length: rows }, (_, i) =>
            user({ id: `u${offset + i}`, username: `user${offset + i}` }),
          ),
        }),
      );
    });
    const { queryClient } = renderPage("/admin/users?offset=50");
    await screen.findByText("user50");
    const read = () =>
      act(() => queryClient.invalidateQueries({ queryKey: ["users", "list"] }));
    // The last page loses its only row, then gets one again.
    total = 50;
    await read();
    await screen.findByText("user0");
    total = 51;
    await read();
    const next = screen.getByRole("button", { name: t("admin.users.next") });
    await waitFor(() => expect(next).toBeEnabled());
    fireEvent.click(next);

    expect(await screen.findByText("user50")).toBeInTheDocument();
  });

  it("deactivates an active user via POST .../deactivate", async () => {
    mockApi.post.mockResolvedValue(undefined);
    renderPage();
    await screen.findByText("alice");

    fireEvent.click(
      screen.getByRole("button", { name: t("admin.users.deactivate") }),
    );

    await waitFor(() => {
      expect(mockApi.post).toHaveBeenCalledWith(
        "/api/admin/users/u1/deactivate",
      );
    });
  });

  it("reactivates a deactivated user via POST .../reactivate", async () => {
    mockApi.get.mockResolvedValue(
      listResponse({ users: [user({ active: false })] }),
    );
    mockApi.post.mockResolvedValue(undefined);
    renderPage();
    await screen.findByText("alice");

    fireEvent.click(
      screen.getByRole("button", { name: t("admin.users.reactivate") }),
    );

    await waitFor(() => {
      expect(mockApi.post).toHaveBeenCalledWith(
        "/api/admin/users/u1/reactivate",
      );
    });
  });

  it("grants platform admin via PUT with grant: true", async () => {
    mockApi.put.mockResolvedValue(undefined);
    renderPage();
    await screen.findByText("alice");

    fireEvent.click(
      screen.getByRole("button", { name: t("admin.users.makeAdmin") }),
    );

    await waitFor(() => {
      expect(mockApi.put).toHaveBeenCalledWith(
        "/api/admin/users/u1/platform-admin",
        {
          body: JSON.stringify({ grant: true }),
        },
      );
    });
  });

  it("revokes another admin's flag directly via PUT with grant: false", async () => {
    mockApi.get.mockResolvedValue(
      listResponse({ users: [user({ is_platform_admin: true })] }),
    );
    mockApi.put.mockResolvedValue(undefined);
    renderPage();
    await screen.findByText("alice");

    fireEvent.click(
      screen.getByRole("button", { name: t("admin.users.revokeAdmin") }),
    );

    await waitFor(() => {
      expect(mockApi.put).toHaveBeenCalledWith(
        "/api/admin/users/u1/platform-admin",
        {
          body: JSON.stringify({ grant: false }),
        },
      );
    });
  });

  it("confirms before revoking your own admin flag (API allows it)", async () => {
    mockMe = { id: "u1" };
    mockApi.get.mockResolvedValue(
      listResponse({ users: [user({ is_platform_admin: true })] }),
    );
    mockApi.put.mockResolvedValue(undefined);
    renderPage();
    await screen.findByText("alice");

    fireEvent.click(
      screen.getByRole("button", { name: t("admin.users.revokeAdmin") }),
    );
    expect(
      screen.queryByRole("button", { name: t("admin.users.deactivate") }),
    ).not.toBeInTheDocument();

    expect(mockApi.put).not.toHaveBeenCalled();
    fireEvent.click(
      screen.getByRole("button", { name: t("admin.users.selfRevokeConfirm") }),
    );

    await waitFor(() => {
      expect(mockApi.put).toHaveBeenCalledWith(
        "/api/admin/users/u1/platform-admin",
        {
          body: JSON.stringify({ grant: false }),
        },
      );
    });
  });

  it("does not offer deactivate or delete for your own row", async () => {
    mockMe = { id: "u1" };
    renderPage();
    await screen.findByText("alice");

    expect(
      screen.queryByRole("button", { name: t("admin.users.deactivate") }),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: t("admin.users.delete") }),
    ).not.toBeInTheDocument();
    expect(screen.getByText(t("admin.users.you"))).toBeInTheDocument();
  });

  it("deletes a user only after the typed username confirm", async () => {
    mockApi.delete.mockResolvedValue(undefined);
    renderPage();
    await screen.findByText("alice");

    fireEvent.click(
      screen.getByRole("button", { name: t("admin.users.delete") }),
    );

    const confirmBtn = screen.getByRole("button", {
      name: t("admin.users.deleteConfirm"),
    });
    expect(confirmBtn).toBeDisabled();
    expect(mockApi.delete).not.toHaveBeenCalled();

    fireEvent.change(screen.getByPlaceholderText("alice"), {
      target: { value: "alice" },
    });
    fireEvent.click(confirmBtn);

    await waitFor(() => {
      expect(mockApi.delete).toHaveBeenCalledWith("/api/admin/users/u1");
    });
  });

  it("disables the row actions while a lifecycle mutation is in flight", async () => {
    // Hold the deactivate request open so the in-flight guard is observable.
    let resolve: (() => void) | undefined;
    mockApi.post.mockImplementation(
      () =>
        new Promise<undefined>((r) => {
          resolve = () => r(undefined);
        }),
    );
    renderPage();
    await screen.findByText("alice");

    const deactivate = screen.getByRole("button", {
      name: t("admin.users.deactivate"),
    });
    fireEvent.click(deactivate);

    await waitFor(() => {
      expect(deactivate).toBeDisabled();
    });
    expect(
      screen.getByRole("button", { name: t("admin.users.delete") }),
    ).toBeDisabled();
    fireEvent.click(deactivate);
    expect(mockApi.post).toHaveBeenCalledTimes(1);

    resolve?.();
    await waitFor(() => {
      expect(deactivate).not.toBeDisabled();
    });
  });

  it("runs an action on another user while the first is in flight (#5676)", async () => {
    mockApi.get.mockResolvedValue(
      listResponse({
        users: [user(), user({ id: "u2", username: "bob" })],
        total: 2,
      }),
    );
    mockApi.post.mockReturnValue(new Promise(() => {}));
    renderPage();
    await screen.findByText("alice");
    const deactivate = screen.getAllByRole("button", {
      name: t("admin.users.deactivate"),
    });
    fireEvent.click(deactivate[0]);
    await waitFor(() => expect(deactivate[0]).toBeDisabled());
    fireEvent.click(deactivate[1]);

    await waitFor(() => expect(deactivate[1]).toBeDisabled());
    expect(deactivate[0]).toBeDisabled();
    expect(mockApi.post.mock.calls).toEqual([
      ["/api/admin/users/u1/deactivate"],
      ["/api/admin/users/u2/deactivate"],
    ]);
  });

  it("surfaces the self_target conflict message on a 409", async () => {
    mockApi.post.mockRejectedValue(
      new ApiError(409, { reason: "self_target" }),
    );
    renderPage();
    await screen.findByText("alice");

    fireEvent.click(
      screen.getByRole("button", { name: t("admin.users.deactivate") }),
    );

    expect(
      await screen.findByText(t("admin.users.error.self_target")),
    ).toBeInTheDocument();
  });

  // The API answers last_platform_admin to a revoke, a deactivation and a
  // delete alike, so the message names all three.
  it.each([
    ["revoke", /管理者の解除/],
    ["deactivate", /無効化/],
    ["delete", /削除/],
  ])("names the %s action in the ja last-admin message", (_action, word) => {
    expect(ja["admin.users.error.last_platform_admin"]).toMatch(word);
  });

  it("keeps a second create dialog open when the cancelled one is answered (#5678)", async () => {
    let answer: (value: unknown) => void = () => {};
    mockApi.post.mockReturnValueOnce(
      new Promise((resolve) => {
        answer = resolve;
      }),
    );
    renderPage();
    await screen.findByText("alice");
    const open = () =>
      fireEvent.click(
        screen.getByRole("button", { name: t("admin.users.create") }),
      );
    const username = () =>
      screen.getByLabelText(t("admin.users.usernameLabel"));
    open();
    for (const [key, value] of [
      ["admin.users.usernameLabel", "first"],
      ["admin.users.emailLabel", "first@example.com"],
      ["admin.users.passwordLabel", "Long-Passw0rd-xy"],
    ] as const) {
      fireEvent.change(screen.getByLabelText(t(key)), { target: { value } });
    }
    fireEvent.click(
      screen.getByRole("button", { name: t("admin.users.createSubmit") }),
    );
    await waitFor(() => expect(mockApi.post).toHaveBeenCalled());
    fireEvent.click(screen.getByRole("button", { name: t("common.cancel") }));
    open();
    fireEvent.change(username(), { target: { value: "second" } });
    answer(user({ username: "first" }));

    expect(
      await screen.findByText(t("admin.users.created")),
    ).toBeInTheDocument();
    expect(username()).toHaveValue("second");
  });

  it("creates a user via POST /admin/users", async () => {
    mockApi.post.mockResolvedValue({
      id: "n1",
      username: "bob",
      email: "bob@example.com",
      is_platform_admin: false,
    });
    renderPage();
    await screen.findByText("alice");

    fireEvent.click(
      screen.getByRole("button", { name: t("admin.users.create") }),
    );
    fireEvent.change(screen.getByLabelText(t("admin.users.usernameLabel")), {
      target: { value: "bob" },
    });
    fireEvent.change(screen.getByLabelText(t("admin.users.emailLabel")), {
      target: { value: "bob@example.com" },
    });
    fireEvent.change(screen.getByLabelText(t("admin.users.passwordLabel")), {
      target: { value: "Sup3rSecret!pw" },
    });
    fireEvent.click(
      screen.getByRole("button", { name: t("admin.users.createSubmit") }),
    );

    await waitFor(() => {
      expect(mockApi.post).toHaveBeenCalledWith("/api/admin/users", {
        body: JSON.stringify({
          username: "bob",
          email: "bob@example.com",
          password: "Sup3rSecret!pw",
        }),
      });
    });
  });

  it.each([
    ["username", "admin.users.usernameLabel"],
    ["email", "admin.users.emailLabel"],
    ["password", "admin.users.passwordLabel"],
  ] as const)(
    "refuses an empty %s before creating",
    async (_field, labelKey) => {
      renderPage();
      await screen.findByText("alice");

      fireEvent.click(
        screen.getByRole("button", { name: t("admin.users.create") }),
      );
      fireEvent.change(screen.getByLabelText(t("admin.users.usernameLabel")), {
        target: { value: "bob" },
      });
      fireEvent.change(screen.getByLabelText(t("admin.users.emailLabel")), {
        target: { value: "bob@example.com" },
      });
      fireEvent.change(screen.getByLabelText(t("admin.users.passwordLabel")), {
        target: { value: "Sup3rSecret!pw" },
      });
      const input = screen.getByLabelText(t(labelKey));
      fireEvent.change(input, { target: { value: "" } });
      fireEvent.click(
        screen.getByRole("button", { name: t("admin.users.createSubmit") }),
      );

      expect(
        await within(input.closest(".field") as HTMLElement).findByText(
          t("common.fieldError.required"),
        ),
      ).toBeInTheDocument();
      expect(mockApi.post).not.toHaveBeenCalled();
    },
  );

  // A value past the request's max_length is refused as a structural 422. The
  // field error is chosen by `type`, never the English `msg`.
  it.each([
    ["username", "admin.users.usernameLabel"],
    ["email", "admin.users.emailLabel"],
    ["password", "admin.users.passwordLabel"],
  ] as const)(
    "shows a structural 422 on %s under that field",
    async (field, labelKey) => {
      mockApi.post.mockRejectedValue(
        new ApiError(422, {
          reason: "validation_error",
          status: 422,
          errors: [
            {
              loc: ["body", field],
              msg: "String should have at most 64 characters",
              type: "string_too_long",
            },
          ],
        }),
      );
      renderPage();
      await screen.findByText("alice");

      fireEvent.click(
        screen.getByRole("button", { name: t("admin.users.create") }),
      );
      fireEvent.change(screen.getByLabelText(t("admin.users.usernameLabel")), {
        target: { value: "bob" },
      });
      fireEvent.change(screen.getByLabelText(t("admin.users.emailLabel")), {
        target: { value: "bob@example.com" },
      });
      fireEvent.change(screen.getByLabelText(t("admin.users.passwordLabel")), {
        target: { value: "Sup3rSecret!pw" },
      });
      fireEvent.click(
        screen.getByRole("button", { name: t("admin.users.createSubmit") }),
      );

      const input = screen.getByLabelText(t(labelKey));
      expect(
        await within(input.closest(".field") as HTMLElement).findByText(
          t("common.fieldError.tooLong"),
        ),
      ).toBeInTheDocument();
      expect(screen.queryByText(t("admin.users.error.generic"))).toBeNull();
    },
  );

  it("shows a password-policy 422 reason inline on the password field", async () => {
    mockApi.post.mockRejectedValue(new ApiError(422, { reason: "too_short" }));
    renderPage();
    await screen.findByText("alice");

    fireEvent.click(
      screen.getByRole("button", { name: t("admin.users.create") }),
    );
    fireEvent.change(screen.getByLabelText(t("admin.users.usernameLabel")), {
      target: { value: "bob" },
    });
    fireEvent.change(screen.getByLabelText(t("admin.users.emailLabel")), {
      target: { value: "bob@example.com" },
    });
    fireEvent.change(screen.getByLabelText(t("admin.users.passwordLabel")), {
      target: { value: "short" },
    });
    fireEvent.click(
      screen.getByRole("button", { name: t("admin.users.createSubmit") }),
    );

    expect(
      await screen.findByText(t("register.reason.too_short")),
    ).toBeInTheDocument();
  });

  it("shows a 409 username conflict inline on the username field", async () => {
    mockApi.post.mockRejectedValue(
      new ApiError(409, { reason: "username_taken" }),
    );
    renderPage();
    await screen.findByText("alice");

    fireEvent.click(
      screen.getByRole("button", { name: t("admin.users.create") }),
    );
    fireEvent.change(screen.getByLabelText(t("admin.users.usernameLabel")), {
      target: { value: "alice" },
    });
    fireEvent.change(screen.getByLabelText(t("admin.users.emailLabel")), {
      target: { value: "new@example.com" },
    });
    fireEvent.change(screen.getByLabelText(t("admin.users.passwordLabel")), {
      target: { value: "Sup3rSecret!pw" },
    });
    fireEvent.click(
      screen.getByRole("button", { name: t("admin.users.createSubmit") }),
    );

    expect(
      await screen.findByText(t("register.reason.username_taken")),
    ).toBeInTheDocument();
  });

  it("shows a generic inline error when create fails without a mapped reason", async () => {
    // A 500 or a network failure carries no reason this form maps; the dialog
    // must still say something.
    mockApi.post.mockRejectedValue(new Error("network down"));
    renderPage();
    await screen.findByText("alice");

    fireEvent.click(
      screen.getByRole("button", { name: t("admin.users.create") }),
    );
    fireEvent.change(screen.getByLabelText(t("admin.users.usernameLabel")), {
      target: { value: "bob" },
    });
    fireEvent.change(screen.getByLabelText(t("admin.users.emailLabel")), {
      target: { value: "bob@example.com" },
    });
    fireEvent.change(screen.getByLabelText(t("admin.users.passwordLabel")), {
      target: { value: "Sup3rSecret!pw" },
    });
    fireEvent.click(
      screen.getByRole("button", { name: t("admin.users.createSubmit") }),
    );

    expect(
      await screen.findByText(t("admin.users.error.generic")),
    ).toBeInTheDocument();
  });

  // Password managers offer their generator on a create-user form's
  // new-password field and save the result against its username field.
  it("marks the create-user username and named new-password fields for password managers", async () => {
    renderPage();
    await screen.findByText("alice");

    fireEvent.click(
      screen.getByRole("button", { name: t("admin.users.create") }),
    );

    expect(
      screen.getByLabelText(t("admin.users.usernameLabel")),
    ).toHaveAttribute("autocomplete", "username");
    const password = screen.getByLabelText(t("admin.users.passwordLabel"));
    expect(password).toHaveAttribute("name", "new-password");
    expect(password).toHaveAttribute("autocomplete", "new-password");
  });

  // A script's form.submit() fires no submit event, so a GET form would put the
  // named credentials in the URL.
  it("posts the create-user form", async () => {
    renderPage();
    await screen.findByText("alice");

    fireEvent.click(
      screen.getByRole("button", { name: t("admin.users.create") }),
    );

    const password = screen.getByLabelText(
      t("admin.users.passwordLabel"),
    ) as HTMLInputElement;
    expect(password.form).toHaveAttribute("method", "post");
  });

  it("keeps the create-user password's name and autocomplete when the show/hide toggle reveals it", async () => {
    renderPage();
    await screen.findByText("alice");

    fireEvent.click(
      screen.getByRole("button", { name: t("admin.users.create") }),
    );
    const input = screen.getByLabelText(t("admin.users.passwordLabel"));
    fireEvent.click(
      within(input.parentElement as HTMLElement).getByRole("button"),
    );

    const revealed = screen.getByLabelText(t("admin.users.passwordLabel"));
    expect(revealed).toHaveAttribute("type", "text");
    expect(revealed).toHaveAttribute("name", "new-password");
    expect(revealed).toHaveAttribute("autocomplete", "new-password");
  });
});

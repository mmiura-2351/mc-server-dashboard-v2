import { fireEvent, screen, waitFor } from "@testing-library/react";
import { useNavigate } from "react-router";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import indexHtml from "../../index.html?raw";
import { clearAccessToken } from "../auth/tokenStore.ts";
import { initLanguage, type Language } from "../i18n/index.ts";
import { COMMUNITY_PERMISSION_CODES } from "../permissions/catalog.ts";
import { MockWebSocket } from "../test/mockWebSocket.ts";
import { renderApp } from "../test/render.tsx";

// The browser tab's title on every page, driven through the real router.
// Community `c1` is "Example" and its server `s1` is "survival". A request this
// file does not answer is held until the test ends, so a page shows what it
// shows while its data loads.

const EXAMPLE = { id: "c1", name: "Example" };
const OTHER = { id: "c2", name: "Other" };
const SURVIVAL = "/communities/c1/servers/s1";

const state: {
  session: "in" | "out" | "held";
  admin: boolean;
  communities: { id: string; name: string }[];
} = { session: "in", admin: true, communities: [] };

let release: () => void = () => {};
let held: Promise<void> = Promise.resolve();

function json(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "content-type": "application/json" },
  });
}

async function serve(input: RequestInfo | URL): Promise<Response> {
  const url = String(input);
  if (url === "/api/auth/session" && state.session !== "held") {
    return state.session === "in"
      ? json({ access_token: "fresh", token_type: "bearer" })
      : new Response("", { status: 401 });
  }
  if (url === "/api/users/me") {
    return json({
      id: "u1",
      username: "alice",
      email: "",
      is_platform_admin: state.admin,
    });
  }
  if (url === "/api/communities") {
    return json(state.communities);
  }
  if (url === "/api/communities/c1/me/permissions") {
    return json({ permissions: COMMUNITY_PERMISSION_CODES, grants: [] });
  }
  if (url === "/api/communities/c1") {
    return json(EXAMPLE);
  }
  if (url === "/api/communities/c1/servers/s1") {
    return json({
      id: "s1",
      community_id: "c1",
      name: "survival",
      server_type: "paper",
      mc_edition: "java",
      mc_version: "1.21.6",
      game_port: 25565,
      desired_state: "stopped",
      observed_state: "stopped",
      assigned_worker_id: null,
      config: {},
      slug: "survival",
    });
  }
  if (url === "/api/communities/c1/servers/gone") {
    return json({ reason: "not_found" }, 404);
  }
  await held;
  return json({ reason: "not_found" }, 404);
}

const fetchMock = vi.fn(serve);

beforeEach(() => {
  vi.stubGlobal("fetch", fetchMock);
  vi.stubGlobal("WebSocket", MockWebSocket);
  MockWebSocket.reset();
  clearAccessToken();
  state.session = "in";
  state.admin = true;
  state.communities = [EXAMPLE, OTHER];
  held = new Promise((resolve) => {
    release = resolve;
  });
});

afterEach(() => {
  release();
  vi.unstubAllGlobals();
  localStorage.clear();
  initLanguage();
});

function startIn(lang: Language) {
  localStorage.setItem("mcsd.lang", lang);
  initLanguage();
}

const ROUTES: {
  path: string;
  en: string;
  ja: string;
  session?: "out";
  communities?: [];
}[] = [
  {
    path: "/login",
    session: "out",
    en: "Sign in — MC Dashboard",
    ja: "サインイン — MC Dashboard",
  },
  {
    path: "/register",
    session: "out",
    en: "Create account — MC Dashboard",
    ja: "アカウントを作成 — MC Dashboard",
  },
  {
    path: "/",
    en: "Servers · Example — MC Dashboard",
    ja: "サーバー · Example — MC Dashboard",
  },
  {
    path: "/",
    communities: [],
    en: "No community yet — MC Dashboard",
    ja: "コミュニティがありません — MC Dashboard",
  },
  {
    path: "/communities/c1",
    en: "Servers · Example — MC Dashboard",
    ja: "サーバー · Example — MC Dashboard",
  },
  {
    path: "/communities/c1/servers/new",
    en: "Create server · Example — MC Dashboard",
    ja: "サーバーを作成 · Example — MC Dashboard",
  },
  {
    path: "/communities/c1/servers/new#import",
    en: "Create server · Import ZIP · Example — MC Dashboard",
    ja: "サーバーを作成 · ZIPをインポート · Example — MC Dashboard",
  },
  {
    path: SURVIVAL,
    en: "survival · Example — MC Dashboard",
    ja: "survival · Example — MC Dashboard",
  },
  {
    path: `${SURVIVAL}#console`,
    en: "survival · Console · Example — MC Dashboard",
    ja: "survival · コンソール · Example — MC Dashboard",
  },
  {
    path: "/communities/c1/settings",
    en: "Community settings · Example — MC Dashboard",
    ja: "コミュニティ設定 · Example — MC Dashboard",
  },
  {
    path: "/communities/c1/settings#roles",
    en: "Community settings · Roles · Example — MC Dashboard",
    ja: "コミュニティ設定 · ロール · Example — MC Dashboard",
  },
  {
    path: "/account",
    en: "Account — MC Dashboard",
    ja: "アカウント — MC Dashboard",
  },
  {
    path: "/resource-packs",
    en: "Resource packs — MC Dashboard",
    ja: "リソースパック — MC Dashboard",
  },
  {
    path: "/admin",
    en: "Platform overview — MC Dashboard",
    ja: "プラットフォーム概要 — MC Dashboard",
  },
  {
    path: "/admin/users",
    en: "User management — MC Dashboard",
    ja: "ユーザー管理 — MC Dashboard",
  },
  {
    path: "/admin/communities",
    en: "Communities — MC Dashboard",
    ja: "コミュニティ — MC Dashboard",
  },
  {
    path: "/admin/workers",
    en: "Workers — MC Dashboard",
    ja: "Worker — MC Dashboard",
  },
  {
    path: "/admin/versions",
    en: "Versions & JARs — MC Dashboard",
    ja: "バージョンとJAR — MC Dashboard",
  },
  {
    path: "/admin/audit",
    en: "Global audit log — MC Dashboard",
    ja: "全体監査ログ — MC Dashboard",
  },
  {
    path: "/no/such/page",
    en: "Page not found — MC Dashboard",
    ja: "ページが見つかりません — MC Dashboard",
  },
];

it.each(
  ROUTES.flatMap(({ en, ja, ...route }) => [
    { ...route, lang: "en" as const, title: en },
    { ...route, lang: "ja" as const, title: ja },
  ]),
)("$path in $lang reads $title", async ({ path, lang, title, ...route }) => {
  state.session = route.session ?? "in";
  state.communities = route.communities ?? state.communities;
  startIn(lang);

  renderApp({ path });

  await waitFor(() => expect(document.title).toBe(title));
});

it.each([
  [SURVIVAL, "Console", "survival", "survival · Console"],
  [
    "/communities/c1/servers/new",
    "Import ZIP",
    "Create server",
    "Create server · Import ZIP",
  ],
  [
    "/communities/c1/settings",
    "Roles",
    "Community settings",
    "Community settings · Roles",
  ],
])(
  "%s names the %s tab, which is not the default",
  async (path, tab, before, after) => {
    renderApp({ path });
    await waitFor(() =>
      expect(document.title).toBe(`${before} · Example — MC Dashboard`),
    );

    fireEvent.click(await screen.findByRole("tab", { name: tab }));

    await waitFor(() =>
      expect(document.title).toBe(`${after} · Example — MC Dashboard`),
    );
  },
);

it("follows a language switch without a reload", async () => {
  renderApp({ path: `${SURVIVAL}#console` });
  await waitFor(() =>
    expect(document.title).toBe("survival · Console · Example — MC Dashboard"),
  );

  fireEvent.change(screen.getByRole("combobox", { name: "Language" }), {
    target: { value: "ja" },
  });

  await waitFor(() =>
    expect(document.title).toBe(
      "survival · コンソール · Example — MC Dashboard",
    ),
  );
});

// Navigates to `to`, as a link on the page would.
function GoTo({ to }: { to: string }) {
  const navigate = useNavigate();
  return (
    <button type="button" onClick={() => navigate(to)}>
      test go
    </button>
  );
}

it.each<{
  shown: string;
  path: string;
  title: string;
  session?: "held";
  admin?: false;
  // The page shown before the navigation to `path`, and its title.
  from?: [string, string];
}>([
  {
    shown: "the session loading",
    path: SURVIVAL,
    session: "held",
    title: "MC Dashboard",
  },
  {
    shown: "a server loading",
    path: "/communities/c1/servers/s2",
    title: "Example — MC Dashboard",
  },
  {
    shown: "a server not found",
    path: "/communities/c1/servers/gone",
    title: "Server not found — MC Dashboard",
  },
  {
    shown: "a community not found",
    path: "/communities/c9",
    title: "Community not found — MC Dashboard",
  },
  {
    shown: "a community not found",
    path: "/communities/c9/servers/new",
    title: "Community not found — MC Dashboard",
  },
  {
    shown: "a community not found",
    path: "/communities/c9/settings",
    title: "Community not found — MC Dashboard",
  },
  {
    shown: "the administrators-only notice",
    path: "/admin/users",
    admin: false,
    title: "Platform administrators only — MC Dashboard",
  },
  {
    shown: "a server loading after another server",
    from: [SURVIVAL, "survival · Example — MC Dashboard"],
    path: "/communities/c1/servers/s2",
    title: "Example — MC Dashboard",
  },
  {
    shown: "another community",
    from: ["/communities/c1", "Servers · Example — MC Dashboard"],
    path: "/communities/c2",
    title: "Servers · Other — MC Dashboard",
  },
])("$path shows $title for $shown", async ({ path, title, from, ...given }) => {
  state.session = given.session ?? "in";
  state.admin = given.admin ?? true;

  if (from === undefined) {
    renderApp({ path });
  } else {
    renderApp({ path: from[0], extras: <GoTo to={path} /> });
    await waitFor(() => expect(document.title).toBe(from[1]));
    fireEvent.click(screen.getByRole("button", { name: "test go" }));
  }

  await waitFor(() => expect(document.title).toBe(title));
});

it("index.html names the app before the script loads", () => {
  const page = new DOMParser().parseFromString(indexHtml, "text/html");
  expect(page.title).toBe("MC Dashboard");
});

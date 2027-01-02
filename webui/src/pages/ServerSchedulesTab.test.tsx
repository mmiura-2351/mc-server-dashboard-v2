import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  act,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { MemoryRouter } from "react-router";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ApiError } from "../api/client.ts";
import {
  MAX_CONSOLE_LINE_BYTES,
  MAX_RETENTION_COUNT,
  MAX_WARNING_MESSAGE_BYTES,
} from "../api/limits.ts";
import { setAccessToken } from "../auth/tokenStore.ts";
import { ToastProvider } from "../components/Toast.tsx";
import { t } from "../i18n/index.ts";
import type { PermissionCode } from "../permissions/catalog.ts";
import type { Can } from "../permissions/useCan.ts";
import { ServerSchedulesTab } from "./ServerSchedulesTab.tsx";

const CID = "c1";
const SID = "s1";

const mockApi = vi.hoisted(() => ({
  get: vi.fn(),
  post: vi.fn(),
  put: vi.fn(),
  patch: vi.fn(),
  delete: vi.fn(),
}));

vi.mock("../api/client.ts", async () => {
  const actual =
    await vi.importActual<typeof import("../api/client.ts")>(
      "../api/client.ts",
    );
  return { ...actual, api: mockApi };
});

vi.mock("../permissions/ActiveCommunityProvider.tsx", () => ({
  useActiveCommunity: () => ({
    communityId: CID,
    setCommunityId: vi.fn(),
    communities: [{ id: CID, name: "Sakura" }],
  }),
}));

import type { TranslationKey } from "../i18n/index.ts";

const DAY_LABEL_KEYS: TranslationKey[] = [
  "schedules.dialog.day.mon",
  "schedules.dialog.day.tue",
  "schedules.dialog.day.wed",
  "schedules.dialog.day.thu",
  "schedules.dialog.day.fri",
  "schedules.dialog.day.sat",
  "schedules.dialog.day.sun",
];

const ALL_CODES: PermissionCode[] = [
  "schedule:read",
  "schedule:manage",
  "server:command",
  "server:start",
  "server:stop",
  "server:restart",
  "backup:schedule",
];

function canFor(codes: PermissionCode[]): Can {
  return (code) => codes.includes(code);
}

function server(overrides: Record<string, unknown> = {}) {
  return {
    id: SID,
    community_id: CID,
    name: "survival",
    slug: "survival",
    server_type: "paper",
    mc_edition: "java",
    mc_version: "1.21.6",
    game_port: 25565,
    desired_state: "running",
    observed_state: "running",
    observed_at: null,
    assigned_worker_id: "worker-a",
    crash_reason: null,
    crash_detail: null,
    crash_not_restarted: false,
    final_snapshot_refusal: null,
    final_snapshot_failure: null,
    final_snapshot_failed_worker_id: null,
    working_set_condition: null,
    creation_incomplete: false,
    working_set_torn_worker_id: null,
    has_enabled_backup_schedule: false,
    config: {},
    join_hostname: null,
    bedrock_address: null,
    bedrock_port: null,
    cpu_millis: null,
    memory_limit_mb: null,
    // A policy, so a backup create offers no retention step unless a test asks
    // for a keep-all server.
    backup_retention: { keep_last: 7 },
    ...overrides,
  };
}

function schedule(overrides: Record<string, unknown> = {}) {
  return {
    id: "sch1",
    server_id: SID,
    name: "nightly backup",
    action: "backup",
    cron: null,
    interval_seconds: 3600,
    timezone: "UTC",
    enabled: true,
    command: null,
    warning_steps: [],
    only_when_running: true,
    next_run_at: "2026-06-07T00:00:00Z",
    last_run_at: "2026-06-06T00:00:00Z",
    created_at: "2026-06-01T00:00:00Z",
    updated_at: "2026-06-01T00:00:00Z",
    created_by: "miura",
    ...overrides,
  };
}

function run(overrides: Record<string, unknown> = {}) {
  return {
    id: "run1",
    schedule_id: "sch1",
    started_at: "2026-06-06T00:00:00Z",
    finished_at: "2026-06-06T00:00:05Z",
    outcome: "failure",
    detail: "worker_unavailable",
    ...overrides,
  };
}

// Route api.get by path: run history, the backups list the create dialog's
// retention step reads, and the schedule list.
function routeGet(
  opts: { schedules?: object[]; runs?: object[]; backups?: object[] } = {},
) {
  mockApi.get.mockImplementation((path: string) => {
    if (path.endsWith("/runs")) {
      return Promise.resolve(opts.runs ?? [run()]);
    }
    if (path.endsWith("/backups")) {
      return Promise.resolve({ backups: opts.backups ?? [] });
    }
    return Promise.resolve(opts.schedules ?? [schedule()]);
  });
}

function testQueryClient() {
  return new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
}

function renderTab(can: Can, srv = server(), queryClient = testQueryClient()) {
  const tree = (current: Can) => (
    <MemoryRouter>
      <QueryClientProvider client={queryClient}>
        <ToastProvider>
          <ServerSchedulesTab server={srv} communityId={CID} can={current} />
        </ToastProvider>
      </QueryClientProvider>
    </MemoryRouter>
  );
  const view = render(tree(can));
  // Capabilities that change under an open tab keep its state and cache.
  return { ...view, rerenderCan: (next: Can) => view.rerender(tree(next)) };
}

beforeEach(() => {
  setAccessToken("tok-1");
  mockApi.get.mockReset();
  mockApi.post.mockReset();
  mockApi.put.mockReset();
  mockApi.patch.mockReset();
  mockApi.delete.mockReset();
});

afterEach(() => {
  vi.clearAllMocks();
});

describe("ServerSchedulesTab table", () => {
  it("renders a schedule row with humanized cadence and next/last run", async () => {
    routeGet();
    renderTab(canFor(ALL_CODES));

    expect(await screen.findByText("nightly backup")).toBeInTheDocument();
    expect(screen.getByText(t("schedules.action.backup"))).toBeInTheDocument();
    expect(
      screen.getByText(t("schedules.cadence.everyHours", { count: 1 })),
    ).toBeInTheDocument();
    expect(screen.getByRole("cell", { name: "UTC" })).toBeInTheDocument();
    expect(
      screen.getByLabelText(
        t("schedules.enabledLabel", { name: "nightly backup" }),
      ),
    ).toBeChecked();
  });

  it("humanizes a cron cadence", async () => {
    routeGet({
      schedules: [schedule({ interval_seconds: null, cron: "*/5 * * * *" })],
    });
    renderTab(canFor(ALL_CODES));

    expect(
      await screen.findByText(
        t("schedules.cadence.cron", { cron: "*/5 * * * *" }),
      ),
    ).toBeInTheDocument();
  });

  it("shows the empty state when there are no schedules", async () => {
    routeGet({ schedules: [] });
    renderTab(canFor(ALL_CODES));

    expect(await screen.findByText(t("schedules.empty"))).toBeInTheDocument();
  });
});

describe("ServerSchedulesTab enabled toggle", () => {
  it("keeps the focus and ignores a second press while it is sent (#5874)", async () => {
    routeGet();
    let answer!: (value: unknown) => void;
    mockApi.patch.mockReturnValue(
      new Promise((resolve) => {
        answer = resolve;
      }),
    );
    renderTab(canFor(ALL_CODES));
    const toggle = await screen.findByLabelText(
      t("schedules.enabledLabel", { name: "nightly backup" }),
    );

    act(() => toggle.focus());
    fireEvent.click(toggle);
    await waitFor(() =>
      expect(toggle).toHaveAttribute("aria-disabled", "true"),
    );
    // The browser takes the focus off a natively disabled control.
    expect(toggle).toBeEnabled();
    fireEvent.click(toggle);
    // A second send would have reached the API by now.
    await act(async () => {});
    expect(mockApi.patch).toHaveBeenCalledTimes(1);

    await act(async () => answer(schedule({ enabled: false })));
    await waitFor(() => expect(toggle).not.toHaveAttribute("aria-disabled"));
    expect(toggle).toHaveFocus();
  });
});

describe("ServerSchedulesTab permissions", () => {
  it("denies the read-only message without schedule:read", () => {
    renderTab(canFor([]));
    expect(screen.getByText(t("schedules.noRead"))).toBeInTheDocument();
    expect(mockApi.get).not.toHaveBeenCalled();
  });

  it("gives a schedule:read-only member a read-only view", async () => {
    routeGet();
    renderTab(canFor(["schedule:read"]));

    await screen.findByText("nightly backup");
    // No create / edit / delete affordances.
    expect(
      screen.queryByRole("button", { name: t("schedules.create") }),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: t("schedules.edit") }),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: t("schedules.delete") }),
    ).not.toBeInTheDocument();
    // Run history stays available; the enabled toggle is read-only.
    expect(
      screen.getByRole("button", { name: t("schedules.history") }),
    ).toBeInTheDocument();
    expect(
      screen.getByLabelText(
        t("schedules.enabledLabel", { name: "nightly backup" }),
      ),
    ).toBeDisabled();
  });

  it("hides create when schedule:manage holds no action permission", async () => {
    routeGet();
    renderTab(canFor(["schedule:read", "schedule:manage"]));

    await screen.findByText("nightly backup");
    expect(
      screen.queryByRole("button", { name: t("schedules.create") }),
    ).not.toBeInTheDocument();
  });

  it("offers only the permitted actions in the create dialog", async () => {
    routeGet({ schedules: [] });
    routePost();
    renderTab(canFor(["schedule:read", "schedule:manage", "server:start"]));

    fireEvent.click(
      await screen.findByRole("button", { name: t("schedules.create") }),
    );
    const select = screen.getByLabelText(t("schedules.dialog.actionLabel"));
    const options = within(select).getAllByRole("option");
    expect(options.map((o) => o.textContent)).toEqual([
      t("schedules.action.start"),
    ]);
  });

  it("hides edit/delete for a row whose action the caller cannot run", async () => {
    // Holds manage but only start — the backup-action row is not writable.
    routeGet();
    renderTab(canFor(["schedule:read", "schedule:manage", "server:start"]));

    await screen.findByText("nightly backup");
    expect(
      screen.queryByRole("button", { name: t("schedules.edit") }),
    ).not.toBeInTheDocument();
    expect(
      screen.getByLabelText(
        t("schedules.enabledLabel", { name: "nightly backup" }),
      ),
    ).toBeDisabled();
  });
});

describe("ServerSchedulesTab create/edit dialog", () => {
  it("shows the warning editor only for stop/restart actions", async () => {
    routeGet({ schedules: [] });
    routePost();
    renderTab(canFor(ALL_CODES));

    fireEvent.click(
      await screen.findByRole("button", { name: t("schedules.create") }),
    );
    const select = screen.getByLabelText(t("schedules.dialog.actionLabel"));

    // Default action is "command": no warnings, but a command field.
    expect(
      screen.queryByText(t("schedules.dialog.warningsLabel")),
    ).not.toBeInTheDocument();
    expect(
      screen.getByLabelText(t("schedules.dialog.commandLabel")),
    ).toBeInTheDocument();

    // Switch to stop: warnings editor appears, command field goes away.
    fireEvent.change(select, { target: { value: "stop" } });
    expect(
      screen.getByText(t("schedules.dialog.warningsLabel")),
    ).toBeInTheDocument();
    expect(
      screen.queryByLabelText(t("schedules.dialog.commandLabel")),
    ).not.toBeInTheDocument();

    // Switch to start: warnings editor disappears again.
    fireEvent.change(select, { target: { value: "start" } });
    expect(
      screen.queryByText(t("schedules.dialog.warningsLabel")),
    ).not.toBeInTheDocument();
  });

  it("shows the only-while-running option only for backup, checked by default", async () => {
    routeGet({ schedules: [] });
    routePost();
    renderTab(canFor(ALL_CODES));

    fireEvent.click(
      await screen.findByRole("button", { name: t("schedules.create") }),
    );
    const select = screen.getByLabelText(t("schedules.dialog.actionLabel"));
    const option = () =>
      screen.queryByLabelText(t("schedules.dialog.onlyWhenRunningLabel"));

    // Default action is "command": no backup option.
    expect(option()).not.toBeInTheDocument();

    fireEvent.change(select, { target: { value: "backup" } });
    expect(option()).toBeChecked();

    fireEvent.change(select, { target: { value: "start" } });
    expect(option()).not.toBeInTheDocument();
  });

  it("creates a backup schedule with the only-while-running option off", async () => {
    routeGet({ schedules: [] });
    routePost({ create: schedule() });
    renderTab(canFor(ALL_CODES));

    fireEvent.click(
      await screen.findByRole("button", { name: t("schedules.create") }),
    );
    fireEvent.change(screen.getByLabelText(t("schedules.dialog.nameLabel")), {
      target: { value: "nightly backup" },
    });
    fireEvent.change(screen.getByLabelText(t("schedules.dialog.actionLabel")), {
      target: { value: "backup" },
    });
    fireEvent.click(
      screen.getByLabelText(t("schedules.dialog.onlyWhenRunningLabel")),
    );
    fireEvent.click(
      screen.getByRole("button", { name: t("schedules.dialog.create") }),
    );

    const createCalls = () =>
      mockApi.post.mock.calls.filter(
        (call) => !(call[0] as string).includes("/preview"),
      );
    await waitFor(() => expect(createCalls().length).toBe(1));
    expect(JSON.parse(createCalls()[0][1].body).only_when_running).toBe(false);
  });

  it("sends no only-while-running value for a non-backup action", async () => {
    routeGet({ schedules: [] });
    routePost({ create: schedule() });
    renderTab(canFor(ALL_CODES));

    fireEvent.click(
      await screen.findByRole("button", { name: t("schedules.create") }),
    );
    fireEvent.change(screen.getByLabelText(t("schedules.dialog.nameLabel")), {
      target: { value: "morning start" },
    });
    fireEvent.change(screen.getByLabelText(t("schedules.dialog.actionLabel")), {
      target: { value: "start" },
    });
    fireEvent.click(
      screen.getByRole("button", { name: t("schedules.dialog.create") }),
    );

    const createCalls = () =>
      mockApi.post.mock.calls.filter(
        (call) => !(call[0] as string).includes("/preview"),
      );
    await waitFor(() => expect(createCalls().length).toBe(1));
    expect(JSON.parse(createCalls()[0][1].body).only_when_running).toBeNull();
  });

  it("leaves the create dialog opened next, and its name, as they were at a cancelled create's answer", async () => {
    routeGet({ schedules: [] });
    routePost();
    const preview = mockApi.post.getMockImplementation() as (
      path: string,
    ) => Promise<unknown>;
    let answer = () => {};
    mockApi.post.mockImplementation((path: string) =>
      path.includes("/preview")
        ? preview(path)
        : new Promise((resolve) => {
            answer = () => resolve(schedule({ name: "first" }));
          }),
    );
    renderTab(canFor(ALL_CODES));
    const open = async () =>
      fireEvent.click(
        await screen.findByRole("button", { name: t("schedules.create") }),
      );
    const name = () => screen.getByLabelText(t("schedules.dialog.nameLabel"));
    const listReads = () =>
      mockApi.get.mock.calls.filter(([path]) =>
        String(path).endsWith("/schedules"),
      ).length;
    await open();
    fireEvent.change(name(), { target: { value: "first" } });
    fireEvent.change(screen.getByLabelText(t("schedules.dialog.actionLabel")), {
      target: { value: "start" },
    });
    fireEvent.click(
      screen.getByRole("button", { name: t("schedules.dialog.create") }),
    );
    await waitFor(() =>
      expect(
        mockApi.post.mock.calls.some(
          ([path]) => !String(path).includes("/preview"),
        ),
      ).toBe(true),
    );
    fireEvent.click(screen.getByRole("button", { name: t("common.cancel") }));
    await open();
    fireEvent.change(name(), { target: { value: "second" } });
    const reads = listReads();

    await act(async () => answer());
    expect(await screen.findByText(t("schedules.created"))).toBeInTheDocument();
    await waitFor(() => expect(listReads()).toBeGreaterThan(reads));
    expect(name()).toHaveValue("second");
  });

  it("edits a backup schedule's only-while-running option from its stored value", async () => {
    routeGet({ schedules: [schedule({ only_when_running: false })] });
    routePost();
    mockApi.patch.mockResolvedValue(schedule());
    renderTab(canFor(ALL_CODES));

    fireEvent.click(await screen.findByText("nightly backup"));
    fireEvent.click(screen.getByRole("button", { name: t("schedules.edit") }));
    const option = screen.getByLabelText(
      t("schedules.dialog.onlyWhenRunningLabel"),
    );
    expect(option).not.toBeChecked();
    fireEvent.click(option);
    fireEvent.click(
      screen.getByRole("button", { name: t("schedules.dialog.save") }),
    );

    await waitFor(() => expect(mockApi.patch).toHaveBeenCalledTimes(1));
    expect(
      JSON.parse(mockApi.patch.mock.calls[0][1].body).only_when_running,
    ).toBe(true);
  });

  it("creates an interval schedule with the composed request body", async () => {
    routeGet({ schedules: [] });
    routePost({ create: schedule() });
    renderTab(canFor(ALL_CODES));

    fireEvent.click(
      await screen.findByRole("button", { name: t("schedules.create") }),
    );
    fireEvent.change(screen.getByLabelText(t("schedules.dialog.nameLabel")), {
      target: { value: "evening restart" },
    });
    fireEvent.change(screen.getByLabelText(t("schedules.dialog.actionLabel")), {
      target: { value: "backup" },
    });
    fireEvent.change(
      screen.getByLabelText(t("schedules.dialog.intervalLabel")),
      {
        target: { value: "30" },
      },
    );
    fireEvent.click(
      screen.getByRole("button", { name: t("schedules.dialog.create") }),
    );

    const createCalls = () =>
      mockApi.post.mock.calls.filter(
        (call) => !(call[0] as string).includes("/preview"),
      );
    await waitFor(() => expect(createCalls().length).toBe(1));
    const [path, init] = createCalls()[0];
    expect(path).toContain(`/communities/${CID}/servers/${SID}/schedules`);
    expect(JSON.parse(init.body)).toEqual({
      name: "evening restart",
      action: "backup",
      timezone: "UTC",
      enabled: true,
      cron: null,
      interval_seconds: 1800,
      command: null,
      warning_steps: null,
      only_when_running: true,
    });
  });

  it("refuses a command past the console limit before saving", async () => {
    routeGet({ schedules: [] });
    routePost({ create: schedule() });
    renderTab(canFor(ALL_CODES));

    fireEvent.click(
      await screen.findByRole("button", { name: t("schedules.create") }),
    );
    fireEvent.change(screen.getByLabelText(t("schedules.dialog.nameLabel")), {
      target: { value: "broadcast" },
    });
    // 483 characters, but 1,449 UTF-8 bytes: the limit is in bytes.
    fireEvent.change(
      screen.getByLabelText(t("schedules.dialog.commandLabel")),
      { target: { value: "あ".repeat(MAX_CONSOLE_LINE_BYTES / 3 + 1) } },
    );
    fireEvent.click(
      screen.getByRole("button", { name: t("schedules.dialog.create") }),
    );

    expect(
      await screen.findByText(
        t("schedules.error.commandTooLong", { max: MAX_CONSOLE_LINE_BYTES }),
      ),
    ).toBeInTheDocument();
    expect(
      mockApi.post.mock.calls.filter(
        (call) => !(call[0] as string).includes("/preview"),
      ),
    ).toEqual([]);
  });

  it("refuses a warning message past its limit before saving", async () => {
    routeGet({ schedules: [] });
    routePost({ create: schedule() });
    renderTab(canFor(ALL_CODES));

    fireEvent.click(
      await screen.findByRole("button", { name: t("schedules.create") }),
    );
    fireEvent.change(screen.getByLabelText(t("schedules.dialog.nameLabel")), {
      target: { value: "nightly stop" },
    });
    fireEvent.change(screen.getByLabelText(t("schedules.dialog.actionLabel")), {
      target: { value: "stop" },
    });
    fireEvent.click(
      screen.getByRole("button", { name: t("schedules.dialog.warning.add") }),
    );
    fireEvent.change(
      screen.getByLabelText(t("schedules.dialog.warning.message")),
      { target: { value: "a".repeat(MAX_WARNING_MESSAGE_BYTES + 1) } },
    );
    fireEvent.click(
      screen.getByRole("button", { name: t("schedules.dialog.create") }),
    );

    expect(
      await screen.findByText(
        t("schedules.error.warningTooLong", {
          max: MAX_WARNING_MESSAGE_BYTES,
        }),
      ),
    ).toBeInTheDocument();
    expect(
      mockApi.post.mock.calls.filter(
        (call) => !(call[0] as string).includes("/preview"),
      ),
    ).toEqual([]);
  });

  // The API refuses both with a structural 422 the dialog cannot place.
  it("refuses a warning with an empty message before saving", async () => {
    routeGet({ schedules: [] });
    routePost({ create: schedule() });
    renderTab(canFor(ALL_CODES));

    fireEvent.click(
      await screen.findByRole("button", { name: t("schedules.create") }),
    );
    fireEvent.change(screen.getByLabelText(t("schedules.dialog.nameLabel")), {
      target: { value: "nightly stop" },
    });
    fireEvent.change(screen.getByLabelText(t("schedules.dialog.actionLabel")), {
      target: { value: "stop" },
    });
    fireEvent.click(
      screen.getByRole("button", { name: t("schedules.dialog.warning.add") }),
    );
    fireEvent.click(
      screen.getByRole("button", { name: t("schedules.dialog.create") }),
    );

    expect(
      await screen.findByText(t("schedules.error.invalidWarnings")),
    ).toBeInTheDocument();
    expect(
      mockApi.post.mock.calls.filter(
        (call) => !(call[0] as string).includes("/preview"),
      ),
    ).toEqual([]);

    // The mark stays on the field the error is about once it is corrected.
    const message = screen.getByLabelText(
      t("schedules.dialog.warning.message"),
    );
    fireEvent.change(message, { target: { value: "Stopping soon" } });
    expect(message).toBeInvalid();
    expect(
      screen.getByLabelText(t("schedules.dialog.warning.offset")),
    ).toBeValid();
  });

  // 1e21 is a whole number to JavaScript, but too large for the API's int.
  it.each(["1.5", "1e21"])(
    "refuses a warning offset of %s before saving",
    async (offset) => {
      routeGet({ schedules: [] });
      routePost({ create: schedule() });
      renderTab(canFor(ALL_CODES));

      fireEvent.click(
        await screen.findByRole("button", { name: t("schedules.create") }),
      );
      fireEvent.change(screen.getByLabelText(t("schedules.dialog.nameLabel")), {
        target: { value: "nightly stop" },
      });
      fireEvent.change(
        screen.getByLabelText(t("schedules.dialog.actionLabel")),
        { target: { value: "stop" } },
      );
      fireEvent.click(
        screen.getByRole("button", { name: t("schedules.dialog.warning.add") }),
      );
      fireEvent.change(
        screen.getByLabelText(t("schedules.dialog.warning.offset")),
        { target: { value: offset } },
      );
      fireEvent.change(
        screen.getByLabelText(t("schedules.dialog.warning.message")),
        { target: { value: "Stopping soon" } },
      );
      fireEvent.click(
        screen.getByRole("button", { name: t("schedules.dialog.create") }),
      );

      expect(
        await screen.findByText(t("schedules.error.invalidWarnings")),
      ).toBeInTheDocument();
      expect(
        mockApi.post.mock.calls.filter(
          (call) => !(call[0] as string).includes("/preview"),
        ),
      ).toEqual([]);
    },
  );

  it("creates a stop schedule carrying warning steps", async () => {
    routeGet({ schedules: [] });
    routePost({ create: schedule() });
    renderTab(canFor(ALL_CODES));

    fireEvent.click(
      await screen.findByRole("button", { name: t("schedules.create") }),
    );
    fireEvent.change(screen.getByLabelText(t("schedules.dialog.nameLabel")), {
      target: { value: "nightly stop" },
    });
    fireEvent.change(screen.getByLabelText(t("schedules.dialog.actionLabel")), {
      target: { value: "stop" },
    });
    fireEvent.click(
      screen.getByRole("button", { name: t("schedules.dialog.warning.add") }),
    );
    fireEvent.change(
      screen.getByLabelText(t("schedules.dialog.warning.offset")),
      { target: { value: "5" } },
    );
    fireEvent.change(
      screen.getByLabelText(t("schedules.dialog.warning.message")),
      { target: { value: "Stopping in 5 minutes" } },
    );
    fireEvent.click(
      screen.getByRole("button", { name: t("schedules.dialog.create") }),
    );

    const createCalls = () =>
      mockApi.post.mock.calls.filter(
        (call) => !(call[0] as string).includes("/preview"),
      );
    await waitFor(() => expect(createCalls().length).toBe(1));
    const body = JSON.parse(createCalls()[0][1].body);
    expect(body.action).toBe("stop");
    expect(body.warning_steps).toEqual([
      { offset_minutes: 5, message: "Stopping in 5 minutes" },
    ]);
  });

  it("caps the warning editor at five steps", async () => {
    routeGet({ schedules: [] });
    routePost();
    renderTab(canFor(ALL_CODES));

    fireEvent.click(
      await screen.findByRole("button", { name: t("schedules.create") }),
    );
    fireEvent.change(screen.getByLabelText(t("schedules.dialog.actionLabel")), {
      target: { value: "restart" },
    });
    const addButton = () =>
      screen.queryByRole("button", {
        name: t("schedules.dialog.warning.add"),
      });
    for (let i = 0; i < 5; i += 1) {
      const button = addButton();
      expect(button).not.toBeNull();
      fireEvent.click(button as HTMLElement);
    }
    expect(addButton()).toBeNull();
  });

  it("disables the action select when editing (action is immutable)", async () => {
    routeGet();
    routePost();
    renderTab(canFor(ALL_CODES));

    fireEvent.click(await screen.findByText("nightly backup"));
    fireEvent.click(screen.getByRole("button", { name: t("schedules.edit") }));

    expect(
      screen.getByText(t("schedules.dialog.editTitle")),
    ).toBeInTheDocument();
    expect(
      screen.getByLabelText(t("schedules.dialog.actionLabel")),
    ).toBeDisabled();
  });

  it("maps a 422 invalid_cron reason to a cadence field error", async () => {
    routeGet({ schedules: [] });
    routePost({
      createError: new ApiError(422, { reason: "invalid_cron" }),
    });
    renderTab(canFor(ALL_CODES));

    fireEvent.click(
      await screen.findByRole("button", { name: t("schedules.create") }),
    );
    fireEvent.change(screen.getByLabelText(t("schedules.dialog.nameLabel")), {
      target: { value: "cronny" },
    });
    fireEvent.change(
      screen.getByLabelText(t("schedules.dialog.cadenceLabel")),
      { target: { value: "cron" } },
    );
    fireEvent.change(screen.getByLabelText(t("schedules.dialog.cronLabel")), {
      target: { value: "not a cron" },
    });
    fireEvent.click(
      screen.getByRole("button", { name: t("schedules.dialog.create") }),
    );

    expect(
      await screen.findByText(t("schedules.error.invalidCron")),
    ).toBeInTheDocument();
  });

  it("maps a 409 duplicate name to a name field error", async () => {
    routeGet({ schedules: [] });
    mockApi.post.mockRejectedValue(
      new ApiError(409, { reason: "schedule_name_exists" }),
    );
    renderTab(canFor(ALL_CODES));

    fireEvent.click(
      await screen.findByRole("button", { name: t("schedules.create") }),
    );
    fireEvent.change(screen.getByLabelText(t("schedules.dialog.nameLabel")), {
      target: { value: "nightly backup" },
    });
    fireEvent.click(
      screen.getByRole("button", { name: t("schedules.dialog.create") }),
    );

    expect(
      await screen.findByText(t("schedules.error.nameExists")),
    ).toBeInTheDocument();
  });

  it("refuses an empty name before saving", async () => {
    routeGet({ schedules: [] });
    routePost();
    renderTab(canFor(ALL_CODES));

    fireEvent.click(
      await screen.findByRole("button", { name: t("schedules.create") }),
    );
    const nameField = screen
      .getByLabelText(t("schedules.dialog.nameLabel"))
      .closest(".field") as HTMLElement;
    fireEvent.click(
      screen.getByRole("button", { name: t("schedules.dialog.create") }),
    );

    expect(
      await within(nameField).findByText(t("common.fieldError.required")),
    ).toBeInTheDocument();
    expect(
      mockApi.post.mock.calls.filter(
        (call) => !(call[0] as string).includes("/preview"),
      ),
    ).toEqual([]);
  });

  it("rejects a sub-60-second interval client-side without a request", async () => {
    routeGet({ schedules: [] });
    routePost();
    renderTab(canFor(ALL_CODES));

    fireEvent.click(
      await screen.findByRole("button", { name: t("schedules.create") }),
    );
    fireEvent.change(screen.getByLabelText(t("schedules.dialog.nameLabel")), {
      target: { value: "too fast" },
    });
    // The number input's min does not block a typed fractional value: 0.5
    // minutes is 30s, below the API's 60s floor.
    fireEvent.change(
      screen.getByLabelText(t("schedules.dialog.intervalLabel")),
      { target: { value: "0.5" } },
    );
    fireEvent.click(
      screen.getByRole("button", { name: t("schedules.dialog.create") }),
    );

    expect(
      await screen.findByText(t("schedules.error.intervalTooShort")),
    ).toBeInTheDocument();
    // Preview POSTs are expected; no create POST should have been made.
    const createCalls = mockApi.post.mock.calls.filter(
      (call) => !(call[0] as string).includes("/preview"),
    );
    expect(createCalls.length).toBe(0);
  });
});

describe("ServerSchedulesTab toggle/delete/history", () => {
  it.each([
    {
      what: "name",
      stored: { cron: "00 4 * * 0", interval_seconds: null },
      change: () =>
        fireEvent.change(
          screen.getByLabelText(t("schedules.dialog.nameLabel")),
          { target: { value: "new name" } },
        ),
      sent: { name: "new name" },
    },
    {
      what: "cadence",
      stored: { cron: null, interval_seconds: 3600 },
      change: () => {
        fireEvent.change(
          screen.getByLabelText(t("schedules.dialog.cadenceLabel")),
          { target: { value: "cron" } },
        );
        fireEvent.change(
          screen.getByLabelText(t("schedules.dialog.cronLabel")),
          { target: { value: "*/5 * * * *" } },
        );
      },
      sent: { cron: "*/5 * * * *", interval_seconds: null },
    },
  ])(
    "sends only the $what when an edit changes nothing else (#5710)",
    async ({ stored, change, sent }) => {
      const row = schedule({
        action: "restart",
        warning_steps: [{ offset_minutes: 5, message: "restarting" }],
        only_when_running: null,
        ...stored,
      });
      routeGet({ schedules: [row] });
      routePost();
      mockApi.patch.mockResolvedValue(row);
      renderTab(canFor(ALL_CODES));
      fireEvent.click(
        await screen.findByRole("button", { name: t("schedules.edit") }),
      );
      change();
      fireEvent.click(
        screen.getByRole("button", { name: t("schedules.dialog.save") }),
      );

      await waitFor(() => expect(mockApi.patch).toHaveBeenCalledTimes(1));
      expect(JSON.parse(mockApi.patch.mock.calls[0][1].body)).toEqual(sent);
    },
  );

  it("toggles a schedule's enabled flag via PATCH", async () => {
    routeGet();
    mockApi.patch.mockResolvedValue(schedule({ enabled: false }));
    renderTab(canFor(ALL_CODES));

    const toggle = await screen.findByLabelText(
      t("schedules.enabledLabel", { name: "nightly backup" }),
    );
    fireEvent.click(toggle);

    await waitFor(() => expect(mockApi.patch).toHaveBeenCalledTimes(1));
    const [path, init] = mockApi.patch.mock.calls[0];
    expect(path).toContain("/schedules/sch1");
    expect(JSON.parse(init.body)).toEqual({ enabled: false });
  });

  it("deletes a schedule after the confirm", async () => {
    routeGet();
    mockApi.delete.mockResolvedValue(undefined);
    renderTab(canFor(ALL_CODES));

    await screen.findByText("nightly backup");
    fireEvent.click(
      screen.getByRole("button", { name: t("schedules.delete") }),
    );
    fireEvent.click(
      screen.getByRole("button", {
        name: t("schedules.deleteDialog.confirm"),
      }),
    );

    await waitFor(() => expect(mockApi.delete).toHaveBeenCalledTimes(1));
    expect(mockApi.delete.mock.calls[0][0]).toContain("/schedules/sch1");
  });

  // Another member deleted it first.
  it("re-reads the list and says so when the deleted schedule is gone", async () => {
    routeGet();
    mockApi.delete.mockImplementation(() => {
      routeGet({ schedules: [] });
      return Promise.reject(new ApiError(404, { reason: "not_found" }));
    });
    renderTab(canFor(ALL_CODES));

    await screen.findByText("nightly backup");
    fireEvent.click(
      screen.getByRole("button", { name: t("schedules.delete") }),
    );
    fireEvent.click(
      screen.getByRole("button", {
        name: t("schedules.deleteDialog.confirm"),
      }),
    );

    expect(
      (await screen.findByText(t("schedules.error.gone"))).closest(".toast"),
    ).not.toBeNull();
    expect(await screen.findByText(t("schedules.empty"))).toBeInTheDocument();
    expect(
      screen.queryByText(t("schedules.error.generic")),
    ).not.toBeInTheDocument();
  });

  it("shows run history with outcome, detail, and timestamps", async () => {
    routeGet({ runs: [run()] });
    renderTab(canFor(ALL_CODES));

    await screen.findByText("nightly backup");
    fireEvent.click(
      screen.getByRole("button", { name: t("schedules.history") }),
    );

    expect(
      await screen.findByText(t("schedules.runs.outcome.failure")),
    ).toBeInTheDocument();
    expect(screen.getByText("worker_unavailable")).toBeInTheDocument();
  });

  it("explains an unknown outcome instead of calling it a failure", async () => {
    // The Worker did not answer in time, so the action may have run.
    routeGet({
      runs: [run({ outcome: "unknown", detail: "worker timed out" })],
    });
    renderTab(canFor(ALL_CODES));

    await screen.findByText("nightly backup");
    fireEvent.click(
      screen.getByRole("button", { name: t("schedules.history") }),
    );

    const badge = await screen.findByText(t("schedules.runs.outcome.unknown"));
    expect(badge).toHaveClass("run-unknown");
    expect(
      screen.getByText(t("schedules.runs.unknownDetail")),
    ).toBeInTheDocument();
    expect(
      screen.queryByText(t("schedules.runs.outcome.failure")),
    ).not.toBeInTheDocument();
  });
});

// Route api.post by path: preview vs. create.
function routePost(
  opts: {
    create?: object;
    createError?: unknown;
    preview?: object;
    previewError?: unknown;
  } = {},
) {
  mockApi.post.mockImplementation((path: string) => {
    if (path.includes("/preview")) {
      if (opts.previewError) return Promise.reject(opts.previewError);
      return Promise.resolve(
        opts.preview ?? {
          next_runs: [
            "2026-07-12T04:00:00Z",
            "2026-07-13T04:00:00Z",
            "2026-07-14T04:00:00Z",
            "2026-07-15T04:00:00Z",
            "2026-07-16T04:00:00Z",
          ],
        },
      );
    }
    if (opts.createError) return Promise.reject(opts.createError);
    return Promise.resolve(opts.create ?? schedule());
  });
}

// A create, an update and a toggle show the schedule the response carries,
// before any refetch.
describe("ServerSchedulesTab mutation responses", () => {
  // Answer the first read of the list and hold every later one.
  function holdRefetch(schedules: object[]) {
    routeGet({ schedules });
    const get = mockApi.get.getMockImplementation() as (
      path: string,
    ) => Promise<unknown>;
    let reads = 0;
    mockApi.get.mockImplementation((path: string) => {
      if (!path.endsWith("/schedules")) {
        return get(path);
      }
      reads += 1;
      return reads === 1 ? get(path) : new Promise(() => {});
    });
  }
  const rowNames = () =>
    screen
      .getAllByRole("checkbox")
      .map((box) => box.closest("tr")?.querySelector("td")?.textContent);

  it("shows a created schedule at its place in the list", async () => {
    holdRefetch([
      schedule({ id: "a", name: "hourly backup" }),
      schedule({ id: "b", name: "weekly restart" }),
    ]);
    routePost({ create: schedule({ id: "c", name: "nightly backup" }) });
    renderTab(canFor(ALL_CODES));

    fireEvent.click(
      await screen.findByRole("button", { name: t("schedules.create") }),
    );
    fireEvent.change(screen.getByLabelText(t("schedules.dialog.nameLabel")), {
      target: { value: "typed" },
    });
    fireEvent.click(
      screen.getByRole("button", { name: t("schedules.dialog.create") }),
    );

    expect(await screen.findByText("nightly backup")).toBeInTheDocument();
    expect(rowNames()).toEqual([
      "hourly backup",
      "nightly backup",
      "weekly restart",
    ]);
  });

  it("shows an updated schedule at its place in the list", async () => {
    holdRefetch([
      schedule({ id: "a", name: "hourly backup" }),
      schedule({ id: "b", name: "weekly restart" }),
    ]);
    routePost();
    mockApi.patch.mockResolvedValue(schedule({ id: "a", name: "zzz" }));
    renderTab(canFor(ALL_CODES));

    fireEvent.click(
      (await screen.findAllByRole("button", { name: t("schedules.edit") }))[0],
    );
    fireEvent.click(
      screen.getByRole("button", { name: t("schedules.dialog.save") }),
    );

    expect(await screen.findByText("zzz")).toBeInTheDocument();
    expect(rowNames()).toEqual(["weekly restart", "zzz"]);
  });

  it("shows a toggled schedule", async () => {
    holdRefetch([schedule()]);
    mockApi.patch.mockResolvedValue(
      schedule({ enabled: false, next_run_at: null }),
    );
    renderTab(canFor(ALL_CODES));

    const toggle = await screen.findByLabelText(
      t("schedules.enabledLabel", { name: "nightly backup" }),
    );
    expect(toggle).toBeChecked();
    fireEvent.click(toggle);

    await waitFor(() => expect(toggle).not.toBeChecked());
    expect(screen.getByText(t("schedules.none"))).toBeInTheDocument();
  });
});

describe("ServerSchedulesTab daily/weekly builder", () => {
  it("composes a daily cron expression when every-day is selected", async () => {
    routeGet({ schedules: [] });
    routePost({ create: schedule() });
    renderTab(canFor(ALL_CODES));

    fireEvent.click(
      await screen.findByRole("button", { name: t("schedules.create") }),
    );
    fireEvent.change(screen.getByLabelText(t("schedules.dialog.nameLabel")), {
      target: { value: "daily test" },
    });
    fireEvent.change(
      screen.getByLabelText(t("schedules.dialog.cadenceLabel")),
      { target: { value: "daily" } },
    );
    fireEvent.change(screen.getByLabelText(t("schedules.dialog.hourLabel")), {
      target: { value: "4" },
    });
    fireEvent.change(screen.getByLabelText(t("schedules.dialog.minuteLabel")), {
      target: { value: "0" },
    });
    fireEvent.click(
      screen.getByRole("button", { name: t("schedules.dialog.create") }),
    );

    await waitFor(() => {
      const postCalls = mockApi.post.mock.calls.filter(
        (call) => !(call[0] as string).includes("/preview"),
      );
      expect(postCalls.length).toBe(1);
    });
    const createCalls = mockApi.post.mock.calls.filter(
      (call) => !(call[0] as string).includes("/preview"),
    );
    const body = JSON.parse(createCalls[0][1].body);
    expect(body.cron).toBe("0 4 * * *");
    expect(body.interval_seconds).toBeNull();
  });

  it("composes a specific-days cron expression", async () => {
    routeGet({ schedules: [] });
    routePost({ create: schedule() });
    renderTab(canFor(ALL_CODES));

    fireEvent.click(
      await screen.findByRole("button", { name: t("schedules.create") }),
    );
    fireEvent.change(screen.getByLabelText(t("schedules.dialog.nameLabel")), {
      target: { value: "weekday test" },
    });
    fireEvent.change(
      screen.getByLabelText(t("schedules.dialog.cadenceLabel")),
      { target: { value: "weekly" } },
    );
    fireEvent.click(screen.getByLabelText(t("schedules.dialog.day.mon")));
    fireEvent.click(screen.getByLabelText(t("schedules.dialog.day.wed")));
    fireEvent.click(screen.getByLabelText(t("schedules.dialog.day.fri")));
    fireEvent.change(screen.getByLabelText(t("schedules.dialog.hourLabel")), {
      target: { value: "18" },
    });
    fireEvent.change(screen.getByLabelText(t("schedules.dialog.minuteLabel")), {
      target: { value: "30" },
    });
    fireEvent.click(
      screen.getByRole("button", { name: t("schedules.dialog.create") }),
    );

    await waitFor(() => {
      const postCalls = mockApi.post.mock.calls.filter(
        (call) => !(call[0] as string).includes("/preview"),
      );
      expect(postCalls.length).toBe(1);
    });
    const createCalls = mockApi.post.mock.calls.filter(
      (call) => !(call[0] as string).includes("/preview"),
    );
    const body = JSON.parse(createCalls[0][1].body);
    expect(body.cron).toBe("30 18 * * 1,3,5");
  });

  it("auto-detects daily mode when editing an every-day cron schedule", async () => {
    routeGet({
      schedules: [
        schedule({
          interval_seconds: null,
          cron: "0 4 * * *",
        }),
      ],
    });
    routePost();
    renderTab(canFor(ALL_CODES));

    await screen.findByText("nightly backup");
    fireEvent.click(screen.getByRole("button", { name: t("schedules.edit") }));

    // The cadence select should show "daily" (every-day cron detected).
    expect(
      screen.getByLabelText(t("schedules.dialog.cadenceLabel")),
    ).toHaveValue("daily");
    expect(screen.getByLabelText(t("schedules.dialog.hourLabel"))).toHaveValue(
      4,
    );
    expect(
      screen.getByLabelText(t("schedules.dialog.minuteLabel")),
    ).toHaveValue(0);
  });

  it("auto-detects weekly mode when editing a specific-days cron schedule", async () => {
    routeGet({
      schedules: [
        schedule({
          interval_seconds: null,
          cron: "30 18 * * 1,3,5",
        }),
      ],
    });
    routePost();
    renderTab(canFor(ALL_CODES));

    await screen.findByText("nightly backup");
    fireEvent.click(screen.getByRole("button", { name: t("schedules.edit") }));

    // The cadence select should show "weekly" (specific days detected).
    expect(
      screen.getByLabelText(t("schedules.dialog.cadenceLabel")),
    ).toHaveValue("weekly");
    expect(screen.getByLabelText(t("schedules.dialog.hourLabel"))).toHaveValue(
      18,
    );
    expect(
      screen.getByLabelText(t("schedules.dialog.minuteLabel")),
    ).toHaveValue(30);
    expect(screen.getByLabelText(t("schedules.dialog.day.mon"))).toBeChecked();
    expect(screen.getByLabelText(t("schedules.dialog.day.wed"))).toBeChecked();
    expect(screen.getByLabelText(t("schedules.dialog.day.fri"))).toBeChecked();
    expect(
      screen.getByLabelText(t("schedules.dialog.day.tue")),
    ).not.toBeChecked();
  });

  it("falls back to raw cron mode for unrecognized patterns", async () => {
    routeGet({
      schedules: [
        schedule({
          interval_seconds: null,
          cron: "*/5 * * * *",
        }),
      ],
    });
    routePost();
    renderTab(canFor(ALL_CODES));

    await screen.findByText("nightly backup");
    fireEvent.click(screen.getByRole("button", { name: t("schedules.edit") }));

    expect(
      screen.getByLabelText(t("schedules.dialog.cadenceLabel")),
    ).toHaveValue("cron");
  });

  it("emits canonical * when all 7 days are checked", async () => {
    routeGet({ schedules: [] });
    routePost({ create: schedule() });
    renderTab(canFor(ALL_CODES));

    fireEvent.click(
      await screen.findByRole("button", { name: t("schedules.create") }),
    );
    fireEvent.change(screen.getByLabelText(t("schedules.dialog.nameLabel")), {
      target: { value: "all days" },
    });
    fireEvent.change(
      screen.getByLabelText(t("schedules.dialog.cadenceLabel")),
      { target: { value: "weekly" } },
    );
    for (const key of DAY_LABEL_KEYS) {
      fireEvent.click(screen.getByLabelText(t(key)));
    }
    fireEvent.change(screen.getByLabelText(t("schedules.dialog.hourLabel")), {
      target: { value: "6" },
    });
    fireEvent.change(screen.getByLabelText(t("schedules.dialog.minuteLabel")), {
      target: { value: "0" },
    });
    fireEvent.click(
      screen.getByRole("button", { name: t("schedules.dialog.create") }),
    );

    await waitFor(() => {
      const postCalls = mockApi.post.mock.calls.filter(
        (call) => !(call[0] as string).includes("/preview"),
      );
      expect(postCalls.length).toBe(1);
    });
    const createCalls = mockApi.post.mock.calls.filter(
      (call) => !(call[0] as string).includes("/preview"),
    );
    const body = JSON.parse(createCalls[0][1].body);
    expect(body.cron).toBe("0 6 * * *");
  });

  it("disables Save and shows hint when specific-days mode has zero days", async () => {
    routeGet({ schedules: [] });
    routePost();
    renderTab(canFor(ALL_CODES));

    fireEvent.click(
      await screen.findByRole("button", { name: t("schedules.create") }),
    );
    // No day is checked yet.
    fireEvent.change(
      screen.getByLabelText(t("schedules.dialog.cadenceLabel")),
      { target: { value: "weekly" } },
    );
    expect(
      screen.getByRole("button", {
        name: t("schedules.dialog.create"),
      }),
    ).toBeDisabled();
    expect(
      screen.getByText(t("schedules.dialog.noDaysSelected")),
    ).toBeInTheDocument();
  });

  // A blank field is no time: sent, it would save as 0.
  it.each(["hourLabel", "minuteLabel"] as const)(
    "refuses a blank %s with a field error and sends no edit (#6427)",
    async (field) => {
      routeGet({
        schedules: [schedule({ interval_seconds: null, cron: "30 4 * * *" })],
      });
      routePost();
      renderTab(canFor(ALL_CODES));

      await screen.findByText("nightly backup");
      fireEvent.click(
        screen.getByRole("button", { name: t("schedules.edit") }),
      );
      const input = screen.getByLabelText(t(`schedules.dialog.${field}`));
      fireEvent.change(input, { target: { value: "" } });
      fireEvent.click(
        screen.getByRole("button", { name: t("schedules.dialog.save") }),
      );

      expect(
        await screen.findByText(t("common.fieldError.required")),
      ).toBeInTheDocument();
      expect(input).toHaveAccessibleDescription(
        t("common.fieldError.required"),
      );
      expect(mockApi.patch).not.toHaveBeenCalled();
    },
  );
});

describe("ServerSchedulesTab humanized cadence", () => {
  it("shows 'Daily at HH:MM' for a daily cron pattern", async () => {
    routeGet({
      schedules: [schedule({ interval_seconds: null, cron: "0 4 * * *" })],
    });
    renderTab(canFor(ALL_CODES));

    expect(
      await screen.findByText(
        t("schedules.cadence.dailyAt", { time: "04:00" }),
      ),
    ).toBeInTheDocument();
  });

  it("shows 'Mon, Wed, Fri at HH:MM' for a specific-days cron pattern", async () => {
    routeGet({
      schedules: [
        schedule({ interval_seconds: null, cron: "30 18 * * 1,3,5" }),
      ],
    });
    renderTab(canFor(ALL_CODES));

    const mon = t("schedules.dialog.day.mon");
    const wed = t("schedules.dialog.day.wed");
    const fri = t("schedules.dialog.day.fri");
    // Intl.ListFormat produces locale-aware joins (e.g. "Mon, Wed, and Fri").
    const days = new Intl.ListFormat("en", { type: "conjunction" }).format([
      mon,
      wed,
      fri,
    ]);
    expect(
      await screen.findByText(
        t("schedules.cadence.daysAt", { days, time: "18:30" }),
      ),
    ).toBeInTheDocument();
  });

  it("keeps raw cron fallback for unrecognized patterns", async () => {
    routeGet({
      schedules: [schedule({ interval_seconds: null, cron: "*/5 * * * *" })],
    });
    renderTab(canFor(ALL_CODES));

    expect(
      await screen.findByText(
        t("schedules.cadence.cron", { cron: "*/5 * * * *" }),
      ),
    ).toBeInTheDocument();
  });
});

describe("ServerSchedulesTab next-runs preview", () => {
  it("shows 5 next runs in the create dialog", async () => {
    routeGet({ schedules: [] });
    routePost();
    renderTab(canFor(ALL_CODES));

    fireEvent.click(
      await screen.findByRole("button", { name: t("schedules.create") }),
    );

    const preview = await screen.findByTestId("next-runs-preview");
    await waitFor(() => {
      const items = within(preview).getAllByRole("listitem");
      expect(items.length).toBe(5);
    });
  });

  it("states the jitter bound under a create's interval preview", async () => {
    routeGet({ schedules: [] });
    routePost();
    renderTab(canFor(ALL_CODES));

    fireEvent.click(
      await screen.findByRole("button", { name: t("schedules.create") }),
    );

    // The default mode is interval. A new schedule has no id to seed its
    // offset, which is below 10% of the interval.
    const preview = await screen.findByTestId("next-runs-preview");
    await waitFor(() => {
      expect(
        within(preview).getByText(t("schedules.dialog.nextRunsApproximate")),
      ).toHaveTextContent("10%");
    });
  });

  it("previews an edited interval schedule's own runs, unqualified", async () => {
    routeGet();
    routePost();
    renderTab(canFor(ALL_CODES));

    fireEvent.click(await screen.findByText("nightly backup"));
    fireEvent.click(screen.getByRole("button", { name: t("schedules.edit") }));

    const preview = await screen.findByTestId("next-runs-preview");
    await waitFor(() =>
      expect(within(preview).getAllByRole("listitem")).toHaveLength(5),
    );
    const previewBodies = mockApi.post.mock.calls
      .filter((call) => (call[0] as string).includes("/preview"))
      .map((call) => JSON.parse(call[1].body));
    expect(previewBodies).toEqual([
      {
        interval_seconds: 3600,
        cron: null,
        timezone: "UTC",
        schedule_id: "sch1",
      },
    ]);
    expect(
      within(preview).queryByText(t("schedules.dialog.nextRunsApproximate")),
    ).not.toBeInTheDocument();
  });

  it("shows loading indicator immediately on dialog open", async () => {
    routeGet({ schedules: [] });
    // Never resolves, so loading stays true.
    mockApi.post.mockReturnValue(new Promise(() => {}));
    renderTab(canFor(ALL_CODES));

    fireEvent.click(
      await screen.findByRole("button", { name: t("schedules.create") }),
    );

    // Visible synchronously: no blank gap.
    const preview = screen.getByTestId("next-runs-preview");
    expect(
      within(preview).getByText(t("schedules.dialog.nextRunsLoading")),
    ).toBeInTheDocument();
  });

  it("fetches preview immediately on mount, debounces subsequent changes", async () => {
    routeGet({ schedules: [] });
    routePost();
    renderTab(canFor(ALL_CODES));

    fireEvent.click(
      await screen.findByRole("button", { name: t("schedules.create") }),
    );

    // The first preview POST fires synchronously on mount, not behind the 500ms
    // debounce.
    const previewCalls = () =>
      mockApi.post.mock.calls.filter((call) =>
        (call[0] as string).includes("/preview"),
      );
    expect(previewCalls().length).toBe(1);

    // A later cadence change is debounced.
    fireEvent.change(
      screen.getByLabelText(t("schedules.dialog.cadenceLabel")),
      { target: { value: "daily" } },
    );
    expect(previewCalls().length).toBe(1);

    await waitFor(() => expect(previewCalls().length).toBe(2));
  });

  it("shows preview validation errors inline", async () => {
    routeGet({ schedules: [] });
    routePost({
      previewError: new ApiError(422, { reason: "invalid_cron" }),
    });
    renderTab(canFor(ALL_CODES));

    fireEvent.click(
      await screen.findByRole("button", { name: t("schedules.create") }),
    );
    fireEvent.change(
      screen.getByLabelText(t("schedules.dialog.cadenceLabel")),
      { target: { value: "cron" } },
    );
    fireEvent.change(screen.getByLabelText(t("schedules.dialog.cronLabel")), {
      target: { value: "bad cron" },
    });

    const preview = await screen.findByTestId("next-runs-preview");
    await waitFor(() => {
      expect(
        within(preview).getByText(t("schedules.error.invalidCron")),
      ).toBeInTheDocument();
    });
    // It may be of a cron still being typed, so it only describes the field.
    const cron = screen.getByLabelText(t("schedules.dialog.cronLabel"));
    expect(cron).toHaveAccessibleDescription(t("schedules.error.invalidCron"));
    expect(cron).toBeValid();
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });
});

describe("ServerSchedulesTab times", () => {
  afterEach(() => {
    vi.unstubAllEnvs();
  });

  it("shows a run at one time, in the schedule's zone, and names that zone", async () => {
    // A viewer in Tokyo, a schedule in New York: 09:00 UTC is 04:00 there.
    vi.stubEnv("TZ", "Asia/Tokyo");
    const zone = "America/New_York";
    const at = "2027-01-02T09:00:00Z";
    routeGet({
      schedules: [
        schedule({ timezone: zone, next_run_at: at, last_run_at: at }),
      ],
      runs: [run({ started_at: at, finished_at: at })],
    });
    routePost({ preview: { next_runs: [at] } });
    renderTab(canFor(ALL_CODES));

    const row = (await screen.findByText("nightly backup")).closest(
      "tr",
    ) as HTMLElement;
    const heads = screen.getAllByRole("columnheader").map((h) => h.textContent);
    const cell = (key: TranslationKey) =>
      row.children[heads.indexOf(t(key))].textContent;
    expect(cell("schedules.col.timezone")).toBe(zone);

    fireEvent.click(
      screen.getByRole("button", { name: t("schedules.history") }),
    );
    const history = await screen.findByRole("dialog");
    const runRow = await waitFor(() => {
      const found = history.querySelector("tbody tr");
      expect(found).not.toBeNull();
      return found as HTMLElement;
    });
    expect(
      within(history).getByText(t("schedules.timesIn", { zone })),
    ).toBeInTheDocument();
    const runTimes = [...runRow.children].slice(2).map((c) => c.textContent);
    fireEvent.click(
      within(history).getAllByRole("button", { name: t("common.close") })[0],
    );

    fireEvent.click(screen.getByRole("button", { name: t("schedules.edit") }));
    const preview = await screen.findByTestId("next-runs-preview");
    const item = await within(preview).findByRole("listitem");
    expect(
      within(preview).getByText(t("schedules.timesIn", { zone })),
    ).toBeInTheDocument();

    expect(item.textContent).toMatch(/\b4:00:00\b/);
    expect([
      cell("schedules.col.lastRun"),
      cell("schedules.col.nextRun"),
      ...runTimes,
    ]).toEqual([
      item.textContent,
      item.textContent,
      item.textContent,
      item.textContent,
    ]);
  });

  it("tells apart the two passes of the hour a DST change repeats", async () => {
    routeGet({
      schedules: [
        schedule({
          timezone: "America/New_York",
          cron: "0 * * * *",
          interval_seconds: null,
        }),
      ],
    });
    // 00:00, 01:00 (EDT), 01:00 (EST) and 02:00 in New York on 2026-11-01.
    routePost({
      preview: {
        next_runs: [
          "2026-11-01T04:00:00Z",
          "2026-11-01T05:00:00Z",
          "2026-11-01T06:00:00Z",
          "2026-11-01T07:00:00Z",
        ],
      },
    });
    renderTab(canFor(ALL_CODES));

    fireEvent.click(
      await screen.findByRole("button", { name: t("schedules.edit") }),
    );
    const preview = await screen.findByTestId("next-runs-preview");
    const items = await waitFor(() => {
      const found = within(preview).getAllByRole("listitem");
      expect(found).toHaveLength(4);
      return found.map((li) => li.textContent);
    });
    expect(new Set(items).size).toBe(4);
  });
});

describe("ServerSchedulesTab timezone select", () => {
  it("offers only a short curated list of major timezones", async () => {
    routeGet({ schedules: [] });
    routePost();
    renderTab(canFor(ALL_CODES));

    fireEvent.click(
      await screen.findByRole("button", { name: t("schedules.create") }),
    );
    const tzSelect = screen.getByLabelText(t("schedules.dialog.timezoneLabel"));
    const options = within(tzSelect)
      .getAllByRole("option")
      .map((o) => o.textContent);
    expect(options.length).toBeLessThanOrEqual(10);
    expect(options).toContain("UTC");
    expect(options).toContain("Asia/Tokyo");
    expect(options).toContain("America/New_York");
    expect(options).toContain("America/Los_Angeles");
    expect(options).toContain("Europe/London");
  });

  // Whatever is picked, the stored zone stays on offer, so it can be picked back.
  it("keeps an unlisted stored timezone among the options whatever is selected (#6428)", async () => {
    routeGet({
      schedules: [schedule({ timezone: "Pacific/Auckland" })],
    });
    routePost();
    renderTab(canFor(ALL_CODES));

    await screen.findByText("nightly backup");
    fireEvent.click(screen.getByRole("button", { name: t("schedules.edit") }));

    const tzSelect = screen.getByLabelText(t("schedules.dialog.timezoneLabel"));
    const options = () =>
      within(tzSelect)
        .getAllByRole("option")
        .map((o) => o.textContent);
    expect(options()).toContain("Pacific/Auckland");
    expect(tzSelect).toHaveValue("Pacific/Auckland");

    fireEvent.change(tzSelect, { target: { value: "Asia/Tokyo" } });
    expect(tzSelect).toHaveValue("Asia/Tokyo");
    expect(options()).toContain("Pacific/Auckland");

    fireEvent.change(tzSelect, { target: { value: "Pacific/Auckland" } });
    expect(tzSelect).toHaveValue("Pacific/Auckland");
  });
});

describe("ServerSchedulesTab keep-all retention (#4084)", () => {
  const RETENTION_PATH = `/api/communities/${CID}/servers/${SID}/backups/retention`;
  // backup:read lets the retention step count the backups it would prune.
  const CAN_COUNT = canFor([...ALL_CODES, "backup:read"]);
  const scheduled = (count: number) =>
    Array.from({ length: count }, (_, i) => ({
      id: `b${i}`,
      source: "scheduled",
      size_bytes: 1024,
    }));
  const createButton = () =>
    screen.getByRole("button", { name: t("schedules.dialog.create") });
  const pruneAck = () =>
    screen.queryByRole("checkbox", {
      name: t("schedules.dialog.retentionPruneAck"),
    });
  // The live region that says what keep-last N deletes.
  const pruneLine = () =>
    within(screen.getByRole("dialog")).getByRole("status");
  const warning = () =>
    screen.queryByText(t("backups.retention.unboundedWarning"));
  // No retention policy, and an enabled backup schedule.
  const KEEP_ALL = {
    backup_retention: null,
    has_enabled_backup_schedule: true,
  };
  const createCalls = () =>
    mockApi.post.mock.calls.filter(
      (call) => !(call[0] as string).includes("/preview"),
    );
  const backupsRead = () =>
    mockApi.get.mock.calls.some((call) =>
      (call[0] as string).endsWith("/backups"),
    );

  async function openBackupCreate() {
    fireEvent.click(
      await screen.findByRole("button", { name: t("schedules.create") }),
    );
    fireEvent.change(screen.getByLabelText(t("schedules.dialog.nameLabel")), {
      target: { value: "nightly backup" },
    });
    fireEvent.change(screen.getByLabelText(t("schedules.dialog.actionLabel")), {
      target: { value: "backup" },
    });
  }

  // Create is held while the step still asks to confirm a prune, so wait for
  // the backups list to be counted first.
  async function submitCreate() {
    await waitFor(() => expect(createButton()).toBeEnabled());
    fireEvent.click(createButton());
  }

  it("warns only for an enabled backup schedule on a server with no retention", async () => {
    routeGet({ schedules: [schedule()] });
    const keepAll = renderTab(canFor(ALL_CODES), server(KEEP_ALL));
    await screen.findByText("nightly backup");
    expect(warning()).toBeInTheDocument();
    keepAll.unmount();

    // No enabled backup schedule takes backups.
    routeGet({ schedules: [schedule({ enabled: false })] });
    const disabled = renderTab(
      canFor(ALL_CODES),
      server({ ...KEEP_ALL, has_enabled_backup_schedule: false }),
    );
    await screen.findByText("nightly backup");
    expect(warning()).not.toBeInTheDocument();
    disabled.unmount();

    // A retention policy bounds what the schedule keeps.
    routeGet({ schedules: [schedule()] });
    renderTab(
      canFor(ALL_CODES),
      server({ ...KEEP_ALL, backup_retention: { keep_last: 7 } }),
    );
    await screen.findByText("nightly backup");
    expect(warning()).not.toBeInTheDocument();
  });

  it("links the warning to the Backups tab only for a member who can set retention", async () => {
    const link = () =>
      screen.queryByRole("link", {
        name: t("schedules.retentionWarning.link"),
      });
    routeGet({ schedules: [schedule()] });
    const editor = renderTab(
      canFor([...ALL_CODES, "backup:read"]),
      server(KEEP_ALL),
    );
    await screen.findByText("nightly backup");
    expect(link()).toHaveAttribute("href", "/#backups");
    editor.unmount();

    renderTab(canFor(["schedule:read"]), server(KEEP_ALL));
    await screen.findByText("nightly backup");
    expect(warning()).toBeInTheDocument();
    expect(link()).not.toBeInTheDocument();
  });

  it("needs both backup:read and backup:schedule for the link", async () => {
    const link = () =>
      screen.queryByRole("link", {
        name: t("schedules.retentionWarning.link"),
      });
    // backup:schedule without backup:read: the Backups tab shows no editor.
    routeGet({ schedules: [schedule()] });
    const noRead = renderTab(
      canFor(["schedule:read", "backup:schedule"]),
      server(KEEP_ALL),
    );
    await screen.findByText("nightly backup");
    expect(warning()).toBeInTheDocument();
    expect(link()).not.toBeInTheDocument();
    noRead.unmount();

    // backup:read without backup:schedule: the editor is not offered.
    const noSchedule = renderTab(
      canFor(["schedule:read", "backup:read"]),
      server(KEEP_ALL),
    );
    await screen.findByText("nightly backup");
    expect(warning()).toBeInTheDocument();
    expect(link()).not.toBeInTheDocument();
    noSchedule.unmount();

    // Both, without schedule:read: the warning reads the server, not the list
    // the member cannot see.
    renderTab(canFor(["backup:read", "backup:schedule"]), server(KEEP_ALL));
    expect(screen.getByText(t("schedules.noRead"))).toBeInTheDocument();
    expect(warning()).toBeInTheDocument();
    expect(link()).toHaveAttribute("href", "/#backups");
  });

  it("prefills keep-last 7 and sets it after creating the backup schedule", async () => {
    routeGet({ schedules: [] });
    routePost({ create: schedule() });
    mockApi.put.mockResolvedValue({ keep_last: 7 });
    renderTab(CAN_COUNT, server({ backup_retention: null }));

    await openBackupCreate();
    expect(screen.getByLabelText(t("backups.retention.modeLabel"))).toHaveValue(
      "keepLast",
    );
    expect(
      screen.getByLabelText(t("backups.retention.keepLastLabel")),
    ).toHaveValue(7);
    await submitCreate();

    await waitFor(() => expect(mockApi.put).toHaveBeenCalledTimes(1));
    const [path, init] = mockApi.put.mock.calls[0];
    expect(path).toBe(RETENTION_PATH);
    expect(JSON.parse(init.body)).toEqual({
      keep_last: 7,
      only_if_unset: true,
    });
    // The schedule is created first; the retention follows it.
    expect(createCalls().length).toBe(1);
    const createOrder =
      mockApi.post.mock.invocationCallOrder[
        mockApi.post.mock.calls.indexOf(createCalls()[0])
      ];
    expect(createOrder).toBeLessThan(mockApi.put.mock.invocationCallOrder[0]);
  });

  it("sets the edited keep-last value", async () => {
    routeGet({ schedules: [] });
    routePost({ create: schedule() });
    mockApi.put.mockResolvedValue({ keep_last: 3 });
    renderTab(CAN_COUNT, server({ backup_retention: null }));

    await openBackupCreate();
    fireEvent.change(
      screen.getByLabelText(t("backups.retention.keepLastLabel")),
      { target: { value: "3" } },
    );
    await submitCreate();

    await waitFor(() => expect(mockApi.put).toHaveBeenCalledTimes(1));
    expect(JSON.parse(mockApi.put.mock.calls[0][1].body)).toEqual({
      keep_last: 3,
      only_if_unset: true,
    });
  });

  it("sets no retention when keep all is chosen", async () => {
    routeGet({ schedules: [] });
    routePost({ create: schedule() });
    renderTab(canFor(ALL_CODES), server({ backup_retention: null }));

    await openBackupCreate();
    fireEvent.change(screen.getByLabelText(t("backups.retention.modeLabel")), {
      target: { value: "none" },
    });
    expect(
      screen.queryByLabelText(t("backups.retention.keepLastLabel")),
    ).not.toBeInTheDocument();
    await submitCreate();

    expect(await screen.findByText(t("schedules.created"))).toBeInTheDocument();
    expect(createCalls().length).toBe(1);
    expect(mockApi.put).not.toHaveBeenCalled();
  });

  it("refuses a keep-last below 1 before creating anything", async () => {
    routeGet({ schedules: [] });
    routePost({ create: schedule() });
    renderTab(canFor(ALL_CODES), server({ backup_retention: null }));

    await openBackupCreate();
    fireEvent.change(
      screen.getByLabelText(t("backups.retention.keepLastLabel")),
      { target: { value: "0" } },
    );
    await submitCreate();

    expect(
      await screen.findByText(
        t("backups.retention.error.keepLast", { max: MAX_RETENTION_COUNT }),
      ),
    ).toBeInTheDocument();
    expect(createCalls().length).toBe(0);
    expect(mockApi.put).not.toHaveBeenCalled();
  });

  it("refuses a fractional keep-last before creating anything", async () => {
    routeGet({ schedules: [] });
    routePost({ create: schedule() });
    renderTab(CAN_COUNT, server({ backup_retention: null }));

    await openBackupCreate();
    fireEvent.change(
      screen.getByLabelText(t("backups.retention.keepLastLabel")),
      { target: { value: "2.5" } },
    );
    await submitCreate();

    expect(
      await screen.findByText(
        t("backups.retention.error.keepLast", { max: MAX_RETENTION_COUNT }),
      ),
    ).toBeInTheDocument();
    expect(createCalls().length).toBe(0);
    expect(mockApi.put).not.toHaveBeenCalled();
  });

  it("keeps the created schedule when the retention cannot be set", async () => {
    let schedules: object[] = [];
    mockApi.get.mockImplementation((path: string) => {
      if (path.endsWith("/backups")) {
        return Promise.resolve({ backups: [] });
      }
      return Promise.resolve(schedules);
    });
    mockApi.post.mockImplementation((path: string) => {
      if (path.includes("/preview")) {
        return Promise.resolve({ next_runs: [] });
      }
      schedules = [schedule()];
      return Promise.resolve(schedule());
    });
    mockApi.put.mockRejectedValue(
      new ApiError(503, { reason: "storage_unavailable" }),
    );
    renderTab(CAN_COUNT, server({ backup_retention: null }));

    await openBackupCreate();
    await submitCreate();

    expect(
      await screen.findByText(t("schedules.error.retentionNotSet")),
    ).toBeInTheDocument();
    // The dialog closes on the created schedule; it is not rolled back.
    expect(
      screen.queryByRole("button", { name: t("schedules.dialog.create") }),
    ).not.toBeInTheDocument();
    expect(mockApi.delete).not.toHaveBeenCalled();
    expect(await screen.findByText("nightly backup")).toBeInTheDocument();
  });

  it("offers no retention step on a server that already has a policy", async () => {
    routeGet({ schedules: [] });
    routePost({ create: schedule() });
    renderTab(
      CAN_COUNT,
      server({ backup_retention: { daily: 7, weekly: 4, monthly: 0 } }),
    );

    await openBackupCreate();
    expect(
      screen.queryByLabelText(t("backups.retention.modeLabel")),
    ).not.toBeInTheDocument();
    await submitCreate();

    expect(await screen.findByText(t("schedules.created"))).toBeInTheDocument();
    expect(mockApi.put).not.toHaveBeenCalled();
    // With no step, nothing is counted.
    expect(backupsRead()).toBe(false);
  });

  it("offers no retention step when creating a schedule of another action", async () => {
    routeGet({ schedules: [] });
    routePost({ create: schedule({ action: "restart" }) });
    renderTab(CAN_COUNT, server({ backup_retention: null }));

    fireEvent.click(
      await screen.findByRole("button", { name: t("schedules.create") }),
    );
    fireEvent.change(screen.getByLabelText(t("schedules.dialog.nameLabel")), {
      target: { value: "nightly restart" },
    });
    fireEvent.change(screen.getByLabelText(t("schedules.dialog.actionLabel")), {
      target: { value: "restart" },
    });
    expect(
      screen.queryByLabelText(t("backups.retention.modeLabel")),
    ).not.toBeInTheDocument();
    await submitCreate();

    expect(await screen.findByText(t("schedules.created"))).toBeInTheDocument();
    expect(createCalls().length).toBe(1);
    expect(mockApi.put).not.toHaveBeenCalled();
    expect(backupsRead()).toBe(false);
  });

  it("offers no retention step when editing a backup schedule", async () => {
    routeGet({ schedules: [schedule()] });
    routePost();
    renderTab(CAN_COUNT, server({ backup_retention: null }));

    await screen.findByText("nightly backup");
    fireEvent.click(screen.getByRole("button", { name: t("schedules.edit") }));
    expect(
      screen.getByRole("button", { name: t("schedules.dialog.save") }),
    ).toBeInTheDocument();
    expect(
      screen.queryByLabelText(t("backups.retention.modeLabel")),
    ).not.toBeInTheDocument();
    expect(backupsRead()).toBe(false);
  });

  it("asks to confirm the scheduled backups the policy deletes now", async () => {
    // Nine sized scheduled backups, one scheduled of unknown size, one manual
    // and one uploaded: keep-last 7 prunes two. The prune leaves the one of
    // unknown size and never deletes manual or uploaded backups.
    routeGet({
      schedules: [],
      backups: [
        ...scheduled(9),
        { id: "n1", source: "scheduled", size_bytes: null },
        { id: "m1", source: "manual" },
        { id: "u1", source: "uploaded" },
      ],
    });
    routePost({ create: schedule() });
    mockApi.put.mockResolvedValue({ keep_last: 7 });
    renderTab(CAN_COUNT, server({ backup_retention: null }));

    await openBackupCreate();
    expect(
      await screen.findByText(
        t("schedules.dialog.retentionPrune", { count: 2 }),
      ),
    ).toBeInTheDocument();
    expect(createButton()).toBeDisabled();

    fireEvent.click(pruneAck() as HTMLElement);
    expect(createButton()).toBeEnabled();
    await submitCreate();

    await waitFor(() => expect(mockApi.put).toHaveBeenCalledTimes(1));
    expect(JSON.parse(mockApi.put.mock.calls[0][1].body)).toEqual({
      keep_last: 7,
      only_if_unset: true,
    });
  });

  it("holds Create again when the acknowledgement is unticked", async () => {
    routeGet({ schedules: [], backups: scheduled(10) });
    routePost({ create: schedule() });
    renderTab(CAN_COUNT, server({ backup_retention: null }));

    await openBackupCreate();
    await screen.findByText(t("schedules.dialog.retentionPrune", { count: 3 }));
    fireEvent.click(pruneAck() as HTMLElement);
    expect(createButton()).toBeEnabled();

    fireEvent.click(pruneAck() as HTMLElement);
    expect(pruneAck()).not.toBeChecked();
    expect(createButton()).toBeDisabled();
  });

  it("describes the acknowledgement by the line that announces the count", async () => {
    routeGet({ schedules: [], backups: scheduled(10) });
    routePost({ create: schedule() });
    renderTab(CAN_COUNT, server({ backup_retention: null }));

    await openBackupCreate();
    const line = await screen.findByText(
      t("schedules.dialog.retentionPrune", { count: 3 }),
    );
    // A live region, so a count that arrives and unticks the box is heard.
    expect(line).toHaveAttribute("role", "status");
    expect(pruneAck()).toHaveAccessibleDescription(
      t("schedules.dialog.retentionPrune", { count: 3 }),
    );
  });

  it("keeps the live region through keep all, so the count is heard on coming back", async () => {
    routeGet({ schedules: [], backups: scheduled(10) });
    routePost({ create: schedule() });
    renderTab(CAN_COUNT, server({ backup_retention: null }));

    await openBackupCreate();
    const line = await screen.findByText(
      t("schedules.dialog.retentionPrune", { count: 3 }),
    );
    const mode = screen.getByLabelText(t("backups.retention.modeLabel"));
    fireEvent.change(mode, { target: { value: "none" } });
    expect(pruneLine()).toBe(line);
    expect(line).toBeEmptyDOMElement();

    // A region inserted with its text is not reliably read out; a text
    // change in one already there is.
    fireEvent.change(mode, { target: { value: "keepLast" } });
    expect(pruneLine()).toBe(line);
    expect(line).toHaveTextContent(
      t("schedules.dialog.retentionPrune", { count: 3 }),
    );
  });

  it("asks again when the number to keep changes", async () => {
    routeGet({ schedules: [], backups: scheduled(10) });
    routePost({ create: schedule() });
    renderTab(CAN_COUNT, server({ backup_retention: null }));

    await openBackupCreate();
    await screen.findByText(t("schedules.dialog.retentionPrune", { count: 3 }));
    fireEvent.click(pruneAck() as HTMLElement);
    expect(createButton()).toBeEnabled();

    fireEvent.change(
      screen.getByLabelText(t("backups.retention.keepLastLabel")),
      { target: { value: "5" } },
    );
    expect(
      screen.getByText(t("schedules.dialog.retentionPrune", { count: 5 })),
    ).toBeInTheDocument();
    expect(pruneAck()).not.toBeChecked();
    expect(createButton()).toBeDisabled();
  });

  it("asks again after a change while the backups cannot be counted", async () => {
    routeGet({ schedules: [] });
    routePost({ create: schedule() });
    renderTab(canFor(ALL_CODES), server({ backup_retention: null }));

    await openBackupCreate();
    fireEvent.click(pruneAck() as HTMLElement);
    expect(createButton()).toBeEnabled();

    // A new number to keep: the generic line is the same, the deletion is not.
    fireEvent.change(
      screen.getByLabelText(t("backups.retention.keepLastLabel")),
      { target: { value: "3" } },
    );
    expect(pruneAck()).not.toBeChecked();
    expect(createButton()).toBeDisabled();

    // Leaving keep-last N and coming back asks again too.
    fireEvent.click(pruneAck() as HTMLElement);
    const mode = screen.getByLabelText(t("backups.retention.modeLabel"));
    fireEvent.change(mode, { target: { value: "none" } });
    fireEvent.change(mode, { target: { value: "keepLast" } });
    expect(pruneAck()).not.toBeChecked();
    expect(createButton()).toBeDisabled();
  });

  it("asks again once the backups that were loading are counted", async () => {
    let answer: (list: object) => void = () => {};
    routeGet({ schedules: [] });
    const get = mockApi.get.getMockImplementation() as (
      path: string,
    ) => Promise<unknown>;
    mockApi.get.mockImplementation((path: string) =>
      path.endsWith("/backups")
        ? new Promise((resolve) => {
            answer = resolve;
          })
        : get(path),
    );
    routePost({ create: schedule() });
    renderTab(CAN_COUNT, server({ backup_retention: null }));

    await openBackupCreate();
    // Confirmed against the counting line while the list loads.
    expect(
      screen.getByText(t("schedules.dialog.retentionPruneCounting")),
    ).toBeInTheDocument();
    fireEvent.click(pruneAck() as HTMLElement);
    expect(createButton()).toBeEnabled();

    // The count arrives: that confirmation does not cover three deletions.
    await act(async () => answer({ backups: scheduled(10) }));
    expect(
      await screen.findByText(
        t("schedules.dialog.retentionPrune", { count: 3 }),
      ),
    ).toBeInTheDocument();
    expect(pruneAck()).not.toBeChecked();
    expect(createButton()).toBeDisabled();
  });

  it("needs no confirmation when the policy deletes nothing", async () => {
    // Exactly as many scheduled backups as keep-last 7 keeps.
    routeGet({ schedules: [], backups: scheduled(7) });
    routePost({ create: schedule() });
    mockApi.put.mockResolvedValue({ keep_last: 7 });
    renderTab(CAN_COUNT, server({ backup_retention: null }));

    await openBackupCreate();
    await waitFor(() =>
      expect(
        mockApi.get.mock.calls.some((call) =>
          (call[0] as string).endsWith("/backups"),
        ),
      ).toBe(true),
    );
    await waitFor(() => expect(pruneAck()).not.toBeInTheDocument());
    expect(
      screen.queryByText(t("schedules.dialog.retentionPruneUnknown")),
    ).not.toBeInTheDocument();
    expect(createButton()).toBeEnabled();
    await submitCreate();
    await waitFor(() => expect(mockApi.put).toHaveBeenCalledTimes(1));
  });

  it("needs no confirmation to keep all", async () => {
    routeGet({ schedules: [], backups: scheduled(10) });
    routePost({ create: schedule() });
    renderTab(CAN_COUNT, server({ backup_retention: null }));

    await openBackupCreate();
    await screen.findByText(t("schedules.dialog.retentionPrune", { count: 3 }));
    fireEvent.change(screen.getByLabelText(t("backups.retention.modeLabel")), {
      target: { value: "none" },
    });
    expect(pruneAck()).not.toBeInTheDocument();
    expect(createButton()).toBeEnabled();
  });

  it("asks to confirm when the backups cannot be counted", async () => {
    const unknown = () =>
      screen.queryByText(t("schedules.dialog.retentionPruneUnknown"));

    // Without backup:read the list cannot be read at all.
    routeGet({ schedules: [] });
    routePost({ create: schedule() });
    mockApi.put.mockResolvedValue({ keep_last: 7 });
    const noRead = renderTab(
      canFor(ALL_CODES),
      server({ backup_retention: null }),
    );
    await openBackupCreate();
    expect(unknown()).toBeInTheDocument();
    expect(createButton()).toBeDisabled();
    fireEvent.click(pruneAck() as HTMLElement);
    await submitCreate();
    await waitFor(() => expect(mockApi.put).toHaveBeenCalledTimes(1));
    expect(
      mockApi.get.mock.calls.some((call) =>
        (call[0] as string).endsWith("/backups"),
      ),
    ).toBe(false);
    noRead.unmount();

    // The list fails.
    mockApi.get.mockImplementation((path: string) =>
      path.endsWith("/backups")
        ? Promise.reject(new ApiError(503, { reason: "storage_unavailable" }))
        : Promise.resolve([]),
    );
    const failed = renderTab(CAN_COUNT, server({ backup_retention: null }));
    await openBackupCreate();
    await waitFor(() => expect(unknown()).toBeInTheDocument());
    expect(createButton()).toBeDisabled();
    failed.unmount();

    // The list has not answered yet: loading never reads as nothing to prune,
    // and says it is counting rather than that it could not count.
    mockApi.get.mockImplementation((path: string) =>
      path.endsWith("/backups") ? new Promise(() => {}) : Promise.resolve([]),
    );
    renderTab(CAN_COUNT, server({ backup_retention: null }));
    await openBackupCreate();
    expect(
      screen.getByText(t("schedules.dialog.retentionPruneCounting")),
    ).toBeInTheDocument();
    expect(unknown()).not.toBeInTheDocument();
    expect(createButton()).toBeDisabled();
  });

  it("stops counting when backup:read is revoked while the dialog is open", async () => {
    routeGet({ schedules: [], backups: scheduled(10) });
    routePost({ create: schedule() });
    const view = renderTab(CAN_COUNT, server({ backup_retention: null }));

    await openBackupCreate();
    await screen.findByText(t("schedules.dialog.retentionPrune", { count: 3 }));
    fireEvent.click(pruneAck() as HTMLElement);
    expect(createButton()).toBeEnabled();

    // The capabilities refetch without backup:read: the list read under it
    // is no longer counted, and the tick given for three deletions does not
    // cover a count that is unknown.
    view.rerenderCan(canFor(ALL_CODES));
    expect(
      screen.getByText(t("schedules.dialog.retentionPruneUnknown")),
    ).toBeInTheDocument();
    expect(
      screen.queryByText(t("schedules.dialog.retentionPrune", { count: 3 })),
    ).not.toBeInTheDocument();
    expect(pruneAck()).not.toBeChecked();
    expect(createButton()).toBeDisabled();

    // Granted again, the count comes back to three. The tick was dropped
    // when the count went unknown, so it asks again.
    view.rerenderCan(CAN_COUNT);
    await screen.findByText(t("schedules.dialog.retentionPrune", { count: 3 }));
    expect(pruneAck()).not.toBeChecked();
  });

  it("stops saying it is counting when backup:read is revoked during the read", async () => {
    routeGet({ schedules: [] });
    const get = mockApi.get.getMockImplementation() as (
      path: string,
    ) => Promise<unknown>;
    mockApi.get.mockImplementation((path: string) =>
      path.endsWith("/backups") ? new Promise(() => {}) : get(path),
    );
    routePost({ create: schedule() });
    const view = renderTab(CAN_COUNT, server({ backup_retention: null }));

    await openBackupCreate();
    expect(
      screen.getByText(t("schedules.dialog.retentionPruneCounting")),
    ).toBeInTheDocument();

    // The read still in flight is not counted, whatever it answers.
    view.rerenderCan(canFor(ALL_CODES));
    expect(
      screen.getByText(t("schedules.dialog.retentionPruneUnknown")),
    ).toBeInTheDocument();
    expect(
      screen.queryByText(t("schedules.dialog.retentionPruneCounting")),
    ).not.toBeInTheDocument();
    expect(createButton()).toBeDisabled();
  });

  describe("with a backups list cached by the Backups tab", () => {
    // The dialog shares the Backups tab's list cache; a visit there leaves
    // a list that may be out of date by the time the dialog opens.
    function renderCached(cached: object[]) {
      const queryClient = testQueryClient();
      queryClient.setQueryData(["backups", CID, SID], { backups: cached });
      renderTab(CAN_COUNT, server({ backup_retention: null }), queryClient);
    }

    // The dialog's own read of the backups list, answered by the test.
    function holdBackupsRead() {
      const read: {
        answer: (list: object) => void;
        fail: (error: unknown) => void;
      } = { answer: () => {}, fail: () => {} };
      routeGet({ schedules: [] });
      const get = mockApi.get.getMockImplementation() as (
        path: string,
      ) => Promise<unknown>;
      mockApi.get.mockImplementation((path: string) =>
        path.endsWith("/backups")
          ? new Promise((resolve, reject) => {
              read.answer = resolve;
              read.fail = reject;
            })
          : get(path),
      );
      routePost({ create: schedule() });
      return read;
    }

    it("does not count the cached list while it is read again", async () => {
      // Seven cached would prune nothing; the fresh read has not answered.
      holdBackupsRead();
      renderCached(scheduled(7));

      await openBackupCreate();
      expect(
        screen.getByText(t("schedules.dialog.retentionPruneCounting")),
      ).toBeInTheDocument();
      expect(pruneAck()).not.toBeChecked();
      expect(createButton()).toBeDisabled();
    });

    it("does not count the cached list when reading it again fails", async () => {
      // Ten cached would read as three deletions, stated as a fact.
      const read = holdBackupsRead();
      renderCached(scheduled(10));

      await openBackupCreate();
      await act(async () =>
        read.fail(new ApiError(503, { reason: "storage_unavailable" })),
      );
      expect(
        await screen.findByText(t("schedules.dialog.retentionPruneUnknown")),
      ).toBeInTheDocument();
      expect(
        screen.queryByText(t("schedules.dialog.retentionPrune", { count: 3 })),
      ).not.toBeInTheDocument();
      expect(createButton()).toBeDisabled();
    });

    it("counts the list read again, and asks again for what it deletes", async () => {
      const read = holdBackupsRead();
      renderCached(scheduled(7));

      await openBackupCreate();
      fireEvent.click(pruneAck() as HTMLElement);
      expect(createButton()).toBeEnabled();

      // The fresh read finds three more than the cache held.
      await act(async () => read.answer({ backups: scheduled(10) }));
      expect(
        await screen.findByText(
          t("schedules.dialog.retentionPrune", { count: 3 }),
        ),
      ).toBeInTheDocument();
      expect(pruneAck()).not.toBeChecked();
      expect(createButton()).toBeDisabled();
    });
  });

  describe("with the backups list read again while the dialog is open", () => {
    // Each read of the backups list answers what `reply` returns at the
    // time, so a test changes it between reads.
    let reply: () => Promise<unknown>;
    const answer = (count: number) => () =>
      Promise.resolve({ backups: scheduled(count) });

    // Renders the tab and returns a refetch of the backups list, as a
    // return to the browser tab makes.
    function renderReadAgain() {
      routeGet({ schedules: [] });
      const get = mockApi.get.getMockImplementation() as (
        path: string,
      ) => Promise<unknown>;
      mockApi.get.mockImplementation((path: string) =>
        path.endsWith("/backups") ? reply() : get(path),
      );
      routePost({ create: schedule() });
      const queryClient = testQueryClient();
      renderTab(CAN_COUNT, server({ backup_retention: null }), queryClient);
      return () =>
        act(() =>
          queryClient.refetchQueries({ queryKey: ["backups", CID, SID] }),
        );
    }

    it("asks again when a count comes back to the one confirmed", async () => {
      reply = answer(10);
      const readAgain = renderReadAgain();

      await openBackupCreate();
      await screen.findByText(
        t("schedules.dialog.retentionPrune", { count: 3 }),
      );
      fireEvent.click(pruneAck() as HTMLElement);
      expect(createButton()).toBeEnabled();

      // Twelve: five deletions, which the tick for three does not cover.
      reply = answer(12);
      await readAgain();
      expect(
        await screen.findByText(
          t("schedules.dialog.retentionPrune", { count: 5 }),
        ),
      ).toBeInTheDocument();
      expect(pruneAck()).not.toBeChecked();

      // Ten again: the dialog asked again and got no answer, so the box
      // stays unticked.
      reply = answer(10);
      await readAgain();
      expect(
        await screen.findByText(
          t("schedules.dialog.retentionPrune", { count: 3 }),
        ),
      ).toBeInTheDocument();
      expect(pruneAck()).not.toBeChecked();
      expect(createButton()).toBeDisabled();
    });

    it("asks again when a count that unticked the box turns unknown", async () => {
      let release: (list: object) => void = () => {};
      reply = () =>
        new Promise((resolve) => {
          release = resolve;
        });
      const readAgain = renderReadAgain();

      // Ticked against the counting line; the count of three unticks it.
      await openBackupCreate();
      fireEvent.click(pruneAck() as HTMLElement);
      await act(async () => release({ backups: scheduled(10) }));
      expect(
        await screen.findByText(
          t("schedules.dialog.retentionPrune", { count: 3 }),
        ),
      ).toBeInTheDocument();
      expect(pruneAck()).not.toBeChecked();

      // The next read fails: the count is unknown as when the box was
      // ticked, but the tick was taken back by the count in between.
      reply = () =>
        Promise.reject(new ApiError(503, { reason: "storage_unavailable" }));
      await readAgain();
      expect(
        await screen.findByText(t("schedules.dialog.retentionPruneUnknown")),
      ).toBeInTheDocument();
      expect(pruneAck()).not.toBeChecked();
      expect(createButton()).toBeDisabled();
    });

    it("announces in one live region each line the reads lead to", async () => {
      let release: (list: object) => void = () => {};
      reply = () =>
        new Promise((resolve) => {
          release = resolve;
        });
      const readAgain = renderReadAgain();

      await openBackupCreate();
      const line = pruneLine();
      expect(line).toHaveTextContent(
        t("schedules.dialog.retentionPruneCounting"),
      );

      // Seven: nothing to prune and nothing to say, but the region stays.
      await act(async () => release({ backups: scheduled(7) }));
      await waitFor(() => expect(pruneAck()).not.toBeInTheDocument());
      expect(pruneLine()).toBe(line);
      expect(line).toBeEmptyDOMElement();

      // A refetch finds ten: Create is held again, and the same region says
      // why.
      reply = answer(10);
      await readAgain();
      await screen.findByText(
        t("schedules.dialog.retentionPrune", { count: 3 }),
      );
      expect(pruneLine()).toBe(line);
      expect(createButton()).toBeDisabled();
    });
  });

  it("leaves a policy that was set after the dialog read the server", async () => {
    // Another session set a policy; the cached server still reads none. The PUT
    // sets the policy only while none is set, so it is refused.
    routeGet({ schedules: [] });
    routePost({ create: schedule() });
    mockApi.put.mockRejectedValue(
      new ApiError(409, { reason: "retention_already_set" }),
    );
    const invalidate = vi.spyOn(QueryClient.prototype, "invalidateQueries");
    renderTab(CAN_COUNT, server({ backup_retention: null }));

    await openBackupCreate();
    await submitCreate();

    // The number chosen is not set, and the toast says why.
    expect(
      await screen.findByText(t("schedules.createdRetentionKept")),
    ).toBeInTheDocument();
    expect(screen.queryByText(t("schedules.created"))).not.toBeInTheDocument();
    expect(createCalls().length).toBe(1);
    expect(mockApi.put).toHaveBeenCalledTimes(1);
    expect(JSON.parse(mockApi.put.mock.calls[0][1].body)).toEqual({
      keep_last: 7,
      only_if_unset: true,
    });
    expect(mockApi.delete).not.toHaveBeenCalled();
    expect(
      screen.queryByText(t("schedules.error.retentionNotSet")),
    ).not.toBeInTheDocument();
    // The server is read again, so the warning reflects the policy found.
    expect(
      invalidate.mock.calls.map(([filters]) => filters?.queryKey),
    ).toContainEqual(["server", CID, SID]);
    invalidate.mockRestore();
  });

  it("refreshes the server list, backups list and statistics after the policy prunes", async () => {
    routeGet({ schedules: [] });
    routePost({ create: schedule() });
    mockApi.put.mockResolvedValue({ keep_last: 7 });
    const invalidate = vi.spyOn(QueryClient.prototype, "invalidateQueries");
    renderTab(CAN_COUNT, server({ backup_retention: null }));

    await openBackupCreate();
    await submitCreate();

    expect(await screen.findByText(t("schedules.created"))).toBeInTheDocument();
    const keys = invalidate.mock.calls.map(([filters]) => filters?.queryKey);
    expect(keys).toContainEqual(["communities", CID, "servers"]);
    expect(keys).toContainEqual(["backups", CID, SID]);
    expect(keys).toContainEqual(["backups", CID, SID, "statistics"]);
    invalidate.mockRestore();
  });

  it("refetches the capabilities when the retention write is refused", async () => {
    routeGet({ schedules: [] });
    routePost({ create: schedule() });
    mockApi.put.mockRejectedValue(
      new ApiError(403, { permission: "backup:schedule" }),
    );
    const invalidate = vi.spyOn(QueryClient.prototype, "invalidateQueries");
    renderTab(CAN_COUNT, server({ backup_retention: null }));

    await openBackupCreate();
    await submitCreate();

    expect(
      await screen.findByText(
        t("permissions.deniedNamed", { permission: "backup:schedule" }),
      ),
    ).toBeInTheDocument();
    // The schedule exists, so the retention failure is still reported.
    expect(
      screen.getByText(t("schedules.error.retentionNotSet")),
    ).toBeInTheDocument();
    expect(
      invalidate.mock.calls.map(([filters]) => filters?.queryKey),
    ).toContainEqual(["capabilities", CID]);
    invalidate.mockRestore();
  });

  it("explains what the chosen retention does", async () => {
    routeGet({ schedules: [] });
    routePost();
    renderTab(CAN_COUNT, server({ backup_retention: null }));

    await openBackupCreate();
    // Keep-last N prunes, so the Backups tab's Damaged and unknown-size line
    // shows under its hint; keep all prunes nothing and shows neither.
    const line = t("backups.retention.damagedAndUnknownHint");
    expect(
      screen.getByText(t("schedules.dialog.retentionKeepLastHint")),
    ).toBeInTheDocument();
    expect(screen.getByText(line)).toBeInTheDocument();
    expect(
      screen.queryByText(t("schedules.dialog.retentionKeepAllHint")),
    ).not.toBeInTheDocument();

    fireEvent.change(screen.getByLabelText(t("backups.retention.modeLabel")), {
      target: { value: "none" },
    });
    expect(
      screen.getByText(t("schedules.dialog.retentionKeepAllHint")),
    ).toBeInTheDocument();
    expect(
      screen.queryByText(t("schedules.dialog.retentionKeepLastHint")),
    ).not.toBeInTheDocument();
    expect(screen.queryByText(line)).not.toBeInTheDocument();
  });
});

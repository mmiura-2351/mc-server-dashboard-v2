import {
  useIsMutating,
  useMutation,
  useQuery,
  useQueryClient,
} from "@tanstack/react-query";
import {
  type KeyboardEvent,
  memo,
  type ReactNode,
  type RefObject,
  useEffect,
  useId,
  useLayoutEffect,
  useRef,
  useState,
} from "react";
import { Link, useNavigate, useParams } from "react-router";
import { ApiError, api } from "../api/client.ts";
import { saveUrlAs } from "../api/download.ts";
import {
  MAX_CONSOLE_LINE_BYTES,
  MAX_NAME_LENGTH,
  nameFits,
  utf8ByteLength,
} from "../api/limits.ts";
import { apiPath } from "../api/path.ts";
import type { components } from "../api/schema";
import { ActionButton } from "../components/ActionControl.tsx";
import { ConfirmDialog } from "../components/ConfirmDialog.tsx";
import { FieldError, fieldErrorProps } from "../components/FieldError.tsx";
import { isComposing } from "../components/isComposing.ts";
import { Modal, topmostDialog } from "../components/Modal.tsx";
import { MotdEditor } from "../components/MotdEditor.tsx";
import { CommunityPageTitle, PageTitle } from "../components/PageTitle.tsx";
import { useToast } from "../components/Toast.tsx";
import { useServerToast } from "../components/useServerToast.ts";
import { shortId } from "../format.ts";
import { type TranslationKey, t } from "../i18n/index.ts";
import { MOTD_KEY } from "../motd.ts";
import { type Can, useCan } from "../permissions/useCan.ts";
import { useOnForbidden } from "../permissions/useOnForbidden.ts";
import { classifyQueryResult } from "../queryState.ts";
import { dashboardPath } from "../routes.ts";
import { ForgeInstallLog } from "./ForgeInstallLog.tsx";
import {
  exportErrorMessage,
  isEulaNotAccepted,
  lifecycleErrorMessage,
  releaseErrorMessage,
} from "./lifecycleErrors.ts";
import { stripMinecraftCodes } from "./mcFormat.ts";
import { stamp, stampedQueryFn, writeMutationResponse } from "./restReads.ts";
import { ServerAddressBadges } from "./ServerAddressBadges.tsx";
import { ServerBackupsTab } from "./ServerBackupsTab.tsx";
import { ServerFilesTab } from "./ServerFilesTab.tsx";
import { ServerPlayersTab } from "./ServerPlayersTab.tsx";
import { ServerPluginsTab } from "./ServerPluginsTab.tsx";
import { ServerResourcePackSection } from "./ServerResourcePackSection.tsx";
import { ServerSchedulesTab } from "./ServerSchedulesTab.tsx";
import { ServerWorkerSection } from "./ServerWorkerSection.tsx";
import { consoleCommandErrorPresentation } from "./serverConsoleErrorPresentation.ts";
import { serverKey } from "./serverKey.ts";
import { serverSettingsErrorPresentation } from "./serverSettingsErrorPresentation.ts";
import {
  actionApplies,
  atRest,
  atRestWriteRefusal,
  converging,
  crashNotRestarted,
  finalSnapshotRefusal,
  heldNoticeKey,
  normalizeState,
  releaseWithoutSnapshotApplies,
  serverAssignedKey,
  startRefusal,
  statePill,
} from "./serverState.ts";
import { isModLoader } from "./serverType.ts";
import { handleTabKeyDown, panelId, tabId, useTabHash } from "./urlState.ts";
import { serversKey } from "./useCommunityEvents.ts";
import { useGone } from "./useGone.ts";
import { useLifecycleMutation } from "./useLifecycleMutation.ts";
import { useMountedRef } from "./useMountedRef.ts";
import {
  type LogEntry,
  type MetricsSample,
  type ServerEventsState,
  TAIL_LINES,
  useLogs,
  useServerEvents,
} from "./useServerEvents.ts";

type ServerResponse = components["schemas"]["ServerResponse"];

export { serverKey };

const TABS = [
  "overview",
  "console",
  "files",
  "backups",
  "schedules",
  "plugins",
  "players",
  "settings",
] as const;
type Tab = (typeof TABS)[number];

const TAB_LABEL: Record<Tab, TranslationKey> = {
  overview: "serverDetail.tab.overview",
  console: "serverDetail.tab.console",
  files: "serverDetail.tab.files",
  backups: "serverDetail.tab.backups",
  schedules: "serverDetail.tab.schedules",
  plugins: "serverDetail.tab.plugins",
  players: "serverDetail.tab.players",
  settings: "serverDetail.tab.settings",
};

/** Server types that do not support plugins/mods (no backend support). */
const PLUGIN_UNSUPPORTED_TYPES = new Set(["vanilla"]);

/** The loader-aware label key for the content tab (Mods vs Plugins). */
function pluginTabLabelKey(serverType: string): TranslationKey {
  return isModLoader(serverType)
    ? "serverDetail.tab.mods"
    : "serverDetail.tab.plugins";
}

/** The label key of the tab `name` on a server of the type `serverType`. */
function tabLabelKey(name: Tab, serverType: string): TranslationKey {
  return name === "plugins" ? pluginTabLabelKey(serverType) : TAB_LABEL[name];
}

/**
 * The mutation body behind both Export buttons (the actions bar and the
 * settings danger zone).
 *
 * An export zip carries the whole working set, so it must never be buffered
 * into a Blob just to attach the Bearer header: mint a short-lived
 * self-authenticating URL and hand it to the browser, which streams it to disk.
 * The grant lives 30 s by default, so minting and clicking are one step, never
 * minted on render or cached. The `download` attribute names the file without
 * waiting for the response's `Content-Disposition`, which gives the same name.
 */
function exportViaGrant(communityId: string, server: ServerResponse) {
  return async () => {
    const grant = await api.post(
      apiPath(
        "/api/communities/{community_id}/servers/{server_id}/export/download-grant",
        { community_id: communityId, server_id: server.id },
      ),
    );
    saveUrlAs(grant.download_url, `${server.name}.zip`);
  };
}

/**
 * The shared wrapper for every server-detail tab panel.
 *
 * `tabIndex={0}` puts the panel itself in the tab sequence: some panels have no
 * focusable descendant in plausible states (a read-only user on an empty
 * backups/schedules/plugins list), so without it activating a tab strands the
 * keyboard user. The WAI-ARIA APG tabs pattern recommends it for every panel of
 * a set once one panel opens on non-focusable content, so the console panel,
 * which opens on a focusable element, has it too.
 */
function TabPanel({ name, children }: { name: Tab; children: ReactNode }) {
  return (
    <div
      role="tabpanel"
      id={panelId("sd", name)}
      aria-labelledby={tabId("sd", name)}
      // biome-ignore lint/a11y/noNoninteractiveTabindex: a focusable tabpanel is the APG tabs pattern itself; the rule has no role exception (eslint-jsx-a11y exempts role="tabpanel" by default).
      tabIndex={0}
    >
      {children}
    </div>
  );
}

/** The key of a server's delete, which the page watches while it is out. */
function deleteKey(communityId: string, serverId: string) {
  return ["servers", "delete", communityId, serverId];
}

export function ServerDetailPage() {
  const { cid, sid } = useParams();
  if (cid === undefined || sid === undefined) {
    return null;
  }
  // Keyed by the server, so every tab's state belongs to one server: a direct
  // jump to another cached server (a history jump) starts from that server, and
  // a save still in flight answers into the server it was sent for.
  return <Loaded key={`${cid}/${sid}`} communityId={cid} serverId={sid} />;
}

function Loaded({
  communityId,
  serverId,
}: {
  communityId: string;
  serverId: string;
}) {
  const can = useCan();
  // The header's incomplete-creation notice, which Start and both Exports name
  // as their reason.
  const creationNoticeId = useId();
  // Active tab lives in the URL hash so Back walks the tab history; #overview
  // is the default and keeps a clean URL.
  const [tab, setTab] = useTabHash(TABS);
  const pageMounted = useMountedRef();
  // One WS per open detail page, shared by all tabs (WEBUI_SPEC.md 7.2).
  const events = useServerEvents(communityId, serverId);
  const query = useQuery({
    queryKey: serverKey(communityId, serverId),
    // Stamped so live status frames are ordered against each REST attempt.
    queryFn: stampedQueryFn(({ signal }) =>
      api.get(
        apiPath("/api/communities/{community_id}/servers/{server_id}", {
          community_id: communityId,
          server_id: serverId,
        }),
        { signal },
      ),
    ),
  });

  const deleting =
    useIsMutating({ mutationKey: deleteKey(communityId, serverId) }) > 0;
  // A deleted server, or one of a community the user is no longer in. A read
  // during a delete from this page may find the server gone first: the page then
  // stays as it is until the delete leaves it.
  const notFound = useGone(serverKey(communityId, serverId), {
    unless: deleting,
  });

  const queryState = classifyQueryResult(query);

  if (notFound) {
    return (
      <div className="empty">
        <PageTitle page={t("serverDetail.notFound.title")} />
        <div className="big">{t("serverDetail.notFound.title")}</div>
        <p className="sub">{t("serverDetail.notFound.body")}</p>
      </div>
    );
  }
  if (queryState.kind === "pending") {
    return (
      <>
        <CommunityPageTitle communityId={communityId} />
        <p className="sub">{t("serverDetail.loading")}</p>
      </>
    );
  }
  // As on the dashboard: a refresh does not help a member without
  // `server:read`.
  if (query.error instanceof ApiError && query.error.status === 403) {
    return (
      <>
        <CommunityPageTitle communityId={communityId} />
        <p className="sub">{t("serverDetail.noRead")}</p>
      </>
    );
  }
  // Any other error only when there is nothing to show: a failed refetch keeps
  // `data`, so the cached page keeps rendering, and the degraded pill already
  // says that live updates are down.
  if (queryState.kind === "error") {
    return (
      <>
        <CommunityPageTitle communityId={communityId} />
        <p className="field-error">{t("serverDetail.loadError")}</p>
      </>
    );
  }

  const server = queryState.data;
  const hidePlugins = PLUGIN_UNSUPPORTED_TYPES.has(server.server_type);
  const visibleTabs = hidePlugins
    ? TABS.filter((name) => name !== "plugins")
    : TABS;
  return (
    <>
      <CommunityPageTitle
        communityId={communityId}
        page={server.name}
        tab={
          tab === TABS[0] ? undefined : t(tabLabelKey(tab, server.server_type))
        }
      />
      <Header
        server={server}
        communityId={communityId}
        can={can}
        degraded={events.degraded}
        statusDetail={events.statusDetail}
        onOpenConsole={() => setTab("console")}
        creationNoticeId={creationNoticeId}
      />
      <div className="tabs" role="tablist">
        {visibleTabs.map((name) => (
          <button
            key={name}
            id={tabId("sd", name)}
            type="button"
            role="tab"
            aria-selected={tab === name}
            aria-controls={panelId("sd", name)}
            tabIndex={tab === name ? 0 : -1}
            className={`tab${tab === name ? " active" : ""}`}
            onClick={() => setTab(name)}
            onKeyDown={(e) =>
              handleTabKeyDown(e, visibleTabs, tab, setTab, "sd")
            }
          >
            {t(tabLabelKey(name, server.server_type))}
          </button>
        ))}
      </div>
      {tab === "overview" && (
        <TabPanel name="overview">
          <Overview
            server={server}
            events={events}
            onOpenConsole={() => setTab("console")}
          />
        </TabPanel>
      )}
      {tab === "console" && (
        <TabPanel name="console">
          <Console
            server={server}
            communityId={communityId}
            can={can}
            events={events}
          />
        </TabPanel>
      )}
      {tab === "files" && (
        <TabPanel name="files">
          <ServerFilesTab server={server} communityId={communityId} can={can} />
        </TabPanel>
      )}
      {tab === "backups" && (
        <TabPanel name="backups">
          <ServerBackupsTab
            server={server}
            communityId={communityId}
            can={can}
          />
        </TabPanel>
      )}
      {tab === "schedules" && (
        <TabPanel name="schedules">
          <ServerSchedulesTab
            server={server}
            communityId={communityId}
            can={can}
          />
        </TabPanel>
      )}
      {tab === "plugins" && (
        <TabPanel name="plugins">
          <ServerPluginsTab
            server={server}
            communityId={communityId}
            can={can}
          />
        </TabPanel>
      )}
      {tab === "players" && (
        <TabPanel name="players">
          <ServerPlayersTab
            communityId={communityId}
            serverId={server.id}
            can={can}
          />
        </TabPanel>
      )}
      {tab === "settings" && (
        <TabPanel name="settings">
          <Settings
            server={server}
            communityId={communityId}
            can={can}
            creationNoticeId={creationNoticeId}
            pageMounted={pageMounted}
          />
        </TabPanel>
      )}
    </>
  );
}

/**
 * The crash reasons the API reports for a crash of the supervised Forge install
 * (CONTROL_PLANE.md Section 6), whose output is in the install log. No reason,
 * or an unknown one, is an unclassified crash.
 */
const FORGE_INSTALL_CRASH_REASONS: ReadonlySet<string> = new Set([
  "forge_install_failed",
  "forge_install_out_of_memory",
  "forge_install_java_incompatible",
]);

/**
 * The loader an install crash's explanation and install log name. A NeoForge
 * install crashes under the same `forge_install_*` reasons as a Forge one, so
 * the reason alone does not say which installer ran.
 */
function installLoader(serverType: string): string {
  return serverType === "neoforge" ? "NeoForge" : "Forge";
}

/**
 * The reasons specific enough to say what the operator should do: a lead, then
 * the list items under it.
 */
const CRASH_REASON_MESSAGE = {
  forge_install_out_of_memory: {
    lead: "serverDetail.crashReason.forgeInstallOutOfMemory",
    items: [],
  },
  forge_install_java_incompatible: {
    lead: "serverDetail.crashReason.forgeInstallJavaIncompatible.lead",
    items: [
      "serverDetail.crashReason.forgeInstallJavaIncompatible.askAdmin",
      "serverDetail.crashReason.forgeInstallJavaIncompatible.recreate",
    ],
  },
  // Crashes of the server process itself.
  java_incompatible: {
    lead: "serverDetail.crashReason.javaIncompatible.lead",
    items: [
      "serverDetail.crashReason.javaIncompatible.askAdmin",
      "serverDetail.crashReason.javaIncompatible.version",
    ],
  },
  out_of_memory: { lead: "serverDetail.crashReason.outOfMemory", items: [] },
} as const satisfies Record<
  string,
  { lead: TranslationKey; items: readonly TranslationKey[] }
>;
type SpecificCrashReason = keyof typeof CRASH_REASON_MESSAGE;

/** The reasons of a failed final snapshot worded for the operator. */
const SNAPSHOT_FAILURE_REASON = {
  transfer_failed: "serverDetail.snapshotFailed.reason.transferFailed",
  not_connected: "serverDetail.snapshotFailed.reason.notConnected",
  not_sent: "serverDetail.snapshotFailed.reason.notSent",
} as const satisfies Record<string, TranslationKey>;

/**
 * The rest of a header notice, behind a disclosure that is closed at first, so
 * the notice shows its lead and what to do. A native disclosure, so the
 * keyboard opens it too.
 */
function NoticeDetails({ items }: { items: readonly string[] }) {
  return (
    <details className="notice-details">
      <summary>{t("common.details")}</summary>
      <ul className="notice-items">
        {items.map((item) => (
          <li key={item}>{item}</li>
        ))}
      </ul>
    </details>
  );
}

/** The words of a failed final snapshot's reason: any other status as it is. */
function snapshotFailureReason(reason: string): string {
  return reason in SNAPSHOT_FAILURE_REASON
    ? t(SNAPSHOT_FAILURE_REASON[reason as keyof typeof SNAPSHOT_FAILURE_REASON])
    : t("serverDetail.snapshotFailed.reason.other", { status: reason });
}

function Header({
  server,
  communityId,
  can,
  degraded,
  statusDetail,
  onOpenConsole,
  creationNoticeId,
}: {
  server: ServerResponse;
  communityId: string;
  can: Can;
  degraded: boolean;
  statusDetail: string;
  onOpenConsole: () => void;
  creationNoticeId: string;
}) {
  const state = normalizeState(server.observed_state);
  // The last crash is stored with the observed state and live frames patch it
  // into the server, so a reload explains it too.
  const crashDetail = server.crash_detail ?? "";
  const crashReason = server.crash_reason ?? "";
  const crashMessage =
    crashReason in CRASH_REASON_MESSAGE
      ? CRASH_REASON_MESSAGE[crashReason as SpecificCrashReason]
      : null;
  const loader = installLoader(server.server_type);
  // A crash under a running intent that the reconciler leaves crashed, as the
  // next attempt fails the same way. The API decides it, by the reconciler's
  // own rule: until an intent commit or an edit of the server comes after the
  // crash.
  const notRestarted = crashNotRestarted(
    state,
    server.desired_state,
    server.crash_not_restarted,
  );
  const pill = statePill(state);
  // Show an applying hint until the server converges on the intent, which a
  // stopped intent does at rest once its Worker is released (WEBUI_SPEC.md
  // 6.4). A crash the reconciler does not restart is not converging.
  const drifting =
    !notRestarted &&
    converging(state, server.desired_state, server.assigned_worker_id !== null);
  // The stop's Worker refused the final snapshot and holds the server until a
  // retry succeeds: say why, to every reader, in place of the release wait
  // Start would show.
  const refusal = finalSnapshotRefusal(server.final_snapshot_refusal);
  const heldNoticeId = useId();
  // The stop is still held, and its final snapshot keeps meeting the end of the
  // host's session: the save-failed notice says so instead.
  const sessionEnded = server.final_snapshot_failure === "session_ended";
  const failedWorker = shortId(server.final_snapshot_failed_worker_id ?? "");
  // A refusal recorded beside the session ends, before or after them, keeps the
  // server held when another stop finds its host away, which the session-end
  // notice gives as a way out. So the refusal's notice and its release stand
  // alone.
  const refusalAlone = sessionEnded && refusal !== null;
  // The data plane refused the last snapshot publish because the host's world
  // lost region files the saved copy has. A reason this client does not word
  // shows nothing.
  const incomplete =
    server.working_set_condition?.reason === "working_set_incomplete"
      ? server.working_set_condition
      : null;
  // A host holds the server's world damaged: no start is sent until a platform
  // administrator has recovered the world and cleared the hold. Its notice
  // stands in for the corrupt one below, whose recovery it is.
  const tornWorker = server.working_set_torn_worker_id ?? null;
  // The last snapshot was refused because the host's world has damaged region
  // files.
  const corrupt =
    tornWorker === null &&
    server.working_set_condition?.reason === "working_set_corrupt";

  return (
    <div className="page-head detail-head">
      <div className="detail-head-main">
        <div className="breadcrumbs">
          <Link to={dashboardPath(communityId)}>
            {t("serverDetail.breadcrumb")}
          </Link>{" "}
          / {server.name}
        </div>
        <div className="detail-title">
          <h1 className="detail-name">{server.name}</h1>
          <span
            className={`pill ${pill.className}${pill.blink ? " blink" : ""}`}
          >
            {t(pill.labelKey)}
          </span>
          {drifting && (
            <span className="pill settling blink" role="status">
              {t("serverDetail.converging")}
            </span>
          )}
          {degraded && (
            <span className="pill live-degraded" role="status">
              {t("dashboard.liveDegraded")}
            </span>
          )}
        </div>
        {state === "crashed" && (
          <div className="crash-detail">
            {crashDetail.length > 0 && (
              <div>
                <span className="crash-detail-label">
                  {t("serverDetail.crashDetail")}
                </span>{" "}
                {crashDetail}
              </div>
            )}
            {crashMessage !== null && (
              <div>
                {t(crashMessage.lead, { loader })}
                {crashMessage.items.length > 0 && (
                  <ul className="notice-items">
                    {crashMessage.items.map((key) => (
                      <li key={key}>{t(key, { loader })}</li>
                    ))}
                  </ul>
                )}
              </div>
            )}
            <div>
              {/* Under a running intent the API refuses a start, a restart
                  finds no live instance, and the reconciler restarts the server
                  itself, unless the crash recurs on every attempt. */}
              {t(
                server.desired_state !== "running"
                  ? "serverDetail.crashBanner.guidance"
                  : notRestarted
                    ? "serverDetail.crashBanner.noAutoRestart"
                    : "serverDetail.crashBanner.autoRestart",
              )}{" "}
              <button type="button" className="link" onClick={onOpenConsole}>
                {t("serverDetail.crashBanner.viewConsole")}
              </button>
            </div>
            {FORGE_INSTALL_CRASH_REASONS.has(crashReason) &&
              can("file:read", { serverId: server.id }) && (
                <ForgeInstallLog
                  communityId={communityId}
                  serverId={server.id}
                  loader={loader}
                  refusal={atRestWriteRefusal(
                    state,
                    normalizeState(server.desired_state),
                    server.assigned_worker_id !== null,
                  )}
                />
              )}
          </div>
        )}
        {state === "unknown" && statusDetail.length > 0 && (
          <div className="crash-detail">
            <span className="crash-detail-label">
              {t("serverDetail.crashDetail")}
            </span>{" "}
            {statusDetail}
          </div>
        )}
        {/* The refusal alone shows the notice: the API clears it only together
            with the assignment, and every release frame, snapshot and read
            carries both, so it never shows on a released server. Not a live
            region, like Start's held note it stands in for; the converging pill
            beside it is one. */}
        {refusal !== null && (
          <div className="held-notice" id={heldNoticeId}>
            {t(heldNoticeKey(refusal))}
          </div>
        )}
        {/* The last stop was released without its final snapshot, or, with
            session_ended, is still held because its final snapshot keeps
            meeting the end of the host's session. The API clears it on the next
            published snapshot or run, or with the hold, so there is nothing to
            dismiss. */}
        {server.final_snapshot_failure && !refusalAlone && (
          <div
            className="snapshot-failed-notice"
            title={server.final_snapshot_failed_worker_id ?? undefined}
          >
            <div className="snapshot-failed-notice-title">
              {t(
                sessionEnded
                  ? "serverDetail.snapshotFailed.sessionEnded.title"
                  : "serverDetail.snapshotFailed.title",
              )}
            </div>
            {sessionEnded ? (
              <>
                <div>
                  {t("serverDetail.snapshotFailed.sessionEnded.body.lead", {
                    worker: failedWorker,
                  })}
                </div>
                <div>
                  {t("serverDetail.snapshotFailed.sessionEnded.body.action", {
                    worker: failedWorker,
                  })}
                </div>
                {/* With the host away, the stop the line above offers releases
                    the server without the save, so that stays in view too. */}
                <div>
                  {t(
                    "serverDetail.snapshotFailed.sessionEnded.body.offlineStop",
                  )}
                </div>
                <NoticeDetails
                  items={[
                    t("serverDetail.snapshotFailed.sessionEnded.body.files", {
                      worker: failedWorker,
                    }),
                    t(
                      "serverDetail.snapshotFailed.sessionEnded.body.offlineWait",
                    ),
                    t("serverDetail.snapshotFailed.sessionEnded.body.clears"),
                  ]}
                />
              </>
            ) : (
              <>
                <div>
                  {t("serverDetail.snapshotFailed.body.lead", {
                    reason: snapshotFailureReason(
                      server.final_snapshot_failure,
                    ),
                  })}
                </div>
                <div>
                  {t("serverDetail.snapshotFailed.body.files", {
                    worker: failedWorker,
                  })}
                </div>
                {/* What loses the changes stays in view: only the rare path
                    and when the notice clears wait behind Details. */}
                <ul className="notice-items">
                  <li>{t("serverDetail.snapshotFailed.body.otherHost")}</li>
                  <li>{t("serverDetail.unsavedChanges.sameHost")}</li>
                </ul>
                <NoticeDetails
                  items={[
                    t("serverDetail.unsavedChanges.damagedFiles"),
                    t("serverDetail.snapshotFailed.body.clears"),
                  ]}
                />
              </>
            )}
          </div>
        )}
        {/* Every snapshot is refused until the operator recovers (STORAGE.md
            Section 4.5), which needs the names the refusal gave. The next
            publish that commits clears it, so there is nothing to dismiss. */}
        {incomplete !== null && (
          <div className="working-set-notice">
            <div className="working-set-notice-title">
              {t("serverDetail.workingSet.incomplete.title")}
            </div>
            <div>{t("serverDetail.workingSet.incomplete.body.lead")}</div>
            <div>{t("serverDetail.workingSet.incomplete.body.recover")}</div>
            <div>{t("serverDetail.workingSet.incomplete.body.loss")}</div>
            <ul className="working-set-notice-files">
              {(incomplete.directories ?? []).map((entry) => (
                <li key={entry.directory}>
                  {entry.directory}: {entry.missing.join(", ")}
                </li>
              ))}
            </ul>
            {incomplete.truncated && (
              <div>{t("serverDetail.workingSet.incomplete.truncated")}</div>
            )}
            <NoticeDetails
              items={[
                t("serverDetail.workingSet.incomplete.body.why"),
                t("serverDetail.workingSet.incomplete.body.clears"),
              ]}
            />
          </div>
        )}
        {corrupt && (
          <div className="working-set-notice">
            <div className="working-set-notice-title">
              {t("serverDetail.workingSet.corrupt.title")}
            </div>
            <div>{t("serverDetail.workingSet.corrupt.body.lead")}</div>
            <div>{t("serverDetail.workingSet.corrupt.body.recover")}</div>
            <NoticeDetails
              items={[t("serverDetail.workingSet.corrupt.body.clears")]}
            />
          </div>
        )}
        {/* Only a platform administrator's clear takes it down, which the
            status frame carries (WEBUI_SPEC.md 2.6). */}
        {tornWorker !== null && (
          <div className="working-set-notice">
            <div className="working-set-notice-title">
              {t("serverDetail.workingSetTorn.title")}
            </div>
            <div>
              {t("serverDetail.workingSetTorn.body.lead", {
                worker: shortId(tornWorker),
              })}
            </div>
            <NoticeDetails
              items={[t("serverDetail.workingSetTorn.body.clears")]}
            />
          </div>
        )}
        {/* Another client can read the flag while the creation still runs, so
            the notice covers that, and the frame that ends the creation takes
            it down (WEBUI_SPEC.md 2.6). */}
        {server.creation_incomplete && (
          <div className="creation-notice">
            <div className="creation-notice-title">
              {t("serverDetail.creationIncomplete.title")}
            </div>
            <div id={creationNoticeId}>
              <div>{t("serverDetail.creationIncomplete.body.lead")}</div>
              <div>{t("serverDetail.creationIncomplete.body.action")}</div>
            </div>
            <NoticeDetails
              items={[t("serverDetail.creationIncomplete.body.files")]}
            />
          </div>
        )}
        <div className="sub">
          <span className="badge type">
            {server.server_type} {server.mc_version}
          </span>
          <ServerAddressBadges
            server={server}
            buttonClassName="badge copyable"
            fallback={
              <span className="badge">
                {server.game_port !== null
                  ? `:${server.game_port}`
                  : t("serverDetail.noPort")}
              </span>
            }
          />
          <span
            className="badge"
            title={server.assigned_worker_id ?? undefined}
          >
            {server.assigned_worker_id !== null
              ? `${t("serverDetail.worker")}: ${shortId(server.assigned_worker_id)}`
              : t("serverDetail.noWorker")}
          </span>
        </div>
      </div>
      <Controls
        server={server}
        communityId={communityId}
        can={can}
        heldNoticeId={heldNoticeId}
        creationNoticeId={creationNoticeId}
      />
    </div>
  );
}

function Controls({
  server,
  communityId,
  can,
  heldNoticeId,
  creationNoticeId,
}: {
  server: ServerResponse;
  communityId: string;
  can: Can;
  // The header's held notice, which Start names as its reason.
  heldNoticeId: string;
  // The header's incomplete-creation notice, Start's reason too.
  creationNoticeId: string;
}) {
  const { showToast } = useToast();
  const showServerToast = useServerToast();
  const onForbidden = useOnForbidden();
  const queryClient = useQueryClient();
  const state = normalizeState(server.observed_state);
  const desired = normalizeState(server.desired_state);
  const assigned = server.assigned_worker_id !== null;
  const refusal = finalSnapshotRefusal(server.final_snapshot_refusal);
  // Start follows the API's start guard, whatever the server reads. While the
  // stop still holds its Worker, show it disabled, with the reason: the
  // header's held notice when the Worker refused the final snapshot. While the
  // creation has not finished, the header's incomplete-creation notice is the
  // reason.
  const startRefused = startRefusal(
    desired,
    assigned,
    server.creation_incomplete,
  );
  const startHeldId = useId();
  const startReasonId =
    startRefused === "creation_incomplete"
      ? creationNoticeId
      : startRefused === "transition_conflict"
        ? refusal !== null
          ? heldNoticeId
          : startHeldId
        : undefined;
  // The export mint needs the server at rest and released, as the at-rest
  // writes do (409 server_unsettled / server_assigned). While a stop still
  // holds its Worker, Export gives the release reason as its tooltip, as a
  // dashboard card's Start does: a second note beside Start's held one would
  // repeat it. While the creation has not finished, the API refuses the export
  // as it does the start (409 creation_incomplete), and the header's
  // incomplete-creation notice is the reason.
  const exportRefused = atRestWriteRefusal(state, desired, assigned);
  const [eulaOpen, setEulaOpen] = useState(false);

  const onError = (error: unknown) => {
    if (onForbidden(error)) {
      return;
    }
    showToast(t(exportErrorMessage(error)), "error");
  };

  // The optimistic pill, its rollback and the settle refetch live in
  // useLifecycleMutation, shared with the dashboard rows. Its toasts name the
  // server, as the dashboard's do.
  const lifecycle = useLifecycleMutation({
    communityId,
    serverId: server.id,
    cacheKey: serverKey(communityId, server.id),
    invalidateKeys: [
      serverKey(communityId, server.id),
      serversKey(communityId),
    ],
    onError: (error, action) => {
      if (onForbidden(error, { server })) {
        return;
      }
      if (isEulaNotAccepted(error)) {
        setEulaOpen(true);
        return;
      }
      showServerToast(
        server,
        t(lifecycleErrorMessage(error, action, refusal)),
        "error",
      );
    },
  });

  const exportMutation = useMutation({
    mutationFn: exportViaGrant(communityId, server),
    onSuccess: () => showToast(t("serverDetail.exportStarted"), "success"),
    onError,
  });

  // The release of a held server without its final snapshot. Not a lifecycle
  // verb: it changes no observed state, so there is no optimistic transition to
  // show.
  const release = useMutation({
    mutationFn: () =>
      api.post(
        apiPath(
          "/api/communities/{community_id}/servers/{server_id}/release-without-snapshot",
          { community_id: communityId, server_id: server.id },
        ),
      ),
    onError: (error) => {
      if (onForbidden(error, { server })) {
        return;
      }
      showServerToast(server, t(releaseErrorMessage(error)), "error");
    },
    // Settled either way, the server's own answer replaces the cache. A success
    // stays pending until it lands, as a lifecycle success does: until then the
    // cache still shows the server held.
    onSettled: (_data, error) => {
      const refetched = Promise.all(
        [serverKey(communityId, server.id), serversKey(communityId)].map(
          (queryKey) => queryClient.invalidateQueries({ queryKey }),
        ),
      );
      return error ? undefined : refetched;
    },
  });

  const pending =
    lifecycle.isPending || exportMutation.isPending || release.isPending;

  return (
    <>
      <div className="actions">
        {can("server:start", { serverId: server.id }) &&
          startRefused === "transition_conflict" &&
          refusal === null && (
            <span className="start-held" id={startHeldId}>
              {t("serverDetail.startAwaitsRelease")}
            </span>
          )}
        {can("server:start", { serverId: server.id }) &&
          startRefused !== "invalid_transition" && (
            <ActionButton
              type="button"
              className="btn success"
              disabled={pending || startRefused !== null}
              aria-describedby={startReasonId}
              onClick={() => lifecycle.mutate({ action: "start" })}
            >
              {t(
                state === "crashed"
                  ? "serverDetail.startCrashed"
                  : "serverDetail.start",
              )}
            </ActionButton>
          )}
        {can("server:stop", { serverId: server.id }) &&
          actionApplies("stop", state, desired, assigned) && (
            <StopControl
              disabled={pending}
              onStop={(force) =>
                lifecycle.mutate({
                  action: "stop",
                  query: force ? "force=true" : undefined,
                })
              }
            />
          )}
        {can("server:stop", { serverId: server.id }) &&
          releaseWithoutSnapshotApplies(
            state,
            desired,
            assigned,
            refusal,
            server.final_snapshot_failure === "session_ended",
          ) && (
            <ReleaseControl
              disabled={pending}
              onRelease={() => release.mutate()}
            />
          )}
        {can("server:restart", { serverId: server.id }) &&
          actionApplies("restart", state, desired, assigned) && (
            <ActionButton
              type="button"
              className="btn"
              disabled={pending}
              onClick={() => lifecycle.mutate({ action: "restart" })}
            >
              {t("serverDetail.restart")}
            </ActionButton>
          )}
        {can("file:read", { serverId: server.id }) && (
          <ActionButton
            type="button"
            className="btn"
            disabled={
              pending || exportRefused !== null || server.creation_incomplete
            }
            aria-describedby={
              server.creation_incomplete ? creationNoticeId : undefined
            }
            title={
              exportRefused === "server_assigned"
                ? t(serverAssignedKey(refusal))
                : undefined
            }
            onClick={() => exportMutation.mutate()}
          >
            {t("serverDetail.export")}
          </ActionButton>
        )}
      </div>
      <Modal
        open={eulaOpen}
        title={t("serverDetail.eulaDialog.title")}
        onClose={() => setEulaOpen(false)}
        footer={
          <>
            <button
              type="button"
              className="btn ghost"
              onClick={() => setEulaOpen(false)}
            >
              {t("common.cancel")}
            </button>
            <button
              type="button"
              className="btn primary"
              onClick={() => {
                setEulaOpen(false);
                lifecycle.mutate({
                  action: "start",
                  query: "accept_eula=true",
                });
              }}
            >
              {t("serverDetail.eulaDialog.accept")}
            </button>
          </>
        }
      >
        <p>
          {t("serverDetail.eulaDialog.body")}{" "}
          <a
            href="https://aka.ms/MinecraftEULA"
            target="_blank"
            rel="noopener noreferrer"
          >
            {t("serverDetail.eulaDialog.link")}
          </a>
        </p>
      </Modal>
    </>
  );
}

// Release a held server without its final snapshot. Its own button and dialog,
// beside the Stop control and never in its menu: Stop's force skips the save
// before the stop, while this gives up the progression since the last snapshot,
// so its dialog says what it gives up (WEBUI_SPEC.md 2.3) instead of the
// force-stop warning.
function ReleaseControl({
  disabled,
  onRelease,
}: {
  disabled: boolean;
  onRelease: () => void;
}) {
  const [open, setOpen] = useState(false);
  const cancelRef = useRef<HTMLButtonElement>(null);

  // Cancel takes the default focus. This runs after the Modal's own effect,
  // which moves focus to the dialog: a child's effects run first.
  useEffect(() => {
    if (open) {
      cancelRef.current?.focus();
    }
  }, [open]);

  return (
    <>
      <ActionButton
        type="button"
        className="btn danger"
        disabled={disabled}
        onClick={() => setOpen(true)}
      >
        {t("serverDetail.release.button")}
      </ActionButton>
      <Modal
        open={open}
        title={t("serverDetail.release.dialogTitle")}
        onClose={() => setOpen(false)}
        footer={
          <>
            <button
              ref={cancelRef}
              type="button"
              className="btn ghost"
              onClick={() => setOpen(false)}
            >
              {t("common.cancel")}
            </button>
            <button
              type="button"
              className="btn danger"
              onClick={() => {
                setOpen(false);
                onRelease();
              }}
            >
              {t("serverDetail.release.confirm")}
            </button>
          </>
        }
      >
        <p>{t("serverDetail.release.dialogBody.lead")}</p>
        <ul className="dialog-items">
          <li>{t("serverDetail.release.dialogBody.otherHost")}</li>
          <li>{t("serverDetail.unsavedChanges.sameHost")}</li>
          <li>{t("serverDetail.unsavedChanges.damagedFiles")}</li>
        </ul>
      </Modal>
    </>
  );
}

// Stop with a graceful/force choice (WEBUI_SPEC.md 6.4). The bare button stops
// gracefully; the caret toggles a small menu whose entries pick the mode.
//
// The menu follows the WAI-ARIA menu-button keyboard pattern: a roving tabindex
// (only the active item is tabbable), arrow keys / Home / End move focus,
// type-ahead jumps to the next item by first letter, Enter/Space activates, and
// Escape closes and returns focus to the trigger.
function StopControl({
  disabled,
  onStop,
}: {
  disabled: boolean;
  onStop: (force: boolean) => void;
}) {
  const [open, setOpen] = useState(false);
  const [confirmForce, setConfirmForce] = useState(false);
  // Index of the focused menu item while open; drives the roving tabindex.
  const [active, setActive] = useState(0);
  const ref = useRef<HTMLSpanElement>(null);
  const triggerRef = useRef<HTMLButtonElement>(null);
  const itemRefs = useRef<(HTMLButtonElement | null)[]>([]);

  const menu = [
    { labelKey: "serverDetail.stopGraceful", force: false, extra: "" },
    { labelKey: "serverDetail.stopForce", force: true, extra: " danger" },
  ] as const;

  const close = () => {
    setOpen(false);
    triggerRef.current?.focus();
  };
  const activate = (force: boolean) => {
    setOpen(false);
    if (force) {
      setConfirmForce(true);
    } else {
      triggerRef.current?.focus();
      onStop(false);
    }
  };

  // Move focus to the menu item once open/active settles, so opening with a key
  // lands focus on the right entry and arrow keys keep DOM focus in step.
  useLayoutEffect(() => {
    if (open) {
      itemRefs.current[active]?.focus();
    }
  }, [open, active]);

  // Close the menu on a click outside it or on Escape, with document listeners
  // attached only while open. Escape returns focus to the trigger so keyboard
  // users are not stranded; the per-item handler below also catches it, and
  // marks it handled without stopping its propagation, so this is the
  // fallback for an Escape pressed while focus is outside the menu.
  useEffect(() => {
    if (!open) {
      return;
    }
    const onClick = (event: MouseEvent) => {
      if (!ref.current?.contains(event.target as Node)) {
        setOpen(false);
      }
    };
    const onKeyDown = (event: globalThis.KeyboardEvent) => {
      // Escape under an open modal closes the modal, not this menu. One that
      // cancels an IME conversion is the IME's.
      if (
        event.key === "Escape" &&
        topmostDialog() === null &&
        !isComposing(event)
      ) {
        // Handled, so the Files tab's listener leaves the Escape alone even
        // when it runs once the menu has closed.
        event.preventDefault();
        setOpen(false);
        triggerRef.current?.focus();
      }
    };
    document.addEventListener("click", onClick);
    document.addEventListener("keydown", onKeyDown);
    return () => {
      document.removeEventListener("click", onClick);
      document.removeEventListener("keydown", onKeyDown);
    };
  }, [open]);

  // Open from the trigger via the keyboard: Enter/Space/Down focus the first
  // item, Up focuses the last (WAI-ARIA menu-button pattern).
  const onTriggerKeyDown = (event: KeyboardEvent<HTMLButtonElement>) => {
    if (
      event.key === "Enter" ||
      event.key === " " ||
      event.key === "ArrowDown"
    ) {
      event.preventDefault();
      setActive(0);
      setOpen(true);
    } else if (event.key === "ArrowUp") {
      event.preventDefault();
      setActive(menu.length - 1);
      setOpen(true);
    }
  };

  const onItemKeyDown = (
    event: KeyboardEvent<HTMLButtonElement>,
    i: number,
  ) => {
    // A key the IME is composing with is the IME's.
    if (isComposing(event.nativeEvent)) {
      return;
    }
    switch (event.key) {
      case "ArrowDown":
        event.preventDefault();
        setActive((i + 1) % menu.length);
        break;
      case "ArrowUp":
        event.preventDefault();
        setActive((i - 1 + menu.length) % menu.length);
        break;
      case "Home":
        event.preventDefault();
        setActive(0);
        break;
      case "End":
        event.preventDefault();
        setActive(menu.length - 1);
        break;
      case "Escape":
        event.preventDefault();
        close();
        break;
      case "Enter":
      case " ":
        event.preventDefault();
        activate(menu[i].force);
        break;
      default: {
        // Type-ahead: jump to the next item whose label starts with the key. A
        // letter with Ctrl, Meta or Alt is the browser's shortcut, as Ctrl+F's
        // find.
        if (
          event.key.length !== 1 ||
          event.ctrlKey ||
          event.metaKey ||
          event.altKey
        ) {
          return;
        }
        const key = event.key.toLowerCase();
        const match = menu.findIndex((m) =>
          t(m.labelKey).toLowerCase().startsWith(key),
        );
        if (match !== -1) {
          event.preventDefault();
          setActive(match);
        }
      }
    }
  };

  return (
    <span className="stop-control" ref={ref}>
      <ActionButton
        ref={triggerRef}
        type="button"
        className="btn"
        disabled={disabled}
        onClick={() => {
          setActive(0);
          setOpen((v) => !v);
        }}
        onKeyDown={onTriggerKeyDown}
        aria-haspopup="menu"
        aria-expanded={open}
      >
        {t("serverDetail.stop")} ▾
      </ActionButton>
      {open && (
        <span className="stop-menu" role="menu">
          {menu.map((item, i) => (
            <button
              key={item.labelKey}
              ref={(el) => {
                itemRefs.current[i] = el;
              }}
              type="button"
              role="menuitem"
              tabIndex={active === i ? 0 : -1}
              className={`btn sm${item.extra}`}
              disabled={disabled}
              onClick={() => activate(item.force)}
              onKeyDown={(event) => onItemKeyDown(event, i)}
            >
              {t(item.labelKey)}
            </button>
          ))}
        </span>
      )}
      <Modal
        open={confirmForce}
        title={t("serverDetail.forceStop.dialogTitle")}
        onClose={() => {
          setConfirmForce(false);
          triggerRef.current?.focus();
        }}
        footer={
          <>
            <button
              type="button"
              className="btn ghost"
              onClick={() => {
                setConfirmForce(false);
                triggerRef.current?.focus();
              }}
            >
              {t("common.cancel")}
            </button>
            <button
              type="button"
              className="btn danger"
              onClick={() => {
                setConfirmForce(false);
                triggerRef.current?.focus();
                onStop(true);
              }}
            >
              {t("serverDetail.forceStop.confirm")}
            </button>
          </>
        }
      >
        <p>{t("serverDetail.forceStop.dialogBody.lead")}</p>
        <ul className="dialog-items">
          <li>{t("serverDetail.forceStop.dialogBody.skips")}</li>
          <li>{t("serverDetail.forceStop.dialogBody.kill")}</li>
        </ul>
      </Modal>
    </span>
  );
}

function Overview({
  server,
  events,
  onOpenConsole,
}: {
  server: ServerResponse;
  events: ServerEventsState;
  onOpenConsole: () => void;
}) {
  // Local RCON echoes are console-only, so the tail shows only real server
  // output and gap markers (WEBUI_SPEC.md 6.4).
  const logs = useLogs(events.logStore);
  const tail = logs
    .filter((e) => e.kind === "line" || e.kind === "gap")
    .slice(-TAIL_LINES);
  return (
    <section>
      <MetricsStrip
        samples={events.metrics}
        running={!atRest(normalizeState(server.observed_state))}
      />
      <OnlinePlayers sample={events.metrics.at(-1)} />
      <div className="card log-tail">
        <div className="log-tail-head">
          <span className="log-tail-title">
            {t("serverDetail.logTailHeading")}
          </span>
          <button type="button" className="btn sm" onClick={onOpenConsole}>
            {t("serverDetail.openConsole")}
          </button>
        </div>
        {tail.length === 0 ? (
          <p className="sub">{t("serverDetail.logTailEmpty")}</p>
        ) : (
          <LogView entries={tail} follow={true} />
        )}
      </div>
    </section>
  );
}

function MetricsStrip({
  samples,
  running,
}: {
  samples: MetricsSample[];
  running: boolean;
}) {
  const latest = samples.at(-1);
  // Until the first frame arrives, say "collecting" while the server is live,
  // running or still coming up (a frame comes every 15 s by default), else "no
  // metrics while stopped": a server at rest sends no metrics.
  if (latest === undefined) {
    return (
      <div className="card metrics-strip metrics-strip-empty">
        <p>
          {t(
            running
              ? "serverDetail.metric.collecting"
              : "serverDetail.metric.idle",
          )}
        </p>
      </div>
    );
  }
  return (
    <div className="card metrics-strip">
      <Sparkline
        labelKey="serverDetail.metric.cpu"
        values={samples.map((s) => s.cpuMillis)}
        // CPU in milli-cores → cores, one decimal.
        current={latest ? `${(latest.cpuMillis / 1000).toFixed(1)}` : null}
        unitKey="serverDetail.metric.cores"
      />
      <Sparkline
        labelKey="serverDetail.metric.memory"
        values={samples.map((s) => s.memoryBytes)}
        current={latest ? formatMiB(latest.memoryBytes) : null}
        unitKey="serverDetail.metric.mib"
      />
      <Sparkline
        labelKey="serverDetail.metric.players"
        values={samples.map((s) => s.playerCount)}
        current={latest ? String(latest.playerCount) : null}
        unitKey={null}
      />
    </div>
  );
}

// Who is online in the latest metrics sample (WEBUI_SPEC.md 6.4), so the card
// leaves with the samples when the server goes to rest. The names are the game
// server's own `list` text, so each one is a text node with its formatting
// codes removed, inside a <bdi> so a bidi control in one name cannot reorder
// the others. The number is always `playerCount`: the list holds at most 100
// names.
function OnlinePlayers({ sample }: { sample: MetricsSample | undefined }) {
  const headingId = useId();
  if (
    sample === undefined ||
    (sample.playerNames === null && sample.playerCount === 0)
  ) {
    return null;
  }
  const names = sample.playerNames;
  const more = names === null ? 0 : sample.playerCount - names.length;
  return (
    <div className="card online-players">
      <div className="online-players-title" id={headingId}>
        {t("serverDetail.online.heading")}
      </div>
      {names === null ? (
        <p>
          {t("serverDetail.online.namesUnknown", {
            count: sample.playerCount,
          })}
        </p>
      ) : names.length === 0 ? (
        <p>{t("serverDetail.online.none")}</p>
      ) : (
        <ul className="online-players-list" aria-labelledby={headingId}>
          {names.map((name, i) => {
            const shown = stripMinecraftCodes(name);
            return (
              // biome-ignore lint/suspicious/noArrayIndexKey: names are positional and the server's text can repeat one
              <li key={i} title={shown}>
                <bdi>{shown}</bdi>
              </li>
            );
          })}
        </ul>
      )}
      {more > 0 && (
        <p className="online-players-more">
          {t("serverDetail.online.more", { count: more })}
        </p>
      )}
    </div>
  );
}

function formatMiB(bytes: number): string {
  return (bytes / (1024 * 1024)).toFixed(0);
}

// A self-drawn sparkline: an inline-SVG polyline over the sample window, scaled
// to its own min/max so the shape reads even for a flat-but-nonzero series. No
// charting dependency (WEBUI_SPEC.md 6.4: self-drawn, client-side only).
function Sparkline({
  labelKey,
  values,
  current,
  unitKey,
}: {
  labelKey: TranslationKey;
  values: number[];
  current: string | null;
  unitKey: TranslationKey | null;
}) {
  const width = 120;
  const height = 28;
  return (
    <div className="metric">
      <div className="metric-label">{t(labelKey)}</div>
      <div className="metric-value">
        {current ?? "—"}
        {current !== null && unitKey !== null && (
          <span className="metric-unit"> {t(unitKey)}</span>
        )}
      </div>
      <svg
        className="sparkline"
        width={width}
        height={height}
        viewBox={`0 0 ${width} ${height}`}
        preserveAspectRatio="none"
        role="img"
        aria-label={t(labelKey)}
      >
        {values.length >= 2 && (
          <polyline
            fill="none"
            stroke="currentColor"
            strokeWidth="1.5"
            points={sparklinePoints(values, width, height)}
          />
        )}
      </svg>
    </div>
  );
}

/** Map a value series to a polyline `points` string spanning the viewbox. */
export function sparklinePoints(
  values: number[],
  width: number,
  height: number,
): string {
  const min = Math.min(...values);
  const max = Math.max(...values);
  const span = max - min || 1;
  const step = width / (values.length - 1);
  return values
    .map((v, i) => {
      const x = i * step;
      // Invert y: SVG origin is top-left, so a higher value sits higher up.
      const y = height - ((v - min) / span) * height;
      return `${x.toFixed(1)},${y.toFixed(1)}`;
    })
    .join(" ");
}

// A single log row, memoized so that an appended entry renders only its own
// row: existing rows keep the same entry objects. The text of a gap follows the
// language, so LogView renders that one itself.
const LogRow = memo(function LogRow({
  entry,
}: {
  entry: Exclude<LogEntry, { kind: "gap" }>;
}) {
  return (
    <div
      className={`log-line ${entry.kind === "line" ? entry.stream : entry.kind}`}
    >
      {entry.kind === "command" ? "> " : ""}
      {entry.stripped}
    </div>
  );
});

// The log stream renderer shared by the Overview tail and the Console. Each
// entry is color-keyed by source (stdout/stderr) or echo kind (command/output);
// a gap entry renders the inline "missed events" divider (WEBUI_SPEC.md 7.2).
// In follow mode it auto-scrolls to the newest line on each update.
function LogView({
  entries,
  follow,
}: {
  entries: LogEntry[];
  follow: boolean;
}) {
  const ref = useRef<HTMLDivElement>(null);
  // Re-scroll to the newest line whenever the entries change while following.
  // biome-ignore lint/correctness/useExhaustiveDependencies: `entries` drives the auto-scroll; re-run on every append.
  useLayoutEffect(() => {
    if (follow && ref.current !== null) {
      ref.current.scrollTop = ref.current.scrollHeight;
    }
  }, [follow, entries]);
  return (
    <div className="log-view" ref={ref}>
      {entries.map((entry) =>
        entry.kind === "gap" ? (
          <div key={entry.id} className="log-gap">
            {t("serverDetail.missedEvents")}
          </div>
        ) : (
          <LogRow key={entry.id} entry={entry} />
        ),
      )}
    </div>
  );
}

function Console({
  server,
  communityId,
  can,
  events,
}: {
  server: ServerResponse;
  communityId: string;
  can: Can;
  events: ServerEventsState;
}) {
  const onForbidden = useOnForbidden();
  const showServerToast = useServerToast();
  const [follow, setFollow] = useState(true);
  const [filter, setFilter] = useState("");
  // Clear hides everything up to (and including) this entry id; -1 hides none.
  // Keyed by id, not position, so the bounded buffer's trim cannot shift it.
  const [clearedThrough, setClearedThrough] = useState(-1);
  const [command, setCommand] = useState("");
  // Local command history for ↑/↓; -1 means "not browsing history".
  const history = useRef<string[]>([]);
  const [historyIndex, setHistoryIndex] = useState(-1);

  const running = normalizeState(server.observed_state) === "running";
  const canCommand = can("server:command", { serverId: server.id });

  const send = useMutation({
    mutationFn: (line: string) =>
      api.post(
        apiPath("/api/communities/{community_id}/servers/{server_id}/command", {
          community_id: communityId,
          server_id: server.id,
        }),
        { body: JSON.stringify({ line }) },
      ),
    onSuccess: (data, line) => {
      const output = (data as { output: string }).output;
      events.appendLocal([
        { kind: "command", line },
        ...(output.length > 0
          ? [{ kind: "output" as const, line: stripMinecraftCodes(output) }]
          : []),
      ]);
    },
    onError: (error, line) => {
      if (onForbidden(error)) {
        return;
      }
      const message = t(consoleCommandErrorPresentation(error));
      events.appendLocal([
        { kind: "command", line },
        { kind: "output", line: message },
      ]);
      // The log is no live region, so a screen reader hears the toast.
      showServerToast(server, message, "error");
    },
  });

  // The API refuses a line past what one RCON command carries (422); say so
  // here instead, and keep the line so it can be shortened.
  const commandBytes = utf8ByteLength(command.trim());
  const commandTooLong = commandBytes > MAX_CONSOLE_LINE_BYTES;
  const tooLongId = useId();

  const submit = () => {
    const line = command.trim();
    // One command at a time. The input stays enabled meanwhile, since a disabled
    // one loses the focus, and keeps the next line for an Enter after the answer.
    if (line.length === 0 || commandTooLong || send.isPending) {
      return;
    }
    history.current = [...history.current, line];
    setHistoryIndex(-1);
    setCommand("");
    send.mutate(line);
  };

  // ↑/↓ browse the local history; at the bottom (index -1) the input is blank.
  const onKeyDown = (event: KeyboardEvent<HTMLInputElement>) => {
    // A key the IME is composing with is the IME's: Enter confirms a
    // conversion, ↑/↓ pick a candidate.
    if (isComposing(event.nativeEvent)) {
      return;
    }
    const items = history.current;
    if (event.key === "ArrowUp" && items.length > 0) {
      event.preventDefault();
      const next =
        historyIndex === -1 ? items.length - 1 : Math.max(0, historyIndex - 1);
      setHistoryIndex(next);
      setCommand(items[next]);
    } else if (event.key === "ArrowDown" && historyIndex !== -1) {
      event.preventDefault();
      const next = historyIndex + 1;
      if (next >= items.length) {
        setHistoryIndex(-1);
        setCommand("");
      } else {
        setHistoryIndex(next);
        setCommand(items[next]);
      }
    } else if (event.key === "Enter") {
      event.preventDefault();
      submit();
    }
  };

  const logs = useLogs(events.logStore);
  const needle = filter.trim().toLowerCase();
  const visible = logs.filter((entry) => {
    if (entry.id <= clearedThrough) {
      return false;
    }
    if (needle.length === 0 || entry.kind === "gap") {
      return true;
    }
    return entry.stripped.toLowerCase().includes(needle);
  });

  return (
    <section className="console">
      <div className="console-toolbar">
        <label className="console-follow">
          <input
            type="checkbox"
            checked={follow}
            onChange={(e) => setFollow(e.target.checked)}
          />
          {t("serverDetail.console.follow")}
        </label>
        <input
          type="text"
          className="console-filter"
          placeholder={t("serverDetail.console.filter")}
          value={filter}
          onChange={(e) => setFilter(e.target.value)}
        />
        <button
          type="button"
          className="btn sm"
          onClick={() => setClearedThrough(logs.at(-1)?.id ?? clearedThrough)}
        >
          {t("serverDetail.console.clear")}
        </button>
      </div>
      <div className="card console-stream">
        {visible.length === 0 ? (
          <p className="sub">{t("serverDetail.logTailEmpty")}</p>
        ) : (
          <LogView entries={visible} follow={follow} />
        )}
      </div>
      {canCommand && (
        <div className="console-input">
          <input
            type="text"
            {...fieldErrorProps(commandTooLong && tooLongId)}
            value={command}
            disabled={!running}
            placeholder={
              running
                ? t("serverDetail.console.commandPlaceholder")
                : t("serverDetail.console.notRunning")
            }
            onChange={(e) => setCommand(e.target.value)}
            onKeyDown={onKeyDown}
          />
          <ActionButton
            type="button"
            className="btn primary"
            disabled={
              !running ||
              send.isPending ||
              command.trim().length === 0 ||
              commandTooLong
            }
            onClick={submit}
          >
            {t("serverDetail.console.send")}
          </ActionButton>
        </div>
      )}
      {canCommand && commandTooLong && (
        <FieldError id={tooLongId} as="p">
          {t("serverDetail.console.tooLong", {
            max: MAX_CONSOLE_LINE_BYTES,
            size: commandBytes,
          })}
        </FieldError>
      )}
      {canCommand && !running && (
        <p className="field-hint">{t("serverDetail.console.notRunning")}</p>
      )}
    </section>
  );
}

// Config keys the start path writes, not the user: they are hidden from the
// overrides editor so they can't be edited or deleted, but a save carries their
// values back (see `Settings`) since the PATCH replaces the whole `config`
// blob. `resolved_jar_sha256` is the resolved JAR's content address,
// `resolved_jar_source` the source fingerprint that detects an update, and
// `delivered_jar_sha256` the JAR last delivered to the Worker.
const SYSTEM_MANAGED_CONFIG_KEYS = new Set([
  "resolved_jar_sha256",
  "resolved_jar_source",
  "delivered_jar_sha256",
]);

// The per-server memory limit rides the `config` blob as a reserved key (unit:
// MiB), but it has a dedicated field rather than a raw override row, so it is
// hidden from the overrides editor and merged back explicitly on save.
const MEMORY_LIMIT_KEY = "memory_limit_mb";
// The API's slug rule (servers/domain/slug.py): a DNS label of 1 to 63
// lowercase letters, digits and hyphens, with no hyphen at either end. The API
// refuses reserved names too.
const SLUG_RE = /^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$/;

// A slug input is valid when it matches the DNS-label regex; blank is also
// allowed (leave field empty → keep the current slug by omitting it from PATCH).
function slugValid(value: string): boolean {
  return value.trim() === "" || SLUG_RE.test(value.trim());
}

// Mirror the API validator (servers/domain/memory_limit.py): a whole number in
// [512, 1 TiB] MiB; the API rejects out-of-range values as `invalid_memory_limit`.
const MEMORY_LIMIT_FLOOR_MIB = 512;
const MEMORY_LIMIT_DEFAULT_CEILING_MIB = 1024 * 1024;

// The per-server CPU allocation rides the `config` blob the same way as the
// memory limit, but the value is a *soft, relative share* (millicores, 1000 =
// one core), not a hard cap.
const CPU_ALLOCATION_KEY = "cpu_millis";
// Mirror the API validator (servers/domain/cpu_allocation.py): a whole number in
// [100, 128000] millicores; the API rejects out-of-range values as
// `invalid_cpu_allocation`.
const CPU_ALLOCATION_FLOOR_MILLIS = 100;
const CPU_ALLOCATION_CEILING_MILLIS = 128_000;

// The keys hidden from the overrides editor: system-managed plus the memory
// limit and CPU allocation, which each have their own field.
const HIDDEN_CONFIG_KEYS = new Set([
  ...SYSTEM_MANAGED_CONFIG_KEYS,
  MEMORY_LIMIT_KEY,
  CPU_ALLOCATION_KEY,
]);

// A non-blank memory-limit input is valid only as a whole number within range;
// blank means "no limit of its own" (the operator max when one is set, else no
// limit) and is always allowed. The operator's max, when set, is the ceiling.
function memoryLimitValid(
  value: string,
  ceiling: number = MEMORY_LIMIT_DEFAULT_CEILING_MIB,
): boolean {
  if (value.trim() === "") {
    return true;
  }
  const parsed = Number(value);
  return (
    Number.isInteger(parsed) &&
    parsed >= MEMORY_LIMIT_FLOOR_MIB &&
    parsed <= ceiling
  );
}

// A non-blank CPU-allocation input is valid only as a whole number within range;
// blank means "unset → auto" and is always allowed.
function cpuAllocationValid(value: string): boolean {
  if (value.trim() === "") {
    return true;
  }
  const parsed = Number(value);
  return (
    Number.isInteger(parsed) &&
    parsed >= CPU_ALLOCATION_FLOOR_MILLIS &&
    parsed <= CPU_ALLOCATION_CEILING_MILLIS
  );
}

interface ConfigRow {
  key: string;
  value: string;
}

function toRows(config: Record<string, unknown>): ConfigRow[] {
  return Object.entries(config)
    .filter(([key]) => !HIDDEN_CONFIG_KEYS.has(key))
    .map(([key, value]) => ({
      key,
      value: typeof value === "string" ? value : JSON.stringify(value),
    }));
}

// The system-managed entries the editor hides but a save must carry back
// unchanged, since the PATCH replaces the whole `config` blob.
function systemManagedConfig(
  config: Record<string, unknown>,
): Record<string, unknown> {
  return Object.fromEntries(
    Object.entries(config).filter(([key]) =>
      SYSTEM_MANAGED_CONFIG_KEYS.has(key),
    ),
  );
}

// The config keys of the dashboard's own settings, which the API takes as
// numbers. Every other key is a server.properties override, which is text.
const NUMBER_CONFIG_KEYS = new Set([
  "snapshot_interval_seconds",
  MEMORY_LIMIT_KEY,
  CPU_ALLOCATION_KEY,
]);

// The number a row of such a key holds. Text that is no JSON value is sent as
// typed, and the API refuses it.
function parseNumberValue(value: string): unknown {
  try {
    return JSON.parse(value);
  } catch {
    return value;
  }
}

// Whether two JSON values are equal, objects compared key by key whatever
// their key order.
function sameJson(a: unknown, b: unknown): boolean {
  if (a === b) {
    return true;
  }
  if (
    typeof a !== "object" ||
    typeof b !== "object" ||
    a === null ||
    b === null ||
    Array.isArray(a) !== Array.isArray(b)
  ) {
    return false;
  }
  const left = a as Record<string, unknown>;
  const right = b as Record<string, unknown>;
  const keys = Object.keys(left);
  return (
    keys.length === Object.keys(right).length &&
    keys.every(
      (key) => Object.hasOwn(right, key) && sameJson(left[key], right[key]),
    )
  );
}

function fromRows(rows: ConfigRow[]): Record<string, unknown> {
  const out: Record<string, unknown> = {};
  for (const row of rows) {
    const trimmed = row.key.trim();
    if (trimmed.length === 0) {
      continue;
    }
    out[trimmed] = NUMBER_CONFIG_KEYS.has(trimmed)
      ? parseNumberValue(row.value)
      : row.value;
  }
  return out;
}

// The Settings form's fields as `server` has them. The config keys that the form
// does not show are left out.
function settingsFields(server: ServerResponse) {
  const text = (value: unknown) =>
    typeof value === "number" ? String(value) : "";
  return {
    name: server.name,
    slug: server.slug,
    port: text(server.game_port),
    rows: toRows(server.config as Record<string, unknown>),
    // Empty string: no limit of its own. A number: the limit in MiB.
    memoryLimit: text(server.memory_limit_mb),
    // Empty string: unset (auto). A number: the allocation in millicores.
    cpuAllocation: text(server.cpu_millis),
  };
}

type SettingsFields = ReturnType<typeof settingsFields>;

// Whether `key` is the same in both. The order of the config keys is left out: a
// save's answer has the order it was sent in, and a later read the database's.
function sameField(
  key: keyof SettingsFields,
  a: SettingsFields,
  b: SettingsFields,
): boolean {
  if (key !== "rows") {
    return a[key] === b[key];
  }
  const byKey = (rows: ConfigRow[]) =>
    [...rows].sort((x, y) => (x.key < y.key ? -1 : x.key > y.key ? 1 : 0));
  return sameJson(byKey(a.rows), byKey(b.rows));
}

function Settings({
  server,
  communityId,
  can,
  creationNoticeId,
  pageMounted,
}: {
  server: ServerResponse;
  communityId: string;
  can: Can;
  // The header's incomplete-creation notice, Export's reason.
  creationNoticeId: string;
  // Whether this server's page is still open, on any of its tabs.
  pageMounted: RefObject<boolean>;
}) {
  const { showToast } = useToast();
  const onForbidden = useOnForbidden();
  const queryClient = useQueryClient();
  const navigate = useNavigate();

  const [initial] = useState(() => settingsFields(server));
  const [name, setName] = useState(initial.name);
  const [slug, setSlug] = useState(initial.slug);
  const [slugError, setSlugError] = useState<string | null>(null);
  const nameErrorId = useId();
  const slugErrorId = useId();
  const portHintId = useId();
  const memoryLimitErrorId = useId();
  const cpuAllocationErrorId = useId();
  const [port, setPort] = useState(initial.port);
  const [rows, setRows] = useState(initial.rows);
  const [memoryLimit, setMemoryLimit] = useState(initial.memoryLimit);
  const [cpuAllocation, setCpuAllocation] = useState(initial.cpuAllocation);
  const [portHint, setPortHint] = useState<TranslationKey | null>(null);
  // Only the latest issued check may apply its result: checks of different
  // ports can resolve out of order, and a stale one must not clobber the
  // current hint.
  const portCheckRequest = useRef(0);
  const [confirmOpen, setConfirmOpen] = useState(false);

  // The operator's memory-limit ceiling, from /meta.
  const metaQuery = useQuery({
    queryKey: ["meta"],
    queryFn: ({ signal }) => api.get("/api/meta", { signal }),
  });
  // A blank field runs under this ceiling when the operator sets one, and with
  // no limit otherwise, so the placeholder, hint and range error say which.
  const operatorMaxMemoryLimitMb: number | null =
    typeof metaQuery.data?.max_memory_limit_mb === "number"
      ? metaQuery.data.max_memory_limit_mb
      : null;
  const maxMemoryLimitMb: number =
    operatorMaxMemoryLimitMb ?? MEMORY_LIMIT_DEFAULT_CEILING_MIB;

  // Relay mode is signalled by a non-null join_hostname (the API exposes it
  // only when relay.enabled). In relay mode the game port is hidden and
  // API-managed; in direct mode it stays editable.
  const relayEnabled = server.join_hostname !== null;
  const canUpdate = can("server:update", { serverId: server.id });
  const memoryLimitOk = memoryLimitValid(memoryLimit, maxMemoryLimitMb);
  const cpuAllocationOk = cpuAllocationValid(cpuAllocation);
  const slugOk = slugValid(slug);
  // An unchanged name is not sent, so a server stored with a longer name can
  // still save its other settings.
  const nameOk = name === server.name || nameFits(name);
  const canDelete = can("server:delete", { serverId: server.id });
  const deleteHeldId = useId();
  // A hold the Worker's refusal of the final snapshot keeps, with no bound,
  // names that refusal.
  const refusal = finalSnapshotRefusal(server.final_snapshot_refusal);
  // A save that rewrites server.properties, and the export, are refused the
  // same way while a stopped server's Worker is still assigned: hold Save and
  // Export, with the reason. Save not while it runs: a safe-keys-only edit
  // passes then. The export needs the server at rest as well.
  const writeRefusal = atRestWriteRefusal(
    normalizeState(server.observed_state),
    normalizeState(server.desired_state),
    server.assigned_worker_id !== null,
  );
  const saveHeld = writeRefusal === "server_assigned";
  const saveHeldId = useId();
  const exportHeldId = useId();
  // The API deletes a server only at rest with no Worker assigned, so Delete is
  // held wherever it refuses, with the reason. A stop holds its Worker until
  // the final snapshot and the release (409 server_assigned). Held with no
  // Worker, the server is not at rest, as under a running intent no Worker has
  // taken yet (409 server_not_stopped).
  const deleteHeld = writeRefusal !== null;
  const canExport = can("file:read", { serverId: server.id });

  const onError = (error: unknown) => {
    if (onForbidden(error)) {
      return;
    }
    // The API refuses an override the platform manages with the reason of a file
    // some Java would misread, whose remedy is another: it is this one when the
    // form holds the key.
    if (
      error instanceof ApiError &&
      error.reason === "platform_managed_key" &&
      error.key !== undefined &&
      rows.some((row) => row.key.trim() === error.key)
    ) {
      showToast(t("common.managedOverride", { key: error.key }), "error");
      return;
    }
    // Slug-specific errors land inline on the field rather than as toasts.
    const { target, key } = serverSettingsErrorPresentation(
      error instanceof ApiError ? error.reason : undefined,
      refusal,
      error instanceof ApiError ? error.body : undefined,
    );
    if (target === "slug") {
      setSlugError(t(key));
      return;
    }
    showToast(t(key), "error");
  };

  // The server's values that the form has taken over, and the form's last save
  // until the page shows it: what it sent, and the server it answered with.
  const synced = useRef(initial);
  const ownSave = useRef<{
    sent: SettingsFields;
    saved: SettingsFields;
  } | null>(null);
  const save = useMutation({
    mutationFn: async () => {
      const sent = { name, slug, port, rows, memoryLimit, cpuAllocation };
      // Re-merge the hidden system-managed keys so the full config replace
      // doesn't drop them, then layer the memory limit and CPU allocation: a
      // number when set, omitted when cleared.
      const config = {
        ...systemManagedConfig(server.config as Record<string, unknown>),
        ...fromRows(rows),
        ...(memoryLimit.trim() === ""
          ? {}
          : { [MEMORY_LIMIT_KEY]: Number(memoryLimit) }),
        ...(cpuAllocation.trim() === ""
          ? {}
          : { [CPU_ALLOCATION_KEY]: Number(cpuAllocation) }),
      };
      const startedAt = stamp();
      const saved = await api.patch(
        apiPath("/api/communities/{community_id}/servers/{server_id}", {
          community_id: communityId,
          server_id: server.id,
        }),
        {
          body: JSON.stringify({
            // Send the name only when it changed: a server stored with a name
            // the rule now refuses can then still save its other settings, and
            // an unchanged name does not make the edit a rename.
            ...(name !== server.name ? { name } : {}),
            // In relay mode the port is hidden and API-managed, so omit it from
            // the PATCH. In direct mode send it only when it changed, as the
            // name: a port makes the edit one that needs the server at rest, so
            // an unchanged one would refuse a safe-keys-only edit of a running
            // server.
            ...(relayEnabled || port === "" || Number(port) === server.game_port
              ? {}
              : { game_port: Number(port) }),
            // Include slug rename only when the field is non-empty and differs
            // from the current value; omit otherwise so the API keeps the slug.
            ...(slug.trim() !== "" && slug.trim() !== server.slug
              ? { slug: slug.trim() }
              : {}),
            // Send the config only when it changed, as the port: the API writes
            // the overrides of a config it is sent into server.properties, over
            // a value the console wrote there. The config it started from goes
            // with it: the API refuses the save when someone else has changed
            // it since.
            ...(sameJson(config, server.config)
              ? {}
              : { config, expected_config: server.config }),
          }),
        },
      );
      return { sent, saved, startedAt };
    },
    onSuccess: ({ sent, saved, startedAt }) => {
      ownSave.current = { sent, saved: settingsFields(saved) };
      setSlugError(null);
      showToast(t("serverDetail.settings.saved"), "success");
      writeMutationResponse(
        queryClient,
        serverKey(communityId, server.id),
        saved,
        startedAt,
      );
      queryClient.invalidateQueries({ queryKey: serversKey(communityId) });
    },
    onError: (error) => {
      if (error instanceof ApiError && error.reason === "config_changed") {
        // The form then takes over what changed and keeps the rest as typed.
        queryClient.invalidateQueries({
          queryKey: serverKey(communityId, server.id),
        });
      }
      onError(error);
    },
  });

  // Take over each field whose value on the server changed, so the form never
  // submits a stale value over a concurrent change. A field that did not change
  // there keeps what is typed, and so does one typed over since this form's own
  // save sent it. While a save runs the form waits for its answer.
  // biome-ignore lint/correctness/useExhaustiveDependencies: only a change of the server, or a save that ends, syncs the form
  useEffect(() => {
    if (save.isPending) {
      return;
    }
    const next = settingsFields(server);
    const before = synced.current;
    const own = ownSave.current;
    const typed: SettingsFields = {
      name,
      slug,
      port,
      rows,
      memoryLimit,
      cpuAllocation,
    };
    const changed = (key: keyof SettingsFields) =>
      !sameField(key, next, before);
    // The change is the save's own, not one made elsewhere that its answer
    // carries too, and the field was typed over since.
    const typedSince = (key: keyof SettingsFields) =>
      own !== null &&
      !sameField(key, own.sent, before) &&
      sameField(key, next, own.saved) &&
      !sameField(key, typed, own.sent);
    const takeOver = (key: keyof SettingsFields) =>
      changed(key) && !typedSince(key);
    if (takeOver("name")) {
      setName(next.name);
    }
    if (takeOver("slug")) {
      setSlug(next.slug);
      setSlugError(null);
    }
    if (takeOver("port")) {
      portCheckRequest.current += 1;
      setPortHint(null);
      setPort(next.port);
    }
    if (takeOver("rows")) {
      setRows(next.rows);
    }
    if (takeOver("memoryLimit")) {
      setMemoryLimit(next.memoryLimit);
    }
    if (takeOver("cpuAllocation")) {
      setCpuAllocation(next.cpuAllocation);
    }
    if ((Object.keys(next) as (keyof SettingsFields)[]).some(changed)) {
      synced.current = next;
      ownSave.current = null;
    }
  }, [server, save.isPending]);

  const remove = useMutation({
    mutationKey: deleteKey(communityId, server.id),
    mutationFn: () =>
      api.delete(
        apiPath("/api/communities/{community_id}/servers/{server_id}", {
          community_id: communityId,
          server_id: server.id,
        }),
      ),
    onSuccess: async () => {
      showToast(t("serverDetail.deleted"), "success");
      queryClient.invalidateQueries({ queryKey: serversKey(communityId) });
      if (pageMounted.current) {
        // Leave at once, also while the dashboard's code still loads.
        await navigate(dashboardPath(communityId), { flushSync: true });
      }
      // The page needed the cached copy until now. Without it, Back does not
      // show the deleted server, and a page of it opened since reads again.
      queryClient.resetQueries({
        queryKey: serverKey(communityId, server.id),
      });
    },
    onError: (error) => {
      setConfirmOpen(false);
      onError(error);
    },
  });

  const exportMutation = useMutation({
    mutationFn: exportViaGrant(communityId, server),
    onSuccess: () => showToast(t("serverDetail.exportStarted"), "success"),
    // The 503s of a save are worded for the save.
    onError: (error) =>
      error instanceof ApiError && error.status === 503
        ? showToast(t(exportErrorMessage(error)), "error")
        : onError(error),
  });

  const checkPort = async () => {
    if (port === "" || Number(port) === server.game_port) {
      portCheckRequest.current += 1;
      setPortHint(
        Number(port) === server.game_port ? "serverDetail.port.current" : null,
      );
      return;
    }
    const parsed = Number(port);
    if (!Number.isInteger(parsed)) {
      portCheckRequest.current += 1;
      setPortHint("serverDetail.port.outOfRange");
      return;
    }
    const requestId = ++portCheckRequest.current;
    try {
      const result = await api.get(
        apiPath("/api/ports/check/{port}", { port: String(parsed) }),
      );
      if (portCheckRequest.current !== requestId) return;
      if (result.in_range === false) {
        setPortHint("serverDetail.port.outOfRange");
      } else if (result.available === false) {
        setPortHint("serverDetail.port.taken");
      } else {
        setPortHint("serverDetail.port.available");
      }
    } catch {
      if (portCheckRequest.current !== requestId) return;
      setPortHint("serverDetail.port.checkError");
    }
  };

  return (
    <section className="settings">
      <div className="card form-card">
        <h2>{t("serverDetail.settings.general")}</h2>
        <label className="field">
          {t("serverDetail.settings.name")}
          <input
            type="text"
            aria-label={t("serverDetail.settings.name")}
            aria-required
            {...fieldErrorProps(!nameOk && nameErrorId)}
            value={name}
            disabled={!canUpdate}
            onChange={(e) => setName(e.target.value)}
          />
          {!nameOk && (
            <FieldError id={nameErrorId}>
              {t("serverDetail.settings.nameTooLong", {
                max: MAX_NAME_LENGTH,
              })}
            </FieldError>
          )}
        </label>
        {server.join_hostname !== null && (
          <label className="field">
            {t("serverDetail.settings.slug")}
            <input
              type="text"
              aria-label={t("serverDetail.settings.slug")}
              {...fieldErrorProps(
                (slugError !== null || !slugOk) && slugErrorId,
              )}
              placeholder={server.slug}
              value={slug}
              disabled={!canUpdate}
              onChange={(e) => {
                setSlug(e.target.value);
                setSlugError(null);
              }}
            />
            {slugError !== null ? (
              <FieldError id={slugErrorId}>{slugError}</FieldError>
            ) : !slugOk ? (
              <FieldError id={slugErrorId}>
                {t("serverDetail.settings.slugInvalid")}
              </FieldError>
            ) : (
              <span className="field-hint">
                {t("serverDetail.settings.slugHint")}
              </span>
            )}
          </label>
        )}
        <div className="form-row">
          {/* In relay mode players join via the slug hostname (port-less) and
              the API allocates the game port, so hide the control. Direct mode
              still needs a port-forward, so keep it. */}
          {relayEnabled ? null : (
            <label className="field">
              {t("serverDetail.settings.gamePort")}
              <input
                type="number"
                aria-label={t("serverDetail.settings.gamePort")}
                {...fieldErrorProps(
                  // A check that failed says nothing about the port.
                  (portHint === "serverDetail.port.taken" ||
                    portHint === "serverDetail.port.outOfRange") &&
                    portHintId,
                )}
                aria-describedby={
                  portHint !== null &&
                  portHint !== "serverDetail.port.checkError"
                    ? portHintId
                    : undefined
                }
                value={port}
                disabled={!canUpdate}
                onChange={(e) => setPort(e.target.value)}
                onBlur={() => void checkPort()}
              />
              {portHint === "serverDetail.port.available" ||
              portHint === "serverDetail.port.current" ? (
                <span id={portHintId} className="field-hint ok">
                  {t(portHint)}
                </span>
              ) : (
                portHint !== null && (
                  <FieldError id={portHintId}>{t(portHint)}</FieldError>
                )
              )}
            </label>
          )}
        </div>
        <label className="field">
          {t("serverDetail.settings.memoryLimit")}
          <input
            type="number"
            aria-label={t("serverDetail.settings.memoryLimit")}
            {...fieldErrorProps(!memoryLimitOk && memoryLimitErrorId)}
            value={memoryLimit}
            disabled={!canUpdate}
            placeholder={
              operatorMaxMemoryLimitMb === null
                ? t("serverDetail.settings.memoryLimitPlaceholderNoLimit")
                : t("serverDetail.settings.memoryLimitPlaceholderMax", {
                    max: operatorMaxMemoryLimitMb,
                  })
            }
            onChange={(e) => setMemoryLimit(e.target.value)}
          />
          {memoryLimitOk ? (
            <span className="field-hint">
              {operatorMaxMemoryLimitMb === null
                ? t("serverDetail.settings.memoryLimitHintNoLimit")
                : t("serverDetail.settings.memoryLimitHintMax", {
                    max: operatorMaxMemoryLimitMb,
                  })}
            </span>
          ) : (
            <FieldError id={memoryLimitErrorId}>
              {operatorMaxMemoryLimitMb === null
                ? t("serverDetail.settings.memoryLimitRangeNoLimit")
                : t("serverDetail.settings.memoryLimitRangeMax", {
                    max: operatorMaxMemoryLimitMb,
                  })}
            </FieldError>
          )}
        </label>
        <label className="field">
          {t("serverDetail.settings.cpuAllocation")}
          <input
            type="number"
            aria-label={t("serverDetail.settings.cpuAllocation")}
            {...fieldErrorProps(!cpuAllocationOk && cpuAllocationErrorId)}
            value={cpuAllocation}
            disabled={!canUpdate}
            placeholder={t("serverDetail.settings.cpuAllocationDefault")}
            onChange={(e) => setCpuAllocation(e.target.value)}
          />
          {cpuAllocationOk ? (
            <span className="field-hint">
              {t("serverDetail.settings.cpuAllocationHint")}
            </span>
          ) : (
            <FieldError id={cpuAllocationErrorId}>
              {t("serverDetail.settings.cpuAllocationRange")}
            </FieldError>
          )}
        </label>
        <ConfigEditor
          rows={rows}
          disabled={!canUpdate}
          serverName={name}
          onChange={setRows}
        />
        <p className="field-hint">{t("serverDetail.settings.atRestHint")}</p>
        {saveHeld && (
          <p className="field-hint" id={saveHeldId}>
            {t(serverAssignedKey(refusal))}
          </p>
        )}
        <ActionButton
          type="button"
          className="btn primary"
          disabled={
            !canUpdate ||
            !nameOk ||
            !memoryLimitOk ||
            !cpuAllocationOk ||
            !slugOk ||
            save.isPending ||
            saveHeld
          }
          aria-describedby={saveHeld ? saveHeldId : undefined}
          onClick={() => save.mutate()}
        >
          {t("serverDetail.settings.save")}
        </ActionButton>
      </div>

      <ServerResourcePackSection
        server={server}
        communityId={communityId}
        can={can}
      />

      <ServerWorkerSection
        server={server}
        communityId={communityId}
        can={can}
      />

      <div className="card danger-zone">
        <h2>{t("serverDetail.danger.heading")}</h2>
        {canExport && (
          <div className="row">
            <div>
              <strong>{t("serverDetail.danger.exportTitle")}</strong>
              <div className="desc">{t("serverDetail.danger.exportDesc")}</div>
              {writeRefusal === "server_assigned" && (
                <div className="field-hint" id={exportHeldId}>
                  {t(serverAssignedKey(refusal))}
                </div>
              )}
            </div>
            <ActionButton
              type="button"
              className="btn"
              disabled={
                exportMutation.isPending ||
                writeRefusal !== null ||
                server.creation_incomplete
              }
              aria-describedby={
                server.creation_incomplete
                  ? creationNoticeId
                  : writeRefusal === "server_assigned"
                    ? exportHeldId
                    : undefined
              }
              onClick={() => exportMutation.mutate()}
            >
              {t("serverDetail.danger.exportButton")}
            </ActionButton>
          </div>
        )}
        {canDelete && (
          <div className="row">
            <div>
              <strong>{t("serverDetail.danger.deleteTitle")}</strong>
              <div className="desc">{t("serverDetail.danger.deleteDesc")}</div>
              {deleteHeld && (
                <div className="field-hint" id={deleteHeldId}>
                  {t(
                    server.assigned_worker_id === null
                      ? "serverDetail.danger.deleteNotAtRest"
                      : refusal === null
                        ? "serverDetail.danger.deleteAwaitsRelease"
                        : serverAssignedKey(refusal),
                  )}
                </div>
              )}
            </div>
            <button
              type="button"
              className="btn danger"
              disabled={deleteHeld}
              aria-describedby={deleteHeld ? deleteHeldId : undefined}
              onClick={() => setConfirmOpen(true)}
            >
              {t("serverDetail.danger.deleteButton")}
            </button>
          </div>
        )}
      </div>

      <ConfirmDialog
        open={confirmOpen}
        title={t("serverDetail.delete.dialogTitle")}
        body={t("serverDetail.delete.dialogBody")}
        confirmPhrase={server.name}
        confirmLabel={t("serverDetail.delete.confirm")}
        promptLabel={t("serverDetail.delete.prompt")}
        onConfirm={() => remove.mutate()}
        onClose={() => setConfirmOpen(false)}
      />
    </section>
  );
}

function ConfigEditor({
  rows,
  disabled,
  serverName,
  onChange,
}: {
  rows: ConfigRow[];
  disabled: boolean;
  serverName: string;
  onChange: (rows: ConfigRow[]) => void;
}) {
  const update = (i: number, patch: Partial<ConfigRow>) =>
    onChange(rows.map((r, j) => (j === i ? { ...r, ...patch } : r)));
  return (
    <div className="field config-editor">
      <span>{t("serverDetail.settings.config")}</span>
      <span className="field-hint">
        {t("serverDetail.settings.configHint")}
      </span>
      {rows.map((row, i) => {
        const motd = row.key.trim() === MOTD_KEY;
        return (
          // biome-ignore lint/suspicious/noArrayIndexKey: positional override rows freely reordered/removed; a key-derived id would collide on duplicate/blank keys.
          <div className={motd ? "config-row motd-row" : "config-row"} key={i}>
            <input
              type="text"
              aria-label={t("serverDetail.settings.configKey")}
              placeholder={t("serverDetail.settings.configKey")}
              value={row.key}
              disabled={disabled}
              onChange={(e) => update(i, { key: e.target.value })}
            />
            {!motd && (
              <input
                type="text"
                aria-label={t("serverDetail.settings.configValue")}
                placeholder={t("serverDetail.settings.configValue")}
                value={row.value}
                disabled={disabled}
                onChange={(e) => update(i, { value: e.target.value })}
              />
            )}
            <button
              type="button"
              className="btn sm ghost"
              disabled={disabled}
              onClick={() => onChange(rows.filter((_, j) => j !== i))}
            >
              {t("serverDetail.settings.configRemove")}
            </button>
            {motd && (
              <MotdEditor
                value={row.value}
                serverName={serverName}
                disabled={disabled}
                onChange={(value) => update(i, { value })}
              />
            )}
          </div>
        );
      })}
      <button
        type="button"
        className="btn sm"
        disabled={disabled}
        onClick={() => onChange([...rows, { key: "", value: "" }])}
      >
        {t("serverDetail.settings.configAdd")}
      </button>
      {!rows.some((row) => row.key.trim() === MOTD_KEY) && (
        <button
          type="button"
          className="btn sm"
          disabled={disabled}
          onClick={() => onChange([...rows, { key: MOTD_KEY, value: "" }])}
        >
          {t("motd.add")}
        </button>
      )}
    </div>
  );
}

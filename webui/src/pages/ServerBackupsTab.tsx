/**
 * Server detail — Backups tab (WEBUI_SPEC.md 6.7).
 *
 * Stats header (count / total size / newest / oldest), a backups table with
 * per-row download / restore / delete, a create button (works while running —
 * the API takes the save-all + snapshot path), and an upload picker. Backup
 * cadence is not configured here: it is a first-class `backup` schedule on the
 * general scheduler, so the tab only points `backup:schedule` holders at the
 * Schedules surface. Those same holders also get the scheduled-backup retention
 * editor (keep-N / tiered / clear), which prunes only `scheduled` backups.
 *
 * Restore requires the server at rest, by `atRestWriteRefusal`: under a stopped
 * intent and reading stopped, crashed or unknown (the API answers 409
 * `server_not_stopped` otherwise), and released by the stop's Worker (409
 * `server_assigned`). Rather than a fragile auto-chain, the restore dialog
 * explains the requirement, offers a one-click stop while the server is not at
 * rest, and asks the user to retry once it is — the honest two-step
 * (WEBUI_SPEC.md 6.7).
 */

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useId, useRef, useState } from "react";
import { backupStatsKey, backupsKey } from "../api/backupQueryKeys.ts";
import {
  ApiError,
  api,
  isUploadAbortError,
  postFormWithProgress,
} from "../api/client.ts";
import { saveUrlAs } from "../api/download.ts";
import { MAX_RETENTION_COUNT } from "../api/limits.ts";
import { apiPath } from "../api/path.ts";
import type { components } from "../api/schema";
import { ActionButton } from "../components/ActionControl.tsx";
import { ConfirmDialog } from "../components/ConfirmDialog.tsx";
import {
  FieldError,
  type FormError,
  fieldErrorProps,
} from "../components/FieldError.tsx";
import { Modal } from "../components/Modal.tsx";
import { ResizableTable } from "../components/ResizableColumns.tsx";
import { revealFocused } from "../components/revealFocused.ts";
import { useToast } from "../components/Toast.tsx";
import { UploadProgressList } from "../components/UploadProgress.tsx";
import { useServerToast } from "../components/useServerToast.ts";
import { trackUpload } from "../components/useUploadProgress.ts";
import { formatDateTime, humanizeBytes, shortId } from "../format.ts";
import { type TranslationKey, t } from "../i18n/index.ts";
import type { Can } from "../permissions/useCan.ts";
import { useOnForbidden } from "../permissions/useOnForbidden.ts";
import { classifyQueryResult } from "../queryState.ts";
import { lifecycleErrorMessage } from "./lifecycleErrors.ts";
import {
  backupErrorDetail,
  backupErrorPresentation,
  backupRestoreErrorPresentation,
} from "./serverBackupsErrorPresentation.ts";
import { serverKey } from "./serverKey.ts";
import {
  atRestWriteRefusal,
  type FinalSnapshotRefusal,
  finalSnapshotRefusal,
  normalizeState,
  serverAssignedKey,
} from "./serverState.ts";
import { gotNoAnswer, type WatchedBody, watchBody } from "./unanswered.ts";
import {
  backupsGrowUnbounded,
  UnboundedBackupsWarning,
} from "./unboundedBackups.tsx";
import { serversKey } from "./useCommunityEvents.ts";

type ServerResponse = components["schemas"]["ServerResponse"];
type BackupResponse = components["schemas"]["BackupResponse"];
type RetentionPolicyBody = components["schemas"]["RetentionPolicyBody"];

// The message reads only an API problem's status and reason; a failure that is
// not an API problem (a network error) takes the fallback.
function backupErrorKey(
  error: unknown,
  fallback?: TranslationKey,
  refusal?: FinalSnapshotRefusal | null,
): TranslationKey {
  const problem = error instanceof ApiError ? error : undefined;
  return backupErrorPresentation(
    problem?.status,
    problem?.reason,
    fallback,
    refusal,
  );
}

export function ServerBackupsTab({
  server,
  communityId,
  can,
}: {
  server: ServerResponse;
  communityId: string;
  can: Can;
}) {
  // What the backup writers can write: 8 GiB plus 8 MiB.
  const MAX_UPLOAD_BYTES = 8 * 1024 * 1024 * 1024 + 8 * 1024 * 1024;
  const serverId = server.id;
  const { showToast } = useToast();
  const onForbidden = useOnForbidden();
  const queryClient = useQueryClient();
  const fileInput = useRef<HTMLInputElement>(null);
  const [restoreTarget, setRestoreTarget] = useState<BackupResponse | null>(
    null,
  );
  const [deleteTarget, setDeleteTarget] = useState<BackupResponse | null>(null);

  const canRead = can("backup:read", { serverId });
  const canCreate = can("backup:create", { serverId });
  const canRestore = can("backup:restore", { serverId });
  const canDelete = can("backup:delete", { serverId });
  // Scheduled backups are a first-class `backup` schedule managed on the
  // Schedules surface; holders of `backup:schedule` are pointed there.
  const canSchedule = can("backup:schedule", { serverId });
  // The restore dialog's one-click stop hits the lifecycle stop endpoint, gated
  // on server:stop. Without it the user must ask an operator to stop the server.
  const canStop = can("server:stop", { serverId });

  const writeRefusal = atRestWriteRefusal(
    normalizeState(server.observed_state),
    normalizeState(server.desired_state),
    server.assigned_worker_id !== null,
  );
  // The API takes a restore from a server at rest under a stopped intent,
  // crashed or unknown as well as stopped.
  const stopped = writeRefusal !== "not_at_rest";
  // A stop holds its Worker until the final snapshot settles, and the API
  // refuses a restore and a manual backup until the release (409
  // server_assigned): the server reads stopped by then, so the dialog holds its
  // confirm and the toolbar holds Create. A running server's Create stays
  // offered: it takes the snapshot path.
  const held = writeRefusal === "server_assigned";
  const refusal = finalSnapshotRefusal(server.final_snapshot_refusal);
  const createHeldId = useId();

  const onError = (error: unknown) => {
    if (onForbidden(error)) {
      return;
    }
    const problem = error instanceof ApiError ? error : undefined;
    showToast(
      t(backupErrorKey(error, undefined, refusal)),
      "error",
      undefined,
      backupErrorDetail(problem?.reason, problem?.detail),
    );
  };

  // A create or a whole upload that no answer came back for may still be saved.
  const onSaveError = (error: unknown) => {
    const problem = error instanceof ApiError ? error : undefined;
    if (gotNoAnswer(problem?.status, problem?.reason)) {
      showToast(t("backups.error.saveNoAnswer"), "error");
      return;
    }
    onError(error);
  };

  const statsQuery = useQuery({
    queryKey: backupStatsKey(communityId, serverId),
    enabled: canRead,
    queryFn: ({ signal }) =>
      api.get(
        apiPath(
          "/api/communities/{community_id}/servers/{server_id}/backups/statistics",
          { community_id: communityId, server_id: serverId },
        ),
        { signal },
      ),
  });

  const listQuery = useQuery({
    queryKey: backupsKey(communityId, serverId),
    enabled: canRead,
    queryFn: ({ signal }) =>
      api.get(
        apiPath("/api/communities/{community_id}/servers/{server_id}/backups", {
          community_id: communityId,
          server_id: serverId,
        }),
        { signal },
      ),
  });

  const refresh = () => {
    queryClient.invalidateQueries({
      queryKey: backupsKey(communityId, serverId),
    });
    queryClient.invalidateQueries({
      queryKey: backupStatsKey(communityId, serverId),
    });
  };

  // A backup the API no longer has, such as one a keep-last prune deleted after
  // the list was read: no retry can reach it, so the list is read again.
  const onRowError = (error: unknown) => {
    if (error instanceof ApiError && error.reason === "not_found") {
      showToast(t("backups.error.gone"), "error");
      refresh();
      return;
    }
    onError(error);
  };

  const create = useMutation({
    mutationFn: () =>
      api.post(
        apiPath("/api/communities/{community_id}/servers/{server_id}/backups", {
          community_id: communityId,
          server_id: serverId,
        }),
      ),
    onSuccess: () => {
      showToast(t("backups.created"), "success");
      refresh();
    },
    onError: (error) => {
      // A crashed server is neither starting nor stopping, and waiting may
      // never settle it: the stop is the remedy.
      if (
        error instanceof ApiError &&
        error.reason === "server_unsettled" &&
        normalizeState(server.observed_state) === "crashed"
      ) {
        showToast(t("backups.error.crashed"), "error");
        return;
      }
      onSaveError(error);
    },
  });

  const upload = useMutation({
    mutationFn: ({ file, body }: { file: File; body: WatchedBody }) => {
      const form = new FormData();
      form.append("file", file);
      return trackUpload(file, (onProgress, signal) =>
        postFormWithProgress(
          apiPath(
            "/api/communities/{community_id}/servers/{server_id}/backups/upload",
            { community_id: communityId, server_id: serverId },
          ),
          form,
          body.watch(onProgress),
          signal,
        ),
      );
    },
    onSuccess: () => {
      showToast(t("backups.uploaded"), "success");
      refresh();
    },
    onError: (error, { body }) => {
      if (isUploadAbortError(error)) return;
      (body.sent ? onSaveError : onError)(error);
    },
  });

  // A backup archive can be multi-GB, so it must never be buffered into a Blob
  // just to attach the Bearer header: mint a short-lived self-authenticating
  // URL and hand it to the browser, which streams it to disk. The grant lives
  // 30 s by default, so minting and clicking are one step — never minted ahead
  // of time or cached.
  const download = useMutation({
    mutationFn: async (backup: BackupResponse) => {
      const grant = await api.post(
        apiPath(
          "/api/communities/{community_id}/servers/{server_id}/backups/{backup_id}/download-grant",
          {
            community_id: communityId,
            server_id: serverId,
            backup_id: backup.id,
          },
        ),
      );
      saveUrlAs(grant.download_url, `${backup.id}.tar.gz`);
    },
    onError: onRowError,
  });

  const remove = useMutation({
    mutationFn: (backup: BackupResponse) =>
      api.delete(
        apiPath(
          "/api/communities/{community_id}/servers/{server_id}/backups/{backup_id}",
          {
            community_id: communityId,
            server_id: serverId,
            backup_id: backup.id,
          },
        ),
      ),
    onSuccess: () => {
      showToast(t("backups.deleted"), "success");
      refresh();
    },
    onError: onRowError,
  });

  if (!canRead) {
    return <p className="sub">{t("backups.noRead")}</p>;
  }
  // The listing is the primary content; its loading/error drive the whole tab.
  // Statistics is secondary and handled inline below, so a stats-only failure
  // does not blank a healthy listing.
  const listState = classifyQueryResult(listQuery);
  if (listState.kind === "pending") {
    return <p className="sub">{t("backups.loading")}</p>;
  }
  // Error only when there is nothing to show (an initial load failed). A
  // failed background refetch retains `data`, so the cached page keeps
  // rendering through transient API blips. Route the error through the
  // presentation contract so a specific reason (e.g. storage_unavailable)
  // reaches the user instead of the generic load message.
  if (listState.kind === "error") {
    return (
      <p className="field-error">
        {t(backupErrorKey(listQuery.error, "backups.loadError"))}
      </p>
    );
  }

  const stats = statsQuery.data;
  const backups = listState.data.backups;
  const busy = create.isPending || upload.isPending;

  return (
    <section className="backups">
      {/* Statistics is secondary: a failure here must not blank the listing.
          While it is still loading render nothing (transient — it resolves
          alongside the listing); on failure surface its reason in the slot
          rather than discarding the message. */}
      {statsQuery.isPending ? null : stats === undefined ? (
        <p className="field-error backups-stats-error">
          {t(backupErrorKey(statsQuery.error, "backups.stats.loadError"))}
        </p>
      ) : (
        <div className="card metrics-strip backups-stats">
          <Stat labelKey="backups.stat.count" value={String(stats.count)} />
          <Stat
            labelKey="backups.stat.totalSize"
            value={humanizeBytes(stats.total_bytes)}
            // total_bytes sums only backups with a recorded size; legacy
            // NULL-size rows are excluded. Flag the figure as partial so it is
            // not misread as full usage.
            hint={
              stats.unknown_size_count > 0
                ? t("backups.stat.totalSizePartial")
                : undefined
            }
          />
          <Stat
            labelKey="backups.stat.newest"
            value={
              stats.newest !== null
                ? formatDateTime(stats.newest)
                : t("backups.none")
            }
          />
          <Stat
            labelKey="backups.stat.oldest"
            value={
              stats.oldest !== null
                ? formatDateTime(stats.oldest)
                : t("backups.none")
            }
          />
        </div>
      )}

      <div className="backups-toolbar">
        {canCreate && (
          <>
            <ActionButton
              type="button"
              className="btn primary"
              disabled={busy || held}
              aria-describedby={held ? createHeldId : undefined}
              onClick={() => create.mutate()}
            >
              {t("backups.create")}
            </ActionButton>
            <ActionButton
              type="button"
              className="btn"
              disabled={busy}
              onClick={() => fileInput.current?.click()}
            >
              {t("backups.upload")}
            </ActionButton>
            <input
              ref={fileInput}
              type="file"
              hidden
              aria-label={t("backups.upload")}
              onChange={(e) => {
                const file = e.target.files?.[0];
                if (file !== undefined) {
                  if (file.size > MAX_UPLOAD_BYTES) {
                    showToast(t("backups.error.tooLarge"), "error");
                  } else {
                    upload.mutate({ file, body: watchBody(file.size) });
                  }
                }
                e.target.value = "";
              }}
            />
            {held && (
              <span className="field-hint" id={createHeldId}>
                {t(serverAssignedKey(refusal))}
              </span>
            )}
          </>
        )}
      </div>

      {backupsGrowUnbounded(server) && (
        <UnboundedBackupsWarning>
          {canSchedule && (
            <span>{t("backups.retention.unboundedSetBelow")}</span>
          )}
        </UnboundedBackupsWarning>
      )}

      {canSchedule && (
        <div className="card backups-retention">
          <p className="sub backups-schedule-note">
            {t("backups.schedule.movedNote")}
          </p>
          <RetentionEditor
            key={retentionKey(server.backup_retention)}
            server={server}
            communityId={communityId}
            onError={onError}
          />
        </div>
      )}

      <UploadProgressList />

      <div className="card backups-table" ref={revealFocused}>
        <ResizableTable storageKey="mcsd.colw.backups" className="data">
          <thead>
            <tr>
              <th>{t("backups.col.created")}</th>
              <th>{t("backups.col.source")}</th>
              <th>{t("backups.col.condition")}</th>
              <th>{t("backups.col.size")}</th>
              <th>{t("backups.col.creator")}</th>
              <th />
            </tr>
          </thead>
          <tbody>
            {backups.length === 0 ? (
              <tr>
                <td colSpan={6} className="sub">
                  {t("backups.empty")}
                </td>
              </tr>
            ) : (
              backups.map((backup) => (
                <tr key={backup.id}>
                  <td>{formatDateTime(backup.created_at)}</td>
                  <td>
                    <span className="badge">{sourceLabel(backup.source)}</span>
                  </td>
                  <td>
                    <HealthBadge health={backup.health} />
                  </td>
                  <td className="num">
                    {backup.size_bytes !== null
                      ? humanizeBytes(backup.size_bytes)
                      : t("backups.unknownSize")}
                  </td>
                  {/* A narrow column cuts a long name, so the title holds the
                      name in full as well as the creator's id. */}
                  <td
                    title={
                      backup.created_by_username != null
                        ? `${backup.created_by_username}\n${backup.created_by}`
                        : (backup.created_by ?? undefined)
                    }
                  >
                    {backup.created_by_username ??
                      (backup.created_by !== null
                        ? shortId(backup.created_by)
                        : t("backups.unknownCreator"))}
                  </td>
                  <td className="row-actions">
                    {/* Disabled while any mint is in flight, so a double-click
                        cannot mint two grants and save twice. */}
                    <ActionButton
                      type="button"
                      className="btn sm"
                      disabled={download.isPending}
                      onClick={() => download.mutate(backup)}
                    >
                      {t("backups.download")}
                    </ActionButton>
                    {canRestore && (
                      // An unreadable backup cannot be restored, forced or not,
                      // so the action is disabled and says why.
                      <button
                        type="button"
                        className="btn sm"
                        disabled={backup.health === "unreadable"}
                        title={
                          backup.health === "unreadable"
                            ? t("backups.restoreUnavailableUnreadable")
                            : undefined
                        }
                        onClick={() => setRestoreTarget(backup)}
                      >
                        {t("backups.restore")}
                      </button>
                    )}
                    {canDelete && (
                      <button
                        type="button"
                        className="btn sm danger"
                        onClick={() => setDeleteTarget(backup)}
                      >
                        {t("backups.delete")}
                      </button>
                    )}
                  </td>
                </tr>
              ))
            )}
          </tbody>
        </ResizableTable>
      </div>

      {restoreTarget !== null && (
        <RestoreDialog
          backup={restoreTarget}
          server={server}
          communityId={communityId}
          stopped={stopped}
          held={held}
          canStop={canStop}
          onDone={refresh}
          onClose={() => setRestoreTarget(null)}
        />
      )}

      <ConfirmDialog
        open={deleteTarget !== null}
        title={t("backups.deleteDialog.title")}
        body={t("backups.deleteDialog.body")}
        confirmPhrase={t("backups.deleteDialog.phrase")}
        confirmLabel={t("backups.deleteDialog.confirm")}
        promptLabel={t("backups.deleteDialog.prompt")}
        onConfirm={() => {
          const target = deleteTarget;
          setDeleteTarget(null);
          if (target !== null) {
            remove.mutate(target);
          }
        }}
        onClose={() => setDeleteTarget(null)}
      />
    </section>
  );
}

// The backup `source` values the backend records (the BackupSource enum in api
// servers/domain/backup.py), mapped to their label keys.
const SOURCE_LABEL_KEY: Record<string, TranslationKey> = {
  manual: "backups.source.manual",
  scheduled: "backups.source.scheduled",
  event: "backups.source.event",
  uploaded: "backups.source.uploaded",
};

// A backup's origin in the active locale; a source not mapped here is shown as
// the API sent it.
function sourceLabel(source: string): string {
  const key = SOURCE_LABEL_KEY[source];
  return key === undefined ? source : t(key);
}

// Condition badge driven by the API `health` field. A healthy backup renders
// nothing — only the at-risk states (quarantined / unreadable / unknown, and
// any future value, which reads as unknown) earn a badge, so a clean list stays
// quiet. Each badge carries a plain-language hover title; no internal jargon
// leaks. Unreadable is kept apart from quarantined because the remedy differs:
// a damaged world can still be force-restored, an unreadable backup cannot.
// A title of more than one part shows each on its own line, the lead first.
const HEALTH_BADGES: Record<
  string,
  {
    className: string;
    label: TranslationKey;
    title: readonly TranslationKey[];
  }
> = {
  quarantined: {
    className: "health-quarantined",
    label: "backups.health.quarantined",
    title: ["backups.health.quarantinedTitle"],
  },
  unreadable: {
    className: "health-unreadable",
    label: "backups.health.unreadable",
    title: [
      "backups.health.unreadableTitle.lead",
      "backups.health.unreadableTitle.recheck",
    ],
  },
};
const UNKNOWN_BADGE = {
  className: "health-unknown",
  label: "backups.health.unknown",
  title: ["backups.health.unknownTitle"],
} as const;

function HealthBadge({ health }: { health: string }) {
  if (health === "healthy") {
    return null;
  }
  const badge = HEALTH_BADGES[health] ?? UNKNOWN_BADGE;
  return (
    <span
      className={`badge ${badge.className}`}
      title={badge.title.map((key) => t(key)).join("\n")}
    >
      {t(badge.label)}
    </span>
  );
}

function Stat({
  labelKey,
  value,
  hint,
}: {
  labelKey: TranslationKey;
  value: string;
  hint?: string;
}) {
  return (
    <div className="metric">
      <div className="metric-label">{t(labelKey)}</div>
      <div className="metric-value">
        {value}
        {hint !== undefined && <span className="metric-unit"> ({hint})</span>}
      </div>
    </div>
  );
}

type RetentionMode = "none" | "keepLast" | "tiered";

/** Remount key: give the editor fresh state whenever the persisted policy changes. */
function retentionKey(policy: ServerResponse["backup_retention"]): string {
  return JSON.stringify(policy ?? null);
}

/** Read the persisted (loosely typed) policy into an editor mode + field strings. */
function readRetention(policy: ServerResponse["backup_retention"]): {
  mode: RetentionMode;
  keepLast: string;
  daily: string;
  weekly: string;
  monthly: string;
} {
  const p = (policy ?? {}) as RetentionPolicyBody;
  const str = (v: number | null | undefined) =>
    typeof v === "number" ? String(v) : "";
  if (typeof p.keep_last === "number") {
    return {
      mode: "keepLast",
      keepLast: String(p.keep_last),
      daily: "",
      weekly: "",
      monthly: "",
    };
  }
  if (
    typeof p.daily === "number" ||
    typeof p.weekly === "number" ||
    typeof p.monthly === "number"
  ) {
    return {
      mode: "tiered",
      keepLast: "",
      daily: str(p.daily),
      weekly: str(p.weekly),
      monthly: str(p.monthly),
    };
  }
  return { mode: "none", keepLast: "", daily: "", weekly: "", monthly: "" };
}

/**
 * Parse a tier field: blank counts as 0; a non-integer, a negative, or a count
 * over {@link MAX_RETENTION_COUNT} is invalid.
 */
function tierValue(raw: string): number | null {
  if (raw.trim() === "") return 0;
  const n = Number(raw);
  return Number.isInteger(n) && n >= 0 && n <= MAX_RETENTION_COUNT ? n : null;
}

// The scheduled-backup retention policy, gated on backup:schedule. Three
// shapes: none (Save clears via DELETE), keep-N (PUT {keep_last}), and tiered
// (PUT {daily, weekly, monthly}). It prunes ONLY `scheduled` backups. The
// editor is keyed on the persisted policy so a save remounts it with the stored
// value; nothing mutates on mount. The client-side check mirrors the API's
// keep_last >= 1 XOR (each tier >= 0, at least one > 0) rule, with the server's
// invalid_retention_policy as a backstop, and the API's bound of
// MAX_RETENTION_COUNT on each count.
function RetentionEditor({
  server,
  communityId,
  onError,
}: {
  server: ServerResponse;
  communityId: string;
  onError: (error: unknown) => void;
}) {
  const { showToast } = useToast();
  const queryClient = useQueryClient();
  const initial = readRetention(server.backup_retention);
  const hasPolicy = server.backup_retention != null;
  const [mode, setMode] = useState<RetentionMode>(initial.mode);
  const [keepLast, setKeepLast] = useState(initial.keepLast);
  const [daily, setDaily] = useState(initial.daily);
  const [weekly, setWeekly] = useState(initial.weekly);
  const [monthly, setMonthly] = useState(initial.monthly);
  const [error, setError] = useState<FormError<
    "keepLast" | "daily" | "weekly" | "monthly"
  > | null>(null);
  const errorId = useId();

  const retentionPath = apiPath(
    "/api/communities/{community_id}/servers/{server_id}/backups/retention",
    { community_id: communityId, server_id: server.id },
  );

  // The status frame of the write carries the policy into the cached server and
  // normally lands before the response: the server is read again only when it
  // has not, as while the socket is down.
  const onWritten = (policy: ServerResponse["backup_retention"]) => {
    const key = serverKey(communityId, server.id);
    const cached =
      queryClient.getQueryData<ServerResponse>(key)?.backup_retention;
    if (
      JSON.stringify(readRetention(cached)) !==
      JSON.stringify(readRetention(policy))
    ) {
      queryClient.invalidateQueries({ queryKey: key });
    }
    queryClient.invalidateQueries({ queryKey: serversKey(communityId) });
  };

  const onMutationError = (err: unknown) => {
    if (err instanceof ApiError && err.reason === "invalid_retention_policy") {
      setError({ message: t("backups.retention.error.invalid"), fields: [] });
      return;
    }
    onError(err);
  };

  const save = useMutation({
    mutationFn: (body: RetentionPolicyBody) =>
      api.put(retentionPath, { body: JSON.stringify(body) }),
    onSuccess: (policy) => {
      showToast(t("backups.retention.saved"), "success");
      onWritten(policy);
      // The PUT starts a prune of the scheduled backups, which runs on after it
      // answers, so the backups table and stats strip refetch too: they show
      // what the prune has deleted so far, and a later refetch the rest. The
      // list's key is a prefix of the statistics', so this covers both.
      queryClient.invalidateQueries({
        queryKey: backupsKey(communityId, server.id),
      });
    },
    onError: onMutationError,
  });

  const clear = useMutation({
    mutationFn: () => api.delete(retentionPath),
    onSuccess: () => {
      showToast(t("backups.retention.cleared"), "success");
      onWritten(null);
    },
    onError: onMutationError,
  });

  const submit = () => {
    setError(null);
    if (mode === "none") {
      clear.mutate();
      return;
    }
    if (mode === "keepLast") {
      const n = Number(keepLast);
      if (
        keepLast.trim() === "" ||
        !Number.isInteger(n) ||
        n < 1 ||
        n > MAX_RETENTION_COUNT
      ) {
        setError({
          message: t("backups.retention.error.keepLast", {
            max: MAX_RETENTION_COUNT,
          }),
          fields: ["keepLast"],
        });
        return;
      }
      save.mutate({ keep_last: n });
      return;
    }
    const d = tierValue(daily);
    const w = tierValue(weekly);
    const m = tierValue(monthly);
    if (d === null || w === null || m === null || d + w + m === 0) {
      // With every count valid, what is wrong is that they are all 0.
      const allZero = d !== null && w !== null && m !== null;
      setError({
        message: t("backups.retention.error.tiered", {
          max: MAX_RETENTION_COUNT,
        }),
        fields: [
          ...(allZero || d === null ? (["daily"] as const) : []),
          ...(allZero || w === null ? (["weekly"] as const) : []),
          ...(allZero || m === null ? (["monthly"] as const) : []),
        ],
      });
      return;
    }
    save.mutate({ daily: d, weekly: w, monthly: m });
  };

  const busy = save.isPending || clear.isPending;
  // "none" with no stored policy is a no-op — skip the pointless DELETE.
  const disabled = busy || (mode === "none" && !hasPolicy);

  return (
    <div className="backups-retention-editor">
      <span className="field-inline">
        {t("backups.retention.modeLabel")}
        {/* aria-label: a select wrapped by its label text would fold the option
            texts into the accessible name — set it explicitly instead. */}
        <select
          aria-label={t("backups.retention.modeLabel")}
          value={mode}
          onChange={(e) => {
            setMode(e.target.value as RetentionMode);
            setError(null);
          }}
        >
          <option value="none">{t("backups.retention.mode.none")}</option>
          <option value="keepLast">
            {t("backups.retention.mode.keepLast")}
          </option>
          <option value="tiered">{t("backups.retention.mode.tiered")}</option>
        </select>
      </span>

      {mode === "keepLast" && (
        <span className="field-inline">
          {t("backups.retention.keepLastLabel")}
          <input
            type="number"
            min={1}
            max={MAX_RETENTION_COUNT}
            aria-label={t("backups.retention.keepLastLabel")}
            aria-required
            {...fieldErrorProps(error?.fields.includes("keepLast") && errorId)}
            value={keepLast}
            onChange={(e) => setKeepLast(e.target.value)}
          />
        </span>
      )}

      {mode === "tiered" && (
        <span className="backups-retention-tiers">
          <span className="field-inline">
            {t("backups.retention.dailyLabel")}
            <input
              type="number"
              min={0}
              max={MAX_RETENTION_COUNT}
              aria-label={t("backups.retention.dailyLabel")}
              {...fieldErrorProps(error?.fields.includes("daily") && errorId)}
              value={daily}
              onChange={(e) => setDaily(e.target.value)}
            />
          </span>
          <span className="field-inline">
            {t("backups.retention.weeklyLabel")}
            <input
              type="number"
              min={0}
              max={MAX_RETENTION_COUNT}
              aria-label={t("backups.retention.weeklyLabel")}
              {...fieldErrorProps(error?.fields.includes("weekly") && errorId)}
              value={weekly}
              onChange={(e) => setWeekly(e.target.value)}
            />
          </span>
          <span className="field-inline">
            {t("backups.retention.monthlyLabel")}
            <input
              type="number"
              min={0}
              max={MAX_RETENTION_COUNT}
              aria-label={t("backups.retention.monthlyLabel")}
              {...fieldErrorProps(error?.fields.includes("monthly") && errorId)}
              value={monthly}
              onChange={(e) => setMonthly(e.target.value)}
            />
          </span>
        </span>
      )}

      <ActionButton
        type="button"
        className="btn sm"
        disabled={disabled}
        onClick={submit}
      >
        {t("backups.retention.save")}
      </ActionButton>

      <p className="sub backups-retention-hint">
        {t(
          mode === "tiered"
            ? "backups.retention.tieredHint"
            : "backups.retention.hint",
        )}
      </p>
      {mode !== "none" && (
        <p className="sub backups-retention-hint hint-secondary">
          {t("backups.retention.damagedAndUnknownHint")}
        </p>
      )}
      {error !== null && (
        <FieldError
          id={errorId}
          className="field-error backups-retention-error"
        >
          {error.message}
        </FieldError>
      )}
    </div>
  );
}

// Restore is at-rest-only, by `atRestWriteRefusal`. While the server is not at
// rest this dialog explains the requirement and offers a one-click stop; the
// user retries restore once it has settled (the honest two-step — no
// auto-chain). At rest it is a typed-confirm restore, whose confirm is held,
// with the reason, while the stop's Worker is still assigned. A 409
// server_not_stopped (state changed mid-flight) is surfaced specifically.
//
// A quarantined backup (health === "quarantined") is known-damaged: the restore
// is gated behind an extra explicit acknowledgement and sent with force=true,
// the operator override the API requires for a corrupt backup. A healthy (or
// unknown) backup takes the typed-confirm path with no force, until the API
// refuses it as corrupt (500 working_set_corrupt) and quarantines it: the
// dialog then turns to the forced restore, and the list is read again so the
// row shows Damaged.
function RestoreDialog({
  backup,
  server,
  communityId,
  stopped,
  held,
  canStop,
  onDone,
  onClose,
}: {
  backup: BackupResponse;
  server: ServerResponse;
  communityId: string;
  stopped: boolean;
  held: boolean;
  canStop: boolean;
  onDone: () => void;
  onClose: () => void;
}) {
  const { showToast } = useToast();
  const showServerToast = useServerToast();
  const onForbidden = useOnForbidden();
  const queryClient = useQueryClient();
  const [typed, setTyped] = useState("");
  const [acknowledged, setAcknowledged] = useState(false);
  const [refusedCorrupt, setRefusedCorrupt] = useState(false);
  const phrase = t("backups.restoreDialog.phrase");
  const quarantined = backup.health === "quarantined" || refusedCorrupt;
  const heldId = useId();

  const invalidateServer = () => {
    queryClient.invalidateQueries({
      queryKey: serverKey(communityId, server.id),
    });
    queryClient.invalidateQueries({ queryKey: serversKey(communityId) });
  };

  const restorePath = apiPath(
    "/api/communities/{community_id}/servers/{server_id}/backups/{backup_id}/restore",
    {
      community_id: communityId,
      server_id: server.id,
      backup_id: backup.id,
    },
  );

  const restore = useMutation({
    mutationFn: () =>
      // force=true is the operator override the API requires to restore a
      // known-corrupt backup; a healthy backup restores without it. The query
      // suffix keeps the schema-literal path type via the cast.
      api.post(
        quarantined
          ? (`${restorePath}?force=true` as typeof restorePath)
          : restorePath,
      ),
    // The Bedrock address in the page header follows the restored plugins. A
    // restore that answers with an error may have published too.
    onSettled: invalidateServer,
    onSuccess: () => {
      showToast(t("backups.restored"), "success");
      onDone();
    },
    onError: (error) => {
      if (onForbidden(error)) {
        return;
      }
      const problem = error instanceof ApiError ? error : undefined;
      // No retry can restore a backup the API no longer has.
      if (problem?.reason === "not_found") {
        showToast(t("backups.error.gone"), "error");
        onDone();
        return;
      }
      if (problem?.reason === "working_set_corrupt") {
        setRefusedCorrupt(true);
        onDone();
      }
      // The API has recorded the backup unreadable, so no retry can restore it:
      // the list is read again and the row shows it. One the platform keys
      // would take past 4 MiB is not recorded, and its row stays as it was.
      if (problem?.reason === "backup_unreadable") {
        onDone();
      }
      showToast(
        t(
          backupRestoreErrorPresentation(
            problem?.status,
            problem?.reason,
            problem?.detail,
          ),
        ),
        "error",
        undefined,
        backupErrorDetail(problem?.reason, problem?.detail),
      );
    },
  });

  // The callbacks of a `mutate` call do not run once the dialog has closed, so an
  // answer never closes another backup's dialog, opened since.
  const sendRestore = () =>
    restore.mutate(undefined, {
      onSuccess: onClose,
      onError: (error) => {
        // The rest of the errors leave a retry open.
        if (
          error instanceof ApiError &&
          (error.status === 403 ||
            error.reason === "not_found" ||
            error.reason === "backup_unreadable")
        ) {
          onClose();
        }
      },
    });

  // A lifecycle stop: its toasts name the server, as the header's do, and word
  // its failures as the header's do, a held server's apart.
  const stop = useMutation({
    mutationFn: () =>
      api.post(
        apiPath("/api/communities/{community_id}/servers/{server_id}/stop", {
          community_id: communityId,
          server_id: server.id,
        }),
      ),
    onSuccess: () => {
      showServerToast(server, t("backups.restoreDialog.stopping"), "success");
      invalidateServer();
    },
    onError: (error) => {
      if (onForbidden(error, { server })) {
        return;
      }
      showServerToast(
        server,
        t(
          lifecycleErrorMessage(
            error,
            "stop",
            finalSnapshotRefusal(server.final_snapshot_refusal),
          ),
        ),
        "error",
      );
    },
  });

  return (
    <Modal
      open={true}
      title={t("backups.restoreDialog.title")}
      onClose={onClose}
      footer={
        <>
          <button type="button" className="btn ghost" onClick={onClose}>
            {t("common.cancel")}
          </button>
          {stopped ? (
            <button
              type="button"
              className="btn danger"
              disabled={
                typed !== phrase ||
                (quarantined && !acknowledged) ||
                restore.isPending ||
                held
              }
              aria-describedby={held ? heldId : undefined}
              onClick={sendRestore}
            >
              {t(
                quarantined
                  ? "backups.restoreDialog.damagedConfirm"
                  : "backups.restoreDialog.confirm",
              )}
            </button>
          ) : (
            canStop && (
              <button
                type="button"
                className="btn"
                disabled={stop.isPending}
                onClick={() => stop.mutate()}
              >
                {t("backups.restoreDialog.stop")}
              </button>
            )
          )}
        </>
      }
    >
      {stopped ? (
        <>
          {quarantined && (
            <p className="restore-damaged-warning">
              {t("backups.restoreDialog.damagedWarning")}
            </p>
          )}
          <p>{t("backups.restoreDialog.body")}</p>
          <label className="field">
            {t("backups.restoreDialog.prompt")}
            <input
              type="text"
              value={typed}
              placeholder={phrase}
              onChange={(e) => setTyped(e.target.value)}
            />
          </label>
          {quarantined && (
            <label className="restore-ack-row">
              <input
                type="checkbox"
                checked={acknowledged}
                onChange={(e) => setAcknowledged(e.target.checked)}
              />
              {t("backups.restoreDialog.damagedAck")}
            </label>
          )}
          {held && (
            <p className="field-hint" id={heldId}>
              {t(
                serverAssignedKey(
                  finalSnapshotRefusal(server.final_snapshot_refusal),
                ),
              )}
            </p>
          )}
        </>
      ) : (
        <>
          <p>{t("backups.restoreDialog.blocked")}</p>
          <p className="sub">
            {t(
              canStop
                ? "backups.restoreDialog.blockedHint"
                : "backups.restoreDialog.blockedNoStop",
            )}
          </p>
        </>
      )}
    </Modal>
  );
}

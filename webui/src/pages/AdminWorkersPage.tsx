import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import { api } from "../api/client.ts";
import { apiPath } from "../api/path.ts";
import type { components } from "../api/schema";
import { Modal } from "../components/Modal.tsx";
import { PageTitle } from "../components/PageTitle.tsx";
import { useToast } from "../components/Toast.tsx";
import {
  heartbeatAge,
  humanizeBytes,
  statusPill,
  workerLoad,
  workerStatusLabel,
} from "../format.ts";
import { t } from "../i18n/index.ts";
import { useOnForbidden } from "../permissions/useOnForbidden.ts";
import { classifyQueryResult } from "../queryState.ts";

// Platform admin Workers page (WEBUI_SPEC.md 6.12): the full fleet table with a
// per-worker drain/undrain toggle. The toggle follows the `drained` flag, not
// `status`: liveness wins in `status`, so a drained Worker that went offline
// reads `offline` and still needs Undrain. Above the table, the API's own
// version (`GET /version`); a Worker on another release is marked beside its
// version (see `onAnotherRelease`).

type WorkerResponse = components["schemas"]["WorkerResponse"];
type DrainResponse = components["schemas"]["DrainResponse"];

// Heartbeats and drain state change on the order of seconds, and the fleet has
// no live stream.
const REFRESH_INTERVAL_MS = 12_000;

// A release tag as scripts/deploy_ref.sh accepts one: vX.Y.Z or vX.Y.Z-rc.N.
const RELEASE_TAG =
  /^v(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)(-rc\.(0|[1-9][0-9]*))?$/;

// Only a release deploy stamps a bare tag, and it rebuilds every component. A
// build of main reads <tag>-N-g<sha>, and a selective rebuild leaves the
// components of one deployment on different commits, so a pair is compared only
// when both sides are release tags (RELEASING.md Section 4.1). With no API
// version, while it loads or when its first load failed, nothing is marked; a
// failed refresh keeps the last one.
function onAnotherRelease(
  workerVersion: string,
  apiVersion: string | undefined,
): boolean {
  return (
    apiVersion !== undefined &&
    RELEASE_TAG.test(apiVersion) &&
    RELEASE_TAG.test(workerVersion) &&
    workerVersion !== apiVersion
  );
}

export function AdminWorkersPage() {
  const workersQuery = useQuery({
    queryKey: ["workers"],
    queryFn: ({ signal }) => api.get("/api/workers", { signal }),
    refetchInterval: REFRESH_INTERVAL_MS,
  });
  const workersState = classifyQueryResult(workersQuery);
  // Polled with the fleet, so a redeployed API is not compared as the old one.
  const versionQuery = useQuery({
    queryKey: ["version"],
    queryFn: ({ signal }) => api.get("/api/version", { signal }),
    refetchInterval: REFRESH_INTERVAL_MS,
  });
  const apiVersion = versionQuery.data?.version;

  return (
    <div className="admin-workers">
      <div className="page-head">
        <div>
          <PageTitle page={t("page.adminWorkers")} />
          <h1>{t("page.adminWorkers")}</h1>
          <div className="sub">{t("admin.workers.subtitle")}</div>
        </div>
      </div>

      {apiVersion !== undefined && (
        <p className="sub">
          {t("admin.workers.apiVersion", { version: apiVersion })}
        </p>
      )}

      {workersState.kind === "pending" ? (
        <p className="sub" role="status">
          {t("admin.workers.loading")}
        </p>
      ) : /* Error only when there is nothing to show: a failed background
           refetch keeps `data`, so the cached page keeps rendering. */
      workersState.kind === "error" ? (
        <p className="field-error" role="alert">
          {t("admin.workers.loadError")}
        </p>
      ) : (
        <Loaded workers={workersState.data.workers} apiVersion={apiVersion} />
      )}
    </div>
  );
}

function Loaded({
  workers,
  apiVersion,
}: {
  workers: WorkerResponse[];
  apiVersion: string | undefined;
}) {
  const { showToast } = useToast();
  const onForbidden = useOnForbidden();
  const queryClient = useQueryClient();
  // The worker pending confirmation; its `drained` picks the action.
  const [confirming, setConfirming] = useState<WorkerResponse | null>(null);
  // An answer closes the dialog that sent it, and no other opened since: each
  // opening sets a copy of its own.
  const closeConfirm = (worker: WorkerResponse) =>
    setConfirming((open) => (open === worker ? null : open));

  const drain = useMutation({
    mutationFn: (worker: WorkerResponse) =>
      api.put(
        apiPath("/api/workers/{worker_id}/drain", { worker_id: worker.id }),
      ),
    onSuccess: (data: DrainResponse | undefined) => {
      const count = data?.servers_stopped ?? 0;
      showToast(
        count > 0
          ? t("admin.workers.drainedCount", { count })
          : t("admin.workers.drained"),
        "success",
      );
      queryClient.invalidateQueries({ queryKey: ["workers"] });
    },
    onError: (error) => {
      if (onForbidden(error)) {
        return;
      }
      showToast(t("admin.workers.drainError"), "error");
    },
    onSettled: (_data, _error, worker) => closeConfirm(worker),
  });

  const undrain = useMutation({
    mutationFn: (worker: WorkerResponse) =>
      api.delete(
        apiPath("/api/workers/{worker_id}/drain", { worker_id: worker.id }),
      ),
    onSuccess: () => {
      showToast(t("admin.workers.undrained"), "success");
      queryClient.invalidateQueries({ queryKey: ["workers"] });
    },
    onError: (error) => {
      if (onForbidden(error)) {
        return;
      }
      showToast(t("admin.workers.undrainError"), "error");
    },
    onSettled: (_data, _error, worker) => closeConfirm(worker),
  });

  const isDraining = confirming?.drained === true;

  return (
    <>
      <div className="card">
        {workers.length === 0 ? (
          <p className="sub">{t("admin.workers.empty")}</p>
        ) : (
          <table className="data">
            <thead>
              <tr>
                <th>{t("admin.workers.colWorker")}</th>
                <th>{t("admin.workers.colStatus")}</th>
                <th>{t("admin.workers.colVersion")}</th>
                <th>{t("admin.workers.colDrivers")}</th>
                <th>{t("admin.workers.colLoad")}</th>
                <th>{t("admin.workers.colResources")}</th>
                <th>{t("admin.workers.colHeartbeat")}</th>
                <th />
              </tr>
            </thead>
            <tbody>
              {workers.map((w) => (
                <tr key={w.id}>
                  <td className="num">
                    <strong>{w.id}</strong>
                  </td>
                  <td>
                    <span className={`pill ${statusPill(w.status)}`}>
                      {workerStatusLabel(w.status, t)}
                    </span>
                    {w.drained && w.status !== "draining" && (
                      <>
                        {" "}
                        <span className="badge">
                          {t("admin.workers.drainedTag")}
                        </span>
                      </>
                    )}
                  </td>
                  <td className="num">
                    {w.version}
                    {onAnotherRelease(w.version, apiVersion) && (
                      <>
                        {" "}
                        <span className="badge">
                          {t("admin.workers.otherRelease")}
                        </span>
                      </>
                    )}
                  </td>
                  <td>
                    {w.capabilities.drivers.map((d) => (
                      <span key={d} className="badge">
                        {d}
                      </span>
                    ))}
                  </td>
                  <td className="num">
                    {workerLoad(w.assigned_count, w.capabilities.max_servers)}
                  </td>
                  <td className="num">
                    {w.capabilities.resources.cpu_cores}
                    {t("admin.workers.cpuCores")} ·{" "}
                    {humanizeBytes(w.capabilities.resources.memory_bytes)}
                  </td>
                  <td>{heartbeatAge(w.last_heartbeat_at, t)}</td>
                  <td className="row-actions">
                    <button
                      type="button"
                      className="btn sm"
                      onClick={() => setConfirming({ ...w })}
                    >
                      {w.drained
                        ? t("admin.workers.undrain")
                        : t("admin.workers.drain")}
                    </button>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        )}
      </div>

      <div className="notice info">{t("admin.workers.notice")}</div>

      <Modal
        open={confirming !== null}
        title={
          isDraining
            ? t("admin.workers.undrainDialogTitle")
            : t("admin.workers.drainDialogTitle")
        }
        onClose={() => setConfirming(null)}
        footer={
          <>
            <button
              type="button"
              className="btn ghost"
              onClick={() => setConfirming(null)}
            >
              {t("common.cancel")}
            </button>
            <button
              type="button"
              className={isDraining ? "btn primary" : "btn danger"}
              disabled={drain.isPending || undrain.isPending}
              onClick={() => {
                if (confirming === null) {
                  return;
                }
                if (isDraining) {
                  undrain.mutate(confirming);
                } else {
                  drain.mutate(confirming);
                }
              }}
            >
              {isDraining
                ? t("admin.workers.undrainConfirm")
                : t("admin.workers.drainConfirm")}
            </button>
          </>
        }
      >
        {/* A confirmation opens with what may be lost. */}
        {!isDraining && (
          <div className="notice warning">
            <div>{t("admin.workers.drainDialogConvergenceWarning.lead")}</div>
            <ul className="dialog-items">
              <li>
                {t("admin.workers.drainDialogConvergenceWarning.connected")}
              </li>
              <li>{t("admin.workers.drainDialogConvergenceWarning.keepUp")}</li>
            </ul>
          </div>
        )}
        <p>
          {isDraining
            ? t("admin.workers.undrainDialogBody")
            : t("admin.workers.drainDialogBody")}
        </p>
      </Modal>
    </>
  );
}

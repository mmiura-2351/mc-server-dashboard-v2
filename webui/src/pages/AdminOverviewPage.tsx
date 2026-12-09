import { useQuery } from "@tanstack/react-query";
import { api } from "../api/client.ts";
import type { components } from "../api/schema";
import {
  formatDateTime,
  heartbeatAge,
  humanizeBytes,
  statusPill,
  workerLoad,
} from "../format.ts";
import { type TranslationKey, t } from "../i18n/index.ts";
import { classifyQueryResult, type QueryResultState } from "../queryState.ts";

// Platform admin Overview (WEBUI_SPEC.md 6.12): worker count by status, the
// servers observed running (#4805), global backup stats, jar-pool stats, and
// the store's free space (#4151). All read from the platform-admin `[A]`
// endpoints; the worker tallies are derived client-side from the fleet list
// (the API gives the list, not the counts) (#474).

type WorkerResponse = components["schemas"]["WorkerResponse"];
type StoreCapacityResponse = components["schemas"]["StoreCapacityResponse"];

// Matches AdminWorkersPage's interval so heartbeat ages and load stay fresh
// without a separate polling policy (#791).
const REFRESH_INTERVAL_MS = 12_000;

export function AdminOverviewPage() {
  const workersQuery = useQuery({
    queryKey: ["workers"],
    queryFn: ({ signal }) => api.get("/api/workers", { signal }),
    refetchInterval: REFRESH_INTERVAL_MS,
  });
  const backupsQuery = useQuery({
    queryKey: ["backups", "statistics"],
    queryFn: ({ signal }) => api.get("/api/backups/statistics", { signal }),
    refetchInterval: REFRESH_INTERVAL_MS,
  });
  const jarPoolQuery = useQuery({
    queryKey: ["versions", "jar-pool", "stats"],
    queryFn: ({ signal }) =>
      api.get("/api/versions/jar-pool/stats", { signal }),
    refetchInterval: REFRESH_INTERVAL_MS,
  });
  const serversQuery = useQuery({
    queryKey: ["admin", "servers", "statistics"],
    queryFn: ({ signal }) =>
      api.get("/api/admin/servers/statistics", { signal }),
    refetchInterval: REFRESH_INTERVAL_MS,
  });
  const capacityQuery = useQuery({
    queryKey: ["storage", "capacity"],
    queryFn: ({ signal }) => api.get("/api/storage/capacity", { signal }),
    refetchInterval: REFRESH_INTERVAL_MS,
  });

  const workersState = classifyQueryResult(workersQuery);
  const backupsState = classifyQueryResult(backupsQuery);
  const jarPoolState = classifyQueryResult(jarPoolQuery);
  const serversState = classifyQueryResult(serversQuery);
  const capacityState = classifyQueryResult(capacityQuery);

  return (
    <div className="admin-overview">
      <div className="page-head">
        <div>
          <h1>{t("page.adminOverview")}</h1>
          <div className="sub">{t("admin.overview.subtitle")}</div>
        </div>
      </div>

      {workersState.kind === "pending" ||
      backupsState.kind === "pending" ||
      jarPoolState.kind === "pending" ||
      serversState.kind === "pending" ? (
        <p className="sub" role="status">
          {t("admin.overview.loading")}
        </p>
      ) : /* Error only when there is nothing to show (an initial load
           failed). A failed background refetch (including polling blips)
           retains `data`, so the cached overview keeps rendering through
           transient API outages (#1805). The Storage tile is left out of
           both: it shows its own loading and error state (#4151). */
      workersState.kind === "error" ||
        backupsState.kind === "error" ||
        jarPoolState.kind === "error" ||
        serversState.kind === "error" ? (
        <p className="field-error" role="alert">
          {t("admin.overview.loadError")}
        </p>
      ) : (
        <Loaded
          workers={workersState.data.workers}
          backups={backupsState.data}
          jarPool={jarPoolState.data}
          serversRunning={serversState.data.running}
          capacity={capacityState}
        />
      )}
    </div>
  );
}

interface LoadedProps {
  workers: WorkerResponse[];
  backups: components["schemas"]["BackupStatisticsResponse"] | undefined;
  jarPool: components["schemas"]["JarPoolStatsResponse"] | undefined;
  serversRunning: number;
  capacity: QueryResultState<StoreCapacityResponse>;
}

function Loaded({
  workers,
  backups,
  jarPool,
  serversRunning,
  capacity,
}: LoadedProps) {
  const online = workers.filter((w) => w.status === "online").length;
  const draining = workers.filter((w) => w.status === "draining").length;
  const offline = workers.length - online - draining;

  return (
    <>
      <div className="grid cols-4 metric-tiles">
        <div className="card metric-tile">
          <div className="label">{t("admin.overview.workers")}</div>
          <div className="value">
            {online}
            <span className="unit">
              {" "}
              / {workers.length} {t("admin.overview.workersOnline")}
            </span>
          </div>
          <div className="hint">
            {draining} {t("admin.overview.workersDraining")} · {offline}{" "}
            {t("admin.overview.workersOffline")}
          </div>
        </div>
        <div className="card metric-tile">
          <div className="label">{t("admin.overview.servers")}</div>
          <div className="value">{serversRunning}</div>
          <div className="hint">{t("admin.overview.serversHint")}</div>
        </div>
        <div className="card metric-tile">
          <div className="label">{t("admin.overview.backups")}</div>
          <div className="value">
            {backups?.count ?? 0}
            <span className="unit">
              {" "}
              · {humanizeBytes(backups?.total_bytes ?? 0)}
            </span>
          </div>
          <div className="hint">
            {t("admin.overview.jarPool")}: {jarPool?.count ?? 0}{" "}
            {t("admin.overview.jars")} ·{" "}
            {humanizeBytes(jarPool?.total_bytes ?? 0)}
          </div>
        </div>
        <StorageTile state={capacity} />
      </div>

      <div className="card">
        <h2>{t("admin.overview.fleet")}</h2>
        {workers.length === 0 ? (
          <p className="sub">{t("admin.overview.fleetEmpty")}</p>
        ) : (
          <table className="data">
            <thead>
              <tr>
                <th>{t("admin.overview.fleetWorker")}</th>
                <th>{t("admin.overview.fleetStatus")}</th>
                <th>{t("admin.overview.fleetLoad")}</th>
                <th>{t("admin.overview.fleetHeartbeat")}</th>
              </tr>
            </thead>
            <tbody>
              {workers.map((w) => (
                <tr key={w.id}>
                  <td className="num">{w.id}</td>
                  <td>
                    <span className={`pill ${statusPill(w.status)}`}>
                      {w.status}
                    </span>
                  </td>
                  <td className="num">
                    {workerLoad(w.assigned_count, w.capabilities.max_servers)}
                  </td>
                  <td>{heartbeatAge(w.last_heartbeat_at, t)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        )}
      </div>
    </>
  );
}

// The store's free space (#4151). Its request is not in the page's gates, so
// a failed one leaves the rest of the Overview in place.
function StorageTile({
  state,
}: {
  state: QueryResultState<StoreCapacityResponse>;
}) {
  return (
    <div className="card metric-tile">
      <div className="label">{t("admin.overview.storage")}</div>
      {state.kind === "data" ? (
        <StorageReading capacity={state.data} />
      ) : (
        <>
          <div className="value">—</div>
          <div className="hint">
            {t(
              state.kind === "error"
                ? "admin.overview.storageLoadError"
                : "admin.overview.storageLoading",
            )}
          </div>
        </>
      )}
    </div>
  );
}

// The API sets the level and the threshold, so nothing here hardcodes one. At
// `unknown` the last figures may be stale, so the tile says since when there
// has been no reading instead of showing them.
function StorageReading({ capacity }: { capacity: StoreCapacityResponse }) {
  const { level, probe, total_bytes, free_bytes, measured_at } = capacity;
  const measured =
    level !== "unknown" && total_bytes !== null && free_bytes !== null;
  let hint: string;
  if (probe === null) {
    hint = t("admin.overview.storageNotMeasured");
  } else if (!measured) {
    hint =
      measured_at === null
        ? t("admin.overview.storageNoReadingYet")
        : t("admin.overview.storageNoReadingSince", {
            time: formatDateTime(measured_at),
          });
  } else if (level === "low") {
    hint = t("admin.overview.storageRefuseBelow", {
      percent: capacity.refuse_below_percent,
    });
  } else {
    hint = t(
      level === "warn"
        ? "admin.overview.storageWarnBelow"
        : "admin.overview.storageWarnsBelow",
      { percent: capacity.warn_below_percent },
    );
  }
  return (
    <>
      <div className="value">
        {measured ? (
          <>
            {humanizeBytes(free_bytes)}
            <span className="unit">
              {" "}
              {t("admin.overview.storageFreeOf", {
                total: humanizeBytes(total_bytes),
                percent: percentFree(free_bytes, total_bytes),
              })}
            </span>
          </>
        ) : (
          "—"
        )}
      </div>
      <div className="hint">
        {probe !== null && (
          <>
            <span className={`pill ${STORAGE_LEVELS[level].pill}`}>
              {t(STORAGE_LEVELS[level].label)}
            </span>{" "}
          </>
        )}
        {hint}
      </div>
    </>
  );
}

// Each level's pill, in the existing pill colours. Keyed by the API's level
// enum, so a new level fails typecheck until it has a pill.
const STORAGE_LEVELS: Record<
  components["schemas"]["CapacityLevel"],
  { pill: string; label: TranslationKey }
> = {
  ok: { pill: "running", label: "admin.overview.storageOk" },
  warn: { pill: "starting", label: "admin.overview.storageWarn" },
  low: { pill: "crashed", label: "admin.overview.storageLow" },
  unknown: { pill: "unknown", label: "admin.overview.storageUnknown" },
};

// Free space in percent, cut (not rounded) to one decimal, so 14.96% reads
// 14.9% beside a "below 15%" warning rather than 15.0%.
function percentFree(free: number, total: number): string {
  return (Math.floor((free * 1000) / total) / 10).toFixed(1);
}

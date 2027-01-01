/** Small shared formatting helpers used across pages. */

import type { TranslationKey } from "./i18n/index.ts";

/** Human-readable byte size (binary units), e.g. 1610612736 → "1.5 GiB". */
export function humanizeBytes(bytes: number): string {
  if (bytes < 1024) {
    return `${bytes} B`;
  }
  const units = ["KiB", "MiB", "GiB", "TiB"];
  let value = bytes / 1024;
  let unit = 0;
  while (value >= 1024 && unit < units.length - 1) {
    value /= 1024;
    unit += 1;
  }
  return `${value.toFixed(1)} ${units[unit]}`;
}

// Render an ISO timestamp in the viewer's locale and timezone, e.g. a raw
// `2026-06-05T13:46:35.411582Z` → "6/5/2026, 1:46:35 PM". The audit log renders
// its times the same way (auditShared.tsx).
export function formatDateTime(iso: string): string {
  return new Date(iso).toLocaleString();
}

// Shorten a UUID to its leading segment for display; callers keep the full id
// in a hover title. The API gives no friendly name for a worker, nor for a
// backup's author (created_by is a bare UUID).
export function shortId(id: string): string {
  return id.split("-")[0];
}

// The pill class of a worker's status: online → running (green), draining →
// starting (amber), anything else (offline) → crashed (red). Shared across the
// Overview and Workers fleet pages.
export function statusPill(status: string): string {
  if (status === "online") {
    return "running";
  }
  if (status === "draining") {
    return "starting";
  }
  return "crashed";
}

// The words of a worker's status: the Overview's Workers tile counts the
// statuses under the same ones.
const WORKER_STATUS_KEY: Record<string, TranslationKey> = {
  online: "admin.overview.workersOnline",
  draining: "admin.overview.workersDraining",
  offline: "admin.overview.workersOffline",
};

// A worker's status in the active locale; a status not mapped here is shown as
// the API sent it.
export function workerStatusLabel(
  status: string,
  tr: (key: TranslationKey) => string,
): string {
  const key = WORKER_STATUS_KEY[status];
  return key === undefined ? status : tr(key);
}

// A Worker's load as "assigned / max". max_servers 0 means the Worker sets no
// cap (CONFIGURATION.md worker.max_servers), shown as ∞ rather than "/ 0".
export function workerLoad(assigned: number, maxServers: number): string {
  return `${assigned} / ${maxServers === 0 ? "∞" : maxServers}`;
}

// Convert a Maven-style version interval (e.g. "[1.9.10,)") to a human-readable
// string (e.g. "1.9.10+"). Non-Maven ranges (fabric semver, plain versions)
// pass through unchanged. Wildcard / empty returns "".
const MAVEN_RE = /^([[(])\s*([^,]*?)\s*,\s*([^\])]*?)\s*([\])])$/;

export function formatRange(range: string): string {
  if (!range || range === "*") return "";

  const m = MAVEN_RE.exec(range);
  if (!m) return range;

  const [, , lo, hi, closeBracket] = m;

  // Lower-bounded only: [lo,) → "lo+"
  if (lo && !hi) {
    return `${lo}+`;
  }
  // Upper-bounded only: (,hi) → "< hi" or (,hi] → "<= hi"
  if (!lo && hi) {
    return closeBracket === "]" ? `<= ${hi}` : `< ${hi}`;
  }
  if (lo && hi) {
    return `${lo} – ${hi}`;
  }
  // Neither bound, as in "(,)": pass through.
  return range;
}

// Compact heartbeat age, e.g. "2s ago" / "4m ago" / "3h ago". A heartbeat ahead
// of this clock reads 0 seconds. Takes a translation function so the output
// respects the active locale.
export function heartbeatAge(
  iso: string,
  tr: (key: TranslationKey, params?: Record<string, string | number>) => string,
): string {
  const seconds = Math.max(
    0,
    Math.round((Date.now() - Date.parse(iso)) / 1000),
  );
  if (seconds < 60) {
    return tr("format.secondsAgo", { value: seconds });
  }
  const minutes = Math.round(seconds / 60);
  if (minutes < 60) {
    return tr("format.minutesAgo", { value: minutes });
  }
  return tr("format.hoursAgo", { value: Math.round(minutes / 60) });
}

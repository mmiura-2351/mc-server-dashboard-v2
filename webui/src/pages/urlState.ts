/**
 * URL-driven view state for tabs, pagination, filters and the file browser. It
 * lives in the URL so the browser's Back restores the previous view rather than
 * the previous route.
 *
 * - tabs → URL hash fragment (`#files`); the default tab keeps a clean URL.
 * - page offset → `?offset=N` query param; offset 0 keeps a clean URL.
 *
 * Reads derive purely from the URL and writes go through `navigate`, so there
 * is no URL→state→URL echo loop.
 */

import { type KeyboardEvent, useCallback, useEffect } from "react";
import { useLocation, useNavigate } from "react-router";

/**
 * Drive the active tab from the URL hash. `tabs` is the allowed set and its
 * first entry is the default. A missing/unknown hash resolves to the default;
 * selecting the default clears the hash so the canonical URL stays clean. Tab
 * switches push a history entry, so Back walks the tab history.
 */
export function useTabHash<T extends string>(
  tabs: readonly T[],
): [T, (tab: T) => void] {
  const location = useLocation();
  const navigate = useNavigate();
  const raw = location.hash.replace(/^#/, "");
  const active = (tabs as readonly string[]).includes(raw)
    ? (raw as T)
    : tabs[0];

  const setTab = useCallback(
    (tab: T) => {
      // Re-selecting the active tab would push a duplicate history entry, which
      // makes Back a double press.
      if (tab === active) return;
      // Each tab's pagination is independent state, so drop any offset param; a
      // Back to the paginated tab restores it through history.
      const hash = tab === tabs[0] ? "" : `#${tab}`;
      navigate(`${location.pathname}${hash}`);
    },
    [navigate, location.pathname, active, tabs],
  );

  return [active, setTab];
}

/**
 * Drive a page offset from the `?offset=N` query param. Offset 0 (the first
 * page) keeps the param out of the URL. Setting the offset pushes a history
 * entry so Back restores the prior page, unless `replace` says that the current
 * page is not one to go back to. Other query params are preserved.
 */
export function useOffsetParam(): [
  number,
  (offset: number, options?: { replace: boolean }) => void,
] {
  const location = useLocation();
  const navigate = useNavigate();
  const raw = Number(new URLSearchParams(location.search).get("offset"));
  const offset = Number.isInteger(raw) && raw > 0 ? raw : 0;

  const setOffset = useCallback(
    (next: number, options?: { replace: boolean }) => {
      // The current offset again would push a duplicate history entry, which
      // makes Back a double press.
      const target = next > 0 ? next : 0;
      if (target === offset) return;
      const params = new URLSearchParams(location.search);
      if (next <= 0) {
        params.delete("offset");
      } else {
        params.set("offset", String(next));
      }
      const search = params.toString();
      // Preserve the current hash (a paginated table can live inside a
      // hash-driven tab) and push a history entry so Back restores the page.
      navigate(
        `${location.pathname}${search ? `?${search}` : ""}${location.hash}`,
        options,
      );
    },
    [navigate, location.pathname, location.search, location.hash, offset],
  );

  return [offset, setOffset];
}

/**
 * Leave a page past the end of the list, as when its last row was deleted, for
 * the last page that has rows. `query` reads the current page; while it runs,
 * its data is another page's or an older read's, whose total says nothing about
 * this page now.
 */
export function useLastPageWithRows(
  query: { isFetching: boolean; data: { total: number } | undefined },
  pageSize: number,
  [offset, setOffset]: ReturnType<typeof useOffsetParam>,
): void {
  const total = query.isFetching ? undefined : query.data?.total;
  useEffect(() => {
    if (total !== undefined && offset > 0 && offset >= total) {
      setOffset(Math.floor(Math.max(0, total - 1) / pageSize) * pageSize, {
        replace: true,
      });
    }
  }, [total, pageSize, offset, setOffset]);
}

/**
 * Drive a set of filter inputs from the query string. Each key maps to a
 * `?key=value` param; a blank value omits its param. The applied filters derive
 * purely from the URL, so sharing a link or reloading restores them.
 * `applyFilters` writes the next set, drops the `offset` param (changing the
 * query invalidates the old page position), keeps the hash (a filtered table
 * can live inside a hash-driven tab), and pushes a history entry so Back
 * restores the prior filter set.
 *
 * Values are stored trimmed and otherwise as typed: the audit endpoints' UTC
 * conversion happens when the request is built.
 */
export function useFilterParams<K extends string>(
  keys: readonly K[],
): [Record<K, string>, (next: Record<K, string>) => void] {
  const location = useLocation();
  const navigate = useNavigate();
  const params = new URLSearchParams(location.search);
  const filters = Object.fromEntries(
    keys.map((key) => [key, params.get(key) ?? ""]),
  ) as Record<K, string>;

  const setFilters = useCallback(
    (next: Record<K, string>) => {
      const params = new URLSearchParams(location.search);
      for (const key of keys) {
        const value = next[key].trim();
        if (value === "") {
          params.delete(key);
        } else {
          params.set(key, value);
        }
      }
      params.delete("offset");
      const search = params.toString();
      // The same filter set again (Apply pressed twice unchanged, or an empty
      // Apply on the first page) would push a duplicate history entry, which
      // makes Back a double press.
      if (search === new URLSearchParams(location.search).toString()) return;
      navigate(
        `${location.pathname}${search ? `?${search}` : ""}${location.hash}`,
      );
    },
    [navigate, location.pathname, location.search, location.hash, keys],
  );

  return [filters, setFilters];
}

/**
 * Drive the file browser's current directory and open file from `?dir=` and
 * `?file=` query params. The root directory and no open file have no param.
 * Other query params are preserved. A change pushes a history entry, so the
 * browser's Back and Forward restore the prior view, unless the caller passes
 * `replace`.
 */
export function useFileBrowserParams(): [
  { dir: string; file: string | null },
  (
    nextDir: string,
    nextFile: string | null,
    options?: { replace?: boolean },
  ) => void,
] {
  const location = useLocation();
  const navigate = useNavigate();
  const params = new URLSearchParams(location.search);
  const dir = params.get("dir") ?? "";
  const file = params.get("file") ?? null;

  const setParams = useCallback(
    (
      nextDir: string,
      nextFile: string | null,
      options?: { replace?: boolean },
    ) => {
      const currentDir = new URLSearchParams(location.search).get("dir") ?? "";
      const currentFile =
        new URLSearchParams(location.search).get("file") ?? null;
      if (currentDir === nextDir && currentFile === nextFile) return;

      const next = new URLSearchParams(location.search);
      if (nextDir === "") {
        next.delete("dir");
      } else {
        next.set("dir", nextDir);
      }
      if (nextFile === null) {
        next.delete("file");
      } else {
        next.set("file", nextFile);
      }
      const search = next.toString();
      navigate(
        `${location.pathname}${search ? `?${search}` : ""}${location.hash}`,
        { replace: options?.replace },
      );
    },
    [navigate, location.pathname, location.search, location.hash],
  );

  return [{ dir, file }, setParams];
}

/** Stable id for a tab button: `<prefix>-tab-<name>`. */
export function tabId(prefix: string, name: string): string {
  return `${prefix}-tab-${name}`;
}

/** Stable id for a tab panel: `<prefix>-panel-<name>`. */
export function panelId(prefix: string, name: string): string {
  return `${prefix}-panel-${name}`;
}

/**
 * WAI-ARIA roving tabindex keyboard handler for a horizontal tab list. Arrow
 * Left/Right move focus and activate the adjacent tab; Home/End jump to the
 * first/last tab. The caller's `setTab` callback is invoked on each move so the
 * URL hash stays in sync.
 */
export function handleTabKeyDown<T extends string>(
  event: KeyboardEvent<HTMLButtonElement>,
  tabs: readonly T[],
  active: T,
  setTab: (tab: T) => void,
  prefix: string,
): void {
  const idx = (tabs as readonly string[]).indexOf(active);
  let next: T | undefined;
  switch (event.key) {
    case "ArrowRight":
      next = tabs[(idx + 1) % tabs.length];
      break;
    case "ArrowLeft":
      next = tabs[(idx - 1 + tabs.length) % tabs.length];
      break;
    case "Home":
      next = tabs[0];
      break;
    case "End":
      next = tabs[tabs.length - 1];
      break;
    default:
      return;
  }
  event.preventDefault();
  setTab(next);
  document.getElementById(tabId(prefix, next))?.focus();
}

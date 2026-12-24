import { hashKey, type QueryKey, useQueryClient } from "@tanstack/react-query";
import { useEffect, useRef, useState } from "react";
import { ApiError } from "../api/client.ts";

/**
 * Whether the last answered read of `queryKey`, the resource a page shows, said
 * that it is gone (404), whatever is cached of it. It holds until a read
 * succeeds: through a failure of another kind, a live frame written to the
 * cached copy, and a reset of the query.
 *
 * Unless `unless`, which holds the answer back, it also drops the cached copy,
 * so a later visit does not show it either. A live frame patches only a cached
 * copy, so it brings none back.
 *
 * The key must not change while the component is mounted: give it a React key.
 */
export function useGone(
  queryKey: QueryKey,
  { unless = false }: { unless?: boolean } = {},
): boolean {
  const queryCache = useQueryClient().getQueryCache();
  const hash = hashKey(queryKey);
  const [gone, setGone] = useState(() =>
    isNotFound(queryCache.get(hash)?.state.error),
  );
  const goneRef = useRef(gone);
  useEffect(() => {
    // A read that changes nothing sets no state.
    const update = (next: boolean) => {
      if (next === goneRef.current) return;
      goneRef.current = next;
      setGone(next);
    };
    return queryCache.subscribe((event) => {
      if (event.type !== "updated" || event.query.queryHash !== hash) return;
      const { action } = event;
      if (action.type === "error" && isNotFound(action.error)) update(true);
      // `manual` marks a write to the cache, not a read.
      if (action.type === "success" && !action.manual) update(false);
    });
  }, [queryCache, hash]);

  const notFound = gone && !unless;
  useEffect(() => {
    if (notFound) queryCache.get(hash)?.setState({ data: undefined });
  }, [notFound, queryCache, hash]);
  return notFound;
}

function isNotFound(error: unknown): boolean {
  return error instanceof ApiError && error.status === 404;
}

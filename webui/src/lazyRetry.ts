import { type ComponentType, lazy } from "react";

/**
 * Wrapper around `React.lazy` that retries a failed dynamic import once before
 * giving up.
 */
export function lazyRetry<T extends ComponentType<unknown>>(
  factory: () => Promise<{ default: T }>,
): React.LazyExoticComponent<T> {
  return lazy(() =>
    factory().catch(() =>
      // One retry — a second failure propagates to the ErrorBoundary.
      factory(),
    ),
  );
}

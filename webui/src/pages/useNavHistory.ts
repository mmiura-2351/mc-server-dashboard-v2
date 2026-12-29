import { useCallback, useRef, useState } from "react";

export type NavState = { dir: string; openFile: string | null };

/**
 * Browser-like navigation history for the file browser: a linear stack of the
 * folder and open file shown. Back and Forward move the index; navigating to a
 * new location clears the forward entries. The returned functions are
 * referentially stable, so they are safe as effect dependencies.
 */
export function useNavHistory(
  /** Initial state (read only on mount; later changes are ignored). */
  initial?: NavState,
) {
  const [, forceRender] = useState(0);
  const stateRef = useRef({
    history: [initial ?? { dir: "", openFile: null }] as NavState[],
    index: 0,
  });

  const s = stateRef.current;
  const current = s.history[s.index];
  const canGoBack = s.index > 0;
  const canGoForward = s.index < s.history.length - 1;

  const navigate = useCallback((next: NavState) => {
    const st = stateRef.current;
    const cur = st.history[st.index];
    if (next.dir === cur.dir && next.openFile === cur.openFile) return;
    st.history = [...st.history.slice(0, st.index + 1), next];
    st.index = st.history.length - 1;
    forceRender((n) => n + 1);
  }, []);

  /** Move back; returns the resulting state (or the current one if already at the start). */
  const goBack = useCallback((): NavState => {
    const st = stateRef.current;
    if (st.index > 0) {
      st.index -= 1;
      forceRender((n) => n + 1);
      return st.history[st.index];
    }
    return st.history[st.index];
  }, []);

  /** Move forward; returns the resulting state (or the current one if already at the end). */
  const goForward = useCallback((): NavState => {
    const st = stateRef.current;
    if (st.index < st.history.length - 1) {
      st.index += 1;
      forceRender((n) => n + 1);
      return st.history[st.index];
    }
    return st.history[st.index];
  }, []);

  /**
   * Sync the stack to a state set from outside (the browser's Back or Forward).
   * When an entry matches the target, move the index there. Otherwise replace
   * the current entry. Either way the other entries stay, so the in-app forward
   * ones survive.
   */
  const jumpTo = useCallback((next: NavState) => {
    const st = stateRef.current;
    const cur = st.history[st.index];
    if (next.dir === cur.dir && next.openFile === cur.openFile) return;
    const matchIdx = st.history.findIndex(
      (e) => e.dir === next.dir && e.openFile === next.openFile,
    );
    if (matchIdx !== -1) {
      st.index = matchIdx;
    } else {
      const newEntries = [...st.history];
      newEntries[st.index] = next;
      st.history = newEntries;
    }
    forceRender((n) => n + 1);
  }, []);

  return {
    current,
    navigate,
    goBack,
    goForward,
    jumpTo,
    canGoBack,
    canGoForward,
  };
}

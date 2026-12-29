import { useLayoutEffect, useRef } from "react";

/** Whether the component is still on the page, for a callback that may run after
 * the user has left it. */
export function useMountedRef() {
  const mounted = useRef(false);
  useLayoutEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
    };
  }, []);
  return mounted;
}

import { useCallback, useEffect, useMemo, useRef } from "react";

export function useLatestRequest() {
  const controllerRef = useRef(null);
  const seqRef = useRef(0);

  const next = useCallback(() => {
    if (controllerRef.current) {
      controllerRef.current.abort();
    }
    const ctrl = new AbortController();
    controllerRef.current = ctrl;
    seqRef.current += 1;
    return { seq: seqRef.current, signal: ctrl.signal };
  }, []);

  const isLatest = useCallback((seq) => seq === seqRef.current, []);

  useEffect(() => {
    return () => {
      if (controllerRef.current) {
        controllerRef.current.abort();
      }
    };
  }, []);

  return useMemo(() => ({ next, isLatest }), [next, isLatest]);
}

/**
 * useAfterLoad.ts
 * Code the first paint does not need, fetched once the page has settled.
 *
 * `load` runs at the visitor's first move, touch or key press, or a few seconds
 * after the window has loaded, whichever is first: early enough to be ready
 * before it is wanted, late enough not to compete with what is being painted.
 * The hook returns true when it has finished. A failed download just leaves it
 * false: nothing the visitor asked for has failed, and opening the thing itself
 * tries again and reports properly.
 */
import { useEffect, useState } from "react";

const SETTLED_MS = 5000;
const SIGNS = ["pointermove", "pointerdown", "touchstart", "keydown", "scroll"] as const;

export function useAfterLoad(load: () => Promise<unknown>): boolean {
  const [loaded, setLoaded] = useState(false);

  useEffect(() => {
    let cancelled = false;
    let timer = 0;
    const settle = () => {
      timer = window.setTimeout(run, SETTLED_MS);
    };
    const stop = () => {
      window.clearTimeout(timer);
      window.removeEventListener("load", settle);
      SIGNS.forEach((sign) => window.removeEventListener(sign, run));
    };
    const run = () => {
      stop();
      load().then(
        () => { if (!cancelled) setLoaded(true); },
        () => {},
      );
    };
    SIGNS.forEach((sign) => window.addEventListener(sign, run, { passive: true }));
    if (document.readyState === "complete") settle();
    else window.addEventListener("load", settle, { once: true });
    return () => {
      cancelled = true;
      stop();
    };
  }, [load]);

  return loaded;
}

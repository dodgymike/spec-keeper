import { useEffect, useRef, useState } from "react";

import { loadClientNames } from "../api/clients";
import type { ClientNames } from "../lib/clientCascade";

const IDLE: ClientNames = { status: "idle" };
const LOADING: ClientNames = { status: "loading" };

/**
 * The client names for `slug` (CLIENT-8). Fetches only while `needed` (something
 * on the page names a client), so a project with no clients never asks. Refetches
 * when `reload` changes; the last good names stay on screen while it does, and a
 * failed refetch keeps them (a first failure is `error`).
 */
export function useClientNames(slug: string, needed: boolean, reload: number): ClientNames {
  const [state, setState] = useState<{ slug: string; names: ClientNames }>({ slug, names: LOADING });
  const last = useRef(state);
  last.current = state;

  useEffect(() => {
    if (!needed) return;
    let cancelled = false;
    if (last.current.slug !== slug) setState({ slug, names: LOADING });
    loadClientNames(slug).then(
      (byId) => !cancelled && setState({ slug, names: { status: "ready", byId } }),
      () => {
        if (cancelled) return;
        setState((prev) => (prev.slug === slug && prev.names.status === "ready" ? prev : { slug, names: { status: "error" } }));
      },
    );
    return () => {
      cancelled = true;
    };
  }, [slug, needed, reload]);

  if (!needed) return IDLE;
  return state.slug === slug ? state.names : LOADING;
}

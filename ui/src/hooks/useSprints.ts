import { useCallback, useEffect, useRef, useState } from "react";

import { listOpenSprints } from "../api/sprints";
import type { SprintChoices } from "../lib/sprintChoice";

/**
 * The project's joinable sprints (planned and active, the backlog included)
 * for the Sprint pickers (SPRINT-17). Refetches when `reload` changes (the
 * page's refresh) or on `reloadSprints()` (after a sprint refusal). The last
 * good list stays while a refetch runs, and a failed refetch keeps it; only a
 * first failure is `error`. Any reader may list sprints; the pickers are
 * offered to writers only.
 */
export function useSprints(slug: string, reload: number): { choices: SprintChoices; reloadSprints: () => void } {
  const [state, setState] = useState<{ slug: string; choices: SprintChoices }>({ slug, choices: { status: "loading" } });
  const [own, setOwn] = useState(0);
  const last = useRef(state);
  last.current = state;

  useEffect(() => {
    let cancelled = false;
    if (last.current.slug !== slug) setState({ slug, choices: { status: "loading" } });
    listOpenSprints(slug).then(
      (list) => !cancelled && setState({ slug, choices: { status: "ready", sprints: list.sprints, truncated: list.truncated } }),
      () =>
        !cancelled &&
        setState((prev) => (prev.slug === slug && prev.choices.status === "ready" ? prev : { slug, choices: { status: "error" } })),
    );
    return () => {
      cancelled = true;
    };
  }, [slug, reload, own]);

  const reloadSprints = useCallback(() => setOwn((n) => n + 1), []);
  return { choices: state.slug === slug ? state.choices : { status: "loading" }, reloadSprints };
}

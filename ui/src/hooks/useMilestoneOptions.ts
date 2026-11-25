import { useCallback, useEffect, useState } from "react";

import { listMilestones } from "../api/milestones";
import type { PlanOptions } from "../components/PlanFormDialog";
import { milestoneChoices } from "../lib/planForm";

/**
 * SPRINT-22: the sprint form's Milestone choices (open milestones), loaded only
 * while `enabled` (the form is open) and again on `reload()`. A failed refetch
 * keeps the last good list.
 */
export function useMilestoneOptions(slug: string, enabled: boolean): { options: PlanOptions; reload: () => void } {
  const [state, setState] = useState<{ slug: string; options: PlanOptions }>({ slug, options: { status: "loading" } });
  const [token, setToken] = useState(0);
  useEffect(() => {
    if (!enabled) return;
    let cancelled = false;
    setState((prev) => (prev.slug === slug && prev.options.status === "ready" ? prev : { slug, options: { status: "loading" } }));
    listMilestones(slug).then(
      (r) => !cancelled && setState({ slug, options: { status: "ready", options: milestoneChoices(r.milestones) } }),
      () => !cancelled && setState((prev) => (prev.slug === slug && prev.options.status === "ready" ? prev : { slug, options: { status: "error" } })),
    );
    return () => {
      cancelled = true;
    };
  }, [slug, enabled, token]);
  const reload = useCallback(() => setToken((n) => n + 1), []);
  return { options: state.slug === slug ? state.options : { status: "loading" }, reload };
}

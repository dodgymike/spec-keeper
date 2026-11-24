import { useCallback, useEffect, useRef, useState } from "react";

import { listOpenSprints, listSprints, type Sprint } from "../api/sprints";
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

/**
 * Every sprint of the project, all states (SPRINT-18: the board's sprint
 * picker and header). `null` while the first load runs or after it failed
 * (`failed`); the last good list stays through a failed refetch. `replace`
 * swaps in one sprint the page just wrote (a start, an edit); `add` appends
 * one it just created, only while the list is still `forSlug`'s (SPRINT-22).
 */
export function useSprintList(slug: string, reload: number): {
  sprints: ReadonlyArray<Sprint> | null;
  failed: boolean;
  replace: (sprint: Sprint) => void;
  add: (sprint: Sprint, forSlug: string) => void;
  reloadList: () => void;
} {
  const [state, setState] = useState<{ slug: string; sprints: ReadonlyArray<Sprint> | null; failed: boolean }>({ slug, sprints: null, failed: false });
  const [own, setOwn] = useState(0);
  const last = useRef(state);
  last.current = state;
  useEffect(() => {
    let cancelled = false;
    if (last.current.slug !== slug) setState({ slug, sprints: null, failed: false });
    listSprints(slug).then(
      (list) => !cancelled && setState({ slug, sprints: list.sprints, failed: false }),
      () => !cancelled && setState((prev) => (prev.slug === slug && prev.sprints !== null ? prev : { slug, sprints: null, failed: true })),
    );
    return () => {
      cancelled = true;
    };
  }, [slug, reload, own]);
  const replace = useCallback(
    (sprint: Sprint) =>
      setState((prev) =>
        prev.sprints === null ? prev : { ...prev, sprints: prev.sprints.map((s) => (s.key === sprint.key ? { ...s, ...sprint } : s)) },
      ),
    [],
  );
  // A late answer from another project's page never lands in this one's list.
  const add = useCallback((sprint: Sprint, forSlug: string) => setState((prev) => withAddedSprint(prev, sprint, forSlug)), []);
  const reloadList = useCallback(() => setOwn((n) => n + 1), []);
  return { sprints: state.slug === slug ? state.sprints : null, failed: state.slug === slug && state.failed, replace, add, reloadList };
}

/**
 * SPRINT-22: `prev` with `sprint` appended, only when `prev` is still
 * `forSlug`'s loaded list and lacks that key; otherwise `prev` unchanged.
 */
export function withAddedSprint<S extends { slug: string; sprints: ReadonlyArray<Sprint> | null }>(prev: S, sprint: Sprint, forSlug: string): S {
  if (prev.slug !== forSlug || prev.sprints === null || prev.sprints.some((s) => s.key === sprint.key)) return prev;
  return { ...prev, sprints: [...prev.sprints, sprint] };
}

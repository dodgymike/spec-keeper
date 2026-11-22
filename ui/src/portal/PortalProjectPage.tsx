/**
 * PORTAL-4: `/portal/projects/:slug`, one project's work as the client sees it.
 * Filters live in the URL (`?status=`, `?epic=`, `?q=`) so a view can be
 * bookmarked or shared; values the server would reject are dropped
 * (`cleanTaskQuery`). More rows come from the `Link: rel="next"` header only.
 */
import { useCallback, useEffect, useRef, useState, type FormEvent, type RefObject } from "react";
import { Link, useParams, useSearchParams } from "react-router-dom";
import {
  PORTAL_STATUSES,
  QUERY_MAX,
  cleanTaskQuery,
  getPortalProject,
  isNotFound,
  listPortalEpics,
  listPortalTasks,
  type PortalEpic,
  type PortalProject,
  type PortalTaskQuery,
  type PortalTaskRow,
} from "./api";
import { Crumbs, LoadError, Loading, NotFound, PageHeading, StatusPill, useDocumentTitle, useLoad } from "./common";
import { formatDate, statusLabel } from "./format";
import { billingLinkLabel, todayUtc, useBillingSource } from "./billing";

interface ProjectData {
  project: PortalProject;
  epics: PortalEpic[];
}

async function loadProject(slug: string): Promise<ProjectData> {
  const [project, epics] = await Promise.all([
    getPortalProject(slug),
    // Workstreams only label and filter the list; without them the page still works.
    listPortalEpics(slug).catch((err) => {
      if (isNotFound(err)) throw err;
      return [] as PortalEpic[];
    }),
  ]);
  return { project, epics };
}

export function PortalProjectPage() {
  const { slug = "" } = useParams();
  const { state, reload } = useLoad(() => loadProject(slug), slug);
  useDocumentTitle(state.phase === "ready" ? state.data.project.name : null);

  if (state.phase === "not-found") return <NotFound />;
  if (state.phase === "loading") return <Loading label="Loading the project…" />;
  if (state.phase === "error") return <LoadError what="this project" onRetry={reload} page />;
  return <ProjectView project={state.data.project} epics={state.data.epics} />;
}

type ListState =
  | { phase: "loading" }
  | { phase: "error" }
  | { phase: "ready"; rows: PortalTaskRow[]; nextOffset: number | null; total: number | null; more: "idle" | "loading" | "error" };

function readQuery(params: URLSearchParams): PortalTaskQuery {
  return cleanTaskQuery({
    status: params.get("status") ?? undefined,
    epic: params.get("epic") ?? undefined,
    q: params.get("q") ?? undefined,
  });
}

export function ProjectView({ project, epics }: ProjectData) {
  const [params, setParams] = useSearchParams();
  const billingShared = useBillingShared(project.slug);
  const query = readQuery(params);
  const queryKey = JSON.stringify(query);
  const [list, setList] = useState<ListState>({ phase: "loading" });
  const [attempt, setAttempt] = useState(0);
  // Bumped by every fresh load; a Show-more answer from an older load is dropped.
  const generation = useRef(0);
  // After Show more: the index of the first added row to focus, or "button" when
  // nothing new arrived (every row was already on screen).
  const firstNewRow = useRef<number | "button" | null>(null);
  const moreRef = useRef<HTMLButtonElement>(null);
  const workHeadingRef = useRef<HTMLHeadingElement>(null);
  const listRef = useRef<HTMLUListElement>(null);

  useEffect(() => {
    let live = true;
    generation.current += 1;
    setList({ phase: "loading" });
    listPortalTasks(project.slug, JSON.parse(queryKey) as PortalTaskQuery).then(
      (page) => live && setList({ phase: "ready", ...page, rows: page.tasks, more: "idle" }),
      () => live && setList({ phase: "error" }),
    );
    return () => {
      live = false;
    };
  }, [project.slug, queryKey, attempt]);

  const showMore = useCallback(() => {
    if (list.phase !== "ready" || list.nextOffset === null || list.more === "loading") return;
    const key = queryKey;
    const gen = generation.current;
    const offset = list.nextOffset;
    setList({ ...list, more: "loading" });
    listPortalTasks(project.slug, { ...(JSON.parse(key) as PortalTaskQuery), offset }).then(
      (page) => {
        if (generation.current !== gen) return;
        setList((prev) => {
          if (prev.phase !== "ready") return prev;
          // A row already on screen (the list shifted between pages) is not shown twice.
          const added = page.tasks.filter((t) => !prev.rows.some((r) => r.public_id === t.public_id));
          firstNewRow.current = added.length > 0 ? prev.rows.length : "button";
          return {
                ...prev,
                rows: [...prev.rows, ...added],
                nextOffset: page.nextOffset,
                total: page.total ?? prev.total,
                more: "idle" as const,
              };
        });
      },
      () => {
        if (generation.current !== gen) return;
        setList((prev) => (prev.phase === "ready" ? { ...prev, more: "error" } : prev));
      },
    );
  }, [list, project.slug, queryKey]);

  useEffect(() => {
    if (list.phase !== "ready" || firstNewRow.current === null) return;
    const target = firstNewRow.current;
    firstNewRow.current = null;
    if (target === "button") {
      // Nothing new: stay on Show more if it is still there, else the list's heading.
      (moreRef.current ?? workHeadingRef.current)?.focus();
      return;
    }
    listRef.current?.querySelectorAll<HTMLAnchorElement>(".portal__task-link")[target]?.focus();
  }, [list]);

  const epicTitle = (key: string | null) => (key ? epics.find((e) => e.key === key)?.title ?? null : null);
  const filtered = Boolean(query.status || query.epic || query.q);

  return (
    <section aria-labelledby="portal-project-title">
      <Crumbs items={[{ label: "Your projects", to: "/portal" }, { label: project.name }]} />
      <PageHeading id="portal-project-title">{project.name}</PageHeading>
      {project.description ? <p className="portal__lede">{project.description}</p> : null}
      {billingShared ? (
        <p className="portal__subnav">
          <Link to={`/portal/projects/${encodeURIComponent(project.slug)}/billing`}>{billingShared}</Link>
        </p>
      ) : null}

      <h2 className="portal__section-title" tabIndex={-1} ref={workHeadingRef}>
        Work on this project
      </h2>
      <Filters
        query={query}
        epics={epics}
        onChange={(next) => {
          const p = new URLSearchParams();
          if (next.status) p.set("status", next.status);
          if (next.epic) p.set("epic", next.epic);
          if (next.q) p.set("q", next.q);
          setParams(p, { replace: true });
        }}
      />

      {list.phase === "loading" ? <Loading label="Loading work…" /> : null}
      {list.phase === "error" ? <LoadError what="the work on this project" onRetry={() => setAttempt((n) => n + 1)} /> : null}
      {list.phase === "ready" ? (
        <>
          <p className="portal__quiet" role="status">
            {list.rows.length === 0
              ? ""
              : list.total !== null && list.total >= list.rows.length
                ? `Showing ${list.rows.length} of ${list.total}`
                : `Showing ${list.rows.length}`}
          </p>
          {list.rows.length === 0 ? (
            <div className="portal__empty">
              {filtered ? (
                <>
                  <p className="portal__state-title">Nothing matches these filters</p>
                  <p>Try a different search, or clear the filters to see everything.</p>
                </>
              ) : (
                <>
                  <p className="portal__state-title">Nothing to show yet</p>
                  <p>When we share work on this project with you, it will appear here.</p>
                </>
              )}
            </div>
          ) : (
            <TaskList slug={project.slug} rows={list.rows} epicTitle={epicTitle} listRef={listRef} />
          )}
          {list.nextOffset !== null ? (
            <p className="portal__more">
              <button
                type="button"
                ref={moreRef}
                className="portal__button portal__button--secondary"
                aria-busy={list.more === "loading"}
                disabled={list.more === "loading"}
                onClick={showMore}
              >
                {list.more === "loading" ? "Loading…" : "Show more"}
              </button>
            </p>
          ) : null}
          {list.more === "error" ? (
            <p className="portal__error" role="alert">
              We couldn&apos;t load more. Please try again.
            </p>
          ) : null}
        </>
      ) : null}
    </section>
  );
}

/**
 * PORTAL-5: the link to hours and costs appears only when the billing source
 * says something is shared (H3: nothing of hours or money shows by default).
 * Returns the link text, or null. A failure hides the link; it never shows an error here.
 * It asks for today only: the shared flags do not depend on the range, and a
 * one-day summary is the cheapest read (it still counts against the report budget).
 */
function useBillingShared(slug: string): string | null {
  const source = useBillingSource();
  const [label, setLabel] = useState<string | null>(null);
  useEffect(() => {
    let live = true;
    setLabel(null);
    const today = todayUtc();
    source.summary(slug, { from: today, to: today }).then(
      (s) => live && setLabel(billingLinkLabel(s)),
      () => undefined,
    );
    return () => {
      live = false;
    };
  }, [source, slug]);
  return label;
}

export function TaskList({
  slug,
  rows,
  epicTitle,
  listRef,
}: {
  slug: string;
  rows: PortalTaskRow[];
  epicTitle: (key: string | null) => string | null;
  listRef?: RefObject<HTMLUListElement>;
}) {
  return (
    <ul className="portal__tasks" ref={listRef}>
      {rows.map((t) => {
        const area = epicTitle(t.epic_key);
        const updated = formatDate(t.completed_at ?? t.updated_at);
        return (
          <li key={t.public_id} className="portal__task">
            <Link className="portal__task-link" to={`/portal/projects/${encodeURIComponent(slug)}/tasks/${t.public_id}`}>
              {t.title}
            </Link>
            <span className="portal__task-meta">
              <StatusPill status={t.status} />
              {area ? <span>{area}</span> : null}
              {updated ? <span>{t.completed_at ? `Finished ${updated}` : `Updated ${updated}`}</span> : null}
            </span>
          </li>
        );
      })}
    </ul>
  );
}

export function Filters({
  query,
  epics,
  onChange,
}: {
  query: PortalTaskQuery;
  epics: PortalEpic[];
  onChange: (next: PortalTaskQuery) => void;
}) {
  const [q, setQ] = useState(query.q ?? "");
  const searchRef = useRef<HTMLInputElement>(null);
  // The form stays mounted across filter changes (so focus stays on the control
  // just used); the search box follows the URL when it changes underneath it.
  useEffect(() => setQ(query.q ?? ""), [query.q]);
  const submit = (e: FormEvent) => {
    e.preventDefault();
    onChange({ ...query, q });
  };
  return (
    <form className="portal__filters" role="search" aria-label="Filter work" onSubmit={submit}>
      <div className="portal__field">
        <label htmlFor="portal-q">Search</label>
        <span className="portal__search">
          <input
            id="portal-q"
            ref={searchRef}
            type="search"
            value={q}
            maxLength={QUERY_MAX}
            onChange={(e) => setQ(e.target.value)}
          />
          <button type="submit" className="portal__button portal__button--secondary">
            Search
          </button>
        </span>
      </div>
      <div className="portal__field">
        <label htmlFor="portal-status">Status</label>
        <select
          id="portal-status"
          value={query.status ?? ""}
          onChange={(e) => onChange({ ...query, q, status: e.target.value || undefined })}
        >
          <option value="">Any status</option>
          {PORTAL_STATUSES.map((s) => (
            <option key={s} value={s}>
              {statusLabel(s)}
            </option>
          ))}
        </select>
      </div>
      {epics.length > 0 ? (
        <div className="portal__field">
          <label htmlFor="portal-epic">Workstream</label>
          <select
            id="portal-epic"
            value={query.epic ?? ""}
            onChange={(e) => onChange({ ...query, q, epic: e.target.value || undefined })}
          >
            <option value="">All workstreams</option>
            {epics.map((e) => (
              <option key={e.key} value={e.key}>
                {e.title}
              </option>
            ))}
          </select>
        </div>
      ) : null}
      {query.status || query.epic || query.q ? (
        <button
          type="button"
          className="portal__link-button"
          onClick={() => {
            onChange({});
            searchRef.current?.focus();
          }}
        >
          Clear filters
        </button>
      ) : null}
    </form>
  );
}

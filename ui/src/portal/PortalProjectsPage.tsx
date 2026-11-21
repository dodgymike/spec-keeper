/** PORTAL-4: `/portal`, the projects the studio has shared with this client. */
import { Link } from "react-router-dom";
import { listPortalProjects, type PortalProject } from "./api";
import { LoadError, Loading, NotFound, PageHeading, useDocumentTitle, useLoad, type Load } from "./common";

export function PortalProjectsPage() {
  const { state, reload } = useLoad(listPortalProjects, "projects");
  return <ProjectsView state={state} onRetry={reload} />;
}

export function ProjectsView({ state, onRetry }: { state: Load<PortalProject[]>; onRetry: () => void }) {
  useDocumentTitle("Your projects");
  if (state.phase === "not-found") return <NotFound />;
  return (
    <section aria-labelledby="portal-projects-title">
      <PageHeading id="portal-projects-title">Your projects</PageHeading>
      {state.phase === "loading" ? <Loading label="Loading your projects…" /> : null}
      {state.phase === "error" ? <LoadError what="your projects" onRetry={onRetry} /> : null}
      {state.phase === "ready" && state.data.length === 0 ? (
        <div className="portal__empty">
          <p className="portal__state-title">No projects yet</p>
          <p>When the studio shares a project with you, you&apos;ll find it here.</p>
        </div>
      ) : null}
      {state.phase === "ready" && state.data.length > 0 ? (
        <ul className="portal__cards">
          {state.data.map((p) => (
            <li key={p.slug} className="portal__card">
              <h2 className="portal__card-title">
                <Link to={`/portal/projects/${encodeURIComponent(p.slug)}`}>{p.name}</Link>
              </h2>
              {p.description ? <p className="portal__card-text">{p.description}</p> : null}
            </li>
          ))}
        </ul>
      ) : null}
    </section>
  );
}

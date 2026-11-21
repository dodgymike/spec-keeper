/**
 * PORTAL-4: pieces every portal page shares. The loading, not-found and
 * error states live here so every page says the same thing in the same words.
 *
 * Not found is deliberately ONE message for every 404 (and for an id or slug
 * the client refused to send): it never says whether something exists, never
 * echoes the id or slug, and never shows the server's error text.
 */
import { useCallback, useEffect, useRef, useState, type ReactNode } from "react";
import { Link } from "react-router-dom";
import { isNotFound } from "./api";
import { portalBrand } from "./access";
import { knownStatus, statusLabel } from "./format";

export type Load<T> =
  | { phase: "loading" }
  | { phase: "ready"; data: T }
  | { phase: "not-found" }
  | { phase: "error" };

/** Run `fn` on mount and whenever `key` changes; `reload()` runs it again. */
export function useLoad<T>(fn: () => Promise<T>, key: string): { state: Load<T>; reload: () => void } {
  // The state remembers which key it belongs to, so on the render where the key
  // changes the previous key's data is never shown under the new URL.
  const [held, setHeld] = useState<{ key: string; state: Load<T> }>({ key, state: { phase: "loading" } });
  const [attempt, setAttempt] = useState(0);
  const fnRef = useRef(fn);
  fnRef.current = fn;

  useEffect(() => {
    let live = true;
    setHeld({ key, state: { phase: "loading" } });
    fnRef.current().then(
      (data) => live && setHeld({ key, state: { phase: "ready", data } }),
      (err) => live && setHeld({ key, state: { phase: isNotFound(err) ? "not-found" : "error" } }),
    );
    return () => {
      live = false;
    };
  }, [key, attempt]);

  const reload = useCallback(() => setAttempt((n) => n + 1), []);
  return { state: held.key === key ? held.state : { phase: "loading" }, reload };
}

/** Sets the tab title to "<page> · <brand>". */
export function useDocumentTitle(page: string | null): void {
  useEffect(() => {
    document.title = page ? `${page} · ${portalBrand()}` : portalBrand();
  }, [page]);
}

/** The page's `<h1>`. It takes focus when it mounts, so a route change is announced. */
export function PageHeading({ id, children }: { id?: string; children: ReactNode }) {
  const ref = useRef<HTMLHeadingElement>(null);
  useEffect(() => {
    ref.current?.focus();
  }, []);
  return (
    <h1 className="portal__title" id={id} tabIndex={-1} ref={ref}>
      {children}
    </h1>
  );
}

export function Loading({ label }: { label: string }) {
  return (
    <p className="portal__quiet" role="status">
      {label}
    </p>
  );
}

/** The single not-found state. Takes no props on purpose: nothing about the request reaches the page. */
export function NotFound() {
  useDocumentTitle("Not found");
  return (
    <section className="portal__state" aria-labelledby="portal-state-title">
      <PageHeading id="portal-state-title">We can&apos;t find that page</PageHeading>
      <p>The link may be out of date, or the page may not be shared with you.</p>
      <p>
        <Link to="/portal" className="portal__button portal__button--secondary">
          Back to your projects
        </Link>
      </p>
    </section>
  );
}

/**
 * Anything other than a 404: a fixed message (the server's text is never shown)
 * and a retry. `page` makes the message the page's focused `<h1>` (when the
 * whole page failed); otherwise it is an alert inside a page that has one.
 */
export function LoadError({ what, onRetry, page = false }: { what: string; onRetry: () => void; page?: boolean }) {
  const title = <>We couldn&apos;t load {what}.</>;
  return (
    <section className="portal__state" role={page ? undefined : "alert"}>
      {page ? <PageHeading>{title}</PageHeading> : <p className="portal__state-title">{title}</p>}
      <p>This is usually temporary. Please try again in a moment.</p>
      <p>
        <button type="button" className="portal__button portal__button--secondary" onClick={onRetry}>
          Try again
        </button>
      </p>
    </section>
  );
}

/** A status pill coloured by `[data-status]` (no inline style: CSP). */
export function StatusPill({ status }: { status: string | null }) {
  return (
    <span className="portal__status" data-status={knownStatus(status) ? status ?? undefined : undefined}>
      {statusLabel(status)}
    </span>
  );
}

/** "Your projects / <project>" breadcrumb trail. The last crumb is the current page. */
export function Crumbs({ items }: { items: { label: string; to?: string }[] }) {
  return (
    <nav aria-label="Breadcrumb" className="portal__crumbs">
      <ol>
        {items.map((item, i) => (
          <li key={i}>
            {item.to ? (
              <Link to={item.to}>{item.label}</Link>
            ) : (
              <span aria-current="page">{item.label}</span>
            )}
          </li>
        ))}
      </ol>
    </nav>
  );
}

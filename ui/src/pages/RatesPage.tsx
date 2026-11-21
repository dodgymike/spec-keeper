/**
 * Rates (BILLING-7): a project's hourly billing rates, for the people who
 * handle billing on it. Route `/projects/:slug/rates`.
 *
 * WHO SEES WHAT. The server answers the rate routes only for a person who holds
 * billing on the project (a `manager`, or a member with `billing: true`, in
 * `spec-humans`); everyone else, administrators and agents included, gets the
 * same 404 as a missing project. So this page asks first (`probeRateAccess`) and
 * loads nothing else until the answer is yes. A "no" is a calm notice that says
 * who can see rates, never an error: in production nobody holds billing until
 * the `spec-humans` backfill has run, so the notice is what everyone sees then.
 *
 * WHAT. Rates are insert-only and effective-dated: a rate is never edited or
 * deleted, a change is a new rate with the time it starts. The page shows one
 * scope's history (this project, an epic, a task, or a client) with the rate in
 * force now, and adds a rate in the scope's own currency. Amounts are integer
 * minor units on the wire; see `lib/rates.ts` for the float-free conversion.
 *
 * MONEY HYGIENE. Rates live in component state only: nothing is cached in
 * storage, and `api/rates.ts` sends every request `cache: "no-store"`. The view
 * is keyed by slug, so moving to another project drops the previous one's rates.
 */
import { useEffect, useId, useMemo, useRef, useState, type FormEvent, type RefObject } from "react";
import { Link, useParams } from "react-router-dom";

import { ApiError, getProject, getTask, listEpics } from "../api/client";
import type { Epic, Project, TaskStatus } from "../api/types";
import {
  createRate,
  isRateError,
  listProjectClients,
  listRates,
  newRateKey,
  probeRateAccess,
  type ProjectClient,
  type Rate,
  type RateScope,
} from "../api/rates";
import { useAuth } from "../auth/AuthContext";
import { Card } from "../components/Card";
import {
  formatInstant,
  formatMinor,
  isBackdated,
  localInputToIso,
  localTimeZoneName,
  minorDigits,
  parseAmountToMinor,
  rateStandings,
} from "../lib/rates";
import "./RatesPage.css";

export function RatesPage() {
  const { slug = "" } = useParams<{ slug: string }>();
  // Keyed: another project's rates never survive a slug change.
  return <RatesView key={slug} slug={slug} />;
}

type ViewState =
  | { status: "checking" }
  | { status: "denied" }
  | { status: "error" }
  | { status: "ready"; project: Project; epics: Epic[]; clients: ProjectClient[] };

function RatesView({ slug }: { slug: string }) {
  const [state, setState] = useState<ViewState>({ status: "checking" });
  const [attempt, setAttempt] = useState(0);
  const headingRef = useRef<HTMLHeadingElement>(null);

  useEffect(() => {
    let cancelled = false;
    setState({ status: "checking" });
    (async () => {
      const access = await probeRateAccess(slug);
      if (cancelled) return;
      if (access === "denied") return setState({ status: "denied" });
      if (access === "unknown") return setState({ status: "error" });
      try {
        const [project, epics, clients] = await Promise.all([getProject(slug), listEpics(slug), listProjectClients(slug)]);
        if (!cancelled) setState({ status: "ready", project, epics, clients });
      } catch {
        if (!cancelled) setState({ status: "error" });
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [slug, attempt]);

  useEffect(() => {
    if (state.status !== "checking") headingRef.current?.focus();
  }, [state.status]);

  return (
    <section className="rates" aria-busy={state.status === "checking"}>
      <p className="rates__back">
        <Link to={`/projects/${encodeURIComponent(slug)}`}>&larr; Back to {slug}</Link>
      </p>
      <h1 className="rates__title" tabIndex={-1} ref={headingRef}>
        Rates
      </h1>
      {state.status === "checking" && <p className="rates__muted">Checking access&hellip;</p>}
      {state.status === "denied" && <RatesDenied slug={slug} />}
      {state.status === "error" && (
        <Card className="rates__notice">
          <h2 className="rates__notice-title">Rates couldn&rsquo;t be loaded</h2>
          <p>The server didn&rsquo;t respond. Nothing was changed.</p>
          <button type="button" className="rates__button" onClick={() => setAttempt((n) => n + 1)}>
            Try again
          </button>
        </Card>
      )}
      {state.status === "ready" && <RatesWorkspace project={state.project} epics={state.epics} clients={state.clients} />}
    </section>
  );
}

/**
 * The calm "not for you" notice, for anyone without billing on the project.
 * It does not say whether the project exists: the server does not either.
 * Exported for render tests.
 */
export function RatesDenied({ slug }: { slug: string }) {
  return (
    <Card className="rates__notice">
      <h2 className="rates__notice-title">Rates for {slug} are visible to billing holders only</h2>
      <p>
        Rates are shown only to people who handle billing on this project: its managers, and members given billing
        access. Administrators and agents are not included.
      </p>
      <p>To get access, ask a manager of this project. A change to your account takes effect at your next sign-in.</p>
    </Card>
  );
}

// --- the workspace (billing holders only) --------------------------------------

type ScopeChoice = "project" | "epic" | "task" | "client";

/** One resolved scope: where its rates live, what to call it, and the currency its rates must use. */
export interface ResolvedScope {
  scope: RateScope;
  label: string;
  /** The currency every rate on this scope must use; null when it cannot be known (see `clientId`). */
  currency: string | null;
  /** The client the scope bills to; null when it has none. */
  clientId: string | null;
}

function clientCurrency(clients: ProjectClient[], clientId: string | null | undefined): Pick<ResolvedScope, "currency" | "clientId"> {
  if (!clientId) return { currency: null, clientId: null };
  return { currency: clients.find((c) => c.public_id === clientId)?.currency ?? null, clientId };
}

/** A pending rate's key, and the scope + time type it belongs to. */
export interface PendingRateKey {
  key: string;
  group: string;
}

/**
 * The `Idempotency-Key` for one rate (`payload`: scope + body, as JSON). Only
 * the LATEST attempt in a `group` (scope + time type) holds a key: retrying it
 * after a lost response replays it, whatever other scopes or time types were
 * tried in between. Attempting a different rate in the same group retires the
 * older key, because the server replays the first body for a key without
 * comparing: replaying an older attempt after a newer one may have landed would
 * save nothing while the page said "Rate added". The cost is at most a
 * duplicate row (an older attempt that did land, retried after a newer one),
 * never a false success.
 */
export function rateKeyFor(keys: Map<string, PendingRateKey>, payload: string, group: string, make: () => string = newRateKey): string {
  let entry = keys.get(payload);
  if (!entry) {
    settleRateKeys(keys, group);
    entry = { key: make(), group };
    keys.set(payload, entry);
  }
  return entry.key;
}

/**
 * After a save in `group`, forget EVERY pending key of that group, not only the
 * one just saved. A key kept from an earlier unconfirmed attempt would otherwise
 * replay that old rate later (after another rate replaced it) and save nothing,
 * while the page said "Rate added".
 */
export function settleRateKeys(keys: Map<string, PendingRateKey>, group: string): void {
  for (const [payload, entry] of keys) if (entry.group === group) keys.delete(payload);
}

function RatesWorkspace({ project, epics, clients }: { project: Project; epics: Epic[]; clients: ProjectClient[] }) {
  const [choice, setChoiceState] = useState<ScopeChoice>("project");
  // Outlives the per-scope form, so switching scope does not lose a pending rate's key.
  const keysRef = useRef(new Map<string, PendingRateKey>());
  const [epicId, setEpicId] = useState(epics[0]?.public_id ?? "");
  const [clientId, setClientId] = useState(clients[0]?.public_id ?? "");
  const [task, setTask] = useState<ResolvedScope | null>(null);
  const [reload, setReload] = useState(0);
  const ids = useId();
  const setChoice = (value: ScopeChoice) => {
    setChoiceState(value);
    if (value !== "task") setTask(null); // the finder's text is gone; don't show a task it no longer names
  };

  const resolved: ResolvedScope | null = useMemo(() => {
    if (choice === "project") {
      return {
        scope: { type: "project", id: project.public_id },
        label: `the ${project.name} project`,
        ...clientCurrency(clients, project.client_id),
      };
    }
    if (choice === "epic") {
      const epic = epics.find((e) => e.public_id === epicId);
      return epic
        ? { scope: { type: "epic", id: epic.public_id }, label: `epic ${epic.key}`, ...clientCurrency(clients, epic.effective_client_id) }
        : null;
    }
    if (choice === "client") {
      const client = clients.find((c) => c.public_id === clientId);
      return client ? { scope: { type: "client", id: client.public_id }, label: `client ${client.name}`, currency: client.currency, clientId: client.public_id } : null;
    }
    return task;
  }, [choice, epicId, clientId, task, project, epics, clients]);

  return (
    <>
      <p className="rates__intro">
        Hourly billing rates for <strong>{project.name}</strong>. Rates can&rsquo;t be edited or deleted: to change a
        rate, add a new one with a start time. The latest rate that has started is in force. Earlier rates stay as
        history. A task&rsquo;s rate overrides its epic&rsquo;s, an epic&rsquo;s overrides the project&rsquo;s, and the
        project&rsquo;s overrides the client&rsquo;s.
      </p>
      <p className="rates__audience">
        Visible only to billing holders on this project. Not to staff, clients, administrators or agents.
      </p>

      <Card className="rates__panel">
        <fieldset className="rates__fieldset">
          <legend className="rates__legend">Show rates for</legend>
          <div className="rates__choices">
            {(
              [
                ["project", "This project"],
                ["epic", "An epic"],
                ["task", "A task"],
                ["client", "A client"],
              ] as const
            ).map(([value, label]) => (
              <label key={value} className="rates__choice">
                <input
                  type="radio"
                  name={`${ids}-scope`}
                  value={value}
                  checked={choice === value}
                  onChange={() => setChoice(value)}
                />
                {label}
              </label>
            ))}
          </div>
          {choice === "epic" &&
            (epics.length === 0 ? (
              <p className="rates__muted">This project has no epics.</p>
            ) : (
              <div className="rates__field">
                <label htmlFor={`${ids}-epic`}>Epic</label>
                <select id={`${ids}-epic`} value={epicId} onChange={(e) => setEpicId(e.target.value)}>
                  {epics.map((e) => (
                    <option key={e.public_id} value={e.public_id}>
                      {e.key}: {e.title}
                    </option>
                  ))}
                </select>
              </div>
            ))}
          {choice === "task" && <TaskFinder slug={project.slug} clients={clients} onFound={setTask} />}
          {choice === "client" &&
            (clients.length === 0 ? (
              <p className="rates__muted">This project has no client.</p>
            ) : (
              <div className="rates__field">
                <label htmlFor={`${ids}-client`}>Client</label>
                <select id={`${ids}-client`} value={clientId} onChange={(e) => setClientId(e.target.value)}>
                  {clients.map((c) => (
                    <option key={c.public_id} value={c.public_id}>
                      {c.name} ({c.currency}){c.archived_at ? ", archived" : ""}
                    </option>
                  ))}
                </select>
                <p className="rates__hint">
                  A client rate is the fallback for that client&rsquo;s work on every project it is attached to.
                </p>
              </div>
            ))}
        </fieldset>
      </Card>

      {resolved && (
        <>
          <RateHistory key={`${resolved.scope.type}:${resolved.scope.id}:${reload}`} slug={project.slug} resolved={resolved} />
          <AddRateForm
            key={`${resolved.scope.type}:${resolved.scope.id}`}
            slug={project.slug}
            resolved={resolved}
            keys={keysRef.current}
            onSaved={() => setReload((n) => n + 1)}
          />
        </>
      )}
    </>
  );
}

function TaskFinder({
  slug,
  clients,
  onFound,
}: {
  slug: string;
  clients: ProjectClient[];
  onFound: (scope: ResolvedScope | null) => void;
}) {
  const [text, setText] = useState("");
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState("");
  const id = useId();

  async function find(event: FormEvent) {
    event.preventDefault();
    const ident = text.trim();
    if (!ident || busy) return;
    setBusy(true);
    setMessage("");
    try {
      const task = await getTask(slug, ident);
      onFound({
        scope: { type: "task", id: task.public_id },
        label: `task ${task.key ?? task.display_id}`,
        ...clientCurrency(clients, task.effective_client_id),
      });
      setMessage(`Showing ${task.key ?? task.display_id}: ${task.title}`);
    } catch (err) {
      onFound(null);
      setMessage(err instanceof ApiError && err.status === 404 ? `No task ${ident} on this project.` : "Lookup failed. Try again.");
    } finally {
      setBusy(false);
    }
  }

  return (
    <form className="rates__finder" onSubmit={(e) => void find(e)}>
      <div className="rates__field">
        <label htmlFor={`${id}-task`}>Task key</label>
        <input id={`${id}-task`} value={text} placeholder="e.g. LH-12" autoComplete="off" onChange={(e) => setText(e.target.value)} />
      </div>
      <button type="submit" className="rates__button" aria-disabled={busy}>
        Find task
      </button>
      <p className="rates__message" role="status">
        {message}
      </p>
    </form>
  );
}

// --- history --------------------------------------------------------------------

type HistoryState =
  | { status: "loading" }
  | { status: "client_denied" }
  | { status: "error" }
  | { status: "ready"; rates: Rate[]; truncated: boolean };

function RateHistory({ slug, resolved }: { slug: string; resolved: ResolvedScope }) {
  const [state, setState] = useState<HistoryState>({ status: "loading" });
  const [attempt, setAttempt] = useState(0);
  const now = useMinuteClock();
  const { user } = useAuth();

  useEffect(() => {
    let cancelled = false;
    setState({ status: "loading" });
    listRates(slug, resolved.scope)
      .then((res) => !cancelled && setState({ status: "ready", ...res, rates: res.rates }))
      .catch((err) => !cancelled && setState({ status: isRateError(err, "client_denied") ? "client_denied" : "error" }));
    return () => {
      cancelled = true;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [slug, resolved.scope.type, resolved.scope.id, attempt]);

  return (
    <section className="rates__history" aria-labelledby={`rates-history-${resolved.scope.id}`} aria-busy={state.status === "loading"}>
      <h2 className="rates__section-title" id={`rates-history-${resolved.scope.id}`}>
        Rates for {resolved.label}
      </h2>
      {state.status === "loading" && <p className="rates__muted">Loading rates&hellip;</p>}
      {state.status === "error" && (
        <p className="rates__muted">
          Rates couldn&rsquo;t be loaded.{" "}
          <button type="button" className="rates__button" onClick={() => setAttempt((n) => n + 1)}>
            Try again
          </button>
        </p>
      )}
      {state.status === "client_denied" && <ClientDeniedNotice />}
      {state.status === "ready" && (
        <RateHistoryTable rates={state.rates} truncated={state.truncated} now={now} me={user?.sub ?? null} />
      )}
    </section>
  );
}

/** `Date.now()`, refreshed every minute, so "In force" and "Scheduled" move on while the page is open. */
function useMinuteClock(): number {
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    const timer = setInterval(() => setNow(Date.now()), 60_000);
    return () => clearInterval(timer);
  }, []);
  return now;
}

/** A client also used on a project where you lack billing. Exported for render tests. */
export function ClientDeniedNotice() {
  return (
    <p className="rates__notice-inline">
      This client is also on a project where you don&rsquo;t have billing access, so its rates are hidden. A client rate
      applies on every project the client is on.
    </p>
  );
}

const STATUS_LABEL: Record<TaskStatus, string> = {
  todo: "To do",
  in_progress: "In progress",
  blocked: "Blocked",
  deferred: "Deferred",
  done: "Done",
  superseded: "Superseded",
  cancelled: "Cancelled",
};

/** `tracked` -> "Tracked time"; `status:blocked` -> "Time in Blocked". */
export function rateKindLabel(kind: string | undefined): string {
  if (kind === "tracked") return "Tracked time";
  if (kind === "agent") return "Agent time";
  if (kind?.startsWith("status:")) {
    const status = kind.slice("status:".length) as TaskStatus;
    return `Time in ${STATUS_LABEL[status] ?? status}`;
  }
  return kind ?? "—";
}

const STANDING_LABEL = { in_force: "In force", scheduled: "Scheduled", replaced: "Ended" } as const;

/** The history, newest first. Exported for render tests (pass a fixed `now`). */
export function RateHistoryTable({
  rates,
  truncated,
  now,
  me,
}: {
  rates: Rate[];
  truncated: boolean;
  now: number;
  me: string | null;
}) {
  if (rates.length === 0) {
    return <p className="rates__muted">No rates yet.</p>;
  }
  // The server's clock is at least the newest created_at it sent: a browser clock running slow must not
  // show a rate that was just added "now" as Scheduled.
  const serverNow = rates.reduce((max, r) => Math.max(max, Date.parse(r.created_at) || 0), 0);
  // The server lists oldest first, so a truncated history is missing the NEWEST rates: no standing can be trusted.
  const standings = truncated ? null : rateStandings(rates, Math.max(now, serverNow));
  const ordered = [...rates].reverse();
  return (
    <>
      {/* Explicit roles: below 640px the table is restyled as blocks, which drops implicit table semantics in some browsers. */}
      <table className="rates__table" role="table">
        <caption className="rates__sr-only">Rate history by time type, newest first</caption>
        <thead role="rowgroup">
          <tr role="row">
            <th scope="col" role="columnheader">Time type</th>
            <th scope="col" role="columnheader">Per hour</th>
            <th scope="col" role="columnheader">Starts</th>
            <th scope="col" role="columnheader">Standing</th>
            <th scope="col" role="columnheader">Added</th>
          </tr>
        </thead>
        <tbody role="rowgroup">
          {ordered.map((rate) => {
            const info = standings?.get(rate.public_id) ?? null;
            const standing = info?.standing ?? "unknown";
            return (
              <tr key={rate.public_id} role="row" className={`rates__row rates__row--${standing}`}>
                <td role="cell" data-label="Time type"><span className="rates__cell">{rateKindLabel(rate.rate_kind)}</span></td>
                <td role="cell" data-label="Per hour" className="rates__amount"><span className="rates__cell">
                  {formatMinor(rate.amount_minor_per_hour, rate.currency)}
                  {rate.currency ? <span className="rates__currency"> {rate.currency}</span> : null}
                </span></td>
                <td role="cell" data-label="Starts"><span className="rates__cell">
                  <time dateTime={rate.effective_from}>{formatInstant(rate.effective_from)}</time>
                  {isBackdated(rate) ? <> <span className="rates__tag">Back-dated</span></> : null}
                </span></td>
                <td role="cell" data-label="Standing"><span className="rates__cell">
                  {info ? (
                    <span className={`rates__standing rates__standing--${standing}`}>{STANDING_LABEL[info.standing]}</span>
                  ) : (
                    "—"
                  )}
                  {info?.endedAt ? (
                    <>
                      {" "}
                      <time dateTime={info.endedAt}>{formatInstant(info.endedAt)}</time>
                    </>
                  ) : null}
                </span></td>
                <td role="cell" data-label="Added"><span className="rates__cell">
                  <time dateTime={rate.created_at}>{formatInstant(rate.created_at)}</time>
                  {rate.created_by_sub && rate.created_by_sub === me ? " (you)" : ""}
                </span></td>
              </tr>
            );
          })}
        </tbody>
      </table>
      {truncated && (
        <p className="rates__muted">
          Showing the oldest {rates.length} rates. Newer rates aren&rsquo;t listed, so standings can&rsquo;t be shown.
        </p>
      )}
    </>
  );
}

function capitalise(text: string): string {
  return text ? text[0].toUpperCase() + text.slice(1) : text;
}

// --- add a rate -----------------------------------------------------------------

const KIND_OPTIONS: [string, string][] = [
  ["tracked", "Tracked time (timers)"],
  ["agent", "Agent time"],
  ...(Object.keys(STATUS_LABEL) as TaskStatus[]).map((s): [string, string] => [`status:${s}`, `Time in ${STATUS_LABEL[s]}`]),
];

/** Copy for a failed save. Exported for tests. */
export function saveFailureMessage(err: unknown): string {
  if (isRateError(err, "network", "server")) {
    return "Not confirmed. The history above has been reloaded: if the rate isn’t there, select Add rate again. The same details won’t add it twice.";
  }
  if (isRateError(err, "denied")) return "You no longer handle billing on this project, so the rate wasn’t saved.";
  if (isRateError(err, "client_denied")) return "This client also works on a project where you don’t handle billing, so you can’t set its rates.";
  if (isRateError(err, "scope_missing")) return "That epic or task no longer exists. Nothing was saved.";
  if (isRateError(err, "forbidden")) return "Your account can see rates but not change them.";
  if (isRateError(err, "signed_out")) return "Your session ended. Sign in again; nothing was saved.";
  if (isRateError(err, "blocked")) return "The request was blocked before it reached the Spec Server. Nothing was saved.";
  if (isRateError(err, "invalid")) {
    if (err.code === "currency_mismatch") return "The client’s currency changed since this page loaded. Reload the page and try again.";
    if (err.code === "no_client") return "This has no client, so its rates have no currency yet. Nothing was saved.";
    if (err.code === "no_identity") return "Rates can only be set by a signed-in person. Nothing was saved.";
    return "The Spec Server didn’t accept this rate. Check the amount and the start time.";
  }
  return "The rate wasn’t saved. Try again.";
}

function amountProblem(reason: "empty" | "format" | "too_many_decimals" | "too_large", currency: string, digits: number): string {
  if (reason === "empty") return "Enter an amount.";
  if (reason === "format") return digits > 0 ? `Digits only, with a point for decimals: 95.${"5".padEnd(digits, "0")}.` : "Digits only, no decimals.";
  if (reason === "too_many_decimals") return `${currency} allows ${digits} decimal place${digits === 1 ? "" : "s"}.`;
  return "Amount too large.";
}

export function AddRateForm({
  slug,
  resolved,
  keys,
  onSaved,
}: {
  slug: string;
  resolved: ResolvedScope;
  keys: Map<string, PendingRateKey>;
  onSaved: () => void;
}) {
  const [kind, setKind] = useState("tracked");
  const [amount, setAmount] = useState("");
  const [when, setWhen] = useState<"now" | "at">("now");
  const [at, setAt] = useState("");
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState("");
  const [failed, setFailed] = useState(false);
  const amountRef = useRef<HTMLInputElement>(null);
  const atRef = useRef<HTMLInputElement>(null);
  const [invalidField, setInvalidField] = useState<"amount" | "at" | null>(null);
  const id = useId();

  const { currency } = resolved;
  if (!currency) {
    return (
      <Card className="rates__panel">
        <h2 className="rates__section-title">Add a rate</h2>
        <p className="rates__notice-inline">
          {resolved.clientId === null
            ? `${capitalise(resolved.label)} has no client, so it has no currency. Set a client on the project to add rates.`
            : `${capitalise(resolved.label)} bills to a client no longer on this project. Re-attach that client or set a different one to add rates.`}
        </p>
      </Card>
    );
  }

  const parsed = parseAmountToMinor(amount, currency);
  const startIso = when === "at" ? localInputToIso(at) : null;
  const startInPast = startIso !== null && Date.parse(startIso) < Date.now();
  const zone = localTimeZoneName();
  const digits = minorDigits(currency);

  async function save(event: FormEvent) {
    event.preventDefault();
    if (busy || !currency) return;
    if (!parsed.ok) {
      setFailed(true);
      setInvalidField("amount");
      setMessage(amountProblem(parsed.reason, currency, digits));
      amountRef.current?.focus();
      return;
    }
    if (when === "at" && startIso === null) {
      setFailed(true);
      setInvalidField("at");
      setMessage("Enter a start date and time (years 2000–2999).");
      atRef.current?.focus();
      return;
    }
    setInvalidField(null);
    const body = { rate_kind: kind, amount_minor_per_hour: parsed.minor, currency, ...(startIso ? { effective_from: startIso } : {}) };
    // Same rate, same key: a retry after a lost response replays rather than adding a second rate.
    const payload = JSON.stringify([resolved.scope, body]);
    const group = JSON.stringify([resolved.scope, kind]);
    const key = rateKeyFor(keys, payload, group);
    setBusy(true);
    setFailed(false);
    setMessage("Saving…");
    try {
      await createRate(slug, resolved.scope, body, key);
      settleRateKeys(keys, group);
      setAmount("");
      setWhen("now");
      setAt("");
      setMessage(`Rate added: ${formatMinor(parsed.minor, currency)} per hour.`);
      onSaved();
    } catch (err) {
      setFailed(true);
      setMessage(saveFailureMessage(err));
      // The outcome is unknown: re-read the history so it shows a rate that did land. The key is kept for a retry.
      if (isRateError(err, "network", "server")) onSaved();
    } finally {
      setBusy(false);
    }
  }

  return (
    <Card className="rates__panel">
      <form className="rates__form" onSubmit={(e) => void save(e)} noValidate>
        <h2 className="rates__section-title">Add a rate for {resolved.label}</h2>
        <div className="rates__field">
          <label htmlFor={`${id}-kind`}>Time type</label>
          <select id={`${id}-kind`} value={kind} onChange={(e) => setKind(e.target.value)}>
            {KIND_OPTIONS.map(([value, label]) => (
              <option key={value} value={value}>
                {label}
              </option>
            ))}
          </select>
        </div>
        <AmountField
          id={`${id}-amount`}
          inputRef={amountRef}
          value={amount}
          currency={currency}
          digits={digits}
          invalid={invalidField === "amount"}
          messageId={`${id}-msg`}
          onChange={(value) => {
            setAmount(value);
            if (invalidField === "amount") setInvalidField(null);
            if (!busy) setMessage("");
          }}
        />
        <fieldset className="rates__fieldset">
          <legend className="rates__legend">Starts</legend>
          <div className="rates__choices">
            <label className="rates__choice">
              <input type="radio" name={`${id}-when`} checked={when === "now"} onChange={() => setWhen("now")} />
              Now
            </label>
            <label className="rates__choice">
              <input type="radio" name={`${id}-when`} checked={when === "at"} onChange={() => setWhen("at")} />
              At a date and time
            </label>
          </div>
          {when === "at" && (
            <div className="rates__field">
              <label htmlFor={`${id}-at`}>Date and time ({zone})</label>
              <input
                id={`${id}-at`}
                ref={atRef}
                type="datetime-local"
                value={at}
                aria-invalid={invalidField === "at" || undefined}
                aria-describedby={[startIso ? `${id}-at-hint` : "", invalidField === "at" ? `${id}-msg` : ""].filter(Boolean).join(" ") || undefined}
                onChange={(e) => {
                  setAt(e.target.value);
                  if (invalidField === "at") setInvalidField(null);
                  if (!busy) setMessage("");
                }}
              />
              {startIso && (
                <p className="rates__hint" id={`${id}-at-hint`}>
                  {startInPast
                    ? `Starts ${formatInstant(startIso)}, in the past. This rate applies from then until the next rate of this type starts. It is recorded as back-dated, and earlier rates stay in the history.`
                    : `Starts ${formatInstant(startIso)}. The current rate applies until then.`}
                </p>
              )}
            </div>
          )}
        </fieldset>
        {parsed.ok && (
          <p className="rates__summary">
            {`Adds ${formatMinor(parsed.minor, currency)}/hour for ${rateKindLabel(kind).toLowerCase()} on ${resolved.label}, starting ${
              when === "now" ? "now" : startIso ? formatInstant(startIso) : "at the time you choose"
            }.`}
          </p>
        )}
        <button type="submit" className="rates__button rates__button--primary" aria-disabled={busy}>
          Add rate
        </button>
        <p id={`${id}-msg`} className={failed ? "rates__message rates__message--error" : "rates__message"} role="status" aria-live="polite">
          {message}
        </p>
      </form>
    </Card>
  );
}

function AmountField({
  id,
  inputRef,
  value,
  currency,
  digits,
  invalid,
  messageId,
  onChange,
}: {
  id: string;
  inputRef: RefObject<HTMLInputElement>;
  value: string;
  currency: string;
  digits: number;
  invalid: boolean;
  messageId: string;
  onChange: (value: string) => void;
}) {
  return (
    <div className="rates__field">
      <label htmlFor={id}>Amount per hour, in {currency}</label>
      <input
        id={id}
        ref={inputRef}
        inputMode={digits > 0 ? "decimal" : "numeric"}
        autoComplete="off"
        value={value}
        aria-invalid={invalid || undefined}
        aria-describedby={invalid ? `${id}-hint ${messageId}` : `${id}-hint`}
        placeholder={digits > 0 ? `e.g. 95.${"0".repeat(digits)}` : "e.g. 9500"}
        onChange={(e) => onChange(e.target.value)}
      />
      <p className="rates__hint" id={`${id}-hint`}>
        {digits > 0 ? `Up to ${digits} decimal place${digits === 1 ? "" : "s"}.` : `${currency} has no decimal places.`}
      </p>
    </div>
  );
}

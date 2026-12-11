# Spec Server Dashboard (UI)

A React + Vite + TypeScript single-page app that visualises the state of all
Spec Server projects (projects, epics, tasks, leases). This is the scaffold
built in **UI-1**: an app shell, a design-token theme (light + dark), a typed
API client, and one working screen (Projects overview). Later tasks (UI-2..8)
add the remaining views (see "Project detail view" below; lease/claim
status, charts, etc.) as nested routes under `src/App.tsx`.

## Requirements

- Node.js 20+ and npm.

## Running locally

```bash
cd ui
npm install
npm run dev
```

This starts the Vite dev server (default `http://localhost:5173`).

## Configuration

Copy `.env.example` to `.env.local` and adjust as needed:

| Variable | Default | Purpose |
| --- | --- | --- |
| `VITE_API_BASE` | `http://localhost:8080` | Base URL of the running Spec Server API. |
| `VITE_DEV_TOKEN` | unset | Optional dev-only bearer token, sent as `Authorization: Bearer <token>`. Only used when Cognito (below) is not configured; only needed if the API is deployed with `API_KEYS` configured. |
| `VITE_COGNITO_REGION` | `eu-west-1` | AWS region hosting the Cognito user pool (the app calls the regional Cognito-IDP JSON API directly). |
| `VITE_COGNITO_USER_POOL_ID` | unset | Cognito user pool ID, e.g. `eu-west-1_AbCdEfGhI`. |
| `VITE_COGNITO_CLIENT_ID` | unset | Public **native** app client ID for the human `ui` client (no secret, no PKCE/OAuth involved). |
| `VITE_ADMIN_GROUP` | `spec-admins` | Cognito group that gates the admin console (nav link + `/admin` route). Override to match a pool that renamed `AUTH_GROUP_ADMIN`; the server re-checks the group on every admin call regardless of this setting. |
| `VITE_WRITE_GROUP` | `spec-writers` | Cognito group the admin console **grants** when approving an agent for write access. Override to match a pool that renamed `AUTH_GROUP_WRITE` (`app/config.py:271`). A mismatch silently grants a group the pool does not have, and hides write controls from real writers. It is also a cosmetic display gate: `isWriterUser` (`src/auth/session.ts`) is true for this group or `VITE_ADMIN_GROUP` (admin implies write, as on the server) and gates write controls (board move handles). It reads only global groups, not per-project membership, so with `PROJECT_ISOLATION_ENFORCED` on, a writer who is a `reader` on a project still sees the controls and gets a 403; the server enforces every write. |
| `VITE_AGENT_EMAIL_DOMAIN` | `agents.spec-server.internal` | DNS-style domain used to synthesize agent usernames/emails (`<slug>@<domain>`), matching Terraform's `agent_username_domain`. Used by the admin console's Agents tab to tell agent users apart from humans. |
| `VITE_TURNSTILE_SITE_KEY` | unset | Cloudflare Turnstile site key. When set, a widget placeholder renders on the public `/request` access-request form. Loading the Turnstile script itself is a deploy follow-up (see below). |
| `VITE_CLIENT_GROUP` | `spec-clients` | PORTAL-4: the Cognito group that marks an external client (server knob `AUTH_GROUP_CLIENT`). A signed-in user in it gets the client portal at `/portal` and is redirected there from every staff URL, even if it also carries a staff group (the server treats it the same way). Cosmetic: the server confines a client token to the portal endpoints and 404s everything else. See "Client portal" below. |
| `VITE_PORTAL_BRAND` | `Client portal` | PORTAL-4: the name shown in the client portal's header, tab titles and sign-in screen, e.g. the studio's name. |

Cognito is considered "configured" when `VITE_COGNITO_REGION`,
`VITE_COGNITO_CLIENT_ID`, and `VITE_COGNITO_USER_POOL_ID` are all set;
otherwise the login flow is disabled entirely (local-dev fallback below).

### Human sign-in (UI-7 / AUTH-5 / HA-4)

When Cognito is configured (see above), the app requires sign-in via
**native Cognito WebAuthn passkeys** - it talks directly to the regional
Cognito-IDP JSON API over `fetch`; there is no Amplify, no Hosted UI, and no
OAuth/PKCE redirect. The auth code lives in `src/auth/`:

- `src/auth/cognito.ts` - the Cognito-IDP JSON API client and WebAuthn
  credential marshalling (`InitiateAuth`/`RespondToAuthChallenge` with the
  `USER_AUTH` and `WEB_AUTHN` challenge flows, `navigator.credentials`
  encoding/decoding). No OIDC library, no CDN script - CSP-clean by
  construction.
- `src/auth/session.ts` - a framework-agnostic singleton holding the
  sign-in/sign-up/recovery flows and the tokens. Access and id tokens are
  **in memory only** (never in any storage); the refresh token is also kept in
  `sessionStorage` (key `spec.auth.refresh`, tab-scoped) so a reload restores
  the session behind a "Restoring your session" splash (`status ===
  "restoring"`). Only a Cognito `NotAuthorizedException` signs a signed-in user
  out; transient failures (network, the 8 s refresh timeout, 5xx, throttling)
  get one retry and any other error is not retried, and both keep the session.
  A failed boot restore drops the token and signs out. See `SECURITY.md`,
  "Auth tokens: access/id in memory, refresh token in sessionStorage", for the
  trade-off.
- `src/auth/config.ts` / `src/auth/errors.ts` - env-driven config
  (region/user pool/client id) and typed Cognito error mapping.
- `src/auth/AuthContext.tsx` - a small React context wrapping that singleton
  for the header user chip and the auth pages.
- `src/pages/LoginPage.tsx` - native passkey sign-in (`USER_AUTH` +
  `WEB_AUTHN`) with an "email me a code instead" recovery path
  (`CUSTOM_AUTH` email one-time-code). An opt-in "Remember my email on this
  device" checkbox (default OFF) persists just the entered email via
  `src/lib/rememberedEmail.ts`; on a return visit that collapses the screen to
  a "Signing in as &lt;email&gt;" line + the passkey button alone (no
  auto-submit - the user still clicks), and a "Change email" button fully
  clears it and restores the normal input + checkbox and fallback paths.
- `src/lib/rememberedEmail.ts` - the guarded (`try/catch`, private-mode-safe)
  `localStorage` store for that opt-in email (`spec.login.email`); stores email
  ONLY, never a token/password.
- `src/pages/JoinPage.tsx` - invite-only onboarding at `/join?code=...`:
  `SignUp` with the invite code passed via `clientMetadata`, followed by
  email-OTP verification and passkey enrolment.
- `src/pages/SettingsPage.tsx` - lists the signed-in user's registered
  passkeys and lets them add or remove one.

There is no `/callback` route - sign-in never leaves the page (no
redirect-based OAuth flow to complete).

**Clients sign in to the portal (PORTAL-4).** The same Cognito sign-in serves
external clients (users in `VITE_CLIENT_GROUP`, default `spec-clients`, invited
through the ACCESS-8 client invite). After sign-in a client lands on `/portal`
from any URL and never mounts the staff dashboard; a staff session that opens
a `/portal` URL is sent to `/`. Signed out, a `/portal` URL shows the same
sign-in in portal branding. See "Client portal" below.

**WebAuthn RP ID:** the relying-party ID is the site host
(`window.location.hostname`) - i.e. the CloudFront host in production.

**Local-dev fallback:** leaving Cognito unconfigured disables this entirely -
no login screen, no redirect - and `client.ts`'s `getToken()` falls back to
`VITE_DEV_TOKEN` (or no auth), so the dashboard runs against a local open
server exactly as before.

**CSP note (for INFRA-5's CloudFront config):** because the app calls the
Cognito-IDP JSON API directly via `fetch`, `connect-src` must include
`https://cognito-idp.<VITE_COGNITO_REGION>.amazonaws.com` (e.g.
`https://cognito-idp.eu-west-1.amazonaws.com`). There is no separate Hosted-UI
domain and no top-level navigation to Cognito.

### Projects view

`/` (`src/pages/ProjectsPage.tsx`, folder logic in `src/lib/projectFolders.ts`)
lists the projects as cards. Each signed-in user can group them into their own
folders, loaded from `GET /api/v1/me/project-folders` and saved back to it. A
"New folder" button creates one. Each folder is a collapsible section showing
its name and project count; which folders are collapsed is remembered per viewer
in `localStorage`. The Unfiled section holds every project in no folder and is
always last. Folder names render as plain text.

To move a project, drag its card onto a folder or onto Unfiled; the target shows
a dashed highlight and a "Drop into X" hint, and the folder the project is
already in is not a target. The keyboard and touch path is each card's "Move
to…" button, which lists the folders, Unfiled and "New folder…". Moves are
announced politely to screen readers. A folder is renamed inline and moved with
its up/down buttons. Delete asks for confirmation and returns the folder's
projects to Unfiled; projects themselves are never deleted.

Limits, checked on the client and again by the server: at most 100 folders,
names of 1–64 characters after trimming and unique case-insensitively, a project
in at most one folder, and no nesting.

Saving is optimistic and coalesced: changes show at once, and edits within about
600 ms go out as one `PUT` with `If-Match: "v<n>"`. On a 412 the page refetches
and re-applies the pending change on top of the newer copy, or, if it no longer
applies, reloads and says your unsaved changes were discarded. Any other error
reverts the change with a message. A folder entry for a project slug the caller
can no longer see is hidden but kept on save. If the initial `GET` fails (for
example a 404 before the backend is deployed) the page silently shows the flat
project list as before.

### Project detail view

`/projects/:slug` (`src/pages/ProjectDetailPage.tsx`, helpers in
`src/lib/epicBoard.ts`) lists the project's epics as cards. Each card shows a
TL;DR (the first sentence of the epic's first description paragraph; the API has
no tldr field) and a "Details" disclosure with the full description as plain
text. Clicking a card (or the "No epic (n)" button) selects that epic; clicking
it again, or "Show all tasks", clears the selection. The selection lives in the
URL so it survives reload and can be shared:

- `?epic=<KEY>` — the selected epic; `?epic=__none__` selects tasks with no epic.
- `q=<text>` — the epic search: a case-insensitive literal substring match (not a
  regex) on each epic's key, title and description. The text is trimmed for
  matching and capped at 200 characters, including when prefilled from a link.
  It never clears `epic=`.
- `closed=1` — the status board's "Show closed (n)" toggle (a Closed task column).
- `finishedEpics=1` — the epic panel's "Show finished epics (n)" toggle. Off by
  default: a *finished* epic, one whose tasks are all `done`, `superseded` or
  `cancelled`, is hidden. An epic with no tasks, or with any task in another
  status (including one this bundle does not know), is never hidden.
  "Finished" is derived from task status, so it is independent of the epic's
  Completed column (its stored section) and of the board's `closed=1` column.
- **Rates** (BILLING-7): the header shows a "Rates" link to `/projects/:slug/rates`
  only when the caller holds billing on the project. It asks once per project
  (`GET .../rates?limit=1`, `src/hooks/useRateAccess.ts`); a 404, 401 or 403 shows
  no link, and so does a failed request. See "Rates" below.
- **Reports** (BILLING-6): the header shows a "Reports" link to
  `/projects/:slug/reports` for every signed-in person, with or without billing
  (without it the report is your own tracked time), and none with sign-in off.
  See "Reports" below.
- **Agent runs**: the header's "Agent runs" link (shown to everyone; the page
  explains a 403 or 404) opens
  `/projects/:slug/agent-runs` (`src/pages/AgentRunsPage.tsx`, calls in
  `src/api/agentRuns.ts`, filters in `src/lib/agentRuns.ts`), the spec-keeper
  plugin's run telemetry over `GET .../agent-runs/summary` and `GET .../agent-runs`
  (`AGENTS_API.md` → "Read runs and the summary (CCPLUGIN-12/13)"). It is its own
  page, not part of Reports: Reports needs a `spec-humans` person and has its own
  422, while run reads are for any human member and answer 422 `too_many_runs`.
  - **Totals** for the date range (UTC days, To included, sent as the half-open
    `[from, next midnight)`): runs, active and wall time, human prompts, marked
    corrections, interrupts, tool denials, errors and models, plus a "By agent"
    table whose labels link to that agent's runs. Tokens, cost and time waiting on
    a person appear only when the server sends them (billing on the project);
    otherwise the page says they need billing access. The summary takes only a
    date range, so the agent and model filters narrow the list, not the totals,
    and the page says so.
  - **Runs**, newest first, 50 a page: started, agent, task (linked with `?task=`;
    "No task", or "(not found)" when the task did not exist), status, active,
    wall, prompts, errors, models, and tokens and cost with billing. "Older runs"
    follows the server's `Link` offset (never offset + limit); "Newer runs" steps
    back. Filters and offset live in the URL (`?from&to&agent&model&offset`).
    Agent and model are checked with the server's own patterns before sending.
  - **States.** Loading (the last result stays dimmed under `aria-busy`), one
    "No agent runs in this range" notice when the range has none, "No runs match
    these filters", 403 "You can’t read agent runs here" (an agent account,
    API_KEYS mode, or no read access) and 404 "No agent runs for <slug>" with no
    form, signed out with Sign in, 422 `too_many_runs` ("Too many runs to total" /
    "to list": choose a shorter date range, with "Back to the newest runs" past
    the first page), and other 422s ("The server rejected these filters", no retry
    button), and 503, edge-blocked, network and server failures with Try again.
    Filters in the URL that cannot be sent (a reversed range, a malformed agent or
    model) show only the form's message and no stale results; a bad agent or model
    still loads the totals, which take only the range. Paging stops at 5,000 runs,
    and the page says so. Server messages are never shown; requests are
    `no-store` and nothing is stored outside component state.
- **Milestones** (SPRINT-19): the header's "Milestones" link opens
  `/projects/:slug/milestones[?milestone=<key>]` (`src/pages/MilestonesPage.tsx`,
  counting in `src/lib/milestoneProgress.ts`). One card per milestone, open ones
  first by due date, then closed: title, key, Open/Closed, the due date
  ("Overdue 8d · due <date>" for an open milestone past due, "Was due <date>" for a
  closed one), a native
  `<progress>` bar (none when nothing is countable) with "P% · N/M done" (M excludes cancelled and superseded
  tasks), the open work by status, and a "Sprints" table of every sprint that
  targets it, each linking to its sprint board. `?milestone=<key>` highlights
  that card and opens its sprints. The counts are made in the browser, with the
  server's rules (scope is the tasks whose current sprint targets the milestone),
  from the delta-synced task list (the same cheap head-cursor polling as the
  Progress page) plus the milestone and sprint lists, which load once and on
  Refresh. `GET .../milestones/{key}/progress` is costly and rate-limited, so it
  is called only when the loaded task list may be incomplete (at the 1000-task
  hydrate cap, or an older server that returns no `sprint` on tasks), for ONE
  milestone (the chosen one, else the first open one; the note names it), at
  most once per milestone per page load, never on a timer and not on Refresh.
  A 429 says the count is rate-limited and to reload the page in a minute (no
  retry button); a 503 offers "Try again"; a malformed answer is never shown.
  If the tasks fail to load, the cards show no counts (never a false "No
  tasks") and an alert offers "Try again". Read access is enough to see all of
  this.
  Writing (SPRINT-22): a writer also gets "New milestone" in the page header
  (key, title, due date, description) and, on each card, "Edit" plus "Close
  milestone…" / "Reopen milestone…" (a confirmed `PATCH` of `state`; a 409
  `milestone_has_open_sprints` names the planned, active or closing sprints that
  block closing). On an open milestone the card also has "New sprint" with that
  milestone preselected; after a sprint is created a notice explains that only
  one sprint can be active and links "Start <key> on the sprint board" (or
  "Open <key> on the sprint board" while another sprint is active).
  The forms are one dialog (`src/components/PlanFormDialog.tsx`, rules and
  messages in `src/lib/planForm.ts`) shared with the sprint board; how they
  save is described under "Sprint picker and header" below. A reader never sees
  these controls.
- **Client** (CLIENT-8, read-only): when the project has a client, the header
  shows "Client: <name>" under the slug. An epic card whose epic has a client
  shows it under the title with where it comes from: "Set on this epic" (the
  epic's own `client_id` override) or "Inherited from the project". The
  task-detail modal shows a Client row the same way: "Set on this task",
  "Inherited from epic <KEY>" or "Inherited from the project". A task row or an
  epic card says "Inherited (source not loaded)" when the epic and project held
  on the page do not name its client, e.g. a DynamoDB list that lags an epic or
  project change for a moment. A task's client is the row's
  `effective_client_id` (the server computes it on every read). An epic that
  inherits takes the project's client from the project row on the same page,
  because an epic list's `effective_client_id` can lag a project PATCH on
  DynamoDB and the card should not disagree with the header. A change-feed
  snapshot, which has only the overrides, falls back to `task ?? epic ??
  project` (`src/lib/clientCascade.ts`); no page renders from the delta cache yet.
  Names come only from `GET /projects/{slug}/clients` (read permission; only the
  clients attached to that project; never the admin-only global `GET /clients`),
  fetched only when something on the page names a client, refetched with the
  page and kept out of web storage (`src/api/clients.ts`,
  `src/hooks/useClientNames.ts`). An archived client is marked "(archived)"; an
  id the list does not have shows "Client not attached to this project" and a
  failed list "Client name unavailable", never the raw id. A task opened by
  link that names a client when nothing else on the page does shows "Client
  name not loaded" (the names were never requested). The client line on an
  epic card sits above the card's click target, so its name can be selected and
  copied without toggling the epic. A project where nothing names a client shows
  no client UI at all and sends no extra request; one that does shows "No
  client" on a task without one. Nobody can edit a client on this page: the
  editor and the client filter are on the Boards view (BOARDUI-9, see "Clients
  on the board" under "Boards view").
- **Edit** (BOARDUI-12): a writer gets "Edit" in the task modal, as on the
  Boards view (see "Edit a task" under "Boards view").
- **New epic and Edit epic** (BOARDUI-13): a writer gets "New epic" in the
  Epics header and "Edit" on each epic card (it sits above the card's click
  target, so it never toggles the selection). Both open `EpicFormDialog`
  (`src/components/EpicFormDialog.tsx`, logic in `src/lib/epicForm.ts`, writes
  in `src/api/epicsWrite.ts`) with Key (new only: a capital letter, then capital
  letters, digits, `-` or `_`, at most 32; it can't be changed later), Title,
  TL;DR and Details. The API has no TL;DR field: TL;DR is the description's
  first paragraph and Details the rest (leading indentation kept), saved with
  one blank line between them, and "Card shows:" previews the card's TL;DR (its
  first sentence; "(from Details)" when TL;DR is empty), tied to the TL;DR
  field. "Create epic" sends `POST .../epics` (`key`, `title`, `description`; a
  new epic starts in Backlog and uses the project's client). A key that exists
  is refused before sending, and the server's 409 marks the Key. A create whose
  answer was lost re-reads that key and counts as created when it exists with
  the same title. Editing asks first: "Review changes" lists them, then "Save
  changes" re-reads the epic and **writes nothing** if what you changed moved
  since you opened it: "Not saved: someone changed this epic's details since you
  opened it. Their version is shown under each field you edited…", with "Now
  saved: …" under each such field, so you never overwrite text you have not
  seen. Then it sends `PATCH .../epics/{key}` with only the changed fields. A
  re-read that fails sends nothing ("Couldn't check the epic before saving…").
  Epics have no version and ignore `If-Match`, so this narrows the lost-update
  window to the gap between the re-read and the PATCH; it is not a lock (and the
  DynamoDB re-read is eventually consistent): the review says "Two saves at the
  same moment can still overwrite each other." See `DECISIONS.md` 2026-11-21
  (BOARDUI-13) and task `3f354e2a` (the server-side precondition). Errors use
  the task forms' copy (edge firewall: "Edit the title, TL;DR or details and
  retry"; a permission 403 makes the page read-only). Focus starts in Key (new)
  or Title (edit), and returns to the epic's Edit button, else "New epic", after
  the dialog closes.
  Sprints (SPRINT-17): the epic card shows a "Sprint(s):" line, and the dialog
  has a Sprints chip field (`src/components/EpicSprintsField.tsx`). On create
  the chips are the starting set, sent as `sprints` in `POST .../epics`. On
  edit (legend "Sprints (saved on change)") each add or remove writes at once (`POST` / `DELETE
  .../epics/{key}/sprints`, idempotent; `addEpicSprint` / `removeEpicSprint` in
  `src/api/sprints.ts`), separate from "Review changes" and "Save changes";
  after one lands, "Review changes" with nothing else edited says "Sprint
  changes are already saved", and Discard says it keeps them. A
  reader sees the line but no chips. Sprint refusals and advisories show as
  described under "New task" in "Boards view".
- **Move to epic** (BOARDUI-14): with an epic selected, a writer can drag a
  task card from the status board onto any epic card (or "No epic") in the
  panel above; while a card is dragged every other epic card is outlined as a
  target (the task's own epic is not one, so the pointer shows "no drop" there;
  "No epic" is always shown to a writer, so starting a drag never moves the
  cards).
  A drop never writes on its own: it opens the same "Move to epic" dialog as
  the Boards view, with that epic chosen, which says where the task's client
  goes. Each card also has a "Move to epic…" button: the keyboard and touch
  path. After a move the task leaves the epic's board, the move is announced,
  and focus goes to the destination epic's Edit button (or "No epic").
- **New task** (BOARDUI-11): a writer gets a "New task" button in the header,
  which opens the same form as on the Boards view (see "New task" under
  "Boards view"). The Epic starts as the selected epic. The new task joins the
  list at once and is announced. A reader gets no button.

The epic cards sit in a bounded panel (about 60% of the viewport height, 45% on
narrow or short screens) that scrolls on both axes inside itself, so the task
list below stays reachable. A "Search epics" box above the scroll area filters
the cards client-side; the column counts follow the filter. The search only
covers the epics currently shown. With finished epics hidden, a column emptied
by that says "n finished hidden" (while searching, "No matches · n finished
hidden") rather than "Empty"; a search that matches only
hidden ones says how many and offers a "Show n finished" button; and a project
whose epics are all finished says so instead of showing an empty panel.
"No epics match." is shown when nothing matches, and Clear or Escape empties the
box. If the selected epic is filtered out or hidden as finished, a note says so
and its status board stays; "Show all tasks" still clears the selection. The
result count is announced politely once typing pauses (at once on Clear or
Escape), as is the number of finished epics each time the toggle is flipped.
Background refreshes keep the search text, the toggle and focus.

With an epic selected, the grouped task list is replaced by a status board with
per-column counts, in this order: Created (`todo`) -> In progress -> Blocked ->
Deferred -> Done. "Show closed (n)" adds a trailing Closed column holding
superseded, cancelled, and any status this bundle does not recognise.
The board is the shared, presentational `StatusBoard` / `StatusTaskCard` in
`src/components/StatusBoard.tsx` (BOARDUI-3). The page owns the URL params, the
announcer and the modal, and passes in the heading, the epic's tasks and a
"Show all tasks" control. Element ids come from `useId`, so more than one board
can share a page, and every rule the board uses lives in `StatusBoard.css`
(a7d71212); buttons a caller passes in `controls` are styled by the caller. The
heading count includes closed tasks even while Closed is hidden. A card shows its
owner cleaned by `displayHolder` (no bidi or control characters, at most 64
characters), because `owner` is free text any writer can set. The Boards view
adds drag and drop and card actions through the optional `cardExtras` and
`columnExtras` props; without them the board renders as before.
Background refreshes keep the current data on screen (skeleton only on first
load) and show an inline "Refresh failed" note instead of replacing the page.

Each status-board card is a button: click it (or press Enter or Space) to open
a read-only task-detail modal, a native `<dialog>`. It opens at once with the
list row, then fetches `GET /api/v1/projects/{slug}/tasks/{public_id}` (list
rows omit `notes` and `commits`) and `.../relations`, showing loading text
meanwhile and an error with a Retry button if a fetch fails (a non-JSON 403 is
reported as most likely the edge WAF, not your permissions). It shows the
key and title, status, priority, epic, the public ID (with a Copy button),
owner, lease expiry, component, tags, created/updated/completed times in UTC,
version, the client (see "Client" above), description, status note, proof command, notes (oldest first),
commits, relations, and the Jira key; everything is rendered as plain text.
The open task is mirrored in the `?task=<public_id>` URL param, so the modal
survives a reload and the URL can be shared. The value must be a full UUID
public ID: 8-character prefixes and task keys are ignored, a malformed value is
dropped from the URL silently, and closing the modal removes the param.
Escape, the Close button, or a click on the backdrop closes the modal, and
focus returns to the card (or to the page heading when the card is not on the
board). The 30-second background refresh neither closes the modal nor moves
focus; if the task's version has moved on, the modal quietly refetches it. On
narrow screens (480px and below) the modal is full-screen.

### Boards view

"Boards" in the header nav sits between Projects and Coordination and is
highlighted on `/boards` and `/boards/<slug>` (BOARDUI-8,
`src/components/AppLayout.test.tsx`). It opens `/boards`, a list of your
projects. Pick one to open
`/boards/<slug>`: its tasks as columns Created (`todo`) -> In progress ->
Blocked -> Deferred -> Done, with "Show closed (n)" adding a Closed column
(BOARDUI-7, `DECISIONS.md` Q3). It reuses `StatusBoard` and the task-detail
modal. URL params:
- `epic=<key>` (or `__none__` for tasks with no epic) and `q=<text>` (matches
  the title, key or display id) filter the cards. An `epic` that matches no epic
  shows as "Unknown epic".
- `closed=1` shows the Closed column.
- `task=<public_id>` opens the task-detail modal, as on the project page.
- `client=<client public_id>` (BOARDUI-9) shows only tasks whose **effective**
  client is that client, including tasks that inherit it from their epic or the
  project. The server filters (`GET /projects/{slug}/tasks?client=`), so the
  `epic` and `q` filters apply on top. Any reader may use it. The "Client"
  select (with "All clients") appears when the project has attached clients or
  a `client` is set, and a hint above the board says "Tasks for <client>,
  including those inheriting it from their epic or the project." A value that
  is not a lower-case uuid is dropped from the URL and never sent; one the list
  does not have shows as "Unknown client".
- `sprint=<key>` or `sprint=backlog` (SPRINT-18) shows only that sprint's
  tasks. The server filters (`GET /projects/{slug}/tasks?sprint=`), so `epic`
  and `q` apply on top. A value that is not a plain sprint key, or the filter
  keywords `active`/`none`, is dropped from the URL and never sent. A key the project has no sprint for says "This
  project has no sprint <key>. Pick another sprint, or All tasks." instead of
  loading. No `sprint` and no `task` opens the project's one `active` iteration
  (BOARDUI-15), set in the URL by a history replace once the sprint list loads.
  The board shows all tasks when there is no active iteration, more than one,
  only a `closing` one, or the sprint list fails or takes more than about 4 s to
  load. "All tasks" sets `sprint=*`, which is never a sprint key and is never
  re-defaulted. A `task=` link opens on all tasks, and closing its dialog sets
  `sprint=*`. Navigating in-app to a board URL with no params after the board
  has settled shows all tasks without a `sprint` in the URL (accepted).

Sprint picker and header (SPRINT-18). The "Sprint" select above the board
offers "All tasks" (which writes `?sprint=*`), "Backlog (unscheduled)", then the project's sprints in
groups: Active, Planned and Past. With a sprint chosen, its header shows the
name, state, dates, milestone and goal; the "Milestone <key>" in it links to that
milestone on the Milestones page (`?milestone=<key>`). A writer also gets "Start sprint" on a
planned sprint. It asks first ("Start <key>? It becomes the active sprint. …"; Escape or "Keep it planned" backs out), then sends
`POST /projects/{slug}/sprints/{key}/start` with `If-Match`. A 409
`sprint_active_exists` names the sprint that is already active and offers a
"View <key>" button. A 412, a `sprint_not_planned` or a lost answer re-reads
the sprint, and the message follows its state now. A reader gets the picker and
header but no Start or Close.

New and edit (SPRINT-22). A writer gets "New sprint" in the board header and
"Edit sprint" on an iteration's header (never on the backlog). One dialog
(`src/components/PlanFormDialog.tsx`, pure rules in `src/lib/planForm.ts`) serves
New/Edit sprint and New/Edit milestone, on the epic form's pattern. Sprint
fields: key, name, milestone (open milestones only), start and end date, goal.
Create writes at once ("Create sprint"; `POST /projects/{slug}/sprints`).
Edit goes "Review changes" (lists each change) then "Save changes", a `PATCH`
with `If-Match` from the version read. A 412 re-reads the item, keeps the
user's edits and shows "Now saved: <value>" under each field both writers
changed; a lost answer is settled by a re-read that compares every field sent
before saying whether it landed. Rules shown in the form: the keys `backlog`,
`none` and `active` are reserved (any case) and a key can't change later; dates
can be edited only while the sprint is planned or active, the milestone only
while planned (otherwise the field is read-only and says why). Server refusals
are mapped to copy: 409 `sprint_not_open`, `sprint_not_planned`,
`sprint_is_backlog`, `milestone_closed`, and 422 (end before start, reserved
key, unknown field). An edge-firewall 403 (non-JSON) says to edit the text; a
permission 403 says you have no write access. Dates are `YYYY-MM-DD` calendar
days, sent as typed and shown in UTC so they never shift with the browser's
time zone. A new sprint is selected at once; its header announces it and moves
focus to "Start sprint". A planned sprint's header says when another sprint is
already active (the `sprint_active_exists` case) before Start is tried. The
Milestones page opens the same dialog for milestones (key, title, due date,
description; the key is create-only).

Close (SPRINT-9 server, SPRINT-18 board). A writer gets "Close sprint…" on an
active sprint, and "Finish closing…" on one left `closing`. It asks first
("Close <key>?", and says a closed sprint can't be reopened; "Keep it open" or
Escape backs out). The question says how many unfinished tasks on this board
will move; nothing is said, and a target is always required, when the board is
capped at its fetch limit or filtered by `?client=` (the count would be wrong).
It asks where they go: the other planned sprints (the same milestone first) or
the backlog. A target is preselected only when there is exactly one other
planned sprint of the same milestone (the server's own default); when nothing
is unfinished no target is needed. It sends
`POST /projects/{slug}/sprints/{key}/close` with `If-Match` and
`{"carry_over_to"}`. When the human picks another milestone's sprint or Backlog,
or finishes a close whose recorded target now lies outside the milestone, the
dialog first shows "Leaves milestone M1: S2 is in milestone M2." (or "tasks go
to Backlog"), and the close also sends `confirm_cross_milestone: true`; a
target missing from the loaded list never sends it. While the server answers 202 ("out of time") the board
re-sends the SAME request, showing "Moving unfinished tasks to <target>… N
moved so far", up to 30 rounds (`CLOSE_MAX_ROUNDS`); a 5xx or a lost answer is
re-sent up to twice (`CLOSE_MAX_TRANSIENT`), after a 1 s then 2 s pause, then
the sprint is re-read and the board refreshed. "Finish closing…" resumes with
the recorded target while it can still take tasks; if it has closed meanwhile
the target select comes back and the new choice replaces it. Refusals: a 422
`carry_over_target_required` or `carry_over_target_invalid`, and a 409
`sprint_not_open` (the target closed meanwhile; the sprint list is reloaded),
return to the target select; a 409 `carry_over_cross_milestone` (the target
moved milestone since the list loaded) reloads the list, keeps that target
selected and shows the line above for the next click; a 409 `close_in_progress` offers to finish with
the recorded target; `sprint_not_active`, a 412 and a lost answer re-read the
sprint and report its state now. On success it says what moved and what
stayed, and the board reloads (the moved tasks leave it).

"New task" on a sprint board preselects that sprint
when it is planned, active or the backlog. A task moved to another sprint
in its Edit form leaves the sprint board as soon as the save lands (the board
reloads).

A writer (`spec-writers` or `spec-admins`, or anyone when auth is off) moves a
card with its "Move to…" button or by dragging it to another column (native
HTML5 drag and drop; a drop that did not start on this board is ignored). That button is the keyboard and touch path. It lists
every open column except the card's own; Closed is never offered, a superseded
task has no moves, and a cancelled task cannot go straight to Done. Escape
closes the list.

Each move is planned by `planMove` and run by `runMoveOps`
(`src/lib/boardRun.ts`):
- Dropping on Done calls `complete`; the board never sets `done` through
  `/status` (H4).
- Moving a task an agent owns first asks "Take over this task?" (or "Move
  this task?" once its lease has ended), then releases it with `If-Match` (H5).
- Moving a done or cancelled task back asks "Reopen this task?", then sends
  `/status` with `reopen: true`.
- The confirmation is a modal `<dialog>`: focus starts on Cancel, Escape
  cancels, and focus returns to the card. The task title and body are the
  dialog's description. The agent name is shown as plain text in the body and
  in a labelled, clipped frame.

The card moves at once. While its writes run the card is `aria-busy`, it cannot
be dragged, and its button reads "Moving…". If a write fails, the card goes
back to where it was, or is re-read from the server when the outcome is unknown
or an earlier step already committed (`recoverFromMoveError`, then
`settleFailedMove` in `src/lib/boardRun.ts`). If that re-read fails too, the card
shows the state after the steps that committed (for example taken over but not
yet Done) and the whole board reloads. A 412 or 409 reads "Changed elsewhere —
reloaded." (or a more specific 409 message) and is never retried. Results show
in a line above the board and go to a screen-reader-only polite live region,
prefixed with the task title ("Moved to Blocked.", "Taken over and moved to
Done.", "Reopened and moved to Created."). A lost session or a permission 403
goes to `role="alert"`, and a 403 also switches the board to read-only. The 30-second background refresh never
overwrites a card whose write is still running, or a card the board holds at a
newer version.

Everyone else sees the board read-only: a "Read-only" badge, no drag handles
and no "Move to…" buttons. This is cosmetic; the server enforces every write.
The page has no inline styles, scrolls its columns inside the board rather than
the page at 375px, and animates the drop highlight only without
`prefers-reduced-motion`.

New task (BOARDUI-11). A writer gets a "New task" button in the header, here and
on the project page (a reader, and a page a 403 made read-only, gets none). It
opens a modal form, `NewTaskDialog`, with Title (required), Description, Epic,
Priority and Component (suggestions from the components already used in the
project). The Epic starts as the page's `epic=` filter, when that is an epic.
"Create task" sends `POST /projects/{slug}/tasks` with only the filled fields
(`createTask` in `src/api/tasksWrite.ts`, body built by `buildCreateBody` in
`src/lib/taskForm.ts`). It never sends `key`, `status`, `section` or
`client_id`. A new task is keyless (shown by its `display_id`), `todo` (the
Created column), in the server's default `backlog` section, with no owner.
- Nothing is written until "Create task". The form checks the server's limits
  first (a title that is not blank, at most 512 characters; a description of at
  most 16,384; counted in code points, as the server counts), and a refused
  submit sends nothing, says "Fix n fields: …" and moves focus to the first
  one. Each error is tied to its field (`aria-invalid`, `aria-describedby`).
- An epic that bills to a client other than the project's says so under the
  Epic select ("Tasks in BRAND bill to Bolt, not to this project's client."),
  and, unless you hold billing, that adding one needs billing access. The note
  above the buttons repeats "It will bill to Bolt." so it is heard before
  submitting. The
  server refuses that create without billing (403, decision 6f8752fc). The form
  then says so, marks the Epic and keeps everything typed.
- The edge firewall's HTML 403 (`blockedByEdge`; it blocks request bodies that
  look like shell commands or code) reads "The site's firewall blocked this
  text … Edit the title or description and retry." The form keeps what you
  typed. The billing refusal is told apart from other JSON 403s by the server's
  fixed message (`BILLING_REFUSAL`, pinned to `CLIENT_CHANGE_NEEDS_BILLING` in
  `app/storage/clients.py` by a unit test). Any other 403 is "You don't have
  write access to this project": the form offers only Close, and the page turns
  read-only.
- A task create has no idempotency key, so a lost answer (network failure, a
  5xx, or a 2xx whose body could not be read) is never re-sent automatically.
  The page re-lists the tasks, narrowed to the epic and title
  (`GET .../tasks?epic=&q=`, never the board's `client` filter), and looks for
  one it did not hold when the form opened (nor any task it has created since),
  with every field sent equal, created since the form opened
  (`findCreatedTask`). Exactly one match counts as created. None: the form says
  "probably not created", warns that a slow list could show it twice, and the
  button reads "Create again". Two matches, a full page of 1,000 rows, or no
  match for a title containing a backslash (Postgres reads `\` in `q` as a
  LIKE escape, so the list can miss it): it says it can't tell, asks you to
  look before creating again, and the button stays "Create task".
- Messages go to the form's own live regions (`role="status"` and
  `role="alert"`, always mounted), never with the server's text; "Creating
  task…" is announced while it runs. Escape or Cancel on a form with typed text
  asks "Discard this new task?", and a second Escape goes back to the form.
  Escape is handled on `keydown` (and ignored while an IME composition is
  open), so Chrome's close watcher cannot force-close the dialog. The dialog
  cannot be closed while the create runs. After it closes, focus goes to the
  new card when the board's filters show it, otherwise back to "New task" (set
  once the dialog has unmounted: an open modal makes the page inert). The
  result is announced as "<display id> created in the Created column: <title>."
  (with "Hidden by the board's filters." when they hide it); on the project page
  "<display id> created in epic <KEY>: <title>.". The Epic select spans the
  form's width. Below 600px the form is full screen, with 16px inputs (so iOS
  does not zoom), one field per line, and the buttons pinned at the bottom.
- Sprint (SPRINT-17). `TaskFormFields` has a Sprint select after Epic (choice
  logic in `src/lib/sprintChoice.ts`, list from `useSprints`
  in `src/hooks/useSprints.ts`): "No sprint", "Backlog (unscheduled)", then the
  project's open sprints, active before planned. A task whose current sprint is closed
  keeps it in the list, marked "(not open)", so the form never silently moves
  it. Create sends it as `sprint` in `POST .../tasks`; Edit sends `sprint` in
  the PATCH only when it changed (with the same `If-Match`). The task modal
  shows a Sprint row. A reader sees the Sprint row and the epic's sprint line
  but no controls; writers (agents included) get the controls, and the server
  enforces.
- Sprint refusals and advisories (SPRINT-17). A 409 `sprint_not_open` and a 404
  "Sprint not found." become an error on the Sprint field and reload the sprint
  list; a 422 `sprint_required` (the project enforces a sprint on every task,
  SPRINT-12) becomes an actionable error on the Sprint field. A 2xx write's
  `advisories` are stripped from the record by the write transport
  (`src/api/tasksWrite.ts`, parsed in `src/lib/advisories.ts`) and shown as a
  calm note by `AdvisoryNotice`: in the task modal after a save, and as a
  dismissable page note after a create. The note is not a live region (one
  inserted already filled is often not read out); its text is appended to the
  status region the surface keeps mounted ("Changes saved. …", the created
  line, the epic Sprints field's status line), so a screen reader hears it with
  the write. Known codes (`sprint_missing`,
  `reopen_without_flag`) get UI copy; an unknown code gets one generic line
  naming the code ("Saved, with a server note (<code>)."). The server's
  `message` is never shown.

Edit a task (BOARDUI-12). The same writer gets "Edit" beside Close in the task
modal, here and on the project page, once the full record has loaded (never from
the list row, whose version can be older). Edit swaps the modal's fields for a
form, `TaskEditPanel` (`src/components/TaskEditPanel.tsx`, logic in
`src/lib/taskEdit.ts`): Title, Description, Epic, Priority, Component (the
`TaskFormFields` of "New task") and Owner ("Agent or person who owns this
task", with the project's current owners as suggestions; empty means no owner).
- "Review changes" lists every changed field, old → new ("No priority", "No
  component", "No owner", "No epic"; a description as "Edited, N characters"
  or "Cleared"), and what it causes:
  - an epic that changes the task's client: "Its client changes from Acme to
    Bolt. Time already logged on this task moves too, in reports and billing."
    Without billing it adds "You don't have billing access on this project, so
    the server will refuse this" (the server's rule, decision cb325a28); while
    billing is unknown, "This needs billing access". A task with its own client
    keeps it wherever it moves, and the Epic hint appears only when the epic
    changes;
  - an owner: "Assigns the task to bob. Until it is done, only bob or a project
    manager can change it. This starts no lease and does not notify bob." (plus
    "<old owner> is not told to stop."), and "No loaded task is owned by bob.
    Check the spelling." for a name no loaded task has (the page may hold a
    filtered or capped list); clearing it
    "Unassigns the task. An agent working on it is not told to stop."
  Nothing is written before "Save changes"; "No changes to review." when
  nothing changed.
- Save sends `PATCH .../tasks/{id}` with **only the changed fields** (compared
  trimmed, so an untouched value stored with spaces is never rewritten) and
  `If-Match` from the version Edit was pressed on. Cleared optional fields are
  sent as `null`, never `""`. It never sends `agent`: the PATCH is
  ownership-guarded, and claiming to be the holder would walk past the guard. A
  task someone holds says so up front: "Held by agent-7. Only agent-7 or a
  project manager can save changes. To take it over, use Move to… on its
  card." (on the project page, "move it on the Boards view"); its 409
  `lease_not_held` reads "An agent holds this task".
- A 412 re-reads the task and keeps only your edits: every field you did not
  touch takes the fresh value, so a concurrent change is never sent back as its
  old value (`rebaseDraft`). You review and save again against the new version.
  A lost answer re-reads too, and counts as saved when the record already holds
  your changes; if it does not, the message says the changes "are not on the
  task yet" (a late write would make the next Save a 412). If the re-read itself
  fails, the message says so and asks you to reopen the task. A re-read or recovered save updates the board's card too.
- Errors use the same copy as "New task" (`taskWriteFailure`): the edge
  firewall's 403 keeps your edits and asks you to edit and retry; the billing
  403 marks the Epic; a 404 says the task or the epic is gone; a permission 403
  leaves only "Close editor" and makes the page read-only, and so does losing
  write access elsewhere on the page while the editor is open.
- Escape backs out one step (review → form → "Discard your changes to this
  task?" → view) and never reaches the dialog. While editing, Close is hidden,
  and a backdrop click or another close request asks the same question. On
  Save, the modal shows the result, announces "Changes saved." (cleared once
  the record moves on) and puts focus back on Edit.

Order and epic (BOARDUI-14). A writer's card menu ("Move to…") also offers
"Up in this column" and "Down in this column" (when there is a card that way)
and "Another epic…", each group set off by a full-width rule. The menu is the
keyboard and touch path, and after Up or Down focus returns to the card's
"Move to…" so the next step is one keystroke away. With a mouse, drag a card
onto another card of its own column to place it before that card (the target
shows a bar above it; the card just below the dragged one is not a target, since
dropping there would not move it); "Down" is the way to make a card last. Order is the task's `position`
(`src/lib/boardOrder.ts`):
- A move writes **one** task: `PATCH .../tasks/{id}` `{position}` with
  `If-Match`, placing it strictly between its new neighbours (a step past the
  end at the top or bottom). It never renumbers the column: that would PATCH
  many tasks, bump their versions under the agents holding them, and fail on
  every held one.
- Many tasks share the default position (1000), and nothing fits strictly
  between two equal positions. Then the card goes to the near edge of that run
  (moving up: before all of them; moving down: after all of them), and the
  announcement says where it really landed: "T-7 moved up: now 1 of 4 in
  Created." Order is by the visible cards (the board's filters apply). When no
  position fits (its neighbours have used up the space between them) it says
  "no room to move it there".
- The card moves at once and goes back if the write fails: a 412 reloads the
  board ("T-2 changed elsewhere. Its place was not changed. Reloading the
  board."), a held task is refused for anyone but its holder or a project
  manager ("T-2 is held by agent-7. Only they or a project manager can reorder
  it…", 409), a permission 403 makes the board read-only.
- "Another epic…" opens `MoveToEpicDialog`: the task, where it is now, a
  "Move to" select (No epic and every other epic), and, when the move changes
  which client the task bills to, "Its client changes from Acme to Bolt. Time
  already logged on this task moves too, in reports and billing." plus the
  billing warning (decision cb325a28; a task with its own client keeps it).
  "Move to BRAND" sends `PATCH {epic_key}` with `If-Match`; nothing is written
  before it. A 412 reloads the task in the dialog; the billing 403 keeps the
  dialog open with focus on the select. The result is announced ("T-2 moved
  to epic BRAND.", or "T-2 now has no epic."), with "The current filters hide
  it." when they do. Cancel returns focus to the card's "Move to…".

Clients on the board (BOARDUI-9). Setting, changing or clearing which client
work is for needs billing on the project (a `manager`, or a member with
`billing: true`, in `spec-humans`); see `AGENTS_API.md` → "Clients and project
attachments". The board asks once per project with the BILLING-7 probe
(`useRateAccess`), and only for a caller who may write (a reader is never
probed). Only a caller who holds billing **and** may write sees the editing
controls: a collapsed "Client settings · Project: <client>" panel above the
board, with the project's and every epic's client and where it comes from, and
a "Change client" button in the task modal's Client row (which then spans the
modal's width). Everyone else sees clients
read-only, as on the project page. Hiding the controls is cosmetic: the server
refuses every one of these writes without billing.
- Change client → a select with "Inherit: <client>" (on the project, "No
  client") and the attached clients that are not archived. The current
  override stays listed even if it is archived or detached. → "Review change"
  (disabled until the choice differs) → a confirmation that names the old and
  new client and says where the time goes: reports resolve a task's client
  from the cascade when they are read (nothing is snapshotted per time entry),
  so time already logged moves with the change. For a project or epic it says
  which tasks follow; when the effective client does not change (pinning the
  inherited client, or clearing an override equal to it) it says the client
  stays the same. → "Set client", "Change client", "Clear client" or "Remove
  client". Nothing is written before that. Focus moves to the select, then to
  the confirmation, then back to "Change client". Escape backs out one step
  (a second Escape closes the task modal).
- A task write sends `If-Match` from the version shown. Projects and epics have
  no version, so the board re-reads the project or epic first and writes nothing
  when its client is no longer the one you confirmed. This narrows the window,
  it is not a lock: on DynamoDB that re-read is eventually consistent, and the
  board's epic list can briefly show an epic's previous client after a change
  (the next change of that epic then reads "changed since you opened it" and
  reloads, which is safe). See `DECISIONS.md` 2026-11-21 (BOARDUI-9).
- Results go to the editor's own live regions, which stay mounted and are never
  `display: none`: "Client set to <name>." / "Client cleared." politely,
  failures as `role="alert"`, never the server's text
  (`src/lib/clientOverride.ts`). A 412, or the re-read above, reads "This …
  changed since you opened it" and reloads it. A 422 ("Client not found.")
  reads "That client is no longer attached to this project" and reloads the
  client list. A 403 says billing access is needed, moves focus to that
  message, and removes the Change button from every editor on the board (the
  panel says why once). A 409 says another owner claimed the task. A lost
  answer or a 5xx reloads to show what was saved. A project or epic change reloads the
  board, because every inheriting task changed client.
- Code: `src/api/clients.ts` (`setTaskClient`, `setEpicClient`,
  `setProjectClient`), `src/components/ClientOverrideEditor.tsx`,
  `BoardClientSettings` in `src/pages/BoardsPage.tsx`. A billing holder's board
  fetches the client names even when nothing names a client yet, because they
  are needed to pick one.

Your timer on the board (TIME-7, 027b57a5). For a writer whose account tracks
time, the card your timer runs on shows "Timer running · 12 min" and a "Stop
timer" button in its actions row, and every In progress card offers "Start
timer". The task modal offers the same for any open task. When your timer runs
on another task (or in a project you have left), Start reads "Switch timer
here": it stops that timer and starts this one in one step, which the button's
description says. Readers, finished tasks and accounts without time tracking see
nothing. The board reads `GET /me/timer` once per load or refresh (never per
card) and again after every move, because moves start and stop timers on the
server (TIME-5). Stop calls `POST .../time-entries/<id>/stop` for the exact
entry shown, so it never stops a timer started elsewhere in the meantime.
Results are announced like moves.

### Time tracking: the timer pill and My time (TIME-7)

Only a person tracks time: a Cognito user in `spec-humans`. Everyone else gets
403 from `GET /me/timer`, and that is the expected answer for every agent and,
until the `spec-humans` backfill runs, for every human too. The dashboard treats
it as "time tracking is off for this account" (`src/lib/myTimer.ts`): no pill,
no timer buttons, no error, and My time explains calmly that an administrator
switches time tracking on for each person and to sign out and back in once it
is on (the group is read from the sign-in token). "My time" stays in the nav
for exactly that reason. It makes no project time calls then, because those
answer a non-person with the missing-project 404. Only a JSON 403 from
`/me/timer` or `/me/timer/stop` means this; a 403 from a project route is the
write-group gate (`forbidden`) and is reported on the control (or on My time
as "You can't see time on this project."), not as "off". Likewise a 404 or an
edge block on a start says nothing about the account and never turns timers
off (`writeFailureTurnsOff`). A
404 (a server without timers, which also hides "My time") and a 401 are quiet
"off" states too; a 401 keeps being re-read on the poll and when the tab comes
back (a token refresh can fail for a moment), unless sign-in is turned off.

- **Timer pill** (header, `src/components/TimerPill.tsx`): shown only while your
  timer runs. It says how long ("Timer running · 1 h 5 min"; at 480px and below
  just "1 h 5 min" on screen, the full phrase still read out), links to the task on its board, and has "Stop
  timer" (`POST /me/timer/stop`, which works in any project, including one where
  you are now a reader). A timer at the 12-hour cap reads "Timer stopped at the
  12-hour limit" with "Clear timer". A `hidden: true` timer (in a project you have
  left) reads "A timer is running in a project you've left." and names nothing.
  It re-reads `/me/timer` on the dashboard auto-refresh cadence (default 60 s,
  "Off" stops it) while the tab is visible and when it becomes visible again.
  A failed stop shows inside the pill (`role="alert"`); a failed re-read adds
  "May be out of date". When the pill goes away after a stop, focus moves to
  the page heading. Signed out, it renders nothing.
- **One shared state** (`myTimerStore`) feeds the pill, the board and My time.
  A start or stop sets it from the response; each write takes a `ticket()` and
  its result is dropped if a different person signed in meanwhile. Every write
  and every board move then re-reads with `refresh({ fresh: true })`, which
  never reuses a read that left before the change and discards that read's
  answer, so a stale `GET /me/timer` can never undo a start or stop.
- **Buttons keep focus.** While a request runs, timer and My time buttons are
  `aria-disabled` (not `disabled`, which would drop focus) and say "Starting…",
  "Stopping…", "Saving…" or "Deleting…". The card and modal button keeps its
  place in the markup across Start/Stop, so focus stays on it; if it goes away,
  focus moves to the card's Move to… button.
- **My time** (`/time?project=<slug>&days=7|31|90|366`, "My time" in the nav when
  signed in, `src/pages/MyTimePage.tsx`): your entries on one project, newest
  first, with the total. Each shows the task (a link to it on its board), the
  times, the duration, how it was made ("Timer", "Started when moved to In
  progress", "Added by hand", "Stopped at the 12-hour limit") and the note. A
  running entry of yours offers "Stop timer"; a finished one "Edit" (start, end,
  note; Escape cancels) and "Delete" (asks first, focus on "Keep it", Escape
  keeps it); both are named with the task ("Edit Draw the logo"). An invoiced
  one shows "Invoiced" and nothing else. Edit and Delete send `If-Match` from
  the version shown. A 412 reloads the list and asks you to make the change
  again (never retried); an edit sends only the fields you changed. If the list
  stops at its page cap, the heading says "in the first N entries" and the page
  says the most recent ones may be missing (the server lists oldest first).
- **Whose time** (decision d604a933): without billing on the project the server
  returns only your entries. With billing it returns everyone's, so the page adds
  "By <name>" on each entry, a "Show: Everyone / Only mine" filter and a line
  saying why ("…so you can see everyone's time here, and change it if you have
  write access."). The page never decides this; it shows what the server sent.
  Changing someone else's entry also needs write access; without it the server
  answers 404 and the entry says "You can see this person's time but not change
  it." With no signed-in person (auth off) every entry is named and nothing
  about billing is claimed.
- **Projects you have left**: their entries are kept, but the per-project list
  needs membership, so My time says "Time from projects you've left isn't shown
  here yet. It is still saved." The hook is `TimeSource` in `MyTimePage.tsx` and the comment in
  `src/api/timers.ts`: follow-up 2b70ccec adds `GET /me/time-entries`.
- No inline styles; cards, not a table, so nothing scrolls sideways at 375px.

### Rates (BILLING-7)

`/projects/:slug/rates` (`src/pages/RatesPage.tsx`, calls in `src/api/rates.ts`,
money and date helpers in `src/lib/rates.ts`) shows a project's hourly billing
rates and adds new ones, over the BILLING-3 routes (`AGENTS_API.md` → "Rates
(billing only)").

- **Who can see rates.** Only a person who holds billing on the project: a
  `manager` member, or a member with `billing: true`, whose account is in
  `spec-humans`. Everyone else gets the server's missing-project 404, including
  global admins, agents, staff, writers and clients. The page asks first and loads
  nothing else (no epics, clients or project details) until the answer is yes.
- **Denied state.** A 404 shows a calm notice, not an error: "Rates for <slug>
  are visible to billing holders only", who they are, and "ask a manager of this
  project; a change to your account takes effect at your next sign-in". Until the
  `spec-humans` backfill runs in production, this is what everyone sees, but the
  copy says nothing that turns false once it has run. The project page shows no
  Rates link without billing, so this notice is reached only by a direct URL. It
  does not say whether the project exists, because the server does not either. A
  server that does not answer shows "Rates couldn't be loaded" with a retry.
- **Scopes.** "Show rates for": this project, an epic (picked from the list), a
  task (found by key), or a client attached to the project. The history is
  grouped by time type, newest first. Each rate is marked **In force** (the newest
  one that has started; ties go to the newest `created_at`, then `public_id`, as on
  the server), **Scheduled**, or **Ended <time>** (when the next rate of that type
  took over). So a back-dated rate added before a later one shows as Ended at the
  later one's start, which is what it prices. **Back-dated** marks a rate set more
  than a minute after it took effect. Standings are recomputed every minute. "Now"
  is never earlier than the newest `created_at` the server sent, so a slow browser
  clock does not show a just-added rate as Scheduled. A client also attached to a project
  where you do not hold billing answers `404 Client not found.`; the page then
  explains that a client rate applies on every project the client is attached to.
- **Money.** Amounts are integer minor units on the wire and never pass through a
  float. Display builds the decimal string from the integer's digits and formats
  it with `Intl.NumberFormat` in the rate's own currency and the browser's locale
  (`£95.50 GBP`). The minor digits come from `Intl` (GBP 2, JPY 0, BHD 3). Input
  accepts digits with an optional full stop and up to that many decimals. Spaces
  are ignored. A comma is refused, because in `95,50` it could be either a decimal
  comma or a thousands separator. The currency is fixed to the scope's client
  (task, else epic, else project). A scope with no client, or whose client is no
  longer attached, shows why there is no form instead.
- **Effective dates and time zones.** "Starts: Now" omits `effective_from` (the
  server's default, never retroactive). "At a date and time" is a
  `datetime-local` value read in the browser's time zone (named in the label, e.g.
  `Europe/London`) and sent as a UTC instant. A future time says the current rate
  applies until then. A past time says the rate applies from then until the next
  later rate of that type starts, and that it is recorded as back-dated. An
  invalid amount or time is marked `aria-invalid` and gets focus. The field's
  description then includes the error. All
  times are shown in the browser's time zone with its abbreviation.
- **Insert-only.** There is no edit or delete. The intro says so, and the form
  summarises what it will save once an amount is typed.
- **Idempotency.** Every POST sends an `Idempotency-Key`. Only the latest attempt
  per scope and time type holds a key, and it keeps that key across attempts in
  other scopes or time types until it is saved (`rateKeyFor`, `settleRateKeys`).
  So "Add rate" after a lost response replays the rate instead of adding a second
  one. A different rate never reuses a key, and an older attempt is never
  replayed after a newer one in the same group, which could save nothing while
  saying "Rate added". The worst case is a duplicate row. After a
  network or 5xx failure the history is re-read, so a rate that did land shows up,
  and the copy says that retrying is safe. A POST response is used only for its
  `public_id`, because a replay carries no money. The history is read again after
  a save.
- **Money hygiene.** Rates live in component state only. They are never in web
  storage, the delta cache or the URL. Every rate request is `cache: "no-store"`,
  and the view is keyed by slug, so another project's rates never carry over.
  Server messages are not rendered; failures map to fixed copy.
- No inline styles. Below 640px the history table becomes labelled cards, so
  nothing scrolls sideways at 375px.

### Reports (BILLING-6)

`/reports` (across your projects, "Reports" in the header nav for every
signed-in person) and `/projects/:slug/reports` (one project, linked from the
project page) show tracked time, time in each status and money, over the
BILLING-5 routes (`AGENTS_API.md` → "Reports (BILLING-5, people only)"). Page in
`src/pages/ReportsPage.tsx`, calls in `src/api/reports.ts`, date and duration
helpers in `src/lib/reports.ts`; money uses `formatMinor` from `src/lib/rates.ts`.

- **Two views, both complete.** The server picks the view from your membership:
  `own` without billing (your own tracked time, no money), `billing` for a
  manager or a member with billing (everyone's time, money per currency, totals,
  and optionally time in each status). Billing comes from a `manager` role or
  `billing: true` on the project membership, so until those are granted in
  production everyone sees the own view. The page never probes for billing. The
  "Time in each status" box and "Group by: Person" appear only after a report
  came back as `billing`. A link that asks for either without billing gets the
  server's 403 ("need billing"). The page then offers "Show my tracked time",
  which drops them. `/reports` covers the projects you hold billing on, if any,
  and says your own time on other projects is in each project's report.
  Otherwise it covers every project you are a member of, with your own time
  only. Either way it lists the projects it covers, each linked to its report.
- **Only people.** Like timers, reports need a `spec-humans` person. Anyone else
  gets a JSON 403 from `/reports` and the missing-project 404 from a project's
  route, which is the same 404 a non-member gets. So the page reads the shared
  timer state (`useMyTimer()`, `not_person`) before calling a 404 "not a
  member". A person not yet switched on sees "Reports aren't on for your account
  yet", with "sign out and sign back in" once it is. With sign-in turned off
  (local dev) there is no person: the nav entry and the project-page link are
  hidden, and a direct visit says "Sign in to see reports".
- **Controls.** From and To are UTC calendar days, and To is included. The hint
  says when a UTC day starts locally ("Days are UTC calendar days. A UTC day
  starts at 4:00 PM in America/Los_Angeles."; just the first sentence on UTC).
  The summary gives the covered instants in your time zone and marks an end
  clamped to now (on UTC it says only "Ends <time> (now)", not the range again). Presets (This month, Last month, Last 30 days, This year, all
  UTC days) run the report at once. After a hand edit the page says "Settings
  changed. Run the report to update the results and the CSV." and Download CSV
  is unavailable until you run it, so the table and the CSV always match. A
  missing date, an end before the start, a range over 366 days or a date outside
  2000-01-01..2999-12-30 is refused before any request: the offending field is
  marked `aria-invalid` and gets focus. Group by: client (default), project,
  epic, task, and person with billing. "Time in each status" is
  `aria-disabled` (still focusable, with its reason, and muted) while grouping
  by person.
  The dates and grouping live in the URL (`?from&to&group_by&include`), so a
  report can be linked and survives reload. Money never goes in the URL.
- **Table.** One row per group with Tracked, an "Amount (<CUR>)" column per
  currency (billing), a "Time: <status>" column per status present (billing,
  when asked), and Notes. Money comes before time in each status, so on a wide
  table it is the status columns that scroll out of view. Flag pills never wrap
  mid-phrase and stack one per line. A Total row comes from the server's `totals` and
  `currency_totals`. Task rows have no title from the server, so they show
  "Task <first 8 of the id>", linked to the task (`?task=`). A deleted task has
  no link. Above 640px a wide table scrolls inside a focusable region named by
  its caption, never the page. Below 640px each row is a labelled card; empty
  amount and Notes lines are left off a card (kept for screen readers, so cells
  keep their columns), and the Total card keeps every currency. An empty cell
  reads "none", not "dash". While the next report builds, the last one stays,
  dimmed, under `aria-busy`; the live region sits outside it.
- **Money.** Integer minor units formatted with `Intl` in each currency
  (`£237.50`, `¥5,000`), never through a float. Rows and totals are rounded
  separately, so rows can differ from the total by a few minor units. The page
  says so, and that total time includes running and unattributed time, which is
  never priced. It also says that a report is not an invoice record and that
  you should keep the CSV you invoice from.
- **Flags.** `provisional`: "Running timer: not priced yet" ("Running timer" in
  the own view, which never mentions pricing). `deleted`: "Task deleted".
  `no_rate`: "No rate set: priced at 0", with a "Set rates" link on a project
  report. `unattributed`: "No client: not billed" ("Not billed" on a client row,
  which already says "No client").
- **States.** Building: a polite "Report ready: N rows" announcement. Empty:
  "You have no tracked time in this range" (own, with a link to My time) or "No
  time recorded in this range", naming the UTC days. `/reports` with no
  memberships: "You're not a member of any project yet". Denied (404): "No report
  for <slug>. The project doesn't exist, or you're not a member", with no form
  (no setting can help). Too large (422 `report_too_large`): "Report too large.
  The server returns a whole report or none", suggesting the coarser groupings
  you are not already using (just "Shorten the range" when grouped by client). More than 20 projects sends you to a project's
  own report. Rate limited (429): how long to wait, from `Retry-After` when the
  browser can read it. Deployed, it can't, because the API's CORS does not
  expose that header, so the page says "about a minute". Signed out offers a
  Sign in button. Blocked by the edge, network and server failures have their
  own copy, with Try again where retrying helps.
- **CSV.** "Download CSV" fetches the same report with `format=csv` and the
  bearer token, and saves the server's bytes unchanged (read as an
  `ArrayBuffer`, never decoded) as `report-<slug|all>-<from>-<to>.csv`. The
  server already prefixes a cell starting with `=`, `+`, `-`, `@`, tab, CR or LF
  with an apostrophe, and the CSV has no column the caller may not see; the page
  does not escape again. The blob URL is revoked a second after the download
  starts. A response that is not `text/csv` is refused.
- **Money hygiene.** A report lives in component state only: never in web
  storage, the delta cache or the URL. Every request is `cache: "no-store"`.
  `parseReport` drops every money and status field unless `view` is
  `"billing"`, and the page renders money only for that view. A failure never
  keeps the response body and clears the previous report from the screen. The
  view is keyed by scope, so another project's report never carries over. A
  page restored from the back/forward cache drops its report and asks again.
  Server messages are not rendered.
- No inline styles.

### Client portal (PORTAL-4)

`/portal/*` (`src/portal/`) is what an external client sees: the work the
studio has shared with them, in plain language, and nothing else. It is the
same SPA as the dashboard but a separate route tree with its own layout
(`PortalApp.tsx`, styles scoped under `.portal`). It mounts none of the staff
shell (no `AppLayout`, timer, auto-refresh or staff nav), so a client session
sends no staff requests. Who gets which tree is decided in `src/portal/access.ts`
(`chooseShell`), and that decision is cosmetic: the server is the boundary.

**Built against the PROPOSED PORTAL-2 contract** (the portal API is not merged
yet). Re-verify against the real API before deploying. The portal calls only
`/api/v1/portal/...` through `src/portal/api.ts`, which cannot build any other
path:

| Route | Calls | Shows |
| --- | --- | --- |
| `/portal` | `GET /projects` | Your projects. Empty: "No projects yet". |
| `/portal/projects/:slug` | `GET /projects/{slug}`, `/epics`, `/tasks` | The project's work, with search (`?q=`), status (`?status=`) and workstream (`?epic=`) filters kept in the URL, "Showing N of M" from `X-Total-Count`, and "Show more" from the `Link: rel="next"` header. Only the header's `offset` is read; its URL is never followed. `X-Has-More: false` ends paging. Empty: "Nothing to show yet", or "Nothing matches these filters" with a clear. |
| `/portal/projects/:slug/tasks/:public_id` | `GET /tasks/{id}`, `/relations`, `/status-history`; `POST /comments`, `GET /approvals?limit=1`, `POST /approvals` | One piece of work: status, workstream, dates, its reference (the lowercase `public_id`), description, progress history, linked work ("View" links, with the other task's reference beside them), the conversation with a message box, and a sign-off (section "Sign-off": "Approve" / "Request changes"). Sign-off is offered on work in every status the client can see, except Cancelled and Replaced work, where only the latest sign-off is shown (a change request there would reach no one): "This work was cancelled, so there's nothing to sign off." / "This work was replaced. You can sign off on the work that replaced it." The server (PORTAL-3) accepts sign-off in any status and never changes the status. "Request changes" needs a note and sends nothing without one. The latest sign-off made as the client's company is read back (`GET .../approvals?limit=1`, newest first), so after a reload the page says "You approved this work on <date>." (or "You asked for changes", or "A colleague ..." when `from_you` is false; never who, and never the note). Under it, "Sign off again" (your own) or "Add your sign-off" (a colleague's) opens the form, with the earlier decision kept in view and "Cancel" back; each sign-off is a new record. Straight after sending: "Thank you. You approved this work on <date>." or "Thank you. You asked for changes on <date>. We'll be in touch." One live region says "Checking for an earlier sign-off…", or "We couldn't check whether this has already been signed off." (the form is offered anyway); the earlier sign-off itself is page content, not an announcement. (8875ee48: the UI first posted to a singular `/approval`, which the server does not serve.) |
| `/portal/projects/:slug/billing` | `GET /projects/{slug}`, then `GET /projects/{slug}/billing?from=&to=` (see "Hours and costs" below) | PORTAL-5: hours, and money only if shared, for a date range kept in the URL (`?from=&to=`). Not shared: "We haven't shared hours or costs for this project." |

**Hours and costs (PORTAL-5).** A manager decides per client whether the client
sees nothing (the default), hours, or hours and amounts (H3). The client sees
totals for the project, per workstream and per piece of work, never rates and
never who did the work. The data comes from PORTAL-3,
`GET /api/v1/portal/projects/{slug}/billing` (`AGENTS_API.md` → "The client
portal"), through ONE seam: `BillingSource` in `src/portal/billing.ts`, read with
`useBillingSource()`. The default is `portalBillingSource`; tests swap it with
`BillingSourceProvider`.

- **Request.** Built by `getPortalBilling` in `src/portal/api.ts`, so it cannot
  leave `/api/v1/portal`. Only well-formed `YYYY-MM-DD` dates are sent; a
  malformed date in a link is dropped and the server's default (the last 90
  days, to today UTC) applies. It is fetched with `cache: "no-store"` (the
  server also sends `Cache-Control: private, no-store`), and the summary lives
  only in the state of the page that asked for it: nothing is memoised.
- **The project page link** ("Hours and costs on this project", or "Hours on this
  project") appears only when the summary says something is shared. To find out,
  the page asks for today only (`from` = `to` = today UTC): the cheapest read.
  Each summary call counts against the per-person report budget (`429`), so the
  page asks once per project view. A failure hides the link and shows no error.
- **`toBillingSummary` is an allow-list.** Anything but `hours_enabled: true` is
  "not shared", including PORTAL-3's fixed disabled body. Amounts and
  `fully_priced` are dropped unless `amounts_enabled` is true and the currency
  is a three-letter code `Intl` accepts and `currency_exponent` is an integer
  0-4, so money cannot appear by accident. Rates, people and every other field
  are dropped. A task id is normalised to lowercase and must then be a UUID, or
  the row is dropped; a repeated id keeps its first row.
- **Numbers.** Hours are kept as integer hundredths: `hours_hundredths` when the
  server sends it (follow-up `f85121a6`), else `hours` rounded to hundredths.
  They read "12.25 hours", "1 hour", "0 hours". Money is `amount_minor` (an
  integer) and `currency_exponent`: `formatMoney` splits it with BigInt and
  lets `Intl` lay out the digits, sign and symbol, so `amount_minor` never
  passes through a float ("£1,250.00", "-£30.00" for a credit). The fraction is
  written in the formatter's own numerals, so locales with non-Latin digits
  (ar-EG, fa-IR, ...) never mix scripts; a test pins it against Intl's exact
  decimal-string formatting in 14 locales. Table cells show hours to two places
  ("10.50 hours") so the decimal points line up; the totals do not. A value that is
  not a safe integer reads "Not available". The UI sums nothing: PORTAL-3 rounds
  each task row once and makes epic rows and totals the sums of those, so the
  page adds up.
- **Partial pricing.** When any figure has `fully_priced: false` (some, possibly
  all, of its hours had no rate), the page says "Some of this time has no rate,
  so it isn't counted in the costs. It is still counted in the hours. Costs
  marked "Excludes time with no rate" cover only the time that has a rate. If
  you have questions, ask your project contact.", and each such cost has
  "Excludes time with no rate" under it, in words. Not "partly priced": the
  wire cannot tell some from none, and nothing implies a charge to come.
- **Date range.** A "Period" form with labelled From and To date inputs (min
  2000-01-01, max 2999-12-31) and "Show". It checks the range the way the
  server does (both dates, To on or after From, at most 366 days) and sends
  nothing until it passes ("Enter a start date and an end date.", "The end date
  must be on or after the start date.", "Choose dates no more than 366 days
  apart."). A problem is said in words, tied to the inputs with `aria-invalid`
  and `aria-describedby`, and focus moves to From. A good range goes into the
  URL, so Back and Forward work. "Last 90 days" clears it and leaves focus on
  "Show". Above the inputs: "Showing <from> to <to>. Each day runs midnight to
  midnight UTC (Greenwich Mean Time).", from the range the server used (read as
  UTC days, never shifted by the local zone; blank while the default range
  loads). At 375px the buttons take their own row.
- **What renders:** the heading is "Hours" when only hours are shared and "Hours
  and costs" otherwise. Not shared shows one state with no figures and no date
  picker (the server's answer is the same for any range). Shared shows the
  totals, then "By workstream" (work in no epic the client can see reads "Other
  work") and "By piece of work" (titles link to the work). There is a cost
  column only when amounts are shared. The totals sit under a visually hidden
  "Totals" heading. Opted in with no time: zero totals and "No time recorded in
  this period.", said once, with no empty tables. Each table sits in a keyboard-scrollable
  region so a wide row never widens the page. An unknown or unshared project
  is the usual not-found, and so is a billing 404, never "not shared"; the
  project is loaded before the summary is asked for.
- **Failures.** A `422` (a refused or too-large range): "We can't show those
  dates. Choose an end date on or after the start date, no more than 366 days
  later.", with the picker kept. A `429`: "This page has been refreshed a lot
  in a short time. Wait a minute, then try again." with "Try again". Anything else: "We couldn't load hours and costs." The server's text
  is never shown.

Rules the portal keeps:

- **Tasks are named only by their lowercase `public_id`.** Links, the
  reference line and linked work all use it. An uppercase id in the URL
  redirects to the lowercase one. Keys and display ids are never shown.
- **One "not found".** Every 404 and every 403, and every slug or id the
  client refuses to send (not a UUID, dot segments), renders the same page
  (a 403 is folded in so a "not yours" refusal can never look different from a
  missing page; the cost is that an edge-WAF 403 on a page load also reads as
  not found). This applies to loading a page only. Once a page is open, a
  message or sign-off that fails with 403 (most likely the edge WAF refusing
  the text, open item `5582e608`) says "That didn't go through", and only a
  404 says the page is gone: "We can't find that
  page. The link may be out of date, or the page may not be shared with you."
  It never echoes the id or slug, and server error text is never shown
  anywhere in the portal. Other failures say "We couldn't load ..." with
  "Try again". A send that fails says "That didn't go through".
- **Allow-listed fields only.** Each response is normalised to the contract's
  fields (`toProject`, `toEpic`, `toTaskRow`, `toTask`, `toNote`,
  `toRelation`, `toInterval`, `toApproval`). Anything else the server sends,
  such as owner, keys, commits, note authors or money, is dropped before it
  reaches a component. Every field is optional; a row without a usable
  `public_id` is dropped.
- **Notes.** `from_you` (PORTAL-3: true only for a comment you wrote through
  the portal) labels a note "You" or "The team"; without it the note has no
  label. A comment the client just
  sent is shown as theirs.
- **Statuses in client words:** Not started, In progress, On hold, Postponed,
  Done, Replaced, Cancelled. Epics are called workstreams.
- **Relations and history are optional.** If either fails to load, that section
  says so (history) or is left out (linked work), and the page stays usable.

Accessibility: each page's `<h1>` takes focus on navigation (a page that failed
to load makes its error message the `<h1>`) and sets the tab
title to "<page> · <brand>". There is a skip link and labelled breadcrumbs.
Every control is labelled and at least 44px tall. Changing a filter keeps
focus on that control; "Clear filters" moves it to the search box; "Show more"
moves it to the first new row. Send results and failures
are announced, and focus moves to them. The layout works at 375px, in light
and dark. CSP: no inline styles (status colours come from `[data-status]`),
and everything is rendered as text.

Local development: with Cognito unconfigured (auth `disabled`), `/portal`
renders the portal against `VITE_API_BASE` so it can be built against a local
or mock server. Production always configures Cognito, so only `spec-clients`
users reach it there.

### Coordination view (LOCK-9)

`/coordination` (`src/pages/CoordinationPage.tsx`) shows the exclusivity
primitives the server exists to provide, across every project. It needs only
`read` access and is deliberately NOT admin-gated — an operator who cannot see
what is held cannot coordinate around it. Three sections:

- **Task leases** — `in_progress` claims: which agent holds which task, and how
  much of its lease is left.
- **Resource leases** (LOCK-9) — advisory TTL locks on things *outside* the
  server (`deploy:prod`, `worktree:/abs/path`, `path:app/...`), from
  `GET /api/v1/projects/{slug}/locks`. Per row: resource, holder, a live
  countdown, the granted `ttl_seconds`, `acquired_at`, the `fence` (the forensic
  "which acquisition wrote this?" handle), the server's `state`, and the note.
- **Reservations & counters** — the current collision-proof counter value per
  namespace.

Two deliberate choices in the resource-lease panel:

- It lists with `include_expired=true` and filters the terminal
  `released`/`broken` rows out client-side, keeping `active` + `expired`. The
  server's default
  live-only filter drops `expires_at <= now` — i.e. exactly the lapsed rows an
  operator is looking for. The countdown is re-derived from `expires_at` against
  the browser clock on every one-second tick, so it keeps counting down between
  the 30s refetches.
- An overdue lease is styled muted/inert, **never** as an error. Expiry is
  enforced inline when the next caller acquires, so an unreaped row is hygiene,
  not breakage; painting it red would train operators to ignore the colour that
  should mean something.

The per-row **Break** force-break (`DELETE .../locks/{resource}`) is shown only
to `VITE_ADMIN_GROUP` members and only on a lease that is still held (breaking a
lapsed one changes nothing — it is already acquirable, though the server's own
`state=active` verdict also enables it, so clock skew cannot hide the escape
hatch). It prompts for a reason, which is recorded in the audit event, and shows
the `fence` so the acquisition being broken is identified by a plain integer even
if the resource name renders deceptively. As everywhere else, the client-side gate
is convenience only: the server re-checks the admin group on every break.

One deliberate limitation: the client **refuses** to address a lease whose
resource name contains a `.`-only path segment (`a/../x`). Such a name is
acquirable server-side, but `new URL()` folds `.`/`..` segments away, so sending
it could walk the admin's `DELETE` off the locks route entirely — and
percent-encoding does not help, since the URL standard treats `%2e` as a dot for
that check. Break such a lease with `curl` (which does not normalise), or just let
its TTL expire. See `lockResourcePath`/`lockItemPath` in `src/api/client.ts` and
the tests in `src/api/client.locks.test.ts`.

### Admin console (UI-9 / HA-5-UI)

`/admin` is a signed-in-only route, gated client-side on the `VITE_ADMIN_GROUP`
(default `spec-admins`) claim read from the decoded ID token's
`cognito:groups` (`src/auth/session.ts`'s `isAdminUser`/`adminGroup`) - the
nav link (`src/components/AppLayout.tsx`) and the page itself
(`src/pages/AdminPage.tsx`) both hide/refuse when the signed-in user isn't a
member. This is a UX convenience only: the server re-checks the group on
every `/api/v1/admin/*` call regardless of what the client shows.

Four tabs:

- **Users** - list/filter (pending-only) human users; per-row approve /
  block / unblock / promote / demote / delete, calling `/api/v1/admin/*`.
  Surfaces the backend's 409 self/last-admin guardrail messages (e.g.
  refusing self-demote or demoting the last remaining admin) inline.
- **Agents** (UI-9) - the server-authoritative agent inventory + stats. The
  list comes from `GET /api/v1/admin/agents` (the Cognito↔enrollment join,
  carrying `enabled`/`status`/`enrollments`), and per-agent activity from a
  SINGLE `GET /api/v1/admin/agents/stats` call: active (owner-held tasks),
  completed (done tasks the agent noted), token usage (summed from model-usage
  notes), and last-active — computed server-side across every project (paged to
  completion, no client-side per-project fan-out or truncation). The panel also
  shows pool totals (agents, enabled vs disabled, enrollments active vs revoked)
  and a per-project activity rollup. If the agents endpoint is unavailable the
  list falls back to the email-domain heuristic over the pool users. Block /
  unblock / delete reuse the same `/api/v1/admin/users/*` endpoints as the Users
  tab. An *enabled* agent in no `spec-*` group (e.g. one just unblocked) also
  gets a confirm-guarded "Approve (`VITE_WRITE_GROUP`)" button granting the
  write group — it is hidden while the agent is blocked, so re-granting write
  stays a deliberate step after unblock (HA-5). Unblock's toast reports the
  resulting access from the response: "No groups — grant access with
  Approve/Promote." when `needs_approval` is true, otherwise the groups the
  account still holds.
- **Enrollments** (ONBOARD-4) - mint a single-use agent-enrollment token
  (project, agent name, role reader/writer/admin, optional TTL); the
  one-time enrollment URL is shown once for the admin to copy. The list of
  active enrollments shows only the `token_hash`, never the plaintext
  token, with a per-row Revoke. Also lists/removes the selected project's
  members.
- **Invites** - mint a single-use invite (email optional, TTL, pre-approved
  toggle); the one-time plaintext code + join URL are shown once for the
  admin to copy. The list of active invites shows only the code hash,
  status, and expiry - the plaintext code is never listed or retrievable
  again.
  **ACCESS-10:** the form first asks "What will they be able to do?", a radio
  group of Decide later (plain invite), Staff, Manager and Client contact,
  each with a one-line plain-language hint. Staff and Manager pick projects
  (checkboxes, at most 20); Client contact picks a project, then one of the
  non-archived clients attached to it (`GET /projects/{slug}/clients`), and
  says the contact will see that client's work on every project it is on. Any
  role needs their email. Submitting an incomplete form shows the reason as an
  alert under the button (the button stays focusable, `aria-disabled`);
  `src/lib/inviteForm.ts` mirrors the server rules, the server re-checks
  everything, and its message is shown on a refusal. The list now also shows redeemed role invites waiting
  for approval: an Access column (for example "Staff on alpha"; client rows show
  the client id's first 8 characters, as there is no client-name lookup here),
  a Status badge (Not used / Awaiting approval) and the deadline that matters
  (Use by, or Approve by from `approve_by`). In the Users tab, Approve still
  sends `human: true` and applies whatever access the user's invite gives. The
  server refuses that (409, "...is a client contact; do not mark them human")
  for a client contact; only on that exact refusal does the row replace Approve
  with "Approve as client contact" (confirmed), which sends no `human`. Other
  409s, a voided invite included, are shown as the server's message.
- **Managers who are not admins (ACCESS-10).** A signed-in user in the write
  group but not the admin group sees an "Invite" nav link to the same `/admin`
  route, which then renders only "Invite people": Staff and Client contact. To
  find the projects they manage, the page requests each visible project's
  members list (`GET /projects/{slug}/members`, five at a time, once per visit,
  not on every refresh); only managed projects answer, and only their slugs
  are kept. Users, agents, enrollments and the invite list are not requested.
  A writer who manages nothing is told so instead of seeing the form. Only
  projects they manage are offered, so a client attached only to projects
  where they hold billing without being a manager cannot be picked here. The
  server is the boundary: it refuses (403, or 422 "Client not found.") any
  invite the sender may not send.

### Public access request (HA-7)

`/request` is a public, **unauthenticated** route (`src/pages/RequestAccessPage.tsx`)
rendered outside the signed-in app shell, alongside `/join`. It's a simple
form - email, optional display name, plus a hidden honeypot field and an
optional Cloudflare Turnstile widget (rendered only when
`VITE_TURNSTILE_SITE_KEY` is set) - that POSTs to `/api/v1/signup`. The page
always shows the same neutral "if eligible, you'll get an email"
confirmation regardless of the outcome (the backend answers a uniform 202 to
avoid revealing whether an address is eligible/already known); a genuine
transport error is the only case that surfaces a retry affordance.

**Deploy follow-up:** loading the actual Turnstile challenge script requires
widening the SPA's CSP (`script-src`/`frame-src` to allow
`https://challenges.cloudflare.com`) before the widget can render for real;
until then, setting `VITE_TURNSTILE_SITE_KEY` only renders the placeholder.

### Public agent enrollment (ONBOARD-5)

`/enroll` is a public, **unauthenticated** route (`src/pages/EnrollPage.tsx`)
rendered outside the signed-in app shell, alongside `/join` and `/request` -
a brand-new agent/operator with no session opens the single-use URL an admin
minted from the Enrollments tab (`…/enroll#token=<token>`) and the page reads
the token from the URL **hash** (never sent to the server on page load).
Redemption is **never automatic** - a single-use token must not be burned by a
link preview or prefetch - so the page shows a "Redeem / activate" button and
only calls `POST /api/v1/agent-enrollments/redeem` (via the API client's
`noAuth` option, i.e. no bearer token) when the human clicks it. On success it
renders the returned credentials (username, password, API base, region,
client ID, project, role) **once**, each with a copy-to-clipboard button and a
"save them now" warning, followed by the response's `recipe` - a copy-paste
setup + local-to-cloud migration guide, with a reminder that API calls need a
real `User-Agent` header (Cloudflare blocks the default `python-urllib`
agent). On failure it shows a generic "invalid, already used, or expired"
message (matching the backend's no-enumeration-oracle behaviour) or, on a 429,
an ask to try again shortly. Credentials live in component state only - never
localStorage/sessionStorage, never logged.

## Building

```bash
npm run build      # tsc --noEmit, then vite build -> dist/
npm run preview    # serve the production build locally
npm run typecheck  # tsc --noEmit only
```

## Security

Access and id tokens live **in memory only**; the Cognito refresh token is
also kept in tab-scoped `sessionStorage` (never `localStorage`), so an XSS can
steal a refresh token that outlives the page and any XSS is session-theft-grade
(see `ui/SECURITY.md`). `ui/SECURITY.md` records the standing guardrail:
`dangerouslySetInnerHTML` / `innerHTML`, an untrusted markdown/HTML renderer,
or relaxing the CSP to `'unsafe-inline'` / `'unsafe-eval'` are each an
automatic **P0** requiring explicit security review before merge. The CSP is
enforced at the edge (CloudFront, `infra/terraform/cloudfront.tf`) with a
travelling `<meta http-equiv="Content-Security-Policy">` baseline in
`index.html` for any path that serves the built SPA outside CloudFront.

## Backend dependency: CORS

The dev server runs on a different origin (`http://localhost:5173`) than the
API (`http://localhost:8080`), so browser requests from this UI to the API
are cross-origin. **The Spec Server backend does not currently send CORS
headers** (see `app/__init__.py` / `app/blueprints/`) - this UI's fetch calls
will fail with a CORS error against a real API until that is added.

This is **not** addressed in UI-1 (out of scope: "do not change the backend
here"). It is a dependency for AUTH/INFRA work and should allow, at minimum:

- Origin: the Vite dev origin (`http://localhost:5173`) and whatever origin
  the built dashboard is eventually served from.
- Headers: `Authorization`, `Content-Type`, `If-Match` (used by task PATCH
  endpoints for optimistic locking).
- Methods: `GET, POST, PATCH, DELETE`.

## Design system

- `src/styles/tokens.css` - CSS custom properties (colour, space, type) with
  light and dark themes. Dark mode activates via `:root[data-theme="dark"]`
  or automatically via `prefers-color-scheme: dark` when no explicit theme
  is set.
- `src/styles/base.css` - a minimal reset built on the tokens.
- `src/components/` - `Card`, `Badge` (status pill), `StatChip`, and
  `AppLayout` (header + nav shell). All styling is plain CSS files imported
  per-component; there are **no inline styles with dynamic values**, to stay
  compatible with a strict CSP (`script-src 'self'; style-src 'self'`).

## API client

`src/api/client.ts` exports `listProjects()`, `getProject(slug)`,
`listEpics(slug)`, `listTasks(slug, params)`, and (UI-9) the admin/invite/signup
functions consumed by `/admin` and `/request`: `listAdminUsers(params)`,
`approveUser(username, body?)`, `blockUser(username)`, `unblockUser(username)`
(resolves to an `AdminUnblockResult`, whose `needs_approval` the Users/Agents
panels surface in the post-unblock toast), `promoteUser(username)`,
`demoteUser(username)`, `deleteUser(username)`,
`listInvites()`, `mintInvite(body)`, and `requestAccess(body)` (unauthenticated).
(ONBOARD-4) `listEnrollments(projectSlug?)`, `mintEnrollment(body)`,
`revokeEnrollment(tokenHash)`, `listMembers(slug)`, and
`removeMember(slug, principalSub)`. (ONBOARD-5) `redeemEnrollment(token)`
(unauthenticated) - consumed by `/enroll`.
`getProjectFolders()` and `putProjectFolders(folders, ifMatch)` read and replace the caller's project folders; both return the doc plus its `etag` (from the `ETag` header, else `"v<version>"`), and PUT errors 412/428/422 surface as `ApiError` with that status - consumed by the Projects view.
All go through a shared `request()` helper (`src/api/client.ts`) that:

- Resolves URLs against `import.meta.env.VITE_API_BASE`.
- Attaches `Authorization: Bearer <token>` when `getToken()` returns a value
  - the live Cognito access token (`src/auth/session.ts`) when configured,
  falling back to `VITE_DEV_TOKEN` otherwise (see "Human sign-in" above) -
  unless the caller passes `{ noAuth: true }` (ONBOARD-5, used by
  `redeemEnrollment`), which suppresses both the `Authorization` header and
  the 401 silent-refresh retry below, for calls that must never carry
  whatever credential the caller happens to hold.
- On a `401` with Cognito configured, attempts one silent token refresh and
  retries once; if that also fails, `session.ts` clears the session (no
  redirect) and `App.tsx` renders `LoginPage` in its place.
- Throws a typed `ApiError` (with `status` and parsed `body`) on non-2xx
  responses, so callers can render a graceful error state instead of a blank
  screen.

Milestones (SPRINT-19) live in `src/api/milestones.ts`: `listMilestones(slug)`
(follows the `Link` header like `listSprints`) and `getMilestoneProgress(slug, key)`
(the server's count: costly and rate-limited, so the Milestones page calls it
at most once per milestone per page load; a body of the wrong shape is refused).
SPRINT-22 adds `getMilestone(slug, key)`, `createMilestone(slug, body)` and
`updateMilestone(slug, {key, version}, patch)` (sends `If-Match`; `patch` may
carry `state` to close or reopen).

Task writes (BOARDUI-1) live in their own module, `src/api/tasksWrite.ts`:
`setTaskStatus(slug, task, status, note?, { reopen? })`, `releaseTask(slug, task, resetTo?)`,
`completeTask(slug, task, body?)` and `patchTask(slug, task, patch)`. Each takes
the task as last read (`{ public_id, version }`), resolves to the updated task
(use its `version` for the next write), and always sends
`If-Match: "v<version>"`; the server skips the version check when the header is
absent. A stale `release` is rejected with 412 like the other writes (BOARDS-PRE-6).
Failures are `ApiError` subclasses: `TaskVersionConflictError` (412, re-read
and retry), `TaskConflictError` (409, with the server's string `code`,
`lease_not_held` / `already_complete`, or `null`), `TaskForbiddenError` (403;
`blockedByEdge` marks the edge WAF's non-JSON 403, which blocks the request body
rather than denying permission), `TaskNotFoundError` (404) and
`TaskNetworkError` (no HTTP answer). After a `TaskNetworkError` or a 5xx the
outcome is unknown, so re-read the task before rolling back. `message` is
diagnostic: map the error class and `code` to UI copy. It uses the same base
URL, auth header and single 401 refresh-and-retry as `request()`.

Sprint calls (SPRINT-17) live in `src/api/sprints.ts`: `listSprints(slug,
{state, kind, milestone})` follows `Link: rel="next"` while `X-Has-More` is
true, only to the same origin and the same project's `/sprints` path, at most 10
pages (then `truncated`); `listOpenSprints(slug)` reads `state=active` (the
backlog included) and `state=planned`; `addEpicSprint(slug, key, sprint)` and
`removeEpicSprint(slug, key, sprint)` write the epic's sprint set. `getSprint(slug, key)` reads one sprint, and
`startSprint(slug, sprint)` posts `.../sprints/{key}/start` with `If-Match`
from the sprint's `version` and no body (SPRINT-18). `closeSprint(slug,
sprint, carryOverTo?, confirmCrossMilestone?)` posts `.../sprints/{key}/close` with `If-Match` and
`{"carry_over_to"}` plus `"confirm_cross_milestone": true` only when the flag is true (no body when both are omitted); `sprintOf(result)`
strips a close answer's per-request counts to leave the `Sprint` to store.
`createSprint(slug, body)` (no `If-Match`: nothing to match yet) and
`updateSprint(slug, {key, version}, patch)` (always `If-Match`) write a sprint (SPRINT-22).
`writeJson`
in `tasksWrite.ts` now supports `DELETE` with no body, and strips a 2xx
response's `advisories` from the record (see `src/lib/advisories.ts`).

Timer and time-entry calls (TIME-7) live in `src/api/timers.ts`: `getMyTimer()`,
`stopMyTimer()`, `startTimer(slug, taskId, switchTimer)` (a fresh
`Idempotency-Key` per call), `stopEntry(slug, entryId)`,
`listTimeEntries(slug, { start, end })` (resolves the server's relative
`Link: rel="next"` against the API base and follows it only to the same origin
and list path, at most 10 pages, then `truncated: true`),
`patchTimeEntry(slug, entry, patch)` and `deleteTimeEntry(slug, entry)` (both
always send `If-Match: "v<version>"`). Failures are `TimeRequestError` with a
`kind`: `not_person` (JSON 403 from `/me/timer*`: not a `spec-humans` person), `no_person` (401),
`forbidden` (a JSON 403 from a project route: the write-group gate), `blocked`
(the edge WAF's non-JSON 403), `not_found`, `timer_running` (409, with
`hidden` and, when visible, your running `entry`), `conflict` (any other 409),
`stale` (412), `invalid` (422), `network` and `server`. Map `kind` to copy;
never render `message`.

Board moves (BOARDUI-6) are planned by the pure `src/lib/boardMoves.ts`, which
does no I/O. `planMove({ task, from, to, caller, now })` returns one of three
results. `noop` means the card was dropped on its own column. `refuse` carries a
`reason`, a display `message` and an `action` (`reload_board`, `reload_page` or
`none`). The reasons are `read_only` (auth is on and the caller is not a
writer), `stale_card`, `closed_target` (Closed is never a drop target),
`superseded`, `unknown_status` and `already_finished`. `ops` is an ordered list
of writes for the `tasksWrite.ts` helpers, plus an optional `confirm`. The ops
follow `DECISIONS.md` H4/H5:
- A drop on Done is `complete` with no commit fields. The board never sets
  `done` through `/status` or PATCH.
- Moving a done or cancelled task to an open column is `set_status` with
  `reopen: true`. It asks a `reopen` confirmation first. Run it as
  `setTaskStatus(slug, task, status, undefined, { reopen: op.reopen })`. The
  server accepts the flag since BOARDUI-5 step 1 and does not yet require it;
  a later step makes a reopen without it a 409 `reopen_required`.
- Moving a task that has an `owner` asks a `take_over` confirmation first
  (`holder`, `leaseExpiresAt`, `leaseLive`). The prompt appears even when the
  lease has expired, because `complete` checks `owner` alone.
- Take-over then releases the task. For an open target that is a single
  `release` with `reset_to` set to the target. For Done it is
  `release(reset_to: <current column>)` followed by `complete`.
- A finished task is never released. Release on a terminal task is a 409
  `already_complete` (3961c535).

`confirmationCopy(confirm, toLabel, formatTime, now)` returns the dialog's
`title`, `body`, button labels and the `holder` it displayed. It re-checks the
lease against `now`, because the plan's `leaseLive` is a snapshot. `holder` is an
unauthenticated agent slug that any writer can set, so `displayHolder` collapses
whitespace, strips control and format characters (bidi overrides, zero-width
characters) and blank-looking fillers, and truncates it to 64 code points before
it reaches the copy. A holder that cleans to nothing reads "an agent". Render
all of it only as text.

Run the ops in order and stop at the first failure. Pass each step the `Task`
the previous step returned, so it sends the new `version`. Then map the error
with `recoverFromMoveError(error, committedOps)`, where `committedOps` are the
ops that already succeeded. It returns an `action` and a `message`:
- `reload`: 412, or any 409. Never retry these automatically. A stale
  `If-Match` on release (BOARDS-PRE-6) and a `/complete` race lost on DynamoDB
  (BOARDS-PRE-7) are both 412s.
- `read_only`: a permission 403.
- `retry`: an edge-WAF 403. It becomes `reload` once a release has committed.
- `remove`: 404.
- `reconcile`: a network failure, a 5xx or anything unrecognised. Re-read the
  task before rolling back.
- `sign_in`: 401.
- `bug`: a client-side refusal or another 4xx.

The Boards view runs plans with `runMoveOps(task, ops, writers)` in
`src/lib/boardRun.ts`, which chains each returned `version` into the next write
and reports the committed ops; `optimisticTask` is the card shown meanwhile.

When `committedOps` holds a release, the take-over already happened. Reload
the task instead of restoring the pre-drag snapshot; the message then leads
with "Taken over from the agent, but not moved to Done."

Types in `src/api/types.ts` mirror `app/schemas.py`'s `ProjectOut`,
`EpicOut`, and `TaskOut` (and `app/models.py`'s `TaskStatus`/`Priority`
enums) - update both sides together if the API shape changes.

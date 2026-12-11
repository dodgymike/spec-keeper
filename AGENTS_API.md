# Agent API Recipe Book

How an AI agent uses the Spec Server to manage its work. The authoritative, machine-readable
contract is `GET /openapi.json` (Swagger UI at `/docs`); this file is the human-readable map from the
SPEC-driven workflow to concrete calls.

Base URL: `http://localhost:8080/api/v1`. Every request needs `Authorization: Bearer <token>`
under whichever auth mode is configured — see "Authentication" below for which kind of token
and which group permission a given call needs. **These routes are the exception and are always
public, in every auth mode:** `POST /signup` and `GET /validate` (the human signup queue, HA-7 —
see "Public signup queue" below), plus `GET /agent-enrollments`, `POST /agent-enrollments/preview`,
and `POST /agent-enrollments/redeem` (the agent self-enrollment discovery/preview/redeem trio,
ONBOARD-3/8 — see "Agent self-enrollment" below) — a not-yet-a-user/agent
has no token to present, so each protects itself instead: the human routes with an origin-guard,
a honeypot, a per-IP rate-limit, and optional Turnstile; the agent routes with a per-IP
rate-limit and an origin-guard (reusing the same HA-7 guards) plus (for preview/redeem) the
single-use-token burn semantics described below.

**Storage backend is transparent.** `STORAGE_BACKEND` selects Postgres (default) or DynamoDB; the
HTTP API — every route, status code, and concurrency guarantee (atomic claim, collision-proof
reservation, advisory resource leases, `If-Match`/412 optimistic locking, task-lease semantics,
idempotency) — is **identical on both**. Parity is enforced by `tests/test_parity.py` for
claim/reservation/optimistic-lock, and by `tests/test_locks_api.py`/`tests/test_locks_storage.py`
for the resource-lease HTTP surface and storage layer (also parametrised over both backends), and
`tests/test_locks_parity.py` proves the multi-thread no-collision race for the lease primitive on
both backends — the same standard `tests/test_parity.py` sets for claim/reservation. See "Take a
resource lease" below. Agents never need to know which backend is live.

## Authentication

Auth is evaluated per request with a precedence ladder (`app/helpers.require_api_key`):

1. **`COGNITO_ISSUER` configured** — every request must carry a valid Cognito RS256 JWT bearer
   token, and the caller's Cognito **group membership** must grant the permission required for
   that request (see the table below). The token's group-list claim (default `cognito:groups`,
   configurable via `AUTH_GROUPS_CLAIM`) is a JSON list; groups map to permissions like this:

   | Group | Permissions |
   |---|---|
   | `spec-admins` | read, write, admin |
   | `spec-writers` | read, write |
   | `spec-readers` | read |

   A caller's effective permissions are the **union** over all its groups. A token with no
   recognized group has no permissions (403 on anything needing read or above).

   | Marker group | Meaning |
   |---|---|
   | `spec-humans` (`AUTH_GROUP_HUMAN`) | The caller is a **human** (staff, manager or client). Grants **no** permission on its own; read only by `app.helpers.caller_is_human()` for human-only behaviour (required for every timer and time-entry route, TIME-4), and **required by every billing check** (7dd9ba19; see "Project membership roles and the billing permission"). |
   | `spec-clients` (`AUTH_GROUP_CLIENT`) | The caller is a **client** principal (lookhere portal; ACCESS-5). Grants **no** permission and **confines** the token: it reaches only the client allow-list (`app.helpers.CLIENT_ALLOWED_ENDPOINTS`; today `GET /healthz`, `/readyz`, `/openapi.json` and the `/api/v1/portal` routes). Every other route, for every method, answers exactly like an unknown URL (`404 {"code": 404, "status": "Not Found"}`), before the body is parsed, **even if the token also carries a permission group or the user holds a project membership**. A client never holds billing, even with `spec-humans`. Where a portal route is allow-listed, a client reads a project only while the client it is linked to (`client_members`, one client per user) is attached to that project and not archived; anything else is the missing-project 404. Within such a project it reads only its own client's tasks and epics, and nothing else; see "Clients and project attachments" → "What a client principal can read" (ACCESS-6). The server refuses to boot if `AUTH_GROUP_CLIENT` names a permission group or `AUTH_GROUP_HUMAN`. A user joins `spec-clients` and is linked to a client only by redeeming a `client` invite and being approved (ACCESS-8; see "Admin: invite-only human signup" and "Approve a pending user"); `approve`'s `group` still accepts only `spec-readers`/`spec-writers`. |
   | `spec-agents` (`AUTH_GROUP_AGENT`) | The caller is an **agent**: the positive marker that `POST .../agent-runs` (telemetry) looks for. Grants **no** permission (an agent still needs `spec-writers` or `spec-admins` to write). New agents get it from `scripts/enrol_agents.py` and the enrolment redeem; existing agents from `scripts/backfill_agents.py` (a dry run unless you pass `--apply`). The server refuses to boot if `AUTH_GROUP_AGENT` names a permission group, `AUTH_GROUP_HUMAN` or `AUTH_GROUP_CLIENT`. Whether a caller without it is refused is the `AUTH_REQUIRE_AGENT_GROUP` switch; see "Report agent-run telemetry" → "Who may call". |

   `spec-humans` is the **only** human-vs-agent signal. Never decide "human" from the
   `@agents.spec-server.internal` e-mail suffix: e-mail is user-writable, and the suffix does
   not appear in the access token. Through the API, only a human `spec-admins` caller, and never
   for itself, can add the marker, via `POST /admin/users/{username}/approve` with
   `"human": true` (see "Admin: user lifecycle"). Out of band, whoever holds Cognito-admin AWS
   credentials can add it, e.g. with the one-off `scripts/backfill_humans.py`. Agent enrolment never adds it. A user cannot add
   itself, because Cognito group membership is admin-API-only. `caller_is_human()` returns the
   following in each auth mode:
   - Cognito JWT: true only if the verified token's groups contain the marker.
   - `API_KEYS`: **false**, because a shared key carries no identity.
   - Fully open (local dev): **true**, because open mode already grants everything.

   Agents authenticate as Cognito **users** (the old M2M client_credentials clients were retired),
   via `USER_PASSWORD_AUTH` — see "Authenticating to the deployed server" below for the recipe.
2. **else `API_KEYS` configured** — the legacy static bearer token, unchanged: send
   `Authorization: Bearer <key>` where `<key>` is one of the comma-separated `API_KEYS` values.
3. **else** — open (local-only default, no `Authorization` header needed).

Only one mode is active at a time: a configured `COGNITO_ISSUER` takes priority over `API_KEYS`,
which takes priority over no auth.

**Method/resource → required permission** (default group names shown; configurable via
`AUTH_GROUP_READ`/`AUTH_GROUP_WRITE`/`AUTH_GROUP_ADMIN`):

| Request | Required permission |
|---|---|
| `GET` / `HEAD` (any resource) | read |
| Mutating calls on `projects` / `agents` | admin |
| All other mutating calls (tasks, epics, reservations, ports, log, chains) | write |
| `GET` / `POST /admin/invites` | admin (both methods — invite listing/minting is admin-only, overriding the default `read` a `GET` would otherwise get). ACCESS-8: a `POST` that carries a `role` needs write plus a human caller instead, with per-role rules (a project manager may send staff and client invites); see "Admin: invite-only human signup" |
| `/admin/users` and `/admin/users/{username}/*` (list/approve/reject/block/unblock/promote/demote/delete) | admin (all methods, overriding the default `read` a `GET` would otherwise get) |
| `/admin/signups` and `/admin/signups/{email_hash}/*` (list/approve/reject) | admin (all methods) |
| `GET`/`POST /admin/agent-enrollments`, `DELETE /admin/agent-enrollments/{token_hash}` | admin (all methods — mint/list/revoke of agent-enrollment tokens is admin-only) |
| `POST /signup`, `GET /validate`, `GET /agent-enrollments`, `POST /agent-enrollments/preview`, `POST /agent-enrollments/redeem` | **none — always public**, in every auth mode (see above) |
| `GET`/`POST /projects/{slug}/members`, `DELETE /projects/{slug}/members/{principal_sub}` | admin, **or** a `manager` member of `{slug}` whose groups grant write (staff members only). Granting role `manager` or `billing: true` (not already held) also needs a billing grantor; omitted fields keep their stored value. See "Project membership roles and the billing permission" below |
| `/clients`, `/clients/{client_id}`, `/clients/{client_id}/archive` (all methods); `PUT`/`DELETE /projects/{slug}/clients/{client_id}`; `GET /projects/{slug}/clients` | The three global routes need **client manager** = admin (a token whose groups grant admin; any key in `API_KEYS` mode; open in local mode), otherwise `404 Client not found.`. `PUT`/`DELETE` need client manager **and** billing on `{slug}`; a `PATCH /clients/{client_id}` whose body contains `currency` needs client manager **and** billing on every project the client is attached to. `GET /projects/{slug}/clients` needs read (project isolation applies). See "Clients and project attachments" below |
| `GET` / `PUT /me/project-folders` | read (both methods — every role manages its OWN layout, overriding the `write` a `PUT` would otherwise need; see "Per-user project folders" under "Optimistic locking") |

A request succeeds if ANY of the caller's groups grant the required permission — e.g. a
`spec-writers` member has read+write but not admin; a `spec-admins` member has all three.

**Failure modes:** missing/malformed/expired/wrong-audience/wrong-issuer/wrong-`token_use` JWT (or
a missing/wrong static key) → **401**; a valid, verified token whose groups don't grant the
required permission → **403**. Both use the standard flask-smorest `{code, status, message}` error
envelope.

### Project membership roles and the billing permission

A membership (`/projects/{slug}/members`) binds a verified Cognito `sub` to a project with a
`role` and a `billing` flag. With `PROJECT_ISOLATION_ENFORCED` on, the role decides what a
non-admin may do on that project. The global group gate above still applies first.

| Role | Project permissions | Extra |
|---|---|---|
| `reader` | read | |
| `writer` | read, write | |
| `admin` | read, write, admin | |
| `staff` | read, write (same as `writer` on every route today) | lookhere studio role |
| `manager` | read, write | manages `staff` members of this project; holds **billing** |

**Billing** covers money, rates and other people's time. (A caller without it still gets their own tracked time from the report routes; see "Reports (BILLING-5, people only)" under "Status keywords".) A caller holds it on a project only
if their membership of THAT project has role `manager` or `billing: true`, and their role and
groups also grant the route's read or write. **A global `spec-admins` group never implies
billing** (decision H1, `DECISIONS.md` 2026-11-15). An admin with no such membership is
denied, even though it bypasses isolation everywhere else. A denial is a 404 identical to a
missing project, so it does not reveal that the project or its money exists. Billing is
enforced whether `PROJECT_ISOLATION_ENFORCED` is on or off. In `API_KEYS` mode there is no
caller identity, so billing is always denied. In the open local mode (no auth at all) every
route, billing included, is open.

**Billing also needs a human caller (task 7dd9ba19, decided 2026-11-19).** Every billing check
(every money route, the attach/detach and currency rules under "Clients and project
attachments", and `portal_settings` on `GET /projects/{slug}/clients`) first requires the
verified access token's `cognito:groups` to contain the human marker `AUTH_GROUP_HUMAN`
(default `spec-humans`). This is checked when the request is made, so a membership with role
`manager` or `billing: true` gives an agent nothing, even if a billing grantor made the grant.
**Admin agents never hold billing.** A caller without the marker gets the same missing-project
404 (or `404 Client not found.` on the clients routes, or no `portal_settings` key), never a
403. The grant is still stored and still listed with `billing: true` on `GET .../members`. It
takes effect only for a token that carries the marker. Only the token's groups count. A request
body, header or e-mail address never does. If `AUTH_GROUP_HUMAN` is misconfigured to name one of
the permission groups, nobody is treated as human, so nobody holds billing. In the open local
mode the caller counts as human, so billing stays open there. In `API_KEYS` mode the caller is
never human, which changes nothing because billing was already denied there.
**After this deploys, nobody holds billing until the `spec-humans` backfill runs**
(`scripts/backfill_humans.py`, a dry-run unless you pass `--apply`). The group had 0 members
in production at the time of the decision. That loses nothing, because nobody held billing in
production before the change either. To give a person billing, add them to `spec-humans` as
well as granting the membership: use the backfill for people who are already approved, or
`POST /admin/users/{u}/approve` with `"human": true`, called by a human admin for someone
other than themselves (10a2e14f). A group change reaches the caller's
access token on the next sign-in or token refresh. A removal from `spec-humans` takes effect
only when the caller's current access token expires (up to 1 hour). A global sign-out stops
the user getting a NEW token with the old groups, but it does not invalidate one already
issued, because this server validates tokens offline against the Cognito JWKS. To cut off
billing at once, also remove the project membership (`DELETE /projects/{slug}/members/{sub}`),
or re-post it with a role other than `manager` and `billing: false`. A `manager` holds billing
whatever its `billing` flag says, so re-posting a manager with `billing: false` revokes
nothing. Since 7fed3218 an omitted `billing` is KEPT, so demoting with `role` alone leaves an
explicit billing grant in place: always send `"billing": false` as well. The membership is read
from storage on every request, on both backends, and the read is strongly consistent on both
(DynamoDB since 7fed3218), so the change applies to the next request. **The gap that let an admin agent mark
users human is closed (10a2e14f):** `approve` with `"human": true` now needs a caller who is
both a `spec-admins` member and human, and who is not the target, so an admin agent cannot
mark anyone human and nobody can mark themselves through the API. See "Admin: user lifecycle" for the
responses and the bootstrap.

**Changing a task held by another owner** (`release`, `status`, `PATCH`; otherwise 409 `lease_not_held`): members
with role `admin` or `manager`, and global `spec-admins`, may; `staff` and `writer` may not.

**Managing members:**
- **Global admins** may add, update and remove any member, as before.
- **Granting role `manager` or `billing: true`** (to a member who does not already hold it) also requires the caller's verified `sub` to be
  listed in the server's `BILLING_GRANTOR_SUBS`. It is empty by default, so nobody can grant
  money access through the API. A global admin (including an admin agent) therefore cannot
  self-grant it. Revoking needs no grantor. Agent enrollment tokens can only grant
  `reader`/`writer`/`admin`.
- **A `manager`** whose groups grant write may list the project's members, and add, update or
  remove **staff members without billing**. Promoting, granting billing, or touching any other
  member is 403. On any other project a manager gets the same 403 as any non-admin. That 403
  is the same whether or not the project exists.
- **A manager's `GET` lists every member of the project**, including admins and agents, with
  their role and `billing` flag. That is membership metadata, never money.
- **`principal_sub` is 1 to 128 characters** (a Cognito `sub` is 36); anything else is 422.
- **`POST` on an existing member updates only the fields you send (7fed3218).** An omitted
  `role`, `principal_name` or `billing` keeps its stored value, so re-posting a member without
  `billing` no longer revokes their grant: send `"billing": false` to revoke it. Send
  `"principal_name": null` to clear a name. Adding a NEW member still needs `role` (422 without
  it); there an omitted `billing` is `false` and an omitted name is null. The billing-grantor rule
  applies to what the write would GRANT: adding the `manager` role or `billing: true` that the
  stored membership does not already hold. Keeping one it holds (renaming a manager, say) needs no
  grantor. The kept values come from the same read the 409 check below compares against, so a
  partial update can never write back a grant or revocation that changed after that read.
- **409 when the member changed mid-request.** Every `POST`, and a manager's `DELETE`, writes only
  if the member's stored role, `billing` and name (or its absence) are still what the server read
  when it checked your permission. If another write landed in between, your write is refused with
  409 `{"code":409,"status":"Conflict","message":"The membership changed while this request was in
  flight. Re-read it and retry."}`. `GET` the members list and decide again: a retry may now be 403
  if the member became something you may not touch, or unnecessary if the member already holds
  what you asked for (on DynamoDB a write whose response was lost can, after an automatic retry,
  report 409 although it landed). If the member is now absent (removed concurrently), a retry
  whose body carries `role` re-adds them; decide whether that is what you want. This stops a write based on a stale read from silently undoing
  a concurrent grant. A `DELETE` of a member the server read as absent is a 204 no-op for every
  caller. An admin's `DELETE` of a present member is unconditional and never 409. There is no
  `If-Match` or ETag on members, and no 412.
- **`DELETE` also stops the removed person's running timer in that project.** In the same
  transaction as the removal (one `TransactWriteItems` on DynamoDB), their running time entry in
  THIS project is closed at `max(now, started_at)`, or at the 12 h cap with `source: "cap"`. A
  timer in another project is untouched. A 409 stops nothing. A `DELETE` the server read as absent
  is the 204 no-op that writes nothing, for every caller admins included, so re-sending a `DELETE`
  never stops a timer (the person stops it with `POST /me/timer/stop`, or the 12 h cap does). A
  `DELETE` of a member read as present stops their timer even if they were removed concurrently
  before the write. Both ways a timer starts are membership-checked inside their write: the start
  route (`POST /projects/{slug}/tasks/{task}/timer`) answers the missing-project 404, and an automatic
  start by a status move (TIME-5) starts nothing while the move still commits, so a removal can
  never miss a timer that was starting at the same moment. On DynamoDB the removal can, under heavy
  timer activity by the same person, end in a retry-safe 503: retry it. See "Timers and time
  entries" for what the removed person then sees.

```bash
# Grantor (spec-admins AND listed in BILLING_GRANTOR_SUBS) makes someone a manager:
curl -s -X POST $B/projects/lookhere/members -H 'Content-Type: application/json' \
  -d '{"principal_sub":"<sub>","principal_name":"Ana","role":"manager"}'
# -> 201 {"project_slug":"lookhere","principal_sub":"<sub>","principal_name":"Ana",
#         "role":"manager","billing":false,"created_at":"..."}
# A manager adds a designer:
curl -s -X POST $B/projects/lookhere/members -H 'Content-Type: application/json' \
  -d '{"principal_sub":"<sub2>","role":"staff"}'
# -> 201 {..., "role":"staff", "billing":false}
# An explicit billing grant without the manager role (grantor only):
#   {"principal_sub":"<sub3>","role":"staff","billing":true}
# A non-grantor admin granting role manager or billing:true (not already held) -> 403
#   "Granting the manager role or the billing permission requires a billing grantor ..."
# Rename a member, keeping their role and billing (omitted fields are kept, 7fed3218):
#   {"principal_sub":"<sub3>","principal_name":"Sam"}      -> 200 {..., "role":"staff", "billing":true}
# Revoke billing explicitly (omitting it no longer revokes):
#   {"principal_sub":"<sub3>","billing":false}             -> 200 {..., "billing":false}
```

**Ask what the verified caller itself is: `GET /projects/{slug}/members/me`** (read-only; any
caller whose token grants read). It returns your own membership (`role`, `billing`, `created_at`)
plus `global_admin`, `isolation_enforced` and `effective_permissions` (sorted `read`/`write`/`admin`:
the token's global-group permissions, intersected with the role's when isolation is on and you are
not a global admin). The caller is the verified token's `sub` only. **No membership is a 404
byte-identical to a missing project**, so a global admin who is not a member gets 404 here even
though `GET /projects/{slug}` is 200 for them, and open local mode and `API_KEYS` mode (no
identity) are always 404. A client-group token gets the unknown-URL 404 (the route is not on
the client allow-list). `billing` is the stored grant only; effective billing also needs the human
marker, so it is not reported. `DELETE /projects/{slug}/members/me` is unchanged: it removes a
member whose sub is literally `me`.

Server code that serves money calls `app.helpers.require_project_billing(slug, perm)` instead
of `require_project_perm`. Serializers that must drop amount, rate or per-person-duration fields
use `app.helpers.caller_has_project_billing(slug)`, which returns a boolean.

Money isolation is structural (ACCESS-11, decision H1). A new money, rate, time, report or portal
route MUST be guarded, or `tests/test_money_isolation.py` fails:

- Guard the whole blueprint with `guard_money_blueprint(blp)` (preferred; it also covers routes added
  later; call it before registration and before any other `before_request` on that blueprint, since
  the test requires the guard to be its first hook), or put `@money_route()` on every method of the
  view, as the outermost decorator so it runs before body parsing. Both call
  `require_project_billing`. `perm` defaults to `read` for GET/HEAD and `write` for everything else,
  and an explicit `perm` can only raise that, never lower it (an unknown value is a `ValueError`). A
  view's own `options` or `head` method is guarded like any other; only Flask's automatic OPTIONS
  answer passes through. Money input schemas keep marshmallow's default `unknown=RAISE`, because the
  test's invalid body is what proves the guard runs before parsing.
- Every blueprint must be listed in `tests/test_money_isolation.py` as money or non-money, so a new
  blueprint is classified on purpose. A money blueprint must use `guard_money_blueprint`.
- The test also walks the URL map as a backstop. Each static path segment is split into lowercase
  words (on `-`, `_`, `.` and camelCase; embedded converters are dropped, `<any(...)>` options
  count). A route with any word in `app.helpers.MONEY_PATH_SEGMENTS` (for example `billing`,
  `rate`, `time`, `timesheet`, `hours`, `report`, `portal`, `invoice`, `cost`, `expense`,
  `payment`, `budget`, `estimate`, `pricing`, `worklog`, `money`) must be guarded and project-scoped,
  i.e. its path contains `/projects/<slug>`. So `time-entries`, `time_entry`, `billing.csv` and `rate-cards` all
  count. Add new money words to that set; do not remove any.
- The client portal is the third audited category: `portal` is a money word, and the portal blueprint is guarded
  with `helpers.guard_client_portal_blueprint(blp)` instead, which admits verified client tokens only (every other
  caller gets the unknown-URL 404, no token is `401`). `tests/test_money_isolation.py` accepts that guard only on
  the blueprints it lists (`_CLIENT_PORTAL_BLUEPRINTS`), pins the portal rules exactly (`_PORTAL_RULES`), allows
  `GET /api/v1/portal/projects` as the one slugless portal rule, and walks every portal rule with every non-client
  token.
- Money can also arrive as a FIELD of an existing serializer (a task list row, the JSON export, a
  feed). The same test fails on any Marshmallow field in `app/` whose name has a money or
  per-person-time word (the set above plus `minutes`, `duration`, `seconds`, `elapsed`, `spent`),
  unless it is effectively marked or in the test's explicit, justified allow-list. To mark a
  response field, wrap it in `app.schemas.money_field(...)`, make it `dump_only`, and declare it on a
  `BillingGatedSchema` subclass. The marker is published in OpenAPI as `x-money: true`. Its key is
  ABSENT (never null) from the response unless `app.helpers.response_may_carry_money()` is true,
  i.e. the caller has billing on the URL's project (a human with billing membership, no global-admin
  bypass); the decision is cached once per request (on the request, not `g`). It applies to every row of `many=True` and
  inside `fields.Nested`. A route with no `<slug>`, or a dump outside a request, always strips, and
  a route that dumps another project's rows must not rely on the marker. A storage failure is a
  503, never a silent strip. The test fails a marker on a loadable field or a plain `Schema` (a
  false marker), and any `BillingGatedSchema` that overrides the strip hook or `dump`, or adds
  another `post_dump`. It also checks a field's `attribute` and `data_key`, not just its name. The
  marker acts only where a gated schema is dumped, so keep money out of output built without one.
  Idempotency replay bodies are stored with money withheld (`app.idempotency.withhold_money`,
  b25d80dc), and every `serialize=` handed to storage must be wrapped in it (the structural test
  enforces this). Also keep money out of: `EventOut.payload`, `ChangeOut.snapshot`, the JSON export/import and
  `copy_backend` documents, and `fields.Dict`/`Raw`/`Method`/`Function` values. Money INPUT fields cannot be marked: put them on a money-guarded route and add a
  justified allow-list entry (a marked field may not also be on the list).
- The guard checks billing on the URL's `<slug>` only. A money route must still look its rows up
  scoped to that project, never by a bare id.
- Behaviour for callers: a global `spec-admins` member with no membership, an admin agent (global
  admin with an `admin` membership but no billing), and any non-member or staff member without
  billing all get a 404 on every money route and method. The body is byte-identical to a missing
  project and is returned before validation, so there is no 422 either. `API_KEYS` mode is denied
  (404). Open local mode (auth off) is allowed. The isolation flag being off does not relax this.
  A storage failure during the check is a 503 (DynamoDB) or 500 (Postgres), never an allow.
- The rate routes (`/projects/{slug}/rates` and `/projects/{slug}/clients/{client_id}/rates`,
  BILLING-3, blueprint `rates`) are money routes behind `guard_money_blueprint`; see "Rates (billing
  only)" below. The time and report routes are described under "Status keywords" (Timers and time entries, Reports), and the client portal routes (`/api/v1/portal`) are the third audited category below. (The `clients` blueprint is declared non-money, and its `portal_settings`, `show_hours` and `show_amounts` response fields carry the `money_field` marker, so they are absent from `GET /projects/{slug}/clients` for callers without billing.) The `SPEC.md` export (markdown and
  `?format=json`), `/events`, `/changes`, `/changes/head` and `/notes` carry no membership or billing
  data, and a JSON import that carries rate or time-entry keys stores none of them. The `billing` flag in the members list is
  membership metadata, visible only to global admins and managers of that project, and is needed to
  revoke grants.

### Clients and project attachments

Clients are global (one per customer, with a name and an ISO 4217 currency). They are archived,
never deleted. An archived client stays attached and listed on its projects but cannot be attached
again.

- **Routes.** `GET /clients` (`include_archived`, `limit` 1-1000 default 200, `offset`; bare array
  with `X-Has-More`, `X-Total-Count`, `Link`: follow `Link`, never compute the next offset from
  `limit`; on DynamoDB the global list is eventually consistent for a moment after a create or
  archive), `POST /clients` 201, `GET /clients/{client_id}`, `PATCH /clients/{client_id}`
  (name and/or currency), `POST /clients/{client_id}/archive` (idempotent, 200; an archive
  racing a concurrent attach waits for it on both backends and returns 200: if the attach
  committed first the client stays attached, if the archive did the attach is the 404; only
  sustained contention on DynamoDB returns a retry-safe 503),
  `GET /projects/{slug}/clients`, `PUT /projects/{slug}/clients/{client_id}` attach (idempotent,
  204), `DELETE /projects/{slug}/clients/{client_id}` detach (204).
- **Who.** A "client manager" is a global admin token for now. A project `manager` membership is
  not one: clients are global, so a list would expose other projects' clients. Attach and detach
  ALSO need billing on that project (role `manager` or `billing: true`); a bare `spec-admins` or
  admin agent without it is refused (decision H1: attachment is client-visible configuration).
  `API_KEYS` mode can manage clients but cannot attach (no identity, so no billing).
- **Changing a client's currency** (a `PATCH /clients/{client_id}` body that contains `currency`,
  even its current value) ALSO needs billing (role `manager` or `billing: true`, with write) on
  EVERY project the client is attached to now. An unattached client needs only a client manager. A
  plain global admin, an admin agent included, cannot change the currency of an attached client.
  The refusal is the same `404 Client not found.`, and nothing in the body is written (a combined
  name + currency PATCH renames nothing). A name-only PATCH needs only a client manager, so send
  only the fields you change. If the client is attached to another project while the update runs,
  the response is 409 with `Retry-After: 1` ("Client attachments changed during the currency
  update; retry.") and nothing is written; the retry re-checks billing against the new
  attachments, so it may then be the 404. In `API_KEYS` mode only an unattached client's currency
  can change. Decision 8f18886d (2026-11-17); attach/detach and the global client list are unchanged.
- **No existence oracle.** Anyone else gets `404 {"message":"Client not found."}`, byte-identical to
  an unknown or malformed id, returned before the body is read. Ids must be canonical lower-case
  uuids; an upper-case id is the same 404. A missing or invalid token is still 401. Attaching an
  unknown or archived client is that same 404.
- **Validation.** 422 with fixed messages: currency must match `^[A-Z]{3}$`; name is 1-255 chars as
  sent, trimmed, no control characters. `portal_settings` is NOT accepted on create or patch (422
  unknown field); it has its own route (below).
- **`portal_settings`** appears on `GET /projects/{slug}/clients` rows only when the caller holds
  billing on THAT project (absent, not null, otherwise, global admins included). It is always
  exactly `{"show_hours": bool, "show_amounts": bool}`. Readers must test each flag for exactly
  `true`. `show_amounts` is only true together with `show_hours`. Both default to false (H3). The
  value is that project's own: the setting is per (client, project) pair and lives on the attachment,
  not on the client, so the same client can show hours on one project and nothing on another
  (decision 2026-11-22).
- **Opting a client in (PORTAL-3, H3).** `PUT /projects/{slug}/clients/{client_id}/portal-settings` with
  `{"show_hours": bool, "show_amounts": bool}` (`show_amounts` defaults false and needs `show_hours`,
  else 422). It writes ONLY this project's setting and needs **billing (write) on this project** (a
  human manager, or a member granted billing; a global admin or an admin agent without billing cannot).
  Billing on the client's other projects is not needed (unlike a currency change). A newly attached
  project starts hidden (both false) until a manager or billing holder on that project opts in.
  Re-attaching an already-attached client changes nothing; detach then attach starts hidden again.
  Attachments that existed before this change kept what the client had set (migration `v24portalpp`
  copied it onto each; a DynamoDB attachment written earlier inherits that frozen value until its
  first opt-in). A caller without billing on this project gets the missing-project 404; an unknown,
  unattached or malformed client is `404 Client not found.`. Answers `200` with the `ProjectClientOut`
  row (portal_settings included). Every change is audited on this project (entity `client`, action
  `update`, `before`/`after` the two flags only, the verified sub); a same-value write is a no-op with
  no entry. `409` with `Retry-After` ("Client attachments changed during the update; retry.") when
  the attachment kept changing under concurrent writes; retry. The client then sees
  `GET /portal/projects/{slug}/billing` (see "The client portal").
- **Detach and attach errors.**
  - 409 "Client is still set on this project, one of its epics or one of its tasks; clear those
    first." is NOT retryable until those references are cleared.
  - 409 with `Retry-After` ("Client attachment was changed by a concurrent request; retry.") IS
    retryable, and is also possible on attach. Retry only when `Retry-After` is present: wait that
    long plus a random 0-1 s, with a capped number of attempts.
  - On DynamoDB a detach that misses its deadline is a retryable 503.
  - A DELETE that returns 404 with message `Client not found.` means one of two things, and the
    body does not say which (on purpose: no existence oracle). Either the client is not attached
    now, because an earlier attempt of yours succeeded (possibly a retry your HTTP library made
    silently; many retry DELETE/PUT on 502/503/504) or someone else detached it. Or you may not
    detach here: you lack client-manager rights or billing on `{slug}`. Under auth an unknown
    project looks the same. Confirm with `GET /projects/{slug}/clients`. If the client is absent,
    you are done. If it is still listed, re-issue the DELETE at most ONCE. A second 404 while it is
    still listed is a permission failure: stop and escalate, never loop. (`404 Project '<slug>' not
    found.` only appears in the open local mode.) Detach is deliberately not idempotent, because
    an idempotent 204 would reveal whether a client exists.
- **Which client the work is for: the override cascade (CLIENT-4).** A project, an epic and a task
  each carry an optional `client_id` override (`null` = inherit). The client a task's work is for is
  `effective_client_id = task.client_id ?? epic.client_id ?? project.client_id`, computed on every
  read and never stored, so one project PATCH re-targets every inheriting task at once.
  - **Responses.** `client_id` (the override) and `effective_client_id` are on every task response
    (list rows and detail, create, PATCH, claim, status, release, renew, commit, complete) and
    every epic response (an epic's effective client is `epic ?? project`). Projects carry
    `client_id` only, which is also their effective client. Only the effective value says who the
    work is for: never read a task's `client_id` alone.
  - **Writes.** `PATCH /projects/{slug}` (not `POST /projects`: a new project has no attachments,
    so attach first, then PATCH), `POST`/`PATCH .../epics[/{key}]` and `POST`/`PATCH
    .../tasks[/{id}]` accept `client_id`: the `public_id` of a client ATTACHED to that project
    (archived ones included), or `null` to clear. A task `client_id` change bumps `version` like
    any PATCH and honours `If-Match` (412).
  - **Who (decisions cb325a28 and 6f8752fc, 2026-11-20).** Billing on the project (role `manager`,
    or `billing: true`, with write) is needed, with no global-admin bypass, so agents, `API_KEYS`
    callers and bare global admins cannot make these writes. cb325a28 gates the EFFECT: any write
    that would change a task's effective client, which covers moving a task to another epic
    (`epic_key`) when the epics resolve to different clients, a `client_id: null` that changes
    `task ?? epic ?? project`, the project's `client_id`, and a `POST .../import` into a project
    where the project or any epic names a client (an import can move tasks; it is not checked per
    task). A JSON import whose document names a client anywhere (a non-null `client_id` on the
    project, an epic or a task) needs billing too (CLIENT-6, 403 before anything is written); a
    `client_id: null` that would clear a stored override is reported in `failed` without billing,
    see "Lossless full-fidelity JSON transport" below.
    **Tightened by decision 6f8752fc (2026-11-20):** setting ANY explicit `client_id` on a task or
    an epic (create or PATCH; any non-null value, even one equal to the inherited client or to
    the stored override, because it pins that level against a later project/epic change) needs
    billing, and so does creating a task whose effective client is not the project's own (under
    an epic that names a different client, including any client in a project that has none), so
    deleting a task and re-creating it under another client's epic is no longer a way round a
    refused move. `DELETE /tasks/{id}` itself still needs only write.
    **Tightened again by decision 90788b5e (2026-11-21):** CLEARING an explicit task or epic
    override (`client_id: null` when that task or epic has one) needs billing too, even when the
    effective client would not change, so a writer cannot remove a billing holder's deliberate pin.
    `client_id: null` on a task or epic with NO override is a no-op and needs only write.
    Needs only write: creating a task with no `client_id` (or `null`) that inherits the project's
    client (no epic, or an epic that inherits or names the project's client); `client_id: null`
    on a task or epic that has no override; moving a task between epics of the same client; a
    project PATCH that echoes its current client. Otherwise `403
    {"message":"Setting or changing which client this work is for needs billing on this project
    (role manager, or billing: true)."}` and nothing is written. Order: the project/epic/task 404,
    `If-Match` 412 and ownership 409 come first, then a malformed id (422), then this 403, then
    the attachment check (422) - so a caller without billing gets the 403 for any well-formed
    task/epic `client_id` (and, on a project PATCH, any client that differs), attached or not.
  - **Errors.** An unknown id, a client attached only to another project, a malformed or
    upper-case id, and a client that is being detached right now are all the SAME `422
    {"code":422,"status":"Unprocessable Entity","message":"Client not found."}`; nothing is written.
    It is a 422, not the 404 the routes above use, because the project, epic or task in the URL
    exists. A 404 still means the project, epic or task is missing (it is checked first, as are a
    stale `If-Match` (412) and the ownership guard (409)). The detaching case is transient: if
    `GET /projects/{slug}/clients` still lists the client, retry once after a second; if it is
    gone, it was detached. If the client stays listed and the 422 persists, a crashed detach may
    have left its mark (DynamoDB only): a billing holder re-sending the attach (`PUT
    .../clients/{client_id}`, idempotent) clears it, as does a new detach. On DynamoDB a write that keeps colliding with concurrent writes to the
    same attachment can return a retry-safe 503; on Postgres so can one that deadlocks with a
    concurrent detach. Nothing was written in either case.
  - **Detach** is refused (409 "still set") while any of the three levels names the client: clear
    the overrides first.
  - **Consistency.** A task's effective client is read-your-writes on both backends. On DynamoDB an
    epic's `effective_client_id` (from `GET`/list epics) can lag a project PATCH by a moment, like
    other DynamoDB list reads; Postgres is immediate.
  - **Change feed.** `GET .../changes` snapshots carry the OVERRIDE `client_id` only, never
    `effective_client_id`: a project or epic change does not rewrite its tasks' snapshots, so a
    delta-synced client computes the effective client from its own cache of the project, epics
    and tasks.
  - **Filter the task list by client (CLIENT-5).** `GET /projects/{slug}/tasks?client=<public_id>`
    returns only tasks whose **effective** client is that client (an inherited one counts: a task
    in an epic of client B, or in a project of client B, matches `client=B`). It combines with
    every other filter, and it is applied BEFORE `limit`/`offset`, so `X-Total-Count`, `X-Has-More`
    and the `Link` next page (its query string keeps `client=`) all describe the filtered set. Read
    permission is enough (every row already shows `effective_client_id`). An id no task resolves
    to (unknown, or attached only to another project) is `200 []`, never an error (an archived
    client still set as an override matches as usual); a value that is not a
    lower-case uuid is `422` with `errors.query.client`. There is no "no client" filter yet. Each
    returned row shows the `effective_client_id` it was selected on. On DynamoDB the filter, like
    the list itself, is eventually consistent, so a task can match its old client for a moment
    after a project or epic PATCH; Postgres sees every PATCH committed before the request. Paging caveat: one project
    or epic `client_id` change moves EVERY task that inherits it into or out of the filtered set at
    once, so a `Link` walk that spans such a change can skip or repeat many rows, not just one (the
    general "offset paging is not a snapshot" rule, at a larger scale). For an exact set, restart
    from `offset=0`, or follow `GET .../changes`.
  - The JSON export/import carries `client_id` at all three levels (CLIENT-6, see "Lossless
    full-fidelity JSON transport" below). `scripts/copy_backend.py` copies clients, attachments,
    client users and the overrides between backends, keeping each client's `public_id` (CLIENT-7,
    README → "Pluggable storage backend"). Portal settings travel with each attachment, per project
    (task 18b3aaaf): a destination attachment with no settings stored is filled in; one that
    already stores different settings, an explicit all-false opt-out included, is reported as failed
    and left unchanged.
- No client principals exist yet (ACCESS-5). `GET /projects/{slug}/clients` lists every client on
  the project and must never be opened to them.
- **What a client principal can read (ACCESS-6).** A client-role caller (`spec-clients`) is confined to the work of
  its OWN client. The server decides this from the client the caller is linked to (`client_members`). The `?client=`
  filter cannot widen it: that filter only narrows, and naming another client returns `200 []`. The confinement is
  applied in the storage layer before pagination, on both backends, so `X-Total-Count`, `X-Has-More` and `Link`
  describe only the caller's rows. It covers:
  - the task list (including `q`, `epic` and `client`), task detail, task notes, status history and relations;
  - the epic list, epic detail and epic notes.

  Only tasks and epics whose **effective** client is the caller's own are returned. Anything else answers exactly
  like an id that does not exist (`404 {"message": "Task '<ident>' not found."}`, or `Epic '<key>'`), so a client
  cannot tell another client's work from a typo. This includes `?epic=<another client's epic>`, and status history,
  which is confined by the task itself (a deleted task's kept history is never shown to a client).

  A visible task under another client's epic comes back with `epic_key: null` ("ungrouped"), on its status
  intervals too. A relation is listed only when the task at its other end is also visible. So a task overridden to
  client B disappears for A, and appears for B, from the next read on. On DynamoDB the list reads the same
  eventually consistent effective-client map as `?client=`, so it can lag a client change for a moment.

  A client never gets the staff shape. It is serialized with explicit allow-lists (ACCESS-7):
  - task list rows: `public_id`, `epic_key`, `title`, `description`, `status`, `status_entered_at`, `created_at`,
    `updated_at`, `completed_at`;
  - task detail: the same fields plus `notes`, where each note is only `body` and `created_at` (no author, no
    `visibility`);
  - epics (list and detail): `public_id`, `key`, `title`, `description`;
  - task relations: `direction`, `kind`, `task_id` (the OTHER task's `public_id`, never its key) and
    `created_at` (21c38083). Staff rows keep `task` (the other end's display id).

  Never sent to a client: `owner`, lease, `commits`, `proof_cmd`, Jira fields, `status_note`, `component`, `tags`,
  `priority`, `section`, `version` (and no `ETag` header on the client task detail), `status_seconds`, client
  fields, the task key / `display_id` and `position`, and any time or money. Key numbers and prefixes, and position
  gaps, could reveal hidden tasks or another client's epic, so a client names a task by `public_id` and lists are
  already in board order. The OpenAPI document still describes only the staff shape for these routes.

  A client names a task **only** by its canonical lowercase `public_id`: on task detail, notes, relations and
  status history, a key (even one of its own tasks) answers exactly like a key that does not exist (`404
  {"message": "Task '<ident>' not found."}`). On the task list, the `owner`, `priority` and `tag` filters are
  refused for a client with the unknown-parameter `422` (`{"errors": {"query": {"owner": ["Unknown field."]}}, ...}`),
  because each would reveal a field the client is never shown; `status`, `epic`, `q`, `client`, `limit` and
  `offset` still work.

  A client only ever sees notes written with `visibility: "client"`, on the task and epic notes reads and in the
  task detail's `notes`. The filter is applied in the storage layer on both backends. The staff note routes
  refuse a client with the missing-project 404 (every staff write gate does); a client comments only through the
  portal (`POST /portal/.../comments`, below).

  The staff routes above (`/projects/{slug}/tasks...`, `/epics...`) stay **off** the client allow-list: a client
  still gets the unknown-URL 404 on them. A client uses the portal routes under `/api/v1/portal` instead (next
  paragraph). Staff, agents and local auth-off mode are unaffected.

  **The client portal (PORTAL-2).** `/api/v1/portal` is the client surface. It admits a VERIFIED `spec-clients`
  token only. Every other caller (global admins, admin agents, managers, staff) gets the unknown-URL 404 before the
  body is parsed; no token is `401`; with no Cognito configured, every portal route is that 404. `{task}` is the
  task's `public_id`; a key never works.

  | Route | What it does |
  |---|---|
  | `GET /portal/projects` | The projects your client is attached to now, each re-checked: `[{slug, name, description}]`. `[]` when your user is not linked to a client or the client is archived. |
  | `GET /portal/projects/{slug}` | One of them: `{slug, name, description}`. |
  | `GET /portal/projects/{slug}/tasks` | Your client's tasks in board order (list-row fields above, no `notes`). Filters `status`, `epic`, `q`, `limit` (default 200, max 1000), `offset`. `owner`, `priority` and `tag` are `422 Unknown field.`; there is no `client` filter. Truncation is in the headers `X-Has-More`, `X-Total-Count` and `Link`: follow `Link` until `X-Has-More` is false. |
  | `GET /portal/projects/{slug}/epics` | `[{public_id, key, title, description}]` for the epics you can see. |
  | `GET /portal/projects/{slug}/tasks/{task}` | One task with its client-visible `notes` (`body`, `created_at`, `from_you`: true only for a comment you wrote through the portal, never who wrote any other note; PORTAL-3). |
  | `GET /portal/projects/{slug}/tasks/{task}/relations` | `[{direction, kind, task_id, title, created_at}]` (`title` is the OTHER task's), only edges whose other end you can see; edges to anything else are not listed at all. |
  | `GET /portal/projects/{slug}/tasks/{task}/status-history` | Closed status intervals, oldest first; query `start`, `end` (both with a zone), `limit`, `offset`. |
  | `POST /portal/projects/{slug}/tasks/{task}/comments` | Body `{"body": "..."}` and nothing else (any other key is `422`). `201 {body, created_at}`. |
  | `POST /portal/projects/{slug}/tasks/{task}/approvals` | Body `{"decision": "approve" \| "request_changes", "comment"?: "..."}`. `201 {id, task_id, decision, comment, created_at, from_you}`. Accepted on a task in any status the client can see; the server does not restrict sign-off by status. |
  | `GET /portal/projects/{slug}/tasks/{task}/approvals` | Sign-offs on the task made as YOUR client, newest first: `[{id, task_id, decision, comment, created_at, from_you}]`; query `limit` (default 50, max 200) and `offset`, paged with `X-Has-More`/`Link`. The first row is the latest decision. `from_you` is true for your own, false for a colleague's (never who). A task handed over from another client shows none of that client's sign-offs. Read from the sign-off store by task and client (strongly consistent), never the event feed. |
  | `GET /portal/projects/{slug}/billing` | PORTAL-3 (H3). Your client's booked hours, and the amounts if your studio shares them, per task and per epic. Query `from`, `to` (UTC dates in the years 2000-2999, `to` inclusive; default `to` today and `from` 89 days before it, i.e. 90 days; at most 366 days after the defaults are applied, else `422`). Not shared (a manager has not opted your client in on THIS project; the setting is per project): `{"hours_enabled": false, "amounts_enabled": false, "currency": null, "currency_exponent": null, "totals": null, "epics": [], "tasks": [], "from", "to"}`, identical whatever time exists and never throttled. Shared: `{hours_enabled: true, amounts_enabled, currency, currency_exponent, from, to, totals: {hours, hours_hundredths, amount_minor, fully_priced}, epics: [{epic_key, title, hours, hours_hundredths, amount_minor, fully_priced}], tasks: [{public_id, title, epic_key, hours, hours_hundredths, amount_minor, fully_priced}]}`. `hours` is a number with two decimals; `hours_hundredths` is the same value as an integer (`hours = hours_hundredths / 100`), and epic rows and `totals` carry the integer sum of the task rows' `hours_hundredths`. Read `hours_hundredths` rather than re-summing or formatting the float `hours` (kept for compatibility); `amount_minor` an integer in the currency's minor units (amount = `amount_minor / 10**currency_exponent`; negative for a credit); `fully_priced` is `false` when some of those hours had no rate your studio set (they count in `hours` but add nothing to `amount_minor`); `amount_minor` and `fully_priced` are null when only hours are shared. Only your client's closed, booked (tracked) time since each task became yours; running timers, other clients, deleted tasks, rates and per-person time never appear. Each task row is rounded once (hours to hundredths, money half-even); every epic row and the totals are the SUM OF THE ROUNDED TASK ROWS, so the page always adds up. The studio's own reports round totals from exact sums instead, so they can differ by a few minor units. `epic_key` null groups tasks in no epic you can see. Always `Cache-Control: private, no-store`. `422` "This summary is too large to build. Choose a shorter date range." when the project's time in the range exceeds the read budget; `429` when called too often (the per-person report budget). |

  Status history shows ONLY the time since the task became the client's (human decision 2a1e9051): earlier
  intervals are not listed, an interval that began earlier is shown starting at that moment, and a task whose
  hand-over moment is not recorded (data written before this change) shows no history. An empty list therefore
  means either no closed interval since the hand-over or an unknown hand-over moment; the server logs the second
  as `{"client_event":"client_history_unknown",...}`. The same moment applies everywhere else a client sees the
  task: notes written before it are not shown (nor notes stamped with another client), and `created_at`,
  `status_entered_at`, `completed_at`, `updated_at` and a relation's `created_at` are never earlier than it
  (all of them are `null` when it is unknown). Every portal list `offset` (board, status history, sign-offs) is at most 100000 (`422` beyond).
  No client view carries per-status durations (`status_seconds`). Both are human decisions of 2026-11-21, as is
  the hand-over time for data that existed before this change: the time `scripts/backfill_client_markers.py`
  runs (see `scripts/README-backfill-client-markers.md`). A comment is always
  `visibility: client`, stamped with your client; its stored author is the verified caller's username (else the
  sub), never text from the body, and `author_label` is null. A sign-off is stored with your client and the
  verified `agent_sub`, and also appears on the staff event feed as a `client_approval` event (`agent` null,
  payload `{decision, comment, client_id}`); the task's status and version do not change, and each call is a new
  record (a retry after a lost response records twice). Both writes re-check, inside the write, that the task is
  still your client's. Anything outside your scope (another client's task, a key instead of a public id, a
  project you are not attached to) answers exactly like something that does not exist: `404`. Errors: `401` no or
  bad token, `404` not found / not yours / not a client token, `422` a bad filter or body, `429` throttled,
  `503` (retry-safe; a write that kept losing to concurrent changes of the same task on DynamoDB, or a lock wait
  that timed out on Postgres). A portal route never answers `403`: every refusal is the byte-identical `404`.
  Lists page with `Link rel="next"` until `X-Has-More` is `false` (`X-Total-Count` is advisory); status history
  pages the same way (default `limit` 200).

  Local development: with auth off (the docker-compose default) every portal route is the `404`, because there
  are no client principals without Cognito. To exercise the portal locally, run the server with
  `COGNITO_ISSUER`, `COGNITO_JWKS_URI` and `COGNITO_AUDIENCE` pointed at a test issuer whose JWKS you serve, and
  mint RS256 access tokens carrying `cognito:groups: ["spec-clients"]` and a `sub` linked to a client
  (`client_members`); `tests/test_portal.py` (via `tests/test_membership_roles.py`) does exactly this with a
  generated key.

  ```bash
  # Client token (spec-clients), not an admin's:
  curl -s -H "Authorization: Bearer $CLIENT_TOKEN" $B/api/v1/portal/projects
  # -> 200 [{"slug":"lookhere","name":"...","description":"..."}]
  curl -s -X POST -H "Authorization: Bearer $CLIENT_TOKEN" -H 'Content-Type: application/json' \
    -d '{"decision":"request_changes","comment":"Logo is the old one."}' \
    $B/api/v1/portal/projects/lookhere/tasks/<task_public_id>/approvals
  # -> 201 {"id":"...","task_id":"<task_public_id>","decision":"request_changes","comment":"Logo is the old one.","created_at":"...","from_you":true}
  ```

  For whoever adds a client-reachable route: a portal route calls `scoped_reads.portal_reads(slug)` (the blueprint
  guard has already verified the client token, so there is no second verification) and the slugless project list
  calls `scoped_reads.client_projects()`, whose empty `200 []` is accepted by the unused-scope backstop only for
  endpoints in `CLIENT_PROJECT_LIST_ENDPOINTS`. The only two client writes are in `CLIENT_WRITE_ENDPOINTS` (comment
  and approval). They use the client-scoped storage writes `append_client_note` and `record_client_approval`
  (`scoped_reads.CLIENT_SCOPED_WRITES`; the sign-off read `list_client_approvals` is a scoped read), which the
  guard admits only with exactly the verified scope AND only on an endpoint in `CLIENT_WRITE_ENDPOINTS`, and which
  re-check the scope inside the write; any other storage write in a client request (`append_task_note`,
  `create_event`, ...) is refused before it commits. The general rule, for every client-reachable route:
  every client-scoped read goes through
  `app.scoped_reads.scoped_reads(slug)`, which runs the project read gate and binds the nine scoped storage reads
  (and `get_project`) to the scope it verified, plus the public-id-only and denied-filter rules and the client
  serializer choice. Two server-side backstops fail closed if a route gets this wrong. Inside a request with a
  verified client token the storage layer is deny-by-default: any of the nine reads made without exactly the scope
  the gate verified is refused with the missing-project 404 (`{"client_event":"client_unscoped_read",...}` at
  ERROR), and so is every other storage call (`client_storage_denied`) except the gate's own lookups, the project
  the gate verified and the readiness ping, each only with the caller's own arguments. A client 2xx from an endpoint other than health
  and `/openapi.json` that made no scoped read for every project its gate verified is replaced by the unknown-URL
  404 (same body and headers) and logged as `{"client_event":"client_scope_unused",...}`. Only reads in
  `scoped_reads.SCOPE_TESTED_ENDPOINTS` and writes in `scoped_reads.CLIENT_WRITE_ENDPOINTS` may join the client allow-list (a test enforces it). A client the project
  gate refuses is logged as `client_scope_denied endpoint=...` at INFO. No log line carries the sub, client or
  project.

```bash
# Client manager (global admin) creates a client:
curl -s -X POST $B/clients -H 'Content-Type: application/json' \
  -d '{"name":"Acme Ltd","currency":"GBP"}'
# -> 201 {"public_id":"<uuid>","name":"Acme Ltd","currency":"GBP","archived_at":null,...}
# Change the currency of a client attached to lookhere: admin AND billing on
# EVERY project it is attached to, else 404 {"message":"Client not found."}
curl -s -X PATCH $B/clients/<uuid> -H 'Content-Type: application/json' -d '{"currency":"EUR"}'
# Attach (admin AND billing on lookhere) -> 204; detach -> 204
curl -s -X PUT    $B/projects/lookhere/clients/<uuid>
curl -s -X DELETE $B/projects/lookhere/clients/<uuid>
# A new attachment starts hidden on this project; opt in per project (billing on lookhere only):
curl -s -X PUT $B/projects/lookhere/clients/<uuid>/portal-settings \
  -H 'Content-Type: application/json' -d '{"show_hours":true,"show_amounts":false}'
# Project list (read); rows carry this project's portal_settings only for a billing holder:
curl -s "$B/projects/lookhere/clients"
# -> [{"public_id":"<uuid>","name":"Acme Ltd","currency":"GBP",...,
#      "portal_settings":{"show_hours":false,"show_amounts":false}}]
# Anyone else on /clients*: 404 {"message":"Client not found."}
# Bill the project's work to it, one epic and one task to another attached client
# (billing on lookhere; a task change bumps version):
curl -s -X PATCH $B/projects/lookhere -H 'Content-Type: application/json' -d '{"client_id":"<uuid>"}'
curl -s -X PATCH $B/projects/lookhere/tasks/LH-7 -H 'Content-Type: application/json' \
  -H 'If-Match: "v3"' -d '{"client_id":"<other-uuid>"}'
# -> 200 {..., "version":4, "client_id":"<other-uuid>", "effective_client_id":"<other-uuid>"}
curl -s -X PATCH $B/projects/lookhere/tasks/LH-7 -H 'Content-Type: application/json' -d '{"client_id":null}'
# -> 200 {..., "client_id":null, "effective_client_id":"<uuid>"}   (inherited again)
# Unknown / unattached / malformed: 422 {"message":"Client not found."}, nothing written
```

### Rates (billing only)

Hourly rates for billing (BILLING-3; decisions H6-H8, `BOARDS_DEEPDIVE.md` §8.1). **Agents never
reach these routes**: they need billing on the URL's project, which needs the `spec-humans` marker
(7dd9ba19). This recipe is for the people and the dashboard that drive them.

- **Routes.** `GET /projects/{slug}/rates` (the project's own project, epic and task rates; query
  `scope_type` project|epic|task, `scope_id`, which needs `scope_type`, `rate_kind`, `limit` 1-1000
  default 200, `offset`), `POST /projects/{slug}/rates` 201, `GET
  /projects/{slug}/clients/{client_id}/rates` (`rate_kind`, `limit`, `offset`), and `POST
  /projects/{slug}/clients/{client_id}/rates` 201. Lists are bare arrays with `X-Has-More`,
  `X-Total-Count` and `Link`: follow `Link`. Rows are in one history order: scope type, scope id,
  kind, then `effective_from`, `created_at`, `public_id`.
- **Who.** Billing on the URL's project (a human whose membership is `manager` or `billing: true`;
  `read` groups for a GET, `write` for a POST, else 403 from the group gate). Everyone else, a bare
  `spec-admins` and every agent included, gets the missing-project 404, byte-identical. It comes
  before the body is parsed and before any rate, scope or currency is read, so no 422 (not even the
  currency one) ever answers a caller without billing. A client rate prices that client's work on
  every project it is attached to, so the client routes also need the client attached to the
  URL's project AND billing on EVERY project it is attached to. Otherwise they answer `404 Client not
  found.`, the same body as an unknown or malformed id. A client attached to no project has no rate
  route.
- **Insert-only, effective-dated, audited (H6).** There is no PATCH or DELETE. To change a rate,
  POST a new one. `effective_from` defaults to now (a rate is never retroactive). An explicit past
  value is a back-dated correction, and the audit log records it as such. Every create writes
  exactly one audit entry in the same transaction, with the verified caller's `sub` as the actor.
  Open local mode has no identity, so a create there is a 422.
- **Fields.** `rate_kind` is `tracked`, `agent` or `status:<task status>`. `amount_minor_per_hour`
  is a JSON integer from 0 to 1000000000000, in minor units (pence for GBP). A float, a string or a
  boolean is a 422. `currency` must equal the currency of the client the scope bills to (the task's
  client, else its epic's, else the project's; for a client rate, the client's own). A mismatch is
  `422 Rate currency must be the client's currency.`, and a scope with no client is `422 This scope
  has no client, so a rate on it has no currency. ...`. The currency is checked only when the rate
  is written. `effective_from` must be timezone-aware, in the years 2000-2999. An unknown key is a
  422. Set a client rate on the client route: `scope_type: client` on `POST .../rates` is a 422.
- **Errors.** 404 `Epic not found.` / `Task not found.` for an unknown or malformed scope id. 404
  `Project '<slug>' not found.` for a `project` scope whose `scope_id` is not this project's
  `public_id`. 503 when the rate was not saved (storage kept conflicting, or its audit entry was
  refused). Nothing is written then, so retry, ideally with the same key.
- **`Idempotency-Key` on both POSTs.** The key is at most 255 bytes (else 422) and is scoped to you
  and the scope. The record is written in the rate's own transaction (under the URL's project), so a
  retry after a lost response replays the original `201` instead of adding a second rate. Of two
  concurrent same-key creates, one inserts and the other replays it. **A replay omits
  `rate_kind`, `amount_minor_per_hour` and `currency`** (replay bodies never store money,
  b25d80dc). Re-read the list for them, and take only `public_id` from a POST response. The same key
  with a different body still replays the first body. Retry a client rate through the SAME project
  URL: the key is recorded under that project, so the same key on another attached project's URL
  inserts a second rate.
- **Money fields.** `rate_kind`, `amount_minor_per_hour` and `currency` are `x-money` on `RateOut`.
- **Not here.** Which rate prices a given slice of time (resolution, the most specific scope wins:
  task, then epic, then project, then client) is BILLING-5's, together with decision 3a39d3a6: a
  rate whose currency does not match the priced work's client is skipped.

```bash
# A manager of lookhere (billing) sets the project's tracked rate, 95.00 GBP/h:
curl -s -X POST $B/projects/lookhere/rates -H 'Content-Type: application/json' \
  -H 'Idempotency-Key: rate-2026-11-21-01' \
  -d '{"scope_type":"project","scope_id":"<project public_id>","rate_kind":"tracked",
       "amount_minor_per_hour":9500,"currency":"GBP"}'
# -> 201 {"public_id":"<uuid>","scope_type":"project","scope_id":"<project public_id>",
#         "rate_kind":"tracked","amount_minor_per_hour":9500,"currency":"GBP",
#         "effective_from":"...","created_by_sub":"<your sub>","created_at":"..."}
# The same request again (same key): 201 with the same public_id, no rate_kind/amount/currency.
# A task rate from 1 December, and a client-wide fallback:
curl -s -X POST $B/projects/lookhere/rates -H 'Content-Type: application/json' \
  -d '{"scope_type":"task","scope_id":"<task public_id>","rate_kind":"tracked",
       "amount_minor_per_hour":12000,"currency":"GBP","effective_from":"2026-12-01T00:00:00Z"}'
curl -s -X POST $B/projects/lookhere/clients/<client uuid>/rates -H 'Content-Type: application/json' \
  -d '{"rate_kind":"tracked","amount_minor_per_hour":8000,"currency":"GBP"}'
# History:
curl -s "$B/projects/lookhere/rates?scope_type=task&scope_id=<task public_id>"
curl -s "$B/projects/lookhere/clients/<client uuid>/rates"
# Without billing (a global admin, any agent, staff): 404 {"message":"Project 'lookhere' not found."}
```

#### Model prices (billing only; audited writes by the global price authority)

The price table agent runs are costed from (TELEM-3). It is vendor list pricing, global to the server,
not per project.

- **Key.** A price is one row per price class `<model>|<normal|fast>|<tier>|<base|long>`, the same key
  agent-run `usage` is posted under, so pricing is an exact lookup. Amounts are integer minor units of
  one `currency` (an ISO 4217 code): `per_mtok_minor` per million tokens (`input`, `output`,
  `cache_write_5m`, `cache_write_1h`, `cache_read`) and `per_request_minor` per request (`web_search`,
  `web_fetch`).
- **Insert-only, effective-dated.** There is no update or delete. A change is a new row with a later
  `effective_from`; the price in force at T is the row with the latest `effective_from <= T` (ties:
  newest `created_at`, then `public_id`). A correction is a back-dated row.
- **Read.** `GET /projects/{slug}/model-prices`, query `price_class`, `limit` 1-1000 default 200,
  `offset`. A bare array ordered by price class, then `effective_from`, `created_at`, `public_id`, with
  `X-Has-More`, `X-Total-Count` and `Link`: follow `Link`.
- **Who.** Billing on the URL's project, exactly as for rates. Everyone else (agents, staff, a bare
  `spec-admins`, API_KEYS mode, clients) gets the same missing-project 404.
- **Money fields.** The amounts and `currency` are `x-money` on `ModelPriceOut`.
- **Write over HTTP (7e71f6fa).** `POST /projects/{slug}/model-prices` with `{"prices": [<row>, ...]}`, 1-25
  rows, each `{price_class, currency, effective_from?, per_mtok_minor?, per_request_minor?}` (at least one
  amount; `effective_from` needs an offset, default now) → **201** `{"prices": [ModelPriceOut, ...]}` in input
  order. Insert-only and effective-dated exactly like the CLI.
  - **Who.** Billing on the URL's project (`write`; else the missing-project 404, byte-identical) AND a global
    admin (`spec-admins`) who is a billing grantor (`BILLING_GRANTOR_SUBS`); a billing holder without that gets
    **403** `Model prices are global: adding one needs a global admin (spec-admins) who is a billing grantor,
    with billing on this project.`, before the body is parsed. Prices are global, so one project's billing is
    never enough to change everyone's. Agents, API_KEYS mode and open local mode cannot write (the audit
    actor must be a verified user: open mode answers 422).
  - **Why a project URL for a global table.** Every money route is project-scoped (the money guard fails closed
    without a `<slug>`), and the URL's project is where the batch's audit entries and its Idempotency-Key record
    live. The prices themselves stay global: the slug scopes nothing else.
  - **All or nothing.** Every row is validated before any is written (a 422 names the row as `prices[<i>]`), and
    the rows, one `audit_log` entry per row (entity `model_price`, action `create`, actor = your `sub`) and the
    key record commit in one transaction. A 503 from a cancelled write means nothing was written, but a 5xx or
    timeout can also follow a commit that landed. So after ANY 5xx or timeout, retry with the SAME
    Idempotency-Key. Without a key, a retry may add a duplicate batch: harmless to pricing (an identical newer row
    wins the tie), but it duplicates the history and the audit entries.
  - **Idempotency-Key** (at most 255 bytes, scoped to you): a retry after a lost response replays **201** with
    the stored body, which omits `currency`, `per_mtok_minor` and `per_request_minor` (b25d80dc): re-read `GET`
    for those. The same key with a different body replays the first; it is not compared, and because the replay
    omits the amounts it LOOKS like success. Never reuse a key for a different batch; after a replay, `GET` to
    confirm the amounts.
  - **Where the audit lives.** Under the URL's project. A project holding price audit entries can be deleted only by
    the same global price authority: anyone else gets **403** `This project holds the audit log of global model price
    changes. ...` and nothing is deleted. Post prices under one dedicated, long-lived ops project so the history is in
    one place. Two rows with one `price_class` and `effective_from` in one batch are a 422.
- **CLI.** Operators can still add rows with `flask model-prices-add FILE --by NAME` (a JSON list; every row is
  validated before any is written, but rows are then written one at a time, not atomically, and NOT audited:
  after a failure, the rows echoed `added` were written, so re-run only the remainder).
- **How a run is priced.** At read time, at the run's fixed `started_at`, so a back-dated correction
  reaches existing runs; nothing is stored on the run. A class with no price (or a nonzero count its
  row does not price) is unpriced, never 0. Each currency is its own total and currencies are never
  mixed. Each currency is rounded half-even once, at the end.

```bash
curl -s "$B/projects/lookhere/model-prices?price_class=<model>%7Cnormal%7C<tier>%7Cbase"
K=$(uuidgen)   # mint ONCE; re-send the same $K on any retry
curl -s -X POST "$B/projects/lookhere/model-prices" -H "Idempotency-Key: $K" \
  -H 'Content-Type: application/json' -d '{"prices": [{"price_class": "<model>|normal|<tier>|base",
  "currency": "USD", "effective_from": "2026-12-01T00:00:00Z", "per_mtok_minor": {"input": 1500, "output": 7500}}]}'
# -> 201 {"prices": [{"public_id": "...", "price_class": "...", "currency": "USD", ...}]}
# A manager who is not a global-admin billing grantor: 403. Without billing on lookhere: 404.
```

### Authenticating to the deployed server

Locally the server runs with **auth off** — no `Authorization` header, no token, nothing to do.
Everything below matters only against a deployed server that has `COGNITO_ISSUER` set.

**Group → route mapping** (what each call needs; see the table above for the authoritative form):
`GET`/`HEAD` → read (any of `spec-readers`/`spec-writers`/`spec-admins`); task/epic/reservation/
note/commit/log/chain mutations → write (`spec-writers` or `spec-admins`); project/agent admin
(create/update a project or the agent roster) → admin (`spec-admins` only). `POST .../import`
and the dry-run `POST .../export/diff` (it writes nothing) need write, `GET .../export` needs read,
and `POST .../tasks/claim-next` needs write; an import can need more: billing when the project or an
epic names a client (403 otherwise), and for a JSON import that changes them, project admin or manager for
`sprint_policy`/`sprint_enforce_after`, project admin for any other setting, and project admin for the
project header (without it the header is a `failed` row, 207, and the rest imports); see "Migrate a SPEC.md
in and out" and "Clients and project attachments"). An agent's Cognito
user is placed in whichever group(s) match the work it does. To check what your own token can do
in one project (role, `global_admin`, `effective_permissions`), call `GET /projects/{slug}/members/me`
(read; 404 if you hold no membership) — see "Project membership roles and the billing permission".

**Mint a token by hand** — *reference only; not a fallback if the helper fails or is blocked (see below)*
(the raw flow — `USER_PASSWORD_AUTH` against the `agents` app client, no client secret involved):

```bash
aws cognito-idp initiate-auth --auth-flow USER_PASSWORD_AUTH \
  --client-id "$AGENTS_CLIENT_ID" \
  --auth-parameters USERNAME="$AGENT_USERNAME",PASSWORD="$AGENT_PASSWORD"
# Reference only: --auth-parameters puts the password in the aws CLI's argv, and the output prints the AccessToken.
# -> {"AuthenticationResult": {"AccessToken": "...", "RefreshToken": "...", "ExpiresIn": 3600, ...}}
# Keep the token out of argv: pass the header from a 0600 file (see "Capture a token into a shell variable").
curl -s -H @"$SPEC_HDR" "$B/projects/spec-server/tasks?status=todo"
```

**Use the helper** (recommended): `scripts/agent_token.py` runs the `USER_PASSWORD_AUTH` flow
against the `agents` app client (no client secret), **caches the access token in memory, and
renews it via `REFRESH_TOKEN_AUTH` shortly before expiry (or by re-authenticating on a 401)** —
so agents never juggle token lifetimes. It resolves the agent's username/password from an AWS
Secrets Manager secret (`AGENT_CREDENTIALS_SECRET_ARN` or `AGENT_CREDENTIALS_SECRET`, selecting
the user via `AGENT_USERNAME` — optional if the secret has exactly one user) or, for dev/CI,
inline env (`AGENT_USERNAME`, `AGENT_PASSWORD`, `COGNITO_CLIENT_ID`, `COGNITO_REGION`; env values
override the corresponding secret fields). It never prints or logs the password or any token.

```python
from scripts.agent_token import authorized_request, get_token

# One-liner: a self-refreshing Bearer token for a manual call.
status, body = authorized_request("GET", f"{B}/projects/spec-server/tasks?status=todo")

# Or grab the raw token to build your own request:
headers = {"Authorization": f"Bearer {get_token()}"}
```

`authorized_request` retries once on a 401 after re-authenticating, which is exactly the
token-expiry case.

**Capture a token into a shell variable** without it showing in the terminal (run from the repo root,
or with `PYTHONPATH` pointing at it, with the same env the helper documents above). `agent_token.py` run
as a script prints only its expiry, and the by-hand flow prints the whole `AccessToken`, so capture
`get_token()` by command substitution and hand curl the header on stdin (first choice, nothing on disk), or
from a 0600 file when you make several calls or need stdin for a request body:

```bash
unset ACCESS_TOKEN   # an earlier `export` survives re-assignment; start clean, and do not export it
ACCESS_TOKEN="$(python3 -c 'from scripts.agent_token import get_token; print(get_token())')" \
  || echo "token mint failed (error above): an empty token gets a 401 that looks like expiry" >&2
# One call: the header on stdin, never on disk (printf is a builtin, so no argv carries the token).
printf 'Authorization: Bearer %s\n' "$ACCESS_TOKEN" | curl -s -H @- "$B/projects/spec-server/tasks?status=todo"
# Several calls, or a body on stdin (`-d @-` also reads stdin): a 0600 file, created once and reused.
{ [ -f "${SPEC_HDR:-}" ] && [ -O "$SPEC_HDR" ] && [ ! -L "$SPEC_HDR" ]; } \
  || SPEC_HDR="$(mktemp "${XDG_RUNTIME_DIR:-/tmp}/spec-hdr.XXXXXX")"   # mktemp creates it 0600
chmod 600 "$SPEC_HDR"
printf 'Authorization: Bearer %s\n' "$ACCESS_TOKEN" >| "$SPEC_HDR"   # >| works under set -o noclobber too
unset ACCESS_TOKEN
curl -s -H @"$SPEC_HDR" "$B/projects/spec-server/tasks?status=todo"
rm -f "$SPEC_HDR"; unset SPEC_HDR   # when done; the file stays (in your per-user XDG_RUNTIME_DIR if set) until you do
```

`-H @file` (curl 7.55.0+) adds one header per line of the file, and `-H @-` reads them from stdin, so
`-H @-` cannot be combined with a request body read from stdin (`-d @-`). Never put the token on a command
line (`-H "Authorization: Bearer $TOKEN"`, `--oauth2-bearer`): argv is readable by other local users through
the process table. Under `set -x` the shell echoes the token on the assignment and `printf` lines, and
`curl -v`, `--trace` and `--trace-ascii` print the `Authorization` header: do not use them with this recipe.
Run it in bash, zsh or sh (in a shell without a `printf` builtin, such as csh, `/usr/bin/printf` would carry
the token in argv). The token expires (about an hour, `ExpiresIn` 3600) and the file does not refresh:
re-run the capture lines on a 401; they reuse the file until you remove it.

**Which identity a human operator uses for runbook probes.** Humans sign in to the dashboard with passkeys or
email OTP and have no password credential, so they cannot run the helper as themselves, and must not copy a
token out of the browser. There is no dedicated operator identity yet. Until there is, an operator whose AWS
credentials can read the `agent-credentials` secret runs the helper as an agent identity, and that has costs:
reading the secret exposes every agent's password, the `spec-admins` ones (`spec-keeper`, `aws-infra` by
default in `scripts/enrol_agents.py`) included, so least privilege here is your discipline, not a control; the
server records every request as that agent; and the server takes a resource lock's `holder` from the verified
caller, so a probe can renew or release that agent's locks; and task leases are not bound to identity at all
(`owner` is an agent slug asserted in the request body), so any caller who sends `agent: <slug>` can renew,
release or complete that agent's tasks: never send `agent` on a probe. So: keep probes
read-only where you can; use a `spec-writers` agent identity that is a member of the project and is not
running at the time, never a `spec-admins` one unless the probe needs admin; and record any write made this
way as operator-made, in a task note or `AGENT_LOG.md`.

**From the Claude Code plugin** (`plugins/spec-keeper`, CCPLUGIN-6): `speckeeper` resolves the same credentials in
the same order, plus a 0600 `~/.config/speckeeper/credentials.json`, and caches the token 0600 in
`~/.local/state/speckeeper/`. It sends a token only to an **approved API origin**: the deployed API is built in, and any other
(including the local `http://localhost:8080` stack) must be added by you to `~/.config/speckeeper/origins.json`.
It also refuses to send the password to a Cognito region or app client that came from the environment (or from a
credentials file the environment named) unless that file pins the same value, because a repository can set both the
API base and the session environment. Its `PreToolUse` credential guard, which denies a tool call naming the token
cache, the credentials file or the approved-origins file (exit 2), runs in **every** project, opted in or not
(2cf2a6f2); every other hook stays opt-in. See
`plugins/spec-keeper/README.md` → "`auth.py` and the credential guard". Its task verbs (`speckeeper claim-next`,
`renew`, `complete`, `release`, `block`, `note`, `bind`, `reserve`, `lock acquire|renew|release`; CCPLUGIN-7)
always send `agent`, send and print an `Idempotency-Key` on `claim-next` and `reserve` (exit 7 means "may have been
applied": re-send only with that key, re-read before anything else), read free text
from a file or stdin, never follow a redirect, and report a Cloudflare HTML 403 as a possible WAF block (exit 5), not
as an auth failure: see `plugins/spec-keeper/README.md` → "The `speckeeper` CLI". Its hooks bind the session or
subagent to the task by the `agent` the API call names (CCPLUGIN-8), so a spec-keeper subagent claiming on a worker's
behalf binds the worker, not itself (adopted at the worker's first appearance when it is the only waiting claim of
its type); a worker that should own a task claimed elsewhere runs `speckeeper bind <task>` first, which is always
right (`plugins/spec-keeper/README.md` → "The binder").

**If the helper fails or is blocked, STOP and report.** Do not fall back to the by-hand
`aws cognito-idp initiate-auth` flow above — that block documents what the helper does, it is not a
fallback, and it needs the `$AGENT_PASSWORD` you do not have. Do not read the credentials secret,
and do not search for token caches, `.env` files or shell profiles. A blocked credential is a signal
to escalate, never an obstacle to route around. Read-only reviewer agents never hold write
credentials at all, so being unable to post their own notes is expected: they report note bodies and
the caller posts them.

## The workflow → API mapping

| Atomic-increment step | API call |
|---|---|
| Read the backlog | `GET /projects/{slug}/tasks?status=todo` |
| **Pick exactly one task** | `POST /projects/{slug}/tasks/claim-next` |
| Claim the ONE task you were dispatched to | `POST /projects/{slug}/tasks/{id}/claim` — see "Claim a specific task by id" |
| Keep a long claim alive (heartbeat) | `POST /projects/{slug}/tasks/{id}/renew` |
| Report your run's telemetry (duration, tokens, errors) | `POST /projects/{slug}/agent-runs` (or `/agent-runs/batch`) — see "Report agent-run telemetry" |
| Read your own run back (`seq`, `status`); list or summarise runs (people only) | `GET /projects/{slug}/agent-runs/{run_id}/ack` (agents); `GET /projects/{slug}/agent-runs`, `.../{run_id}`, `.../summary` (human members) — see "Read runs and the summary (CCPLUGIN-12/13)" |
| Restate / inspect a task | `GET /projects/{slug}/tasks/{id}` (returns `ETag`) |
| Record a discovered follow-up | `POST /projects/{slug}/tasks` |
| Reserve a migration/table/queue number | `POST /projects/{slug}/reservations` |
| Take a lease on a resource the server doesn't own (deploy wave, worktree, file) | `POST /projects/{slug}/locks` |
| Attach a commit / test result | `POST /projects/{slug}/tasks/{id}/commits` |
| Block / defer / supersede / reopen | `POST /projects/{slug}/tasks/{id}/status` (task held by another owner → **409** `lease_not_held`; send `agent`; reopening a finished task → send `"reopen": true`) |
| How long has it been in each status? | `status_entered_at` / `status_seconds` on the task, or `GET /projects/{slug}/tasks/{id}/status-history` (see "Status keywords" → "Read time in status") |
| **Flip the checkbox to done** | `POST /projects/{slug}/tasks/{id}/complete` |
| Give a task back unfinished | `POST /projects/{slug}/tasks/{id}/release` (optional `If-Match`; `reset_to` not open → **422**; stale → **412**; finished task → **409** `already_complete`; task held by another owner → **409** `lease_not_held`, so send `agent`) |
| "My specs" | `GET /projects/{slug}/tasks?owner=<me>` |

`{id}` is either the human key (`RULEPERF-9c`) or the task's `public_id`.
On the routes in this table, the `public_id` may be spelled any way PostgreSQL's `uuid` type accepts,
with the same result on both backends (6c9fbe42): upper or mixed case, no hyphens, wrapped in `{...}`,
or a hyphen after any group of 4 hex digits. All of these name the same task, and responses carry the
task's stored `public_id`, which is canonical lowercase for every task the server creates or imports.
The human key is matched first and exactly. Any other `{id}` is a **404**, like an unknown id: for
example `urn:uuid:<id>`, a misplaced hyphen, surrounding whitespace, or an id containing `#` (`%23`).
A client (portal) caller is narrower: it must send the canonical lowercase form (see "Clients and
project attachments").

**Release** (`POST .../release`, body `{"reset_to": "todo"}` by default) clears the owner and lease and sets the
status you give it. `reset_to` must be an **open** status — `todo`, `in_progress`, `blocked` or `deferred`; `done`,
`superseded`, `cancelled` (or anything else) is **422** and writes nothing, on both backends (6bd5fecf). A 422 is not
retryable: change the body. Finish a task with `POST .../complete`, which records your commit and checks ownership.
An agent giving work back should use `todo`: a task released to `in_progress` has no owner and no lease, so
`claim-next` never hands it out again (on the board that state means a human is working on it). Release also
refuses a **finished** task — `done`, `superseded` or `cancelled` — with **409** `{"code":"already_complete"}` and
writes nothing, on both backends, so a superseded task can never be handed out by `claim-next` again. The checks run
in this order: body (422), permission and unknown task (403/404), `If-Match` (stale → 412), finished task (409),
then ownership (409 `lease_not_held`).
**Ownership:** a release of a task held by ANOTHER owner is refused with **409** `{"code":"lease_not_held"}` and
writes nothing, on both backends. "Held by another" = the task has an `owner`, it differs from the agent you assert,
and the task is not finished; lease liveness is not consulted (an expired lease is still held, as in `complete`). Assert
who you are with the optional body field `agent` (`{"reset_to":"todo","agent":"<your-slug>"}`); it falls back to the
verified identity, which on the deployed server is a namespaced alias and never your slug, so **always send `agent`**.
A release of your OWN claimed task without `agent` (and without `If-Match`) now 409s. An unowned task needs no
assertion. Exempt: project members with role `admin` or `manager` and global `spec-admins` callers (on the deployed
server the `spec-keeper` and `aws-infra` principals are in `spec-admins`), and the deliberate Boards take-over, a
release that sends a matching `If-Match` (stale is 412 as before), which releases whoever holds it. In `API_KEYS` mode
and the local auth-off mode nobody is exempt by role: send `agent`, or `If-Match` to take over. `on_behalf_of` is not
accepted here (422); only `/complete` has it.
**Timers:** a release that leaves `in_progress` stops every running timer on the task; a release with `reset_to: "in_progress"` by a verified human (the board take-over) starts that person's timer. Agents never start one. See "Status keywords" → Timers.
**On a 409 `already_complete` from a release,
the task was finished or superseded by someone else: stop working on it and do not re-open it** — re-opening
finished work (`POST .../status` with `"reopen": true`) is a human or spec-keeper decision, not a way to get your release through.

The "Read the backlog" and "My specs" rows above return **list** rows, which omit `notes` and
`commits` entirely (see "Filtering" → "List rows omit `notes` and `commits`"); only the "Restate /
inspect a task" row (`GET .../tasks/{id}`) returns them.

Reading the backlog to check whether something already exists (a duplicate check, "has this been
filed?")? A single `GET .../tasks` call is **not proof of absence** unless you page it to
`X-Has-More: false` first — see "Filtering" below.

## Claim exactly one task (collision-proof)

```bash
curl -s -H 'Content-Type: application/json' \
  -X POST $B/projects/corsearch/tasks/claim-next \
  -d '{"agent":"alice","priority_max":"P1","epic":"RULEPERF"}'
```
- Returns the claimed task (status now `in_progress`, `owner` = you, plus an `ETag`), or **HTTP 204**
  when nothing is claimable.
- **HTTP 503 is not "nothing claimable".** On DynamoDB, a candidate task can still be unresolved when
  its retries run out because of a transient backend cancellation (throttling or a transaction
  conflict), without having been lost to another claimer. If no task was claimed and any candidate
  ended that way, the server answers 503 instead of 204, so do not stop work on it. Retry with
  backoff, using the same `Idempotency-Key` (BOARDS-PRE-2). A task lost to another claimer still
  ends in 204, as on Postgres.
- Optional body filters: `epic`, `component`, `priority_max` (only tasks at/above this priority),
  `lease_ttl` (seconds).
- **`sprint` (SPRINT-11)** filters exactly like `epic`, with the `GET /tasks?sprint=` vocabulary: a sprint
  key (or `public_id`) or `backlog`; `active` for the project's active (or closing) sprint; `none` for tasks
  in no sprint. Nothing matching is **204**, `active` when no sprint is active is **204**, an unknown sprint
  is **404**, a malformed value **422**. The filter also applies to reclaiming expired leases. Example:
  `{"agent":"alice","sprint":"active"}`. Tasks a SPEC.md import creates are in no sprint (SPEC.md has
  no sprint syntax), or in `backlog` while the project's `effective_sprint_policy` is not `off`, so
  `sprint: "active"` answers 204 for them until each is moved into the active sprint with a PATCH of `sprint`
  ("Put a task in a sprint (SPRINT-5)"); `none` (policy `off`) or `backlog` (policy on), or no `sprint`, claims them. A zero
  `tasks_placed_in_backlog` is expected with the policy `off` (or when every open task already had an open sprint).
- **Project preference `claim_prefers_active_sprint`** (default `false`; set with `PATCH /projects/{slug}`,
  project admin): when `true` and the body sends no `sprint` (or `null`), the claim first tries the active
  sprint and, only if that finds nothing, claims as if unfiltered, so backlog and unscheduled tasks are still
  handed out. A `sprint` in the body always wins (no fallback). The other filters (`epic`, `component`,
  `priority_max`) apply to both attempts. With the preference off, claims ignore sprints entirely, as before.
  Either way each attempt is one ordinary atomic claim, so N racers still get N distinct tasks on both
  backends, and an `Idempotency-Key` replays whichever attempt won. **With the preference on, the sprint outranks
  priority**: a P3 in the active sprint is handed out before a P0 outside it, and there is no per-call opt-out (send
  an explicit `sprint`, e.g. `"none"`, to narrow instead, or ask a project admin to turn the preference off). A 204
  for `sprint: "active"` does not say whether a sprint is current: `GET .../sprints?state=active,closing&kind=iteration`
  does (`active` here means the iteration in `active` or `closing`). On DynamoDB a
  claim within about a second of a PATCH of the setting can still apply the old value.
- Ordering: priority `P0→P3` (then unprioritized), then `position`, then age (with the preference on, within each
  attempt).
- **Never** list tasks and pick one yourself — two agents would race onto the same task. `claim-next`
  uses `FOR UPDATE SKIP LOCKED`, so N simultaneous callers get N distinct tasks.
- Expect to hold this task for more than about `LEASE_DEFAULT_TTL / 3`? See "Keep a claimed
  task's lease alive (heartbeat)" below — beat the heartbeat or `claim-next` will hand the same
  task to another agent once your lease expires. Your heartbeat survives concurrent writes to the
  task on both backends: a PATCH or status write racing it cannot put the old expiry back.
- A claim by a verified human (`spec-humans`) starts that person's timer; an agent's claim starts none. See "Status keywords" → Timers.

### Claim a specific task by id (dispatched work, 9e44bf07)

When a dispatcher hands you ONE task, claim that task, not "the next one": `claim-next` with filters
can hand you a different task.

```bash
curl -s -H 'Content-Type: application/json' -H 'If-Match: "v1"' \
  -X POST $B/projects/corsearch/tasks/9e44bf07-a148-471c-a025-fcdedbc6bd86/claim \
  -d '{"agent":"alice","lease_ttl":1800}'
```
- `{id}` is the task's key or full `public_id`. Body: `agent` (required, your slug, stored as
  `owner`, the same field and trust as `claim-next`'s) and optional `lease_ttl` seconds (default
  `LEASE_DEFAULT_TTL`, clamped to `LEASE_MAX_TTL` like `/renew`). `If-Match` is optional.
- **Same atomicity and claimability as `claim-next`**, on both backends: it succeeds only if the task is
  `todo` and unowned (or already owned by you), or `in_progress` with an **expired** lease. An expired lease is
  stealable by anyone, exactly as `claim-next` reclaims it. N agents claiming one id at once get one 200
  and N-1 409 `task_held`.
- **200** returns the task (`in_progress`, `owner` = you, a fresh `lease_expires_at`, `version` +1) with
  its new `ETag`. The lease is the same as a `claim-next` lease: renew it, complete it the same way.
- **409 `{"code":"task_held"}`**: someone else holds it. That means a live lease, a `todo` task owned by
  someone else, or a task claimed by `PATCH owner` with no lease (never reclaimed automatically). You
  also get it if you already hold the task yourself: a retry of a claim that landed answers this, naming
  you: the body's `owner` is the holder's slug, so `owner` equal to your own `agent` means your earlier
  claim landed and the task is yours. `owner: null` means the task kept changing while you claimed it:
  re-read it and claim again. Otherwise do not work the task. No `Retry-After`.
- **409 `{"code":"not_claimable"}`**: the status is not `todo` (`blocked`, `deferred`, `done`,
  `superseded`, `cancelled`, or `in_progress` with no owner). It stays unclaimable until someone
  changes its status.
- **412**: the `If-Match` you sent is stale. Checked before anything else. Re-read the task.
- **404**: unknown task, or a task in another project. **422**: missing or invalid `agent`, or
  `lease_ttl` < 1. **503** (DynamoDB only): transient backend cancellations, nothing written, retry.
- `Idempotency-Key` is accepted and silently ignored (no error, no replay). Nothing is written on any
  non-200.
- **Older server** (404 on this route, which is also the answer for a missing task, so check that
  `GET .../tasks/{id}` returns 200 first): fall back to `PATCH /tasks/{id}` with `owner`,
  `status: "in_progress"` and `If-Match`. That leaves **no lease**: it cannot be renewed or reclaimed,
  and `complete` needs `on_behalf_of` when someone other than the owner completes it.

## Keep a claimed task's lease alive (heartbeat)

A task claimed via `claim-next` carries a lease that expires after `LEASE_DEFAULT_TTL` (1800s /
30 min). Once it expires, `claim-next` treats the task as reclaimable and can hand it to a
**different** agent while you are still working it — two agents then duplicate the same work
(a real incident pattern, not a hypothetical). **The rule:** if you expect to work a claimed task
for longer than about `LEASE_DEFAULT_TTL / 3` (10 minutes at the default), beat the heartbeat
every `LEASE_DEFAULT_TTL / 3` — two missed beats before you lose it, the same convention used by
the advisory resource-lease renew described in the "Distinct from" bullet below.

```bash
curl -s -H 'Content-Type: application/json' \
  -X POST $B/projects/corsearch/tasks/RULEPERF-9c/renew \
  -d '{"agent":"alice","lease_ttl":1800}'
```
- Body: `agent` (your slug; must match the task's stored `owner`) — omit it only when the server
  can infer your identity from a verified token. `lease_ttl` is optional seconds, defaults to
  `LEASE_DEFAULT_TTL`, and must be positive.
- **200** returns the task (same shape as any other task response) with an extended
  `lease_expires_at` — this is SERVER-authoritative; re-read `lease_expires_at` from every renew
  response and never compute it locally.
- **409** `{"code":"lease_not_held"}` — you are not the task's `owner`, the task is already finished
  (`done`/`cancelled`/`superseded`), it has no active lease, or the lease had **already expired**. A
  renew never revives an expired lease, because the task may already have been legitimately
  reclaimed. On a 409, STOP working the task and re-claim it via `claim-next` — do not assume you
  still hold it. The `message` tells you which of those four it was, so you can tell "re-claim it"
  from "stop, it was never/no longer yours". There is no `Retry-After`: retrying cannot succeed.
- A 5xx or a timeout on a beat is NOT "you lost the lease" — only the 409 is. Retry the beat.
- `blocked` and `deferred` tasks ARE still renewable: parking a task does not release it.
- **404** unknown task. **422** when `agent` is omitted and the server has no verified identity
  for you.
- **Does NOT bump `version`** and does not change the task's `ETag`/`updated_at` — deliberate, so
  a heartbeat never invalidates a cached ETag. Don't send `If-Match` on a renew (it is not
  honoured) and don't expect `version` to move.
- **A write racing your heartbeat never undoes it** (39d1ef7d), on either backend. A `PATCH` or
  `POST .../status` that read the task before your beat landed keeps your renewed
  `lease_expires_at`. (A `POST .../release` still ends the lease, as it always does.) Postgres waits
  on the row lock. DynamoDB detects the race, re-reads, and applies the write again. Because the
  heartbeat bumps no `version`, that write still succeeds even if it sent `If-Match` from before the
  beat; it gets 412 only when the `version` really moved (e0d057e8: 412 always means your `If-Match` is
  stale). On DynamoDB, a write that keeps losing this race can return **503** after its retries, as can a
  write the backend rejects outright (e.g. an item-size limit; a re-send can fail the same way, so bound your
  retries, e.g. 3 with backoff, then stop and report). In that case nothing was written: re-send a `PATCH` or
  `POST .../status` as is. For a `POST .../release`: if it sent `If-Match`, re-send with the SAME `If-Match`; if
  it sent none, re-read and re-send only if the fresh read still shows YOU as `owner`, with `agent` and the
  `If-Match` from that read (see "Optimistic locking"; admins/managers and `spec-admins` are exempt from the
  ownership guard, so for them that re-read is the ONLY protection against releasing another agent's fresh claim). (Before
  this fix, DynamoDB could put the old expiry back, and `claim-next` would then hand your task to a
  second agent although you had renewed.)
- Only tasks claimed via `claim-next` or `POST /tasks/{id}/claim` have a lease. A task "claimed" by
  `PATCH /tasks/{id} {"owner": ...}` has no lease — it cannot be renewed (409) and is also never
  reclaimed, so it needs no heartbeat.
- Distinct from the advisory **resource**-lease renew (`POST .../locks/{resource}/renew`), which
  extends your hold on a *named resource outside the server* (a deploy wave, a git worktree, a
  file path), not a task: its conflict code is `lock_not_held` and it requires a `fence`; this
  task heartbeat's conflict code is `lease_not_held` and takes no `fence`.
- Shares its `lease_not_held` code and the same ownership model — the task's stored `owner`
  string checked against an asserted agent slug, not a verified identity — with the `complete`
  guard below (`POST .../complete`). They diverge on ONE point: renew additionally requires the
  lease to be **live** (an expired lease is never revived, above); `complete` does **not** consult
  lease liveness at all — an owner can complete its own task even after the lease has expired. See
  "Complete a task" below.

### Report agent-run telemetry (agent-run v1)

`POST /projects/{slug}/agent-runs` records one run's duration, token usage and errors; it is
separate from the task lease above (it does not renew anything). Contract: `agent-run/1`. The write
routes are below; the read routes (list, detail, ack, summary) are under "Read runs and the summary
(CCPLUGIN-12/13)" at the end of this section.

*Producer: the spec-keeper Claude Code plugin (CCPLUGIN-9).* In a project that opts in with
`.claude/speckeeper.json`, the plugin's hooks (task events, `Stop`, `SubagentStop`, `SessionEnd`) build these
bodies and queue them for its detached sender, which posts them to `/agent-runs/batch`; an agent need not call this
route itself. Its `seq` is `2 x (bytes of the run's transcript consumed + human prompts + events its binding ever had +
spool drops) + 1` when the body is terminal, so it only grows and a re-fired hook resends an equal `seq` (a no-op). A
subagent's runs end at its `SubagentStop`, one segment per stop (a child run is one per parent binding and segment, so a
resumed subagent's later work is a new child run, and a missed `SubagentStart` loses nothing). A killed or interrupted
subagent's run is attributed only to the parent tasks active up to 30 minutes past its last activity, and stays
`running` until its parent task closes or the session ends (or, for a killed session, until the server reaper closes
it). A run is posted terminal
only once its transcript was read to the end, and `SessionEnd` posts runs still open as `aborted`. Details: `plugins/spec-keeper/README.md` → "The plugin skeleton" → "H-6".

**Who may call.** Agents only. A `spec-humans` caller gets **403**, a client token gets **404**, shared
`API_KEYS` mode gets **403** (no per-principal identity to own a run), and auth-open local mode stores
the owner `local`. The run's owner is the verified token's `sub`, never a body field; another
principal's `run_id` is a 404. The gate and the size cap run before the body is parsed, so a caller
who may not write learns nothing from a 422.

*The agent marker (9e76b046).* An agent is a verified writer that is neither `spec-humans` nor
`spec-clients`, and it should carry the positive marker group `spec-agents` (`AUTH_GROUP_AGENT`), which
grants no permission. The switch `AUTH_REQUIRE_AGENT_GROUP` (default off) decides what happens to a
writer without the marker:

- **Off (rollout default):** it still writes telemetry, as under the earlier negative rule, and the
  server logs a WARNING line `{"agent_marker": "fallback", "group", "project", "sub_prefix"}` (the first
  8 characters of its `sub`) each time. Those lines are how an operator finds unmarked identities.
- **On:** it gets **403** `This token does not carry the agent marker group. If you are an agent, re-authenticate: a new token carries your current groups.` Groups are read from the access token, so a token minted before you were added to `spec-agents` lacks it until it is renewed (access tokens last 1 h): mint a fresh one and retry. A human caller's 403 keeps its own text, `Only agents write agent-run telemetry.`

A `spec-humans` caller is 403 whether or not it also carries the marker. If `AUTH_GROUP_AGENT` is
misconfigured to name a permission group, `AUTH_GROUP_HUMAN` or `AUTH_GROUP_CLIENT`, the server refuses
to boot, and if that happens after boot every caller gets 403. Rollout steps: `infra/README.md` →
"Plan / apply" → "Agent marker rollout (9e76b046)".

```bash
curl -s -X POST "$B/projects/$SLUG/agent-runs" -H "Authorization: Bearer $TOKEN" \
  -H 'Content-Type: application/json' -d '{
  "contract": "agent-run/1",
  "run_id": "<uuid5 of session|context|task|n, canonical lowercase>",
  "seq": 3,
  "status": "running",
  "started_at": "2026-11-21T10:00:00Z",
  "task_id": "<full task public_id, or null>",
  "usage": {"<model>|normal|<tier>|base": {"input": 1200, "output": 340, "cache_read": 5000}}
}'
# -> 201 {"run_id": "...", "seq": 3, "status": "running", "applied": true, "prompt_stored": false}
```

- **`run_id`** is a canonical lowercase UUID, deterministic per (session, context, task, ordinal `n`):
  uuid5 of `<session_id>|<context_id>|<task_public_id>|<n>`. That is what makes a restarted sender
  idempotent. `task_id` must be the FULL public id (an 8-character prefix is a 422) or null.
- **`usage`** is keyed by price class `<model>|<normal|fast>|<tier>|<base|long>`.
- **Cumulative SET, with `seq`.** Every post carries the run's totals so far plus a monotonic integer
  `seq`; an applied post REPLACES the mutable fields, never adds, so a retry cannot double-count.
  - Higher `seq`: **201** (run created) or **200**, `applied: true`.
  - Equal or lower `seq`: **200**, `applied: false`, with the **stored** `seq` and `status`. A safe retry.
  - `completed`, `released` and `aborted` are terminal and freeze the run. A terminal post must carry
    `ended_at` (else 422). A HIGHER `seq` after a terminal post is **409** `code=run_frozen`: permanent,
    drop it (a duplicate of the final post is the 200 above, not a 409).
- **The reaper.** An open (`running`/`blocked`) run with no post for 12 h is closed as `aborted` with
  `source=reaped` by the operator command `flask reap-agent-runs [SLUG] [--ttl-hours 12] [--limit 500]`.
  It is a soft freeze: a later higher-`seq` post from the run's owner reopens it. It is not a 409.
- **Runs are deleted with their project, on both backends** (45429d8a). A post or batch against a deleted or
  being-deleted project is **404** `Project '<slug>' not found.`: do not retry, the project is gone. A batch that was
  already running when the DELETE began returns per-run `404 not_found` for its later runs instead; drop those too.
  A re-created slug starts with no runs, and a post made with a request that began before the delete never lands in
  the re-created project.
- **Fixed at the first write** (a later value is ignored, never an error): `task_id`, `parent_run_id`,
  `chain_run_id`, `chain_step`, `session_ref`, `started_at`, and the prompt hash/length/redactions.
  Timestamps and durations are clamped server-side (at most 120 s in the future; at most 72 h per run).
- **An unknown task, or one in another project, is accepted**: the run is stored as non-billable and
  the response never says so (the producer's spool still drains).
- **Limits.** One post is at most **64 KiB** (else 413). Unknown keys are a **422** at every level, and so is
  any timestamp outside the years 2000-2100.
- **`POST /projects/{slug}/agent-runs/batch`** takes `{"runs": [ ... ]}`: 1 to 25 runs, at most
  256 KiB (422 for an empty or over-long list, 413 for the body). The 200 response is
  `{"results": [ ... ]}`, one outcome per run in order: `index`, `run_id`, `status_code` (what that run
  would have got alone) and either the single-post body or `code`/`message`/`errors` (`not_found`,
  `run_frozen`, `invalid`, `too_large`, `backend_unavailable`, `not_attempted`, `deadline`, or `internal`
  for an unexpected error in that one run, which never stops the others).
  - The batch **stops at the first storage fault**, or after **10 s**. The faulted run gets 503
    `backend_unavailable`; every run after it gets 503 `not_attempted` (or `deadline`). All are
    retryable. If the FIRST run faulted, the whole response is 503 with `Retry-After: 5`.
- **`prompt.body_gz_b64`** is validated (base64url, at most 24,576 characters) then discarded
  undecoded: `prompt_stored` is always `false` until CCPLUGIN-11. Send `sha256`/`length`/`redactions`.
- **The response never carries tokens or money**: `{run_id, seq, status, applied, prompt_stored}`.
  `Idempotency-Key` is ignored (the `seq` rule is the idempotency); no event is emitted.
- **What a sender does with each answer (spool table):**

  | Answer | Action |
  |---|---|
  | 200 or 201 (whatever `applied` says) | Success: drain it from the spool. |
  | Network failure, 429, 5xx, or a per-run 503 | Retry with jittered backoff. |
  | 404, 409, 413, 422, per-run 500 `internal` | Permanent: drop it and log locally. A 409 `run_frozen` for an open entry is a counted drop (a producer bug); for a terminal entry the run is already closed, so the plugin drains it without counting a drop. |
  | 401 or 403 on the whole request | Stop sending and keep the spool: the token expired (re-mint it) or the agent lost `write` on the project. |

  The spec-keeper Claude Code plugin's sender implements this table (`plugins/spec-keeper/lib/speckeeper/spool.py`); a 401/403 pauses that project's sending for 10 minutes and keeps the spool, it retries a whole-request 404 slowly instead of dropping it, because a deleted project and a server without the route look the same, and a whole-request 413 is split and resent when it covers several runs, or retried slowly when it covers one, because only an edge in front of the server can refuse a run the plugin accepted (at most 64 KiB).

#### Read runs and the summary (CCPLUGIN-12/13)

Four read routes. The list, detail and summary are for **people**, not agents. An agent reads only its
own run's `seq` and `status`, through `ack`.
People can also read them in the dashboard at `/projects/<slug>/agent-runs` ("Agent runs" on the
project page), which shows the summary totals (grouped by agent) and pages the list.

```bash
# list, newest first (started_at, then run_id, both descending)
curl -s -D- "$B/projects/$SLUG/agent-runs?model=<model>&from=2026-11-01T00:00:00Z&to=2026-12-01T00:00:00Z&limit=50" \
  -H "Authorization: Bearer $TOKEN"
# one run, with events and producer
curl -s "$B/projects/$SLUG/agent-runs/<run_id>" -H "Authorization: Bearer $TOKEN"
# an agent's read-back of its OWN run
curl -s "$B/projects/$SLUG/agent-runs/<run_id>/ack" -H "Authorization: Bearer $TOKEN"
# -> 200 {"run_id": "...", "seq": 3, "status": "running"}
# summary
curl -s "$B/projects/$SLUG/agent-runs/summary?group_by=epic&from=2026-11-01T00:00:00Z&to=2026-12-01T00:00:00Z" \
  -H "Authorization: Bearer $TOKEN"
```

- **`GET /projects/{slug}/agent-runs`** returns a bare JSON array of runs. Filters:
  - `task`: the full task public_id (an 8-character prefix is a 422).
  - `epic`: the epic the run's task is in NOW, not when the run was written.
  - `agent`: the run's `agent_label`.
  - `model`: a model id; matches runs that used it in any price class.
  - `from` and `to`: on `started_at`, half-open `[from, to)`, ISO 8601 with an offset.
  - `limit` 1-200 (default 50) and `offset` 0-5,000 (default 0).
- **Paging.** The response carries `X-Has-More` and, when more exist, a `Link` header (`rel="next"`)
  that keeps your filters. Follow `Link` until `X-Has-More` is `false`. Never compute the next offset
  as `offset + limit`.
  - **Only the newest 5,000 runs of a query can be paged.** A page reads every run before it, so a walk
    past 5,000 runs (or a selective `agent`/`model`/`epic` filter that has to skip that many) ends in
    422 `too_many_runs`. Narrow `to` (or `from`) and page again.
  - **De-duplicate by `run_id`.** Paging is by offset over a newest-first list that keeps growing: a
    run posted between two pages, or a late post with an older `started_at` (producers spool, and
    `started_at` may be up to 72 hours back), shifts later pages, so a row can repeat or, under a late
    post, be skipped. For a stable read, fix `to` more than 72 hours in the past (a late post can
    carry a `started_at` up to 72 hours back).
- **`GET /projects/{slug}/agent-runs/{run_id}`** is the same run view plus `events` and `producer`. A
  missing run, a malformed id and a run in another project are all 404 `Agent run not found.`
- **`GET /projects/{slug}/agent-runs/{run_id}/ack`** is for agents only (the writer gate: a human gets
  403, a client 404). It returns `{run_id, seq, status}` as stored, for the caller's OWN run. Another
  principal's run gets the same 404 as a missing run.
- **`GET /projects/{slug}/agent-runs/summary?group_by=task|epic|agent|model|day`** aggregates the runs
  that started in `[from, to)`. `group_by` is required; `day` is the UTC date of `started_at`. The body
  is `{group_by, from, to, runs_read, rows, totals}`. Each row has `key`, `runs`, `wall_seconds`,
  `active_seconds`, `human_prompts`, `marked_corrections`, `interrupts`, `tool_denials`, `errors`
  (`tool_errors` summed over tools, `api_errors`, `refusals`, `test_failures`, `hook_errors`,
  `spool_dropped`) and `models`. With billing it also has `human_wait_seconds`, `tokens` (summed counts
  per model; a count that is zero is left out) and `cost`.
  - A null `key` is the unattributed row: no task, no epic, no `agent_label`, or no usage. `totals` has
    no `key`.
  - `human_prompts` counts DISTINCT prompt ids per row, so parallel runs sharing one prompt count it
    once. `marked_corrections` counts the distinct prompts marked with `/spec-keeper:correction`.
  - With `group_by=model` a run counts in each model it used, so those rows do not add up to `totals`.
    Every other grouping partitions the runs, and its rows do.
  - `runs_read` is how many runs were read for the answer.
  - **Filters (ff17a4e8).** The summary takes the list's `task`, `epic`, `agent` and `model` filters, with
    the same names, validation (a bad value is 422) and meaning, so its rows and `totals` follow the list's
    filter: `?group_by=day&task=<public_id>` is one task's totals. A filter chooses runs, and a chosen run
    counts whole: with `model=X`, a run that also used model Y still adds its Y tokens and cost, and with
    `group_by=model` it still has a Y row. An unknown `epic` gives an empty summary. Only `from`/`to` and
    `task` narrow the 5,000-run bound. `agent`, `model` and `epic` are applied after the read, so a range
    over 5,000 runs is still 422 `too_many_runs` however few runs match (except an unknown `epic`,
    which is an empty summary before any run is counted), and `runs_read` counts the runs
    read before those three filters (the matching count is `totals.runs`).
- **Who can read (H-P3).** Human project members only. The gate is `helpers.require_run_reader`.
  - An agent, or shared `API_KEYS` mode, gets **403** with a fixed message:
    `Agent-run reads are for people on the project. An agent reads its own run with GET .../agent-runs/{run_id}/ack.`
  - A client token gets the unknown-URL 404. A non-member gets the missing-project 404.
- **Money keys need billing on the project.** Without it these keys are ABSENT, not null:
  - on a run: `agent_sub`, `human_wait_seconds`, `usage`, `producer_cost`, `prompt`, `cost`;
  - on a summary row and `totals`: `human_wait_seconds`, `tokens`, `cost`.

  They are published in the OpenAPI document as `x-money: true`. A run still carries its durations,
  counts, `models`, `human` (prompt count, `marked_corrections`, interrupts, tool denials) and
  `errors`. Prompt ids and prompt text are never returned; text storage is CCPLUGIN-11.
- **Cost** is `{costs: {<currency>: <integer minor units>}, unpriced: [<price class>, ...]}`. Each run is
  priced at its own `started_at` from the model price table. A class with no price in force is listed
  in `unpriced`, never counted as 0, and currencies never mix. Cost is computed only for billing
  readers, from one read of the price table per request. Sums are exact and rounded half-even ONCE per
  row, so a row's cost is not the sum of rounded run costs.
- **Errors.**
  - **422** `code=too_many_runs`: the request would read over 5,000 runs, or a summary body would pass
    the response cap. It is never a partial result. Narrow `from`/`to` (or add `task`).
  - **503** with `Retry-After: 5`: the backend was throttled or unavailable, or the read used up its
    10-second budget. Retry after the delay; nothing was changed.
  - **422** on a bad query, for example a `from` without a UTC offset, `from >= to`, an unknown
    `group_by`, or `limit` outside 1-200.
  - **404** `Agent run not found.` on the detail and ack routes.
- **Eventual consistency.** On DynamoDB a run posted a moment ago may not be listed or counted yet.
- **Wait time is billing-only, but not secret from staff.** `human_wait_seconds` is hidden without
  billing, yet `wall_seconds - active_seconds` (and the `blocked`/`unblocked` event times on the
  detail view) give staff an upper bound on it. The marking hides the exact figure only.

## Complete a task (definition-of-done)

```bash
curl -s -H 'Content-Type: application/json' \
  -X POST $B/projects/corsearch/tasks/RULEPERF-9c/complete \
  -d '{"agent":"alice","commit_sha":"6d0c3ab","repo":"zeal-backend","test_summary":"5/5 jest","proof_cmd":"pytest -k sampler"}'
```
Sets `status=done`, stamps `completed_at`, closes the lease, clears `owner`, and records the
commit — but only through a single guarded write: **a task with an owner can only be completed by
that owner.** This closes a real race: agent A claims a task, its lease lapses, agent B
legitimately re-claims it via `claim-next`, and A's late `complete` would otherwise silently
overwrite B's in-progress work and attribute A's commit to it. Now that 409s instead.

- Body adds two optional fields to `commit_sha`/`repo`/`test_summary`/`proof_cmd`:
  - `agent` — the agent asserted to own the task, CHECKED against the task's stored `owner`.
    Falls back to the verified caller identity (`username`, then `sub`) when omitted. **On the
    deployed server you must send this**: an enrolled agent's Cognito `username` is a
    project-namespaced alias (`<agent>.<project>.<hash>@agents.spec-server.internal`), so the
    fallback essentially never equals an agent slug — omitting `agent` there means "asserts
    nothing," which 409s any owned task.
  - `on_behalf_of` — the deliberate, AUDITED marker for completing ANOTHER agent's claimed work
    (the documented spec-keeper-completes-for-implementer flow). It must MATCH the task's stored
    `owner` — a mismatch 409s the same way `agent` would — so you cannot clobber a claim you
    haven't read, and it is recorded in the `completed` event payload. It needs only the `write`
    permission (not `admin`). `agent` and `on_behalf_of` are **mutually exclusive** — sending both
    is **422**.
- Both `agent` and `on_behalf_of` share the same agent-slug validation as `claim-next`'s `agent`,
  `TaskPatch.owner`, `TaskQuery.owner`, and `renew`'s `agent` — 1-200 characters, at most 512 UTF-8
  bytes, no embedded NUL or lone surrogates — so an out-of-bounds value is **422**. One behaviour
  change worth knowing: `{"agent": ""}` (empty string) is now a **422** instead of being silently
  treated as "no assertion sent"; `null`/omitted is unchanged and still means no assertion. These
  rules bound the REQUEST BODY only — the identity fallback above is not subject to them (it is a
  signature-verified Cognito claim, not caller-chosen text).
- **409** `{"code":"lease_not_held"}` — the task is owned by someone other than the asserted agent,
  or the request asserted no agent at all while the task has an owner. Not retryable: re-claim it
  with `claim-next`, or complete it deliberately with `on_behalf_of` naming the current owner. The
  `message` tells you which of the three it was (no agent asserted / owner mismatch / the claim
  changed under you mid-request).
- **409** `{"code":"already_complete"}` — the task is already `done` (or `superseded`/
  `cancelled`). If this is a retry of your own completion, treat the 409 as success: the task is
  done and its commit is already recorded. `complete` has no `Idempotency-Key` support, so a
  genuine retry after a network blip surfaces this 409 rather than replaying a cached response.
- **412** is unchanged and means ONLY an `If-Match` version mismatch (send `If-Match: "v<version>"`
  to make the call conflict-safe). It is unrelated to the two 409s above and is checked first on
  both backends, including when two requests race (BOARDS-PRE-7): a complete that sent `If-Match`
  and lost to a concurrent write (another complete, a PATCH, or a release + re-claim) gets 412,
  never 409. So a retried completion that re-sends the same `If-Match` gets **412**, not the 409
  above: re-read with `GET /tasks/{id}` (list rows omit `commits`), and if it is `done` with your
  commit recorded, your first attempt landed.
- **Without `If-Match`, a race you did not cause never surfaces as 412** (adde6a5b), on either
  backend. A complete racing an unrelated write (a PATCH, a status write, a heartbeat, a Jira
  write-back) returns 200: Postgres waits on the row lock, DynamoDB re-reads and retries. A transient
  backend conflict (throttling, a transaction conflict) is retried the same way, **with or without**
  `If-Match`; only a stale `If-Match` is 412. The 409s above are still decided from the fresh state.
- **503** (DynamoDB only): the completion kept losing such races, or the backend rejected it, and
  nothing was written (no status change, no commit, no event). It is safe to re-send the same
  request. As with any 5xx or timeout, if the re-send returns 409 `already_complete`, an earlier
  attempt landed: re-read the task and check your commit is recorded. Its retries can leave gaps in
  the change `seq`; follow the cursor, never `seq + 1`.
- **Lease liveness is NOT part of the guard.** An owner can complete its own task even after its
  lease has expired; a stranger cannot complete it even while the lease is dead. This is
  deliberate — guarding on liveness would reopen the same race one lease-expiry later, once the
  *second* owner's lease also lapses.
- A task with **no owner** (never claimed) completes with no assertion needed — the common
  create-then-complete and unclaimed-task flows are unchanged.
- A task assigned via `PATCH {"owner": ...}` has an owner but no lease (see "Keep a claimed task's
  lease alive" above) — it now also requires the `agent`/`on_behalf_of` assertion to be completed.
- **This is an integrity aid against ACCIDENTAL stale completion, not an enforcement boundary**:
  `POST .../release`, `POST .../status` and `PATCH` now carry the same owner-slug guard (409
  `lease_not_held`, `agent` in the body), but a determined caller can still assert another's slug, or take a
  task over with a release sending `If-Match`, and complete it — `owner` is an unauthenticated agent slug,
  not a verified principal. `DELETE .../tasks/{id}`, adding a `supersedes` relation (which flips the
  destination to superseded and clears its owner), and import are NOT owner-guarded.
- A **`done` task can no longer be "completed" again to record a commit**: the `complete` guard's
  terminal-status term (`status NOT IN {done, superseded, cancelled}`) rejects it regardless of
  `owner`, so a subsequent `complete` 409s `already_complete` and records nothing. Use `complete`
  directly the first time, or re-open the task via `POST .../status` (with `"reopen": true`) before completing it again.

## Reserve a number (collision-proof)

```bash
curl -s -H 'Content-Type: application/json' \
  -X POST $B/projects/corsearch/reservations \
  -d '{"namespace":"migration","reserved_by":"alice","note":"add rule_previews index"}'
# -> {"namespace":"migration","value":24,"reserved_by":"alice",...}
```
Each call to the same `namespace` returns the next distinct value — **no two agents ever get the
same number**, even under concurrency. Use the returned `value` to name your resource (e.g.
`migration 024`). Namespaces are independent (`migration`, `table`, `queue`, …).

**Namespace rules.** `namespace` must be 1-64 characters, the first character alphanumeric, the
remainder drawn from `[A-Za-z0-9._:/-]` (the pattern is anchored `\A...\Z`, so e.g. a trailing
newline is rejected) — a bad namespace is a **422**. `:` and `/` are admitted in the remainder
because a live consumer shapes namespaces like `lock:<repo-relative-path>` (e.g.
`lock:pcb-ecp5-fx3-board/gen/gen_mic.py`); the first character must still be alphanumeric (`:foo`
and `/foo` are still **422**), `#` and any whitespace/control character are still rejected, and the
1-64 cap did **not** move — a path-shaped namespace longer than 64 characters still won't fit, and
that's intended: the cap is not a mechanism that convention should rely on. **Do not truncate a
long path to make it fit.** Truncation is the one failure mode here that is completely silent: two
paths sharing a 64-character prefix collapse onto the SAME namespace, `reserve_number` never errors
on a shared namespace, and the two callers then quietly share one "mutex" with no signal at all.
**This is also not an endorsement of using a namespace as a file mutex** — `reserve_number` is a
ticket dispenser, not a mutex: it has no TTL, no release, and confers no exclusivity over the thing
you name. If your path does not fit, that is the signal to take a resource lease
(`POST /projects/{slug}/locks`, see "Take a resource lease" below) instead — which is what you
wanted in the first place.

Two names are **reserved** and always **422**: `lock-fence` and `changelog`. They back the server's
own internal counters — the resource-lease fencing token and the change-log sequence — which share
the SAME `counters` keyspace as your reservations; reserving against either would let a caller move
the lock fence or the change-log cursor by however many values the call burns. This is enforced by
the `ReservationIn` Marshmallow schema, so it also shows up in `/openapi.json`.

**Seed a namespace over pre-existing numbering** with `initial_value` — the highest number
ALREADY in use outside the server. The first reservation on that namespace then returns
`initial_value + 1`, not 1. This is for exactly the case where a dispenser is introduced AFTER
numbers already exist by hand: four parallel agents on a sibling project once independently minted
`MOBILE-21`/`23`/`24` on the same day because no dispenser existed for task keys yet; the fix was a
`task-key-MOBILE` namespace, but a fresh counter starting at 1 would have collided head-on with the
hand-minted `MOBILE-1..28` — so instead of burning 28 throwaway reservations in a loop just to catch
up, seed it once:

```bash
curl -s -H 'Content-Type: application/json' \
  -X POST $B/projects/mobile-app/reservations \
  -d '{"namespace":"task-key-MOBILE","initial_value":28,"reserved_by":"spec-keeper"}'
# -> {"namespace":"task-key-MOBILE","value":29,"reserved_by":"spec-keeper",...}
```

`initial_value` applies **only** the first time a namespace's counter is created. If
`task-key-MOBILE` already has a counter (e.g. someone already reserved against it), passing
`initial_value` again is a silent **no-op** — it is ignored, the call just returns the next value as
normal, and the counter can never move backwards. Default `0` means "no explicit seed" — which
yields the historic first value `1` *unless* auto-seed applies (see immediately below).
Validation: `initial_value` must be a strict integer (a float or numeric string
is a 422) in the range `0..1_000_000_000`.

**Auto-seed: the `MOBILE` case above now also happens automatically, with no `initial_value`
needed**, the first time a namespace is used whose name (or a `-`-boundary suffix of it, e.g.
`task-key-AUTH` → `AUTH`) matches the prefix of existing task keys — e.g. a first-ever
`task-key-AUTH` reservation with a pre-existing task `AUTH-8` in the project returns `9`, not `1`,
even though nobody passed `initial_value:8`. This is **best-effort, namespace-birth-only, and NOT a
collision guarantee**: it runs exactly once, at the moment a namespace's counter is first created
(never retroactively — a task minted after the namespace already has a counter never bumps it), it
only recognises the `<PREFIX>-<digits>` task-key convention (an ALL-CAPS alphanumeric prefix — a
lowercase or path-shaped namespace such as `lock:<path>` or plain `migration` is never a candidate,
by design, at zero cost), and it is not itself an atomic allocation — it is a hint fed into the SAME
atomic upsert `initial_value` feeds (see "Monotonicity is the invariant" note in the reservations
test suite): concurrent racers on a namespace's first-ever reservation still get distinct,
non-colliding values, but the derived seed itself is only as fresh as this call's own strongly
consistent read of the task table. A caller that passes an explicit, non-zero `initial_value`
**suppresses auto-seed entirely** — the explicit value is taken as-is, not merged with the derived
seed — so pass `initial_value` yourself whenever you know the true high-water mark rather than
relying on the derived scan. If the scan itself would have to read past
`RESERVE_AUTOSEED_MAX_ITEMS` (20,000) matching task keys, the call fails with a **409** naming
`initial_value` as the fix, rather than silently seeding low.

**409 — an occupied range.** `POST /reservations` can also fail with a **409** when the namespace's
counter row is absent but the value range it would allocate into is already occupied by
pre-existing (orphaned) reservation rows — e.g. numbers that were minted by some other means
before the counter existed. Both backends retry the allocation **in-request, up to 8 times**,
walking the counter past the occupied values; a shallow occupied range self-heals within the one
call. Deeper than 8 consecutive occupied values returns 409 — and the counter is nonetheless left
advanced by however many the retries cleared, so **the correct remedy is to repeat the identical
request, unchanged**: each call clears up to 8 more occupied values, and a further identical call
is likely to succeed. Passing a higher `initial_value` does **not** help here — the namespace's
counter now exists (from this call's own retries), so per the rule above the seed is structurally
ignored. **This 409 is not idempotent**: an automated client must not blind-retry it under a
policy that assumes a 409 leaves state untouched — every attempt, including the failing ones,
advances the counter, so retrying with a *different* body (e.g. a fresh `Idempotency-Key`) does
not undo that.

This is a DIFFERENT 409 from the auto-seed-scan-cap 409 two paragraphs up — do not apply this
retry advice there. The auto-seed 409 is **not** retryable (the scan cap is deterministic on the
same data); its only remedy is passing an explicit `initial_value`.

**Values are unique and strictly increasing, never guaranteed contiguous.** On both backends the
counter bump and the reservation's audit-row write are two separate steps, not one atomic unit; a
crash between them burns a number — a gap, never a duplicate, never a rewind. Do not assume
`max(value)` over `GET /reservations` equals the namespace's `current_value` in `GET /counters`,
and do not build tooling that expects every integer in a namespace's range to have a matching
reservation row — a gap is expected behaviour, not a bug to report.

Inspect: `GET /projects/{slug}/reservations?namespace=migration` · `GET /projects/{slug}/counters`.
A namespace containing `/` or `:` (e.g. `lock:path/to/file`) may be sent either raw or percent-
encoded in the `?namespace=` query parameter — both are legal in a query component (RFC 3986 §3.4),
and both are verified equivalent against **both storage backends** (by
`tests/test_parity.py::test_namespace_charset_colon_slash_round_trip`, which sends each form
explicitly), so `?namespace=lock:path/to/file` and `?namespace=lock%3Apath%2Fto%2Ffile` return the
same rows.
(Verified at the storage layer, not through the deployed Cloudflare → API Gateway edge; query-string
values pass through un-normalised there, but that path is not covered by a test.) The two forms are
unambiguous only because the namespace charset excludes `%`, `#`, `&`, `=` and `+` — if that charset
is ever widened to admit any of them, this equivalence must be re-derived, not assumed
(`_NAMESPACE_CHARSET_RE`, `app/schemas.py`).

## Take a resource lease (advisory mutex over a named resource outside the server)

`claim-next` hands you WORK and `POST /reservations` hands you a NAME; `POST /projects/{slug}/locks`
hands you PERMISSION to touch something the server does not own — a deploy wave, a preview
environment, a git worktree, a shared file path. Six routes, all under
`/api/v1/projects/{slug}/locks`:

| Verb | Path | What it does |
|---|---|---|
| `POST` | `/locks` | Acquire — or steal an expired lease. `201` fresh/steal, `200` idempotent re-acquire by the current holder, `409` held by someone else. |
| `GET` | `/locks` | List (`?holder=`, `?include_expired=1`; live only by default). |
| `GET` | `/locks/{resource}` | Read one. `404` if never leased. |
| `POST` | `/locks/{resource}/renew` | Heartbeat: push `expires_at` out. |
| `POST` | `/locks/{resource}/release` | Release. Idempotent. |
| `DELETE` | `/locks/{resource}` | Force-break — **admin only**; agents must never call this. |

**Before you reach for a lease at all — partition first, idempotency second, queue third, lease
last.** A lease over a resource you could instead give yourself exclusive ownership of (your own
git worktree), or a write you could instead make idempotent (a conditional put that no-ops on
retry), is the wrong tool — see `AGENT_MUTEX_DEEPDIVE.md` §6.3 for the full list of where a lease
is the wrong answer (per-file locks, data migrations/backfills, terraform state, append-only logs,
the task backlog itself).

**Spell your `resource` string canonically — the server does NOT normalise it.** The key IS the
lock identity: `path:report/report.html` and `file:report/report.html` are two *different*,
unrelated locks over the same file, so a typo'd prefix or casing silently defeats the whole point.
Follow the classes and examples in `AGENT_MUTEX_DEEPDIVE.md` §4.4 (`deploy` · `infra` · `migration`
· `worktree` · `path`): lowercase, one prefix per class, `worktree:` keys are the **absolute**
path, `path:` keys are **repo-relative** with no leading `/` (a leading `/` is rejected anyway —
see the validation rules above).

**Acquire, heartbeat, release:**

```bash
# Acquire (resource is any string naming something outside the server; must be
# URL-addressable — no leading '/', no whitespace/'?'/'#'/control characters):
curl -s -H 'Content-Type: application/json' \
  -X POST $B/projects/corsearch/locks \
  -d '{"resource":"deploy:prod","ttl_seconds":1800,"note":"SEC-FIX wave"}'
# -> 201 {"resource":"deploy:prod","holder":"deploy-coordinator","fence":42,
#         "state":"active","acquired_at":"...","expires_at":"...",
#         "ttl_seconds":1800,"released_at":null,"note":"SEC-FIX wave"}

# While you work, renew at roughly TTL/3 (never let it lapse):
curl -s -H 'Content-Type: application/json' \
  -X POST $B/projects/corsearch/locks/deploy:prod/renew \
  -d '{"fence":42,"ttl_seconds":1800}'
# -> 200 {..., "fence":42, "expires_at":"<pushed out>"}

# Release when done:
curl -s -H 'Content-Type: application/json' \
  -X POST $B/projects/corsearch/locks/deploy:prod/release -d '{"fence":42}'
# -> 204, whether it was live or already gone
```

- `ttl_seconds` is optional (default `LOCK_DEFAULT_TTL`, 900s) and **clamped, never rejected**, to
  `LOCK_MAX_TTL` (3600s) — read the granted value back from the response, never assume what you
  asked for.
- `fence` is a monotonic integer stamped on every acquire/steal; `renew` and `release` both require
  it, and a stale fence is rejected (`409 lock_not_held`) rather than silently accepted — that is
  what stops a paused holder from touching a lease another agent has since taken.
- **A re-acquire by the SAME holder before expiry is idempotent**: `200`, the SAME fence, an
  extended `expires_at`. It is not reentrant (no depth counter) — treat "acquire while you already
  hold it" as a safe retry, not a nested lock.
- **A release by the rightful holder is recorded even if your TTL lapsed while you were working**:
  `released` + a real `released_at`, whether or not the hygiene sweep had already marked the row
  `expired`. The outcome no longer depends on sweep timing — only your `holder`/`fence` matter.
- **Do not blindly retry a release after a timeout.** Because a same-holder re-acquire preserves the
  fence (previous bullet), `release` cannot tell a live-extended lease apart from the earlier
  generation you meant to release — both carry the same `holder`/`fence`. A duplicated or retried
  release from an earlier work unit can therefore drop a lease you have since extended, and another
  agent can then acquire it while you still believe you hold it. Reproduced on both backends. If a
  release call times out, `GET /locks/{resource}` and check the fence before retrying — do not fire
  the release again on faith.
- **`holder` is never taken from your request body when the server has a verified identity for
  you** (Cognito auth on) — it is derived from your access token (`current_identity()`), so you
  cannot release or renew another agent's lease by naming them, and another agent cannot release or
  renew yours. The body `holder` field exists only as a fallback for auth-disabled local dev and
  the legacy shared `API_KEYS` mode (every caller shares one credential there, so there is no
  principal to impersonate); it is ignored whenever Cognito auth is configured.
- **Force-break is admin-only.** `DELETE /projects/{slug}/locks/{resource}` requires the platform
  admin group; agents must never call it — a wedged holder is already handled by TTL +
  steal-on-expiry, and force-breaking someone else's live lease is a human decision.
- **`Idempotency-Key` on acquire is capped at 255 bytes (UTF-8)** — the same shared bound as
  `claim-next`/`reservations`; see "Make claim/reserve safe to retry (idempotency)" above for the
  exact `422` body and rationale. Among the lock routes, only the acquire (`POST /locks`) reads the
  header; `renew`, `release`, `GET`, and the admin `DELETE` do not.

**A held lease — `409`:**

```json
{
  "code": "lock_held",
  "status": "Conflict",
  "message": "Resource 'deploy:prod' is held.",
  "resource": "deploy:prod",
  "holder": "deploy-coordinator",
  "expires_at": "2026-07-26T18:04:00+00:00",
  "fence": 42
}
```
plus a `Retry-After` header (seconds until the current lease's remaining life). A `renew`/`release`
conflict instead returns `"code": "lock_not_held"` — you are not the holder, your fence is stale, or
the lease already expired (a renew **never** resurrects an expired lease).

**What to do on a `409` (never proceed anyway):**

1. Log the body — `holder`/`expires_at`/`fence` are the observability win.
2. If `expires_at` is already in the past, retry once immediately — you will steal it.
3. Otherwise back off: honour `Retry-After` if present, else jittered exponential starting at 5s
   capped at 60s — never poll faster than once per 5s (the per-principal throttle is 120 req/10s,
   and polling must not starve another agent's budget). Give up after `min(time until expires_at,
   10 minutes)`.
4. **Do not force-break** (`DELETE .../locks/{resource}`) — that is admin-only and a human decision.
5. On timeout, stop cleanly: mark your task `blocked` (or release it) with a note naming the
   resource, the current holder, and `expires_at`.
6. While you hold a lease, treat a `409` on `renew` as "you lost it" — stop touching the resource
   and report; do not re-acquire and continue as if nothing happened.
7. Release before an interactive pause or a human-review step — never hold a lease across one.

**The advisory disclaimer — read this before you rely on a lease for anything.** A resource lease is
**advisory coordination between agents that call the API, not a distributed-systems safety
guarantee.** It DOES stop two cooperating agents — both of which acquire before touching the
resource — colliding, and it DOES stop a crashed/abandoned holder wedging a resource forever (TTL +
steal-on-expiry). It does **NOT** stop an agent that never calls the API at all — nothing intercepts
a stray `terraform apply`, `git commit`, or `Edit` call, so "only deploy-coordinator deploys" is
still a prompt convention, not something the lease enforces on a non-participating process. It also
does **NOT** stop a paused holder that resumes after expiry and writes anyway: the second holder has
the lease, but the first still has open file handles and live AWS credentials — closing that
requires the *protected resource itself* to check the fence, and `terraform apply`, `aws s3 sync`,
a CloudFront invalidation, a git worktree, and a Markdown file cannot check one. What the fence
actually buys is (a) rejecting a stale holder's own `renew`/`release` and (b) forensics — every
lease event carries the fence, so "which acquisition wrote this?" is a query, not an archaeology
session. See `AGENT_MUTEX_DEEPDIVE.md` §4.7 for the full list of what a lease does and does not
protect.

*What is proven, and how:* the HTTP and storage behaviour above by `tests/test_locks_api.py` and
`tests/test_locks_storage.py`, both parametrised over Postgres and DynamoDB. The **concurrency race
itself** by `tests/test_locks_parity.py` (LOCK-5), which drives everything through the HTTP API so
each case runs against both backends: 8 threads released simultaneously by a `threading.Barrier`
(each on its own test client) must yield exactly one `201` and seven `409`s, and all seven losers
must name the *same* holder and fence as the winner — an assertion a read-then-write implementation
fails, via either a double-win or inconsistent loser bodies. Also covered there: steal-on-expiry
yields a strictly greater fence, renew never resurrects an expired lease, release is idempotent but
holder-scoped, fences are strictly monotonic, and the response shape is identical across backends.
No adapter divergence was found on any case.

Remember what that does *not* prove: it proves the server hands out the lease correctly under a
race. It cannot prove an agent honoured it — the lease is advisory (see the disclaimer above).

## Create a task

```bash
curl -s -H 'Content-Type: application/json' \
  -X POST $B/projects/corsearch/tasks -d '{
    "key":"RULEPERF-10",          // optional human ID; unique per project
    "title":"cache rule previews",
    "description":"...full body, can include a _Proof:_ line...",
    "epic_key":"RULEPERF",        // optional grouping
    "priority":"P1",              // P0..P3 or omit
    "component":"BE",             // FE/BE/ML/AWS/... free text
    "proof_cmd":"pytest -k preview_cache",
    "tags":["needs-approval"],   // replaceable later with PATCH {"tags":[...]} (see "Optimistic locking"); at most 50 tags, each 1-64 chars, else 422
    "client_id":"<uuid>",         // optional override; any value needs billing (see "Clients")
    "sprint":"S12"                // the delivered milestone's sprint, or "backlog" if unplanned (SPRINT-5)
  }'
```

**Always send `sprint`**: the sprint of the milestone the task delivers, namely the active iteration's key from
`GET .../sprints?state=active&kind=iteration` when it targets that milestone, otherwise that milestone's planned sprint
(`GET .../sprints?milestone=<key>&state=planned`); `"backlog"` only for genuinely unplanned work (plain
`?state=active` also lists the always-active backlog sprint, first)
and read `advisories` in the response: `sprint_missing` means the task went in without one; a 422 with
`code: "sprint_required"` means the project enforces it, so add the sprint and retry once (both below).
The deployed server accepts `sprint` only after the sprint deploy, **wave 28**; an older server rejects
the unknown field with a 422, so check the deployed state before sending it.

The response carries `client_id` (the task's own override, `null` = inherit) and
`effective_client_id` (task ?? epic ?? project). Any non-null `client_id` needs billing on the
project, even one equal to what the task would inherit, and so does an `epic_key` whose epic
resolves to a client other than the project's own (403 otherwise; decision 6f8752fc). A create
with no `client_id` (or `null`) that inherits the project's client needs only write. An id not
attached to the project is `422 {"message":"Client not found."}`. See "Clients and project
attachments".

**A 201 is the task as committed, identically on both backends (1eb7386d).** The body is built
from the create's own write, plus the `jira_issue_key` / `jira_sync_error` the Jira auto-sync
recorded, not from a read after the commit, so it equals a later `GET .../tasks/{id}` (a Jira
sync does not change `updated_at` on either backend, 1e573f68). A create that committed is never answered 404 or 503 because a read after it lagged or was
throttled (a DynamoDB eventually consistent read could do both before). Still ambiguous: a 5xx
from the write itself (the SDK gave up on a throttled or unreachable transaction), a 504, or a
transport timeout. Before re-sending, check whether the first attempt landed: `GET .../tasks/{key}` if you
sent a `key`, otherwise list with `?q=<title>` and compare. Without either, a re-send may create a
duplicate, unless you sent an `Idempotency-Key`:

**`Idempotency-Key` makes a re-send safe (6183a460, both backends).** Send the header (at most 255 bytes, else
`422` before anything is written) and re-send the identical request after a timeout or 5xx: a create that landed
replays its original `201` body verbatim, with no second task, and one that did not land is created now. The key is
recorded in the same transaction as the task, so there is no window where the task exists without it. It is scoped
to the caller: another caller reusing your key gets a real create, never your task. The body is not compared, so the
same key with a different body replays the FIRST task; use a fresh key for a different task (and after a
`sprint_required` 422, which wrote nothing). Concurrent creates with one key make exactly one task; the others get
its `201`. The replay is checked before the `key` duplicate check, so a re-send of a create that has a task `key`
replays instead of `409`. The replay is checked before the sprint-policy check too, so a re-send replays even if the
project's sprint policy became `enforced` meanwhile. A keyed create from a verified identity with no `sub` is `401`
(a key needs a caller to scope it to). The replayed body is the task as created: the Jira fields and any later change are not
reflected (`GET` it for current state), and it carries no `advisories`. No header: unchanged.

Add `"sprint": "<sprint key>"` (or `"backlog"`) to put the new task in a sprint; the response carries `sprint` and
`sprint_entered_at`. See "Put a task in a sprint (SPRINT-5)" under Sprints.

**`sprint_missing` (SPRINT-12).** When the project's `effective_sprint_policy` is `advisory`, a create (or a later
`PATCH`) that leaves an open task without a sprint still succeeds (201/200) but carries
`"advisories": [{"code": "sprint_missing", "field": "sprint", "phase": "advisory", "enforce_after": "<date>|null", ...}]`
and `X-Spec-Advisory: sprint_missing`. Fix it by sending `"sprint"` (the delivered milestone's sprint, or `"backlog"` only for
genuinely unplanned work). A task whose sprint is closed or cancelled counts as having none, so its next PATCH is
told to move it. Terminal tasks, claim-next, renew, release, complete, `/status` and imports never carry it. The same
code is on `POST /epics` and `PATCH /epics/{key}` for an epic that is in no open sprint and still has open work (or no
tasks yet); add it with `POST .../epics/{key}/sprints`. With the policy `off` (the default) nothing is checked. On
DynamoDB the epic case is best-effort for about a second after a policy PATCH (the project and its policy are read
with an eventually consistent `GetItem`); whether the epic still has open work is no longer a reason, since it is
read strongly from per-task markers, so a task write is seen at once. A project created before those markers existed
and not yet backfilled by an operator (`scripts/reconcile_epic_markers.py`) is read the slow way, and one too large
to check within the read budget gets no epic advisory (the write still succeeds with 200/201; nothing is wrong with
the request). The task case is decided from the task as written. Imports do not yet place unscheduled tasks in `backlog`
(that arrives with sprint import/export).

**`sprint_required` (SPRINT-14; a server deployed before it only warns under `enforced`).** When the project's
`effective_sprint_policy` is `enforced`, the same writes
(`POST /tasks`, `PATCH /tasks/{id}`, `POST /epics`, `PATCH /epics/{key}`) are refused instead of warned, with **422**
`{"code": "sprint_required", "status": "Unprocessable Entity", "field": "sprint", "message": "..."}` and nothing
written. `code` is a STRING here, unlike the integer `code` of a marshmallow 422: branch on `code == "sprint_required"`,
add a sprint (the delivered milestone's sprint, or `"backlog"` only if genuinely unplanned) and retry once. It is returned when the write would leave an
OPEN task (not `done`/`superseded`/`cancelled`) or open epic (one with a non-terminal task, or no tasks) in no open
sprint, namely:
- task create without `sprint`, or with `"sprint": null`; task PATCH with `"sprint": null`; a task PATCH that leaves the
  task in a closed/cancelled sprint (it omits `sprint`, or re-sends that same sprint);
- epic create without `sprints` (or `[]`); epic PATCH of an open epic that is in no open sprint (fix it first with
  `POST /epics/{key}/sprints`).

A request that NAMES a different sprint is decided exactly as without the policy (**404** unknown, **409**
`sprint_not_open` if not `planned`/`active`), so `sprint_required` means the request omitted or cleared the sprint, or
kept the item in a closed one. Terminal tasks are never refused (a PATCH to `done` that also clears `sprint` is fine).
`claim-next`, `renew`, `release`, `complete`, `POST .../status`, imports and `copy_backend` are exempt. If the check
cannot read what it needs (for example an epic's open state on a DynamoDB project) the write fails closed with a
retry-safe **503** and nothing written; it never allows. Under `enforced` no `sprint_missing` advisory is emitted (the
422 replaces it); `advisory` behaves as above.

Order on a task PATCH under `enforced`: 404 unknown task, then **412** for a stale `If-Match`, then 404 for an unknown
`sprint` named while the task is in a sprint, then `sprint_required`, then everything else the write checks (409
`lease_not_held`, 409 `sprint_not_open`, the billing 403). (Under `off`/`advisory` an unknown `sprint` is the 404 before
the 412.) So a 422 means your `If-Match` was current; fix the sprint and re-send with
the same `If-Match`. On a create, `sprint_required` comes before the duplicate-key 409, an unknown `epic_key` 404 and
the billing 403. A retry of a write that timed out can get `sprint_required` even though the first attempt landed
(the policy may have been switched in between): GET the item before re-sending a create. The check covers only the
four writes above. It does not refuse `DELETE /epics/{key}/sprints/{sprint}` taking an open epic out of its last open
sprint (filed for a decision, `57b9c7f7`), or a task create/PATCH whose `epic_key` puts an open task into an epic that
is in no open sprint (only the task is checked); the epic's next PATCH is refused until it is added to a sprint.

## Optimistic locking (avoid lost updates)

1. `GET .../tasks/{id}` → read `version` (also returned as `ETag: "v3"`).
2. `PATCH .../tasks/{id}` with header `If-Match: "v3"`.
3. If another agent changed it meanwhile → **412 Precondition Failed**. Re-read and retry.

Every task PATCH bumps `version`, a `client_id` change included (CLIENT-4). The 412 is checked before
`client_id` is, so a stale `If-Match` wins over a bad client id.

**Change a task's tags** with `PATCH .../tasks/{id} {"tags": [...]}` (d0aacd6f, both backends; a server
deployed before it 422s the field as unknown). The list **replaces** the whole tag set, the same as
import's tag handling: `[]` clears it, omitting `tags` keeps it, and duplicates are dropped. Tags are
stored and returned **sorted** on both backends (create and import too), so order carries no meaning. It
is validated like create (a list of at most 50 strings, each 1-64 characters; `null`, a non-string, an
over-long list or an over-long/empty tag is 422, nothing written) and bumps
`version` like any PATCH. To add one tag, read the task, append, and send the whole list with `If-Match`,
so a concurrent tag edit gets 412 instead of being overwritten. `GET .../tasks?tag=<t>` filters on the
stored set, so it lists the task under its new tags (on DynamoDB list and plain GET reads are eventually
consistent, so a read right after the PATCH can show the old tags; the PATCH response itself carries the new set):
```bash
curl -s -X PATCH $B/projects/spec-server/tasks/<id> -H 'Content-Type: application/json' \
  -H 'If-Match: "v3"' -d '{"tags":["tech-debt","docs"]}'
# -> 200 {..., "version":4, "tags":["docs","tech-debt"]}
```

`PATCH` is ownership-guarded: changing a task held by another owner is **409** `lease_not_held`, nothing written. Send
`agent` in the body (not a task field, not stored); `If-Match` does NOT exempt a PATCH (take over with a release first).
Assigning an unowned task (`{"owner":"x"}`) still works; handing over a held one needs the owner
(`{"owner":"bob","agent":"alice"}`) or an admin/manager. See "The workflow → API mapping" → Release.

`If-Match` is optional (lenient for single-agent use) but recommended whenever you read-then-write.
A weak ETag `W/"v<n>"` (what Cloudflare hands back when it compresses a response) is accepted and means the same as `"v<n>"`, on tasks, on `PUT /me/project-folders`, and on time-entry `PATCH`/`DELETE`. The version compare is numeric, leading zeros ignored (`"v03"` == `"v3"`), on every route that honours `If-Match` (tasks, including claim-by-id `POST .../claim`, milestones, sprints, time entries (`PATCH`/`DELETE`), `PUT /me/project-folders`); a token that is not a version number (`*`, junk, a list) is a 412 on all of them. Leading zeros are ignored only within a length cap on milestones, sprints, time entries (`PATCH`/`DELETE`) and `PUT /me/project-folders`: those take at most 10 digits, so a longer token is a 412 there even when its value is current; task routes (including claim-by-id) have no such cap.
It is honoured by `PATCH`, `POST .../status`, `POST .../complete` and (since BOARDS-PRE-6) `POST .../release`: a release carrying a stale `If-Match` returns **412** and writes nothing, so a board drag-back cannot clobber a concurrent change. A release with no `If-Match` skips only the version check; it still goes through the ownership guard (see "Release").
On a 412 from a release you **retried after a timeout**, re-read the task first: if `owner` is null and `status` equals your `reset_to`, your first release already landed — do not re-send it. Re-send only if the fresh read still shows YOU as `owner`, with `agent` and the `If-Match` from that read (pinning that version also pins you as owner). Admins/managers and `spec-admins` are exempt from the ownership guard, so for them this re-read check is the ONLY protection against releasing another agent's fresh claim. A 409 `already_complete` on the retry means the task was finished meanwhile: stop.
The check is atomic on both backends: among concurrent writers sending the same `If-Match`, exactly one succeeds and the rest get 412, so re-read and retry. The loser of a concurrent `/complete` that sent `If-Match` gets 412 on both backends (BOARDS-PRE-7; DynamoDB used to return 409 `already_complete`). A `PATCH`, `POST .../status` or `POST .../release` sent **without** `If-Match` never gets 412 on either backend (BOARDS-PRE-8): concurrent unconditional writes all succeed, each bumping `version` once (Postgres serialises on the row lock; DynamoDB re-reads and retries). On DynamoDB only, an unconditional write that keeps losing to concurrent writers can return **503** after its retries; nothing was written. The same holds for a `PATCH`, `/status` or `/release` sent **with** `If-Match` whose version is still current but which keeps losing to a lease heartbeat or Jira write-back (those bump no `version`, so they are retried rather than 412'd; 39d1ef7d). Since c5fb5e4b a transient backend conflict on those three routes (throttling, a transaction conflict) is retried the same way with or without `If-Match`, so it never produces a 412; out of retries is the 503 above. Since e0d057e8 a 412 on those three routes means only that your `If-Match` is stale: on DynamoDB a rare non-retryable backend rejection (such as an item-size limit) is a **503** at once, with or without `If-Match`, and writes nothing (it used to surface as 412 under `If-Match`); a re-send can fail the same way, so bound your retries (e.g. 3 with backoff), then stop and report. Postgres never maps a storage failure to 412 either (it is a 500 there, rolled back, nothing written). A `PATCH` or `/status` is safe to re-send; for a release that got 503: if it sent `If-Match`, re-send with the SAME `If-Match` (a 503 wrote nothing; a 412 then means the task moved, so stop); otherwise re-read first and re-send only if the fresh read still shows YOU as `owner`, with `agent` and the `If-Match` from that read (pinning that version also pins you as owner). Admins/managers and `spec-admins` are exempt from the ownership guard, so for them that re-read is the ONLY protection against releasing another agent's fresh claim. On DynamoDB those retries can leave gaps in the change `seq`; follow the cursor, never `seq + 1`. `DELETE .../tasks/{id}` is serialised the same way (STATUSLOG-7): of several concurrent deletes exactly one gets 204 and the rest 404 (one delete tombstone in the change feed), and a delete racing a PATCH or status write still deletes the task — Postgres waits on the row lock, DynamoDB re-reads and retries (503 after its retries on DynamoDB only; nothing was deleted, re-send it). A DELETE you re-send after a timeout that returns 404 means the first one landed: treat that 404 as success. `POST .../complete` behaves the same way since adde6a5b: without `If-Match` it never 412s on a race, and on DynamoDB it can 503 after its retries with nothing written (see "Complete a task").

### Advisories on successful writes (`advisories`, `X-Spec-Advisory`)

A write that **succeeded** but relied on behaviour that is about to change (a flag that will become required, a field
that will be enforced) says so in the response, so you can fix your caller before the 4xx arrives (SPRINT-1). Read it on
every 2xx `POST`/`PUT`/`PATCH`/`DELETE`:

```python
status, body = authorized_request("POST", f"{B}/projects/{slug}/tasks/{tid}/status",
                                  data=json.dumps({"status": "todo"}).encode(),
                                  headers={"Content-Type": "application/json"})
for adv in json.loads(body).get("advisories", []):   # absent when there is nothing to say
    log.warning("server advisory %s on %s: %s", adv["code"], adv["field"], adv["message"])
# -> 200 {..., "status": "todo",
#         "advisories": [{"code": "reopen_without_flag", "field": "reopen", "phase": "advisory",
#                         "enforce_after": null,
#                         "message": "This moved a finished task back to an open status without ..."}]}
#    X-Spec-Advisory: reopen_without_flag
```

- **The body is authoritative.** `advisories` is a top-level array on the JSON object the route already returns. Each
  entry is `{"code", "field", "phase", "enforce_after", "message"}`: branch on **`code`** (stable); `message` is prose and
  may change; `field` names the request field concerned (or `null`); `phase` is `"advisory"` (accepted and warned; a
  later phase rejects the same request); `enforce_after` is an informational date or `null`; nothing flips on it.
- **The key is absent** when there is nothing to say, so compare with `body.get("advisories", [])`, never
  `body["advisories"]`. It never appears on a `GET`, on a list row, or on an error response, and it does not change the
  `ETag` (that is still the `version`).
- **`X-Spec-Advisory`** mirrors the codes as a comma-separated list on the same responses, for curl, logs and proxies.
  It is the only channel when the response body is not a JSON object (a list or an empty `204`). The house client
  `scripts/agent_token.authorized_request` returns `(status, body)` and drops headers, which is why the body is
  primary. The header is **not** in the CORS expose list; browser code reads the body.
- **Codes today:** `reopen_without_flag` on `POST .../tasks/{id}/status` (see "Status keywords"); `sprint_missing` on
  `POST /tasks`, `PATCH /tasks/{id}`, `POST /epics` and `PATCH /epics/{key}` while the project's sprint policy is
  `advisory` (see "Create a task"; under `enforced` the same writes return 422 `sprint_required` instead, not an advisory). New codes are added beside the endpoint that emits them; ignore a code you do not know, and any key inside an entry you do not know,
  rather than fail.
- A re-sent write whose first attempt already landed (a timeout retry, or an `Idempotency-Key` replay) normally comes back
  **without** the advisory, because this request changed nothing; the server log still recorded the first one. So an
  advisory is a hint to fix your caller, never a record you can rely on receiving.

### Projects and epics — no version, `If-Match` ignored

Projects and epics carry no `version`/ETag and ignore `If-Match` (never 412). `PATCH` on `/projects/{slug}` and `/projects/{slug}/epics/{key}` is field-level on both backends: concurrent PATCHes of different fields both persist. Concurrent PATCHes of the same field are last-writer-wins, so a read-modify-write of one field by several agents is not protected. Both accept `client_id`, the client override (on a project, a change of the effective client needs billing; on an epic, any non-null value needs billing, and `null` needs it when the epic has an override to clear; see "Clients and project attachments"); the project's and the epic's change-feed snapshots then carry that `client_id`. A project PATCH also accepts `sprint_policy` (`off`, `advisory` or `enforced`; `null` returns the project to the server default `SPRINT_POLICY_DEFAULT`, itself `off` unless configured, never `enforced`) and `sprint_enforce_after` (an informational `YYYY-MM-DD` or `null`, copied into each `sprint_missing` advisory; nothing flips on it). Those two need project **admin or manager** (a PATCH that also sends any other field needs admin); every project read and the change-feed snapshot carry them plus `effective_sprint_policy`, the policy in force (SPRINT-12, see "Create a task"). In a snapshot, `effective_sprint_policy` is as of that write: a change of the server default writes no change row, so re-GET the project after a deploy. **Switching to `enforced` (SPRINT-13)** is refused with **409** and nothing is written while the project is not ready: `code: "sprint_backfill_required"` with `unscheduled_open_count` while any open task has no sprint (or only a closed/cancelled one) or any open epic (one with a non-terminal task, or no tasks) is in no open sprint; on DynamoDB also `code: "epic_markers_not_ready"` until an operator has run `scripts/reconcile_epic_markers.py --apply` for the project (Postgres is always ready). Fix the first with `POST /projects/{slug}/sprint-backfill` (project admin or manager, no body): it moves every such task into `backlog` (version +1, one change entry; leaving a closed sprint writes a history interval with `left_reason: "backfill"`) and adds every such epic to `backlog`, and answers `{"tasks_moved", "epics_moved", "has_more", "untrackable", "failed"}`. It is idempotent and time-budgeted: re-send it until `has_more` is `false` (cap your loop: a task that keeps changing under it keeps `has_more` true), then send the PATCH again. `failed` lists items a write refused (`{"item", "error"}`, at most 50); they stay unscheduled, so the switch is still refused until you fix them, and re-sending does not help. `untrackable` counts items whose id is a legacy non-uuid (DynamoDB data imported before STATUSLOG-5): they cannot carry a sprint, so they are never moved and never counted against the switch (always 0 on Postgres). The count is live, not a "backfill ran" flag, so an import that brought unscheduled items back is caught. It is a read before the write, not a lock: an item created unscheduled between the count and the switch stays so, and on DynamoDB the task count reads an eventually consistent index, so a task written about a second earlier can be missed too (a candidate the index still shows unscheduled is confirmed with a strong read before the switch is refused); the backfill works under any policy, so run it once more after switching. Re-sending `enforced` to a project that already has it is not a switch and is never refused. **Under `enforced` (SPRINT-14), task and epic writes that leave an open item in no open sprint are refused with 422 `sprint_required` (see "Create a task"); a server deployed before SPRINT-14 only warns under `enforced`, exactly like `advisory`.** A project PATCH also accepts `claim_prefers_active_sprint` (JSON `true`/`false` only; SPRINT-11, see "Claim exactly one task"), returned on every project read and in the project's change-feed snapshot (`false` until set). Every project PATCH, even an empty one, bumps the project's `updated_at`. A PATCH racing a project DELETE returns 404 and never recreates the row (epics have no DELETE route; they go with their project). The change-log snapshot an epic PATCH writes to `GET .../changes` always includes a concurrent PATCH's committed fields. A project PATCH likewise writes one `entity_type: "project"` upsert to `GET .../changes` (keyed by the project's `public_id`, snapshot = the `GET /projects/{slug}` body), on both backends, so a delta-synced client sees project changes; a feed consumer should ignore entity types it does not know rather than fail. A 503 on an epic or project PATCH usually means it lost repeated races to other PATCHes of the same epic or project (DynamoDB only); it is safe to retry. On DynamoDB, those retries can leave gaps in the change `seq`; follow the cursor, never `seq + 1`.

`POST /projects` requires `slug` to match `[A-Za-z0-9][A-Za-z0-9._-]{0,63}` (1-64 chars, ASCII letter or digit first, then letters, digits, `.`, `_`, `-`; the same pattern `/me/project-folders` uses). Anything else (`#`, `/`, whitespace, non-ASCII, over 64 chars) is **422** with `{"code":422,"errors":{"json":{"slug":["Project slug must be 1-64 characters: ..."]}},"status":"Unprocessable Entity"}` and nothing is created, on both backends. (`#` is rejected because DynamoDB keys embed the slug.) The rule applies at creation only: there is no project rename, and an existing project whose slug predates the rule (or arrived via `scripts/copy_backend.py`) stays readable, patchable, deletable and mintable. `POST /projects/{slug}/import` loads into an existing project; the document's own `project.slug` does not create one.

`DELETE /projects/{slug}` removes the project and everything it owns: members, client attachments, epics, tasks, agents, locks, reservations and counters, status intervals, agent runs (telemetry), idempotency records and the event/change log. A new project created later with the same slug starts empty and inherits none of it, on both backends. On Postgres the delete is one transaction. On DynamoDB it runs in batches, with a time budget, and removes the project itself last. So if a DELETE fails with any 5xx (503 included) or times out, the project usually still exists (`GET` returns 200, and re-creating the slug returns 409) with some of its contents gone. Repeat the DELETE until it returns 204 or 404. Both mean the project is gone; 404 means an earlier attempt finished it. Repeated attempts make progress: on DynamoDB each call reads the project's contents a page at a time and deletes each page before reading the next (b55d1498), so every call deletes something however large the project is, and a call slowed by DynamoDB throttling stops at its time budget with the same 503 instead of running into the server's timeout. Each call writes one `{"delete_project_event": ...}` JSON log line saying how it stopped (`done`, `gone`, `not_found`, `refused_audit`, or for a 503 `budget`, `throttled`, `storage_error`, `sweeps_exhausted`) with the counts of sweeps, items deleted, chunks and pages read, so an operator can follow a long delete. Do not reuse the slug before then, and do not repeat a DELETE once you know the slug may have been re-created: a DELETE that starts after the old project is gone deletes the new one, on both backends. **A write that races the DELETE leaves nothing behind, on both backends** (f59957e9). Once the delete has committed, every write gets 404 on both backends; on Postgres a write that was blocked behind the delete's lock may instead fail with a retryable error. On DynamoDB the DELETE first marks the project as being deleted. From then on every write that creates or rewrites something in it returns 404 `Project '<slug>' not found.`, the same answer Postgres gives once its delete has committed. That covers every task, epic, note, event, decision, reservation, lock acquire (fresh or re-acquire), agent, membership, client override (never the `422 Client not found.`), rate, audit, import and agent-run write (`POST .../agent-runs`; a `POST .../agent-runs/batch` that starts after the DELETE has begun is refused whole with 404, while one already running when it begins returns per-run `404 not_found` results for its later runs: drop them). So a project that a failed DELETE left half-deleted still answers `GET` with 200 and still holds its slug, but nothing can be added to it until a repeated DELETE finishes. A few small in-place updates of something that already exists still succeed until the DELETE removes that item, and never recreate it once it is gone: a task-lease renewal, a lock renew or release, a membership role change sent with `expected`, the Jira sync write-back. Stopping a timer that runs in the project also still works, and so does switching away from it (starting a timer in another project, or a move there that starts one automatically), so the person can always start one elsewhere. A re-created slug never continues the old project's counters: reservations, lock fences and the change feed start again at 1. Two DELETEs of the same project can run at once; if one finishes and the slug is re-created while the other is still working, the other stops without touching the new project. On DynamoDB an import writes in chunks of up to 99 items, so one that the DELETE interrupts can have written some of its new tasks before it gets 404: if the DELETE finishes they go with the project; if the project still exists afterwards (the DELETE was refused), repeat the import. An import can also stop part-way with a 503 when the table is busy (throttling); what it wrote is kept, and repeating the same import finishes it (already-imported tasks read back as unchanged). On Postgres the epics and tasks of an import are one transaction; since SPRINT-15 its project settings, milestones and sprints are written first, each in its own transaction (see the JSON import recipe). On both backends, an unredeemed agent-enrollment token minted for the old project is not revoked, but it is bound to that project and is refused against a new project with the same slug (`e11815c0`, see "Redeem failure modes").

**A project with audit-log entries needs a human with billing to delete it (c3cd9384, decided 2026-11-20).** A project's audit log is its money history (decision H6: every rate change and time-entry edit is recorded), and deleting the project erases it on both backends. So when the project has at least one audit entry, `DELETE /projects/{slug}` additionally requires the caller to hold **billing on that project** as a **human**: a `spec-humans` token whose membership of the project has role `manager` or `billing: true` and whose role and groups grant write (the same test as every other money write, see "Project membership roles and the billing permission"). Everyone else who passes the admin gate, including admin agents (even with a billing membership: agents never hold billing) and global or project admins without billing, gets **403** `{"code":403,"status":"Forbidden","message":"This project has audit-log entries. Deleting it erases them, which needs a human caller (spec-humans) with billing on this project."}` and nothing is deleted. Do not retry a 403: the repeat-until-204-or-404 rule above is for 5xx only. A project without audit entries is deleted exactly as before. Agent runs do not count: a project with runs but no audit entries is deleted as before, with no billing check, because runs are not money (decision 2026-11-21, 45429d8a). In `API_KEYS` mode nobody holds billing, so a project with audit entries cannot be deleted through the API; in the open local mode it can. On DynamoDB, an audited write (a rate change, a time-entry edit) cannot land once a DELETE has started: it gets 404 like every other write (see above), so it cannot stop the DELETE part-way. If one committed just before the DELETE marked the project, the DELETE refuses with the same 403 before deleting anything, and the project takes writes again. Memberships are still deleted last, after a final audit re-check, so if an audit entry ever does turn up part-way, the DELETE stops with the 403 and the project, its memberships and all its audit entries remain. Some other contents such as tasks may be gone, the project takes no writes, and only a human with billing can finish the delete. If nobody holds billing on the project any more, a billing grantor (`BILLING_GRANTOR_SUBS`) must grant it first. On Postgres the delete is atomic; if it is blocked by concurrent writes (a deadlock or a lock wait over 5 s) it answers a retry-safe 503 with nothing deleted, so repeat it. **A project holding the audit of a global model price change (7e71f6fa)** — any `model_price` entry, written by `POST /projects/{slug}/model-prices` — additionally needs the global price authority: a global admin (`spec-admins`) who is a billing grantor, with billing on the project. A billing holder without that gets **403** `This project holds the audit log of global model price changes. Deleting it erases them, which needs a global admin (spec-admins) who is a billing grantor, with billing on this project.` and nothing is deleted. It is checked at the same points as the rule above: on DynamoDB, before every sweep until deleting has begun, and on every page of audit entries.

### Milestones — versioned, unlike epics

A **milestone** is a per-project target that sprints aim at ("Client X brand refresh v1"; `SPRINTS_DEEPDIVE.md`
§4.1). Stored on both backends since SPRINT-2; routes since SPRINT-4.

- Fields: `public_id`, `key`, `title`, `description` (or null), `due_date` (`YYYY-MM-DD` or null; informational, nothing
  flips on it), `state` (`open` | `closed`, default `open`), `version`, `created_at`, `updated_at`, `created_by_sub`,
  `created_by_label` (the verified caller, never taken from the body).
- `key` matches `^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$` (no `#`, no spaces), is unique per project (a duplicate is
  **409**, and of several concurrent creates of one key exactly one wins), and is **immutable**. A milestone resolves by
  `key` or `public_id`; a key is tried first, because a key may itself look like a uuid.
- **Unlike epics, milestones carry `version` and honour `If-Match`:** every update bumps `version` (even an empty one),
  and a stale `If-Match` is **412** with nothing written; of several concurrent updates sending the same `If-Match`
  exactly one wins. Without `If-Match` an update never 412s (on DynamoDB it can 503 after its retries; nothing written).
- A **412 or 409 right after a timeout or 5xx may be your own write** that landed: re-read and compare the fields
  you sent before retrying (`created_by_sub` names a Cognito user, which parallel agent instances share).
- No delete: close it (`state: closed`). A project delete removes its milestones.
- **Progress (SPRINT-10):** `GET /milestones/{key}/progress` (read) says how far the milestone is. See "Read
  progress" below.
- **Change feed, export/import, copy (SPRINT-15):** every create and update writes one `entity_type: "milestone"`
  upsert to `GET .../changes` (snapshot = the `GET /milestones/{key}` body; never a tombstone, as there is no
  delete). The JSON export carries every milestone and the import creates the ones the project lacks (an existing
  one is never changed); `copy_backend` copies them. See "Full-fidelity JSON export" under the import recipe.

**HTTP recipe (SPRINT-4).** Reads need `read` on the project; every write needs `write` (decision H-S8 A: agents in
`spec-writers` plan milestones and sprints too). A client token gets 404 (off the client allow-list).

```bash
API=https://api.spec.elasticninja.com/api/v1/projects/$SLUG
curl -s -X POST "$API/milestones" -H "$AUTH" -H 'Content-Type: application/json' \
  -d '{"key":"v1","title":"Spec Server 1.0","due_date":"2027-03-31"}'      # 201, ETag: "v1"
curl -s "$API/milestones?state=open&limit=200" -H "$AUTH"                   # paged list, by key
curl -s -i "$API/milestones/v1" -H "$AUTH"                                  # one, with ETag
curl -s -X PATCH "$API/milestones/v1" -H "$AUTH" -H 'If-Match: "v1"' \
  -H 'Content-Type: application/json' -d '{"state":"closed"}'               # 200, ETag: "v2"
```

- `POST /milestones` takes `key`, `title` (required, no control characters, at most 500), `description`, `due_date`,
  `state`. `PATCH /milestones/{key}` takes any of `title`, `description`, `due_date`, `state`. **Any other body field is
  422**, including `created_by_sub`/`created_by_label`: the creator is always your verified token.
- `If-Match` must be one version: `"v3"`, `v3`, `"3"`, `3`, or the weak `W/"v3"` a compressing proxy may hand you.
  Anything else (`*`, a list, more than 10 digits) is **412** `If-Match must be one version, ...` with nothing
  written: **do not retry that header**, it can never match. A stale version is a different 412, `Version conflict:
  ...`: re-GET and retry. Send the `ETag` of an item response, or `"v<version>"` from its body.
- `PATCH` to `state: closed` while a planned, active or closing sprint targets the milestone is **409**
  `{"code": "milestone_has_open_sprints", ...}` (a string `code`, like `lock_held`). Cancel or close the sprint first.
- `GET /milestones` is paged like `GET /tasks`: `limit` 1-1000 (default 200), `offset`; headers `X-Total-Count`,
  `X-Has-More` and, when more remain, `Link: rel="next"`. Follow `Link` until `X-Has-More` is `false`.

**Read progress (SPRINT-10).** Decisions H-S1 A and H-S2 A. A milestone's progress counts every task whose CURRENT
sprint targets the milestone, in any sprint state: planned, active, closing, closed or cancelled. Tasks are counted
with no weighting.

```bash
curl -s "$API/milestones/v1/progress" -H "$AUTH"
# -> 200 {"milestone":"v1","milestone_id":"<uuid>","title":"Spec Server 1.0","state":"open","due_date":"2027-03-31",
#         "total":42,"done":30,"excluded":2,"open":10,
#         "by_status":{"todo":6,"in_progress":3,"blocked":1,"deferred":0,"other":0},"percent_done":75.0,
#         "by_sprint":[{"sprint":"S12","sprint_id":"<uuid>","name":"Sprint 12","state":"closed",
#                       "start_date":"2027-01-04","end_date":"2027-01-15","total":20,"done":18, ...}, ...]}
curl -s "$API/sprints/S13/progress" -H "$AUTH"
# -> 200 {"sprint":"S13","sprint_id":"<uuid>","name":"Sprint 13","state":"active","kind":"iteration",
#         "start_date":"2027-01-18","end_date":"2027-01-29",
#         "milestone":"v1","total":22,"done":12, ...,"milestone_progress":{...the body above...}}
```

- The counts are `total` (tasks in scope), `done`, `excluded` (`cancelled` + `superseded`, kept out of the
  denominator) and `open` (everything else). `by_status` splits `open` into `todo`, `in_progress`, `blocked`,
  `deferred` and `other` (a stored status outside the enum, which only a DynamoDB import can write; usually 0). Every
  key is always present, and they always sum to `open`.
- `percent_done` is `100 * done / (total - excluded)`, rounded to one decimal. It is `null` when nothing is countable.
- `by_sprint` lists every sprint that targets the milestone, including empty ones, in sprint-list order.
- A sprint's own counts are its current tasks. They equal its `by_sprint` row. The sprint body also carries its
  `start_date` and `end_date`. For the backlog sprint, `milestone` and `milestone_progress` are null (on DynamoDB also
  if the milestone item is missing after a bad import). `state` is the MILESTONE's state (`open`/`closed`) in the
  milestone body, and the SPRINT's state in the sprint body and in each `by_sprint` row.
- **What stays in scope.** A task finished in a closed sprint keeps that sprint, so done work stays counted. Carried-over
  work moves to a sprint of the same milestone and stays counted. A task moved to another milestone's sprint, or to
  the backlog, leaves scope. Work that is in no sprint is not counted, so progress reads high early on. Plan future
  work into `planned` sprints of the milestone.
- Progress is computed on every read and is strongly consistent on both backends. A completion shows up at once. A
  task moved during the read is counted once; on DynamoDB a read that keeps changing is a **503**: retry.
- **The response is small, but the read is not cheap.** On DynamoDB it reads about one read unit per task in scope,
  so a 2,000-task milestone costs about 20 BatchGetItem calls and about 2,100 strongly consistent read units. Call it
  at most once per page load, never on a timer (an `If-None-Match` saves nothing: the server still reads it all). The
  body is about 0.5 KB per sprint. A live view should add up its
  delta-synced task rows instead. The two routes share a per-person budget (30 calls a minute): over it,
  **429** with `Retry-After`.
- Unknown milestone or sprint: **404**. Both routes need `read`. They are off the client allow-list, so a client
  token gets **404**.

### Sprints — versioned, one active per project

A **sprint** is a per-project iteration (`SPRINTS_DEEPDIVE.md` §4.2–§4.3, decisions H-S4/H-S5 accepted 2026-11-21).
Stored on both backends since SPRINT-3; routes since SPRINT-4. What is fixed:

- Fields: `public_id`, `key` (same shape as a milestone key, immutable), `name`, `goal` (or null), `start_date`,
  `end_date`, `state`, `kind`, `milestone` (the target milestone's key), `carry_over_to`, `closed_at`, `version`,
  `created_at`, `updated_at`, `created_by_sub`, `created_by_label`.
- `kind: "iteration"` targets exactly one **open** milestone and needs both dates (`end_date >= start_date`).
  `kind: "backlog"` is the project's single `key: "backlog"` sprint ("nobody has scheduled this"): created on first
  use, no milestone, no dates, always `state: "active"`, never started, cancelled or closed. The key `backlog` (any
  case) is reserved.
- States: `planned → active` (start), `planned → cancelled` (cancel) and `active → closing → closed` (close,
  SPRINT-9; "Close a sprint" below). Nothing flips on dates. **At most one `active` or `closing` iteration per project**, also under a race:
  the loser gets **409** `sprint_active_exists` naming the active sprint.
  "The current sprint" is the `kind: "iteration"` one in `active`/`closing`; filtering on `state: "active"` alone also
  returns the backlog.
- `name`/`goal` change any time; dates only while `planned` or `active` (else **409** `sprint_not_open`); the milestone
  only while `planned` (**409** `sprint_not_planned`). A sprint cannot target a closed milestone (**409**
  `milestone_closed`), and **a milestone cannot be closed while a planned, active or closing sprint targets it**
  (**409** `milestone_has_open_sprints`); both checks are atomic with the write.
- Like milestones: `version` + `If-Match` (412), resolution by `key` then `public_id`, no delete (cancel it), removed
  with the project. **SPRINT-15:** every create (the backlog's included), update, start, cancel and close step
  (`closing`, then `closed`) writes one `entity_type: "sprint"` upsert to `GET .../changes` (snapshot = the
  `GET /sprints/{key}` body); export/import and `copy_backend` carry sprints in their state, the active one taking
  the destination's single active slot.

**HTTP recipe (SPRINT-4).** Same permissions, `If-Match` rule, unknown-field 422 and paging as milestones above.
History (SPRINT-7), items (SPRINT-8) and close (SPRINT-9) are below; progress (SPRINT-10) is under "Read progress"
above.

```bash
curl -s -X POST "$API/sprints" -H "$AUTH" -H 'Content-Type: application/json' \
  -d '{"key":"S12","name":"Sprint 12","milestone":"v1","start_date":"2027-01-04","end_date":"2027-01-15"}'
                                                                            # 201 planned, ETag: "v1"
curl -s -X POST "$API/sprints/S12/start" -H "$AUTH" -H 'If-Match: "v1"'    # 200 active, ETag: "v2"
curl -s "$API/sprints?state=active,closing&kind=iteration" -H "$AUTH"       # the current sprint, active or closing ([] if none)
curl -s -X POST "$API/sprints" -H "$AUTH" -H 'Content-Type: application/json' \
  -d '{"kind":"backlog"}'                                                   # 200, the backlog sprint
```

- `POST /sprints` with `kind` omitted (or `iteration`) needs `key`, `name` (no control characters, at most 200),
  `milestone`, `start_date`, `end_date`; `goal` is optional. **404** `Milestone not found.` for an unknown milestone,
  **409** `{"code": "milestone_closed"}` for a closed one, **409** `{"code": 409, "message": "Sprint 'S12' already
  exists."}` for a duplicate key, **422** for `backlog` as a key. `{"kind": "backlog"}` alone (any other field is 422)
  returns the project's backlog sprint with **200**, creating it on first use; every call returns the same one.
- `PATCH /sprints/{key}` takes `name`, `goal`, `start_date`, `end_date`, `milestone`; `key`, `kind`, `state` and anything
  else are 422. State changes only through `POST /sprints/{key}/start` (no body), `POST /sprints/{key}/cancel` and
  `POST /sprints/{key}/close` (optional body `{"carry_over_to": ..., "confirm_cross_milestone": true}`); send `If-Match`.
- Every sprint 409 carries a **string** `code`: `sprint_active_exists` (with `active_sprint`, the active sprint's key),
  `sprint_not_planned`, `sprint_not_open`, `sprint_is_backlog`, `milestone_closed`, and from close/cancel
  `sprint_not_active`, `close_in_progress` and `carry_over_cross_milestone`; their 422s carry `carry_over_target_required` or
  `carry_over_target_invalid`. A duplicate key is the plain numeric-`code` 409.
- `GET /sprints` is paged (as above) and filters on `state`, `kind` and `milestone`; order is the backlog first, then
  `start_date`, then key. **The current sprint is the iteration in state `active` or `closing`**; `?state=active`
  alone also returns the backlog sprint, which is always active.
- **`state` takes a comma-separated list**, so `?state=active,closing&kind=iteration` returns the current sprint in one
  query, with no window between two GETs in which a close moves it from one answer to the other. Each value must be one of
  `planned`, `active`, `closing`, `closed`, `cancelled`, with no spaces and at most five items (anything else, or an
  empty item as in `active,`, is **422**); a repeat is ignored, and the order is the same as above whichever order you
  list the states in. A single value works
  as before. Same on both backends.
- **Retrying a start (or a create) after a timeout or 5xx.** Your first call may have landed. **Always send `If-Match`
  on start and cancel**: without it a retried start answers **409** `sprint_not_planned` whether your first call landed
  or not. With it, a retry answers **412**. Then `GET /sprints/{key}` and decide by the OUTCOME, not by who did it
  (there is no `started_by`): `state: "active"` means the start you wanted is done, so carry on (even if `version` is
  higher: someone may have renamed it since); `state: "planned"` at a higher version means someone changed it, so
  re-read and decide; `state: "cancelled"` means stop; **409** `sprint_active_exists` naming a different sprint is a
  real loss. For a retried create that answers 409, GET the key and **compare every field you sent** (name,
  milestone, dates, goal): `created_by_sub` identifies a Cognito user, not an agent instance, and parallel instances of
  one role share a user (in open local or `API_KEYS` mode it is null).
- **A start is undone only by closing.** Cancel works only on a planned sprint; an active sprint holds the project's
  single active slot until it is closed (below). Start deliberately, with `If-Match`.
- Text fields refuse NUL and lone surrogates (422, on both backends); `title` and `name` also refuse control,
  bidi-override, zero-width and line-separator characters. `start` takes no body, `cancel` takes only
  `carry_over_to`, and `close` takes only `carry_over_to` and `confirm_cross_milestone` (a JSON boolean): an absent body
  or `{}` is fine, any other JSON field (such as `version`) or a JSON `null` is 422, and a non-JSON body is ignored. Use `If-Match`.

**Close a sprint, with carry-over (SPRINT-9).** Close ends an active sprint and moves its UNFINISHED tasks to the
next sprint; cancel does the same for a planned sprint (decision H-S10 A; `SPRINTS_DEEPDIVE.md` §5.3).

```bash
curl -s -X POST "$API/sprints/S12/close" -H "$AUTH" -H 'If-Match: "v2"' -H 'Content-Type: application/json' \
  -d '{"carry_over_to":"S13"}'          # 200 {...sprint, "state":"closed", "carried":7, "stayed_done":12,
                                       #      "stayed_excluded":1, "complete":true}, ETag: "v4"
curl -s -X POST "$API/sprints/S12/close" -H "$AUTH" -H 'If-Match: "v2"'      # no target: the default (below)
curl -s -X POST "$API/sprints/S14/cancel" -H "$AUTH" -H 'If-Match: "v1"' \
  -H 'Content-Type: application/json' -d '{"carry_over_to":"backlog"}'       # planned -> cancelled, same sweep
```

- **What moves.** Every task of the sprint that is NOT `done`, `cancelled` or `superseded` moves to `carry_over_to`
  (whatever its status or owner; a claimed task keeps its lease). Each move bumps the task's `version` (a stale
  `If-Match` on it is then 412: re-read), appends a history interval (`left_reason: carried_over`, or
  `sprint_cancelled` for a cancel) and a change-feed entry. Finished tasks STAY, so a done task's sprint is the one
  it was finished in. An epic with a carried task joins the target; its membership of the old sprint stays.
- **The target.** `carry_over_to` is a sprint key, public_id or `backlog`, and must be open (`planned`/`active`, or
  the backlog; else **409** `sprint_not_open`). Omitted: the ONE other `planned` sprint of the same milestone, if
  there is exactly one. Omit the field to get that default: a JSON `"carry_over_to": null` is **422** (a validation
  error on `carry_over_to`, nothing written), never read as omitted, on close and cancel alike. With no target and unfinished work: **422** `{"code": "carry_over_target_required"}`, nothing
  written (never a guess between several). With nothing unfinished no target is needed (`carry_over_to: null`). One
  exception to "nothing written": if unfinished work appears just after such a target-less start (a task reopened, or
  joined, at the same moment), the same 422 carries `"state": "closing"` (or `"cancelled"`): the sprint did change, and a
  re-send with `carry_over_to` finishes it.
  Unknown target, or the sprint itself: **422** `carry_over_target_invalid`.
- **Leaving the milestone needs a confirmation (close only).** A `close` whose target is the backlog or a sprint of
  another milestone (an unknown milestone on either side counts as different, then `milestone` or `target_milestone` is null) is **409**
  `{"code": "carry_over_cross_milestone", "carry_over_to": "<target>", "milestone": "<this>", "target_milestone": "<its>"}`
  and no task or sprint-close state is written (a fresh close stays `active`; a resume stays `closing` with its recorded target; resolving `backlog` may create the backlog sprint, as any reference to it does). Send
  `{"carry_over_to": "backlog", "confirm_cross_milestone": true}` (JSON boolean only; anything else is 422) to do it.
  It applies to a fresh close AND to every re-send of a resume (the confirmation is not recorded), checked after
  the `If-Match` (412, fresh close only) and target checks (422/409 above). It is not checked when no target applies, and
  the same-milestone default never triggers it. **Cancel** does not take the field (422: unknown field) and
  never asks.
- **Close** is `active → closing → closed` and bumps `version` twice (`closed_at` set). While `closing` nothing can
  join the sprint (409 `sprint_not_open`), it still holds the project's active slot and its milestone cannot close.
  At `closed` the slot is free: `?sprint=active` is empty and another sprint can start, on both backends. Only an
  active sprint closes: **409** `sprint_not_active` otherwise (`sprint_is_backlog` for the backlog). **Cancel** is
  `planned → cancelled` (one `version` bump), then the same sweep. A resume that replaces the target (below) bumps
  `version` once more.
- **It is resumable, so re-send it.** The sweep works in chunks (up to 10 tasks per transaction), and one request
  spends about 8 seconds on it. Which tasks a partial sweep moved first is unspecified. **202** with `"complete": false` (state `closing`, or `cancelled` with tasks left) means
  out of time: re-send the SAME request. So does a **503** or a timeout: every chunk that committed is kept, nothing
  half-moved. A re-send resumes with the RECORDED `carry_over_to` and does not check `If-Match` (the close was
  already decided); `carried` counts THIS request's moves. A different target while the recorded one is still open
  is **409** `{"code": "close_in_progress", "carry_over_to": "<recorded>"}`; if the recorded target was closed or
  cancelled meanwhile, the one you send (or the default) replaces it. Once finished, a re-sent close is **409**
  `sprint_not_active` and a re-sent cancel **409** `sprint_not_planned`: GET the sprint, `closed`/`cancelled` means
  done.
- A task reopened after its sprint closed stays, open, in the closed sprint; move it with a PATCH of `sprint`. A task
  reopened in a CANCELLED sprint is different: a re-sent cancel sweeps it (with the same target rules).

**Put a task in a sprint (SPRINT-5).** A task is in at most ONE sprint at a time (decision H-S3 A). Send `sprint` on
`POST /tasks` or `PATCH /tasks/{id}`: a sprint key (or its `public_id`), `"backlog"` (the backlog sprint, created on
first use) or `null` (no sprint). Every task response, list rows included, carries `sprint` (the KEY, or null) and
`sprint_entered_at` (when it joined; null without a sprint); so does the task's change-feed snapshot.

```bash
curl -s -X POST "$API/tasks" -H "$AUTH" -H 'Content-Type: application/json' \
  -d '{"title":"cache rule previews","sprint":"S12"}'                       # 201, "sprint": "S12"
curl -s -X PATCH "$API/tasks/<id>" -H "$AUTH" -H 'If-Match: "v1"' -H 'Content-Type: application/json' \
  -d '{"sprint":"backlog"}'                                                 # 200, moved; ETag: "v2"
```

- Only a `planned` or `active` sprint (or the backlog) can be joined: **409** `{"code": "sprint_not_open", "sprint":
  "<key>"}` for a closing, closed or cancelled one, checked atomically with the write. An unknown sprint is **404**
  `Sprint not found.`; a malformed value is **422**. Nothing is written on any of these.
- A move is an ordinary task PATCH: it bumps `version`, honours `If-Match` (**412**) and the ownership guard (**409**
  `lease_not_held`). On a PATCH an unknown sprint is reported before a stale `If-Match`, and `sprint_not_open` after it.
- **Sending the sprint the task is already in changes nothing and is never refused**, even when that sprint has since
  closed, so a client that sends the whole form back is safe. Leaving a sprint is always allowed.
- Each move appends one closed interval to the task's **sprint history** (which sprint, when it joined and left, why:
  `moved`, `removed` or `deleted`, and the version before the move), atomically with the move. Deleting a task closes
  its interval as `deleted`. History is append-only; read it with "Read sprint history (SPRINT-7)" below.
- `claim-next`, `renew`, `release`, `complete`, `/status` and imports never change a task's sprint.

**Put an epic in sprints (SPRINT-6).** An epic may be in SEVERAL sprints at once (it normally spans iterations;
decision H-S3 A). Epics carry no `version`, so the set is never PATCHed (a `sprints` field on `PATCH /epics/{key}` is
**422**): change it with two idempotent calls, or give the starting set on create.

```bash
curl -s -X POST "$API/epics" -H "$AUTH" -H 'Content-Type: application/json' \
  -d '{"key":"RULEPERF","title":"Rule performance","sprints":["S12"]}'   # 201, "sprints": ["S12"]
curl -s -X POST "$API/epics/RULEPERF/sprints" -H "$AUTH" -H 'Content-Type: application/json' \
  -d '{"sprint":"S13"}'                                                  # 200, "sprints": ["S12","S13"]
curl -s -X DELETE "$API/epics/RULEPERF/sprints/S12" -H "$AUTH"           # 200, "sprints": ["S13"]
```

- Every epic response (`GET /epics`, `GET /epics/{key}`, create, PATCH) and the epic's change-feed snapshot carry
  `sprints`: the current sprint keys, sorted (`[]` for none).
- `POST .../epics/{key}/sprints` takes `{"sprint": "<key, public_id or backlog>"}`. Already a member: **200**, nothing
  written, never refused (whatever the sprint's state). Otherwise only a `planned` or `active` sprint (or the backlog)
  can be joined: **409** `{"code": "sprint_not_open"}`. Unknown epic or sprint: **404**; a null or malformed sprint:
  **422** (checked first, before the epic is looked up).
- `DELETE .../epics/{key}/sprints/{sprint}`: not a member: **200**, nothing written. Leaving is always allowed and
  appends one closed interval (`removed`) to the epic's sprint history, atomically with the change.
- `POST /epics` may carry `"sprints": [...]` (at most 20; the same open rule, 404 and 409; duplicates collapse).
- Retrying either call after a timeout is safe: both are set operations, so a repeat answers 200 with the same set.

**Read sprint history (SPRINT-7).** Three paged reads (`limit` 1-1000, default 200, `offset`; follow `Link` until
`X-Has-More` is false; `X-Total-Count` is the row count). Each row: `entity_type` (`task`/`epic`), `entity_id` (the
public_id; outlives the entity), `entity_key` (display, as of the move), `sprint`, `sprint_id`, `joined_at`,
`left_at`, `left_reason` (`moved`, `removed`, `deleted`, `carried_over` and `sprint_cancelled` (SPRINT-9); later
`backfill`),
`to_sprint`, `actor_sub`/`actor_label` (the verified mover; the label is display only; **both null unless you hold
billing on the project or it is your own move**, the status-history rule, because a move can ride in the same PATCH as
a status change), `entity_version` (tasks: the version before the move).

```bash
curl -s "$API/tasks/RULEPERF-10/sprint-history" -H "$AUTH"   # closed intervals, then the open one
curl -s "$API/epics/RULEPERF/sprint-history" -H "$AUTH"      # one open row per current sprint
curl -s "$API/sprints/S12/history?kind=task&start=2027-01-01T00:00:00Z" -H "$AUTH"   # past members
```

- `GET /tasks/{id}/sprint-history` and `GET /epics/{key}/sprint-history`: oldest first; the row(s) with `left_at:
  null` are the CURRENT membership (one for a task, one per sprint for an epic). Strongly consistent on both backends,
  and never torn by a concurrent move (re-read and retried; a **503** if it kept changing: retry).
  **404** for an unknown entity, including a deleted task (its history is kept but answers like a task that never
  existed).
- `GET /sprints/{key}/history`: the PAST members (closed rows only) of one sprint, by `left_at`; `kind=task|epic`,
  `start`/`end` (with a zone) bound `left_at`. Current members are not here (see the task list's sprint filter). On
  DynamoDB this reads a secondary index, so a move made a moment ago can be missing briefly; Postgres is immediate.

**List a sprint's current members (SPRINT-8).**

```bash
curl -s "$API/tasks?sprint=S12&status=todo" -H "$AUTH"      # task-list rows in S12, ANDed with other filters
curl -s "$API/tasks?sprint=active" -H "$AUTH"               # the active (or closing) iteration's tasks ([] if none)
curl -s "$API/tasks?sprint=none" -H "$AUTH"                 # tasks in no sprint at all
curl -s "$API/epics?sprint=S12" -H "$AUTH"                  # epics in S12 now
curl -s "$API/sprints/S12/items?kind=task&status=todo" -H "$AUTH"   # same task rows as ?sprint=S12
curl -s "$API/sprints/S12/items?kind=epic" -H "$AUTH"       # S12's epics
```

- `?sprint=` on `GET /tasks` takes a sprint key (or public_id; `backlog` included), `none` (no sprint) or `active` (the
  project's active-or-closing iteration; an empty page when there is none). It is applied before `limit`/`offset`, so
  `X-Total-Count`, `Link` and `X-Has-More` describe the filtered set. An unknown sprint is **404**, a malformed value
  **422**. `none` and `active` are keywords, so they (and `backlog`) cannot be used as a sprint key (**422** on create).
- `GET /sprints/{key}/items` returns the sprint's CURRENT members, paged like the task list: `kind=task` (default,
  takes `status`) gives task-list rows (no `notes`/`commits`), in task-list order; `kind=epic` gives epic rows.
  `status` with `kind=epic` is **422**; an unknown sprint is **404**.
- `?sprint=` on `GET /epics` takes the same values (`none` = epics in no sprint).
- A sprint key, `backlog` or `active` filter, `GET /sprints/{key}/items` and `GET /epics?sprint=` are strongly
  consistent on both backends (on DynamoDB the task filter reads the sprint's pointer items and fetches only those
  tasks, never the whole task list). `?sprint=none` on the task list, like the unfiltered list, is eventually
  consistent on DynamoDB. `?sprint=` is not available to client (portal) callers: **422**. `active` is resolved once
  per request: a sprint closing during the read can give a page of its members or an empty page.

### Per-user project folders (`/me/project-folders`) — `If-Match` is REQUIRED here

Each caller has ONE private folder layout grouping the projects they can see (the dashboard's
drag-into-folders on the projects screen). It is keyed on the **verified caller identity** — the
Cognito token's `sub`, never anything in the request — so you can only ever read or replace your
own. With Cognito auth off (local dev, or shared `API_KEYS`) there is no per-user identity and every
caller shares the single principal `local` — in `API_KEYS` mode folders are therefore **shared by
every key holder, not private**. Any role (reader/writer/admin) may manage its own
layout. Unlike tasks, `If-Match` is **mandatory** on the write:

```bash
curl -si $B/me/project-folders
# -> 200, ETag: "v0"   {"folders":[],"version":0}            # never saved yet

curl -s -X PUT $B/me/project-folders -H 'If-Match: "v0"' -H 'Content-Type: application/json' \
  -d '{"folders":[{"name":"Work","projects":["corsearch","spec-server"]},{"name":"Later"}]}'
# -> 200, ETag: "v1"
#    {"folders":[{"id":"<uuid>","name":"Work","position":0,"projects":["corsearch","spec-server"]},
#                {"id":"<uuid>","name":"Later","position":1,"projects":[]}],"version":1}
```

- `PUT` replaces the **whole** layout. No `If-Match` → **428**; a stale one → **412** (re-GET, merge,
  retry). Of concurrent PUTs on one version exactly one wins. Use `"v0"` for the first save. A weak
  `W/"v<n>"` (what Cloudflare hands back on a compressed response) is accepted as `"v<n>"`.
- A folder `id` that is a valid UUID is kept, **normalised** to canonical lowercase 8-4-4-4-12 (so an
  uppercase or `{braced}` id comes back in canonical form — track folders by the id the server
  returns); omit it and the server assigns one. Array order is authoritative — `position` is accepted
  (so a GET body can be PUT back verbatim) but renumbered 0..n-1. A name is stored and returned exactly
  as sent minus surrounding whitespace — never case-folded or Unicode-normalised.
- **422** on: more than 100 folders; a name not 1–64 chars after trimming, or containing a control,
  lone-surrogate, private-use, line/paragraph-separator or format character (bidi overrides,
  zero-width and other invisible characters; ZWJ and tag characters, which emoji need, are allowed); two names equal case-insensitively after NFC; a slug not matching `[A-Za-z0-9][A-Za-z0-9._-]{0,63}`;
  a project in more than one folder (or twice in one); more than 2000 slugs in total; a duplicate or
  non-UUID `id`; any unknown field. There is no nesting. On this route the 422 body carries a
  human-readable top-level `message` (the first problem, e.g. `"'Bad Slug' is not a valid project
  slug."`) alongside the usual `errors` tree; 412 and 428 carry `message` too.
- **Visibility is checked at read time** with the same rule as `GET /projects` (membership when
  project isolation is enforced, everything when it is not). A slug you cannot currently see —
  whether it exists or not — is silently **dropped** from a `PUT` request and filtered out of every
  response, so a response never reveals a project's existence and a revoked membership or deleted
  project simply disappears. Saving while access is revoked does **not** lose the filing: a stored
  project that still exists but is hidden from you stays in its folder (matched by `id`) and
  reappears when access returns — unless you deleted that folder, the project was deleted, or keeping
  it would pass the 2000-slug cap, in which case it is dropped silently. Projects in no folder are
  "unfiled": derive them from `GET /projects`. A project created a moment ago may not yet be
  visible on DynamoDB (index lag) and be dropped from that PUT — re-file it.
- No event is emitted: it is personal data, and event streams are per-project and readable by
  every member.

## Filtering ("my specs" and more)

```
GET /projects/{slug}/tasks?owner=alice          # one agent's specs
GET /projects/{slug}/tasks?status=in_progress
GET /projects/{slug}/tasks?epic=RULEPERF&priority=P0
GET /projects/{slug}/tasks?tag=needs-approval
GET /projects/{slug}/tasks?q=preview            # free-text on title/description
GET /projects/{slug}/tasks?client=<uuid>        # effective client (CLIENT-5; see "Clients")
GET /projects/{slug}/tasks?sprint=S12           # in sprint S12 now; also backlog | none | active (SPRINT-8)
```

`limit` (default 200, max 1000) and `offset` (default 0) paginate every filtered result.

### List rows omit `notes` and `commits`

`GET /projects/{slug}/tasks` (the list endpoint, with or without filters) returns each row
**without** the `notes` and `commits` keys — they are **absent**, not empty arrays. Don't read
`row.get("notes", [])` as "this task has no notes": it will silently return `[]` on every row,
whether or not notes exist. Fetch `GET /projects/{slug}/tasks/{id}` for one task to get its
`notes` and `commits` populated in full — that is now the only place they come from on a task
response. Every other single-task response still carries both in full: create (`POST .../tasks`),
`PATCH .../tasks/{id}`, `claim-next`, and `complete`.

This is the list *projection* (OpenAPI component `TaskListOut`) vs. the detail shape (`TaskOut`).
`notes`+`commits` were measured as the dominant share of a list page's bytes, so dropping them
from the list row keeps more real task rows inside `LIST_MAX_BYTES` before a page gets trimmed
(see "Paging correctly" below) — it does not remove the byte budget, and it does not change
`limit`/`offset` or the truncation headers. In particular, `limit=1000` (the max) is still **not**
a safe way to "get it all in one call": at the ~2,930 B/row measured on production-shaped rows
that is ~2.93 MB against the 3,000,000-byte budget, a margin of about 2% — and 2,930 is an
*average*, so a project with heavier-than-average rows trims at `limit=1000` anyway. Handle
`X-Has-More` whatever `limit` you pick.

### Paging correctly — a bare array is not proof you've seen everything

The response body is unchanged: a bare JSON array, on purpose (four external consumers parse it as
one — no envelope, ever). Truncation is signalled entirely via response headers:

```bash
curl -si "$B/projects/corsearch/tasks?status=todo&limit=200" | grep -i '^x-has-more\|^x-total-count\|^link:'
# X-Has-More: true
# X-Total-Count: 308
# Link: </api/v1/projects/corsearch/tasks?status=todo&limit=200&offset=200>; rel="next"
```

- **`X-Has-More: true|false`** — always present, on every page, and **exact** (the server
  over-fetches one extra row to determine it). This is the correct loop terminator.
- **`X-Total-Count`** — count matching the filter, ignoring `limit`/`offset`. A recent snapshot,
  **not** atomic with the page — advisory (progress/UI) only. **Never** use it to decide "have I
  seen everything"; use `X-Has-More`.
- **`Link: <...>; rel="next"`** — present only when `X-Has-More` is `true`. A relative
  URI-reference; follow it verbatim for the next page (it already carries the right `offset`).
- **From browser JS (cross-origin), all three are readable only because they are listed in
  `Access-Control-Expose-Headers`.** Against the deployed API that list comes solely from API
  Gateway's gateway-managed CORS (`infra/terraform/apigw.tf` → `expose_headers`), which *replaces*
  any CORS headers the Lambda returns; self-hosted, it comes from `CORS_EXPOSE_HEADERS` (README →
  "Configuration"). A header missing from that list is silently invisible to `fetch()` — it looks
  exactly like a server that never sent it, so check there first before debugging the server.

**A page can come back SHORTER than `limit`.** There's a response byte budget
(`LIST_MAX_BYTES`, default 3,000,000 — see README → "Configuration") that trims a page rather than
ever emitting a body that would exceed the deployed Lambda's 6 MB response cap; this is
data-dependent (large notes/descriptions), so it doesn't trip at a fixed row count. Consequently:

- **Never compute the next offset from `limit` or from `X-Total-Count`.** Follow `Link`, or use
  `offset + len(page)`. A consumer striding by `limit` silently skips rows once a page is trimmed.
- **A bare list call is not proof of absence.** Checking "does this task already exist?" or "have I
  read the whole backlog?" against one `GET .../tasks` page is unsound unless `X-Has-More` is
  `false` — a consumer that read 200 of 308 tasks and reported that as the whole backlog is exactly
  the bug this header exists to catch (four independent reports of it). Keep paging with `Link` (or
  `offset + len(page)`) until `X-Has-More: false` before concluding a task doesn't exist.
- **Offset paging is not a snapshot.** Concurrent inserts/deletes/reprioritisation can duplicate or
  skip rows across a walk. For an exact feed, use the cursor-based `GET .../changes?since=`
  (`seq`-ordered, UI-DELTA-5) instead of walking `tasks`/`events` by offset.

## Relations

```bash
curl -s -H 'Content-Type: application/json' \
  -X POST $B/projects/corsearch/tasks/RULEPERF-10/relations \
  -d '{"target":"RULEPERF-4","kind":"supersedes"}'   # blocks | supersedes | relates | follow_up
```
`supersedes` also sets the target's status to `superseded` and links it back.
It also **clears the target's `owner` and lease** (a superseded task is finished — an agent that had
claimed it loses it from `?owner=<me>` and can no longer renew it) and **bumps the target's `version`**
by one, with a change-feed entry for the target, identically on both backends. Re-sending an edge
that already exists leaves the target untouched. So an `If-Match` you hold for the target is stale
after a supersede — re-read it before the next mutation.
A concurrent write to the target is absorbed (Postgres waits on the row lock; DynamoDB re-reads
and retries). Only under sustained contention or throttling can DynamoDB return **503**, with nothing
written — retry it; re-sending an edge that now exists is a no-op for the target.

Remove one edge (the reverse of the create above) — `target` and `kind` are **required query
parameters**, not a JSON body:

```bash
curl -si -X DELETE \
  "$B/projects/corsearch/tasks/RULEPERF-10/relations?target=RULEPERF-4&kind=supersedes"
# 204 No Content
```
Requires `write` — the same permission that deletes the whole task. **204** whether or not a
matching edge existed, so a retried `DELETE` is safe (idempotent). **404** if either `RULEPERF-10`
or `target` doesn't resolve to a task — a typo is always caught, never silently treated as "no such
edge". **422** on an invalid/missing `target`/`kind`. The edge is identified by its full key
`(source, target, kind)` — with both `A blocks B` and `A relates B` present, deleting `kind=blocks`
leaves `relates` intact. On DynamoDB an edge is stored as a mirrored pair (outgoing + incoming); the
delete removes both directions in one transaction, so it disappears from the source's outgoing list
AND the target's incoming list. Deleting a `supersedes` edge clears the destination task's
`superseded_by` pointer but **deliberately leaves its status at `superseded`** — same as the
`delete_task` cascade below, move it back explicitly with `POST /tasks/<id>/status
{"status":"todo","reopen":true}` if you want it worked on again.

Deleting a task removes every relation edge touching it, in both directions, so a neighbour's
`GET .../relations` never shows an edge to a deleted task. A deleted task's time entries and status
history survive the delete and stay attributed (in billing reports) to the client it had when it was
deleted: its own override, else its epic's current client, else the project's. Tasks deleted before
deleted-task records existed (alembic `n9deletedtasks`) have none and still fall back to the project's
client. If the deleted task had superseded
another, the superseded task's status stays `superseded` — it does not revert to `todo`; move it
back explicitly with `POST /tasks/<id>/status {"status":"todo","reopen":true}` if you want it worked on again.
Relation data written before that cleanup landed in `delete_task` may still contain stale edges
or a stranded `superseded_by` pointer; `scripts/reconcile_ghost_relations.py` (dry-run by default)
sweeps and cleans them in bulk. For a single known edge, `DELETE .../relations?target=...&kind=...`
above also repairs a stranded `superseded_by` pointer as a side effect — it clears the pointer
whenever it still names the source, even if no matching relation row remains to delete.

List every relation touching a task, in both directions:

```bash
curl -s $B/projects/corsearch/tasks/RULEPERF-10/relations
```
Each entry has `direction` (`outgoing` if this task is the source of the edge, `incoming` if it's
the target), `kind`, `task` (the *other* task's display id), and `created_at`. Empty array if the
task has no relations — this is the only way to read relations back; there's no separate
project-wide relations listing endpoint.

## Notes (comments on a task)

Attach timestamped free-text notes to a task — investigation findings, context, hand-off detail.
They're append-only and show up on the task (`GET .../tasks/<id>` includes a `notes` array). A
task's notes do **not** appear on `GET .../tasks` list rows — see "Filtering" → "List rows omit
`notes` and `commits`" — only `GET .../tasks/<id>` or the dedicated notes endpoints below return
them.

```bash
curl -s -X POST $B/projects/corsearch/tasks/RULEPERF-1/notes \
  -H 'Content-Type: application/json' \
  -d '{"body":"DLQ root cause is the Athena CSV race; see request id abc","author":"alice"}'

curl -s $B/projects/corsearch/tasks/RULEPERF-1/notes     # one task's notes, oldest first
```

Adding a note also emits a `note` event into the project's stream; its `payload` is `{"visibility": "<the
note's visibility>"}`.

Every note has a `visibility`: `internal` (the default when you omit it; staff and agents only) or `client`
(also shown to a client principal who can see the task or epic). Send it on `POST .../tasks/<id>/notes` and
`POST .../epics/<key>/notes`, for example `{"body":"...","author":"alice","visibility":"client"}`. Any other
value, including `null` or an empty string, is a `422`. It cannot be changed after the note is written (notes are
append-only). Existing notes are all `internal`. A client-role caller is only ever given `client` notes, and
sees only `body` and `created_at` for each. Only a **human** caller may write a `client` note (the verified
`spec-humans` marker; true in local auth-off mode, false with static `API_KEYS`); an agent gets `403 {"message":
"Only a human may write a note clients can see (visibility 'client')."}` and should post `internal`.

**Who wrote it (L8).** Each note returns `author` and `author_label`. Against the deployed (Cognito) server,
`author` is your **verified** Cognito username, whatever the body said; on the deployed pool that username is your
`sub`, an opaque id, not your agent name. The `author` you send is kept as `author_label`, an unverified display
label. So keep sending `"author":"<role>"`: when a caller posts a read-only gate's verdict on its behalf
(`"author":"reviewer"` with the caller's token), the note reads `author: "<the caller's sub>"`, `author_label:
"reviewer"`, and the dashboard shows "reviewer (via 3f2a1b2c…)" with the full id in the tooltip. Read
`author_label` (falling back to `author`) for "which role said this"; read `author` for "who actually posted
it". With auth off or static `API_KEYS` nothing changes: `author` is the value you sent and `author_label` equals
it. `author_label` is not a request field (sending it is a `422`); `author` is at most 256 characters. Notes
written before this change have `author_label: null`.

**Epic-level notes** (a journal about an epic, not just its tasks):

```bash
curl -s -X POST $B/projects/corsearch/epics/RULEPERF/notes \
  -H 'Content-Type: application/json' \
  -d '{"body":"descoped the ablation sub-epic for v1","author":"planner"}'
curl -s $B/projects/corsearch/epics/RULEPERF/notes      # this epic's notes
```

**List notes across the whole project** (newest first), with filters. The feed merges task and
epic notes; each row is tagged with `scope` (`task`/`epic`) and its `task` or `epic` key:

```bash
curl -s "$B/projects/corsearch/notes"                       # all notes (tasks + epics)
curl -s "$B/projects/corsearch/notes?scope=epic"            # epic notes only
curl -s "$B/projects/corsearch/notes?scope=task"            # task notes only
curl -s "$B/projects/corsearch/notes?author=feature-runner" # by author
curl -s "$B/projects/corsearch/notes?task=RULEPERF-1"       # one task
curl -s "$B/projects/corsearch/notes?epic=RULEPERF"         # one epic
curl -s "$B/projects/corsearch/notes?since=2026-06-30T17:00:00&limit=50"
```

Each row carries `scope`, `task`, `epic`, `author`, `author_label`, `body`, `visibility`, and `created_at`.
`?author=` matches the verified `author` **or** the `author_label`, so `?author=reviewer` still finds a gate's
notes posted by its caller.

## Status keywords

```bash
curl -s -H 'Content-Type: application/json' \
  -X POST $B/projects/corsearch/tasks/EC2-PROD-SCALE/status \
  -d '{"status":"blocked","note":"blocked on RISE AWS access","agent":"alice"}'
```
Statuses: `todo`, `in_progress`, `blocked`, `deferred`, `done`, `superseded`, `cancelled`.

`/status` is ownership-guarded: on a task held by another owner it returns **409** `{"code":"lease_not_held"}` and
writes nothing. Assert yourself with the optional body field `agent` (`{"status":"blocked","agent":"<your-slug>"}`);
without it the verified identity is used, which on the deployed server is not your slug. A task with no owner, or a
finished one (`done`/`superseded`/`cancelled`, so a reopen works for anyone with write), needs no assertion.
Project `admin`/`manager` members and global `spec-admins` are exempt. `If-Match` does NOT exempt `/status`; take
the task over with a release first.

**Reopening a finished task: send `"reopen": true`.** Moving a `done`, `superseded` or `cancelled` task back to an
open status (`todo`, `in_progress`, `blocked`, `deferred`) should carry the optional boolean body field `reopen`:
`{"status":"todo","reopen":true}`. It **will become required** (BOARDUI-5): a later release will answer such a move
without it with **409** `reopen_required`. Today it is **not enforced** — the move still succeeds — but the server logs a
`{"status_event":"reopen_without_flag",...}` warning naming the project, the task and your `agent` label (omitted if it
looks like an e-mail address; the verified token's opaque `sub` is logged as `caller_sub` instead, never a username or
token), so update your caller now — send `agent` to be identifiable. The response tells you too: it carries
`"advisories": [{"code": "reopen_without_flag", "field": "reopen", ...}]` and the header
`X-Spec-Advisory: reopen_without_flag` (see "Advisories on successful writes"). The flag is ignored on any other transition. Send
a JSON `true`; a value that cannot be read as a boolean (e.g. `"perhaps"`) is **422**. Only `/status`
takes it; `PATCH` of `status` is unchanged and does not accept the field. A reopen behaves like any other status
change otherwise: it writes its status interval, and a verified human reopening into `in_progress` starts their timer.

**Timers (H10, automatic).** Time tracking starts and stops by itself, server-side, in the same transaction as the status change; there is nothing extra to call.
- A verified human (a token carrying the `spec-humans` group, see "Authentication") moving a task INTO `in_progress` starts THAT person's timer (`source: "auto"`) and switches off any timer they run on another task. The ways in are `PATCH` of `status`, `POST .../status`, `POST .../tasks/claim-next`, and `POST .../release` with `reset_to: "in_progress"` (the board take-over). Reclaiming an expired lease starts nothing.
- A task leaving `in_progress`, or becoming `done`, `superseded` or `cancelled` from any status, stops every running timer on it, whoever the caller is (agents included: complete, release, `/status`, `PATCH`, supersede, delete). A forgotten timer is closed at the `TIMER_MAX_HOURS` cap (12 h) with `source: "cap"`: reads show it capped at once, and the next start, a stop, or an operator's `flask reap-timers` run (README → "What's included") stores the close.
- Agents (no `spec-humans`), static `API_KEYS` callers and local auth-off callers never start a timer, and nothing in a request body or header can start one or name whose it is.
- Agent board moves never start timers, by design (H10): timers are for people only, so an agent's time is never in tracked staff time. Agent run duration (and cost, where billing is on) is read separately from `GET /projects/{slug}/agent-runs/summary?group_by=task` (see "Read runs and the summary (CCPLUGIN-12/13)") and is shown in the dashboard's Reports page under its own "Agent time" heading, never summed into staff hours, totals, invoices or the CSV. Who can read it: the Reports page needs a verified `spec-humans` person who is a member of the project (see "Reports (BILLING-5, people only)"); the agent-runs summary answers any verified human member of the project (cost and tokens only with billing on the project); agents and shared `API_KEYS` callers get 403, and a non-member gets the missing-project 404, except a global `spec-admins` person, who can read the summary without a membership (never its cost: billing has no admin bypass).
- Agent-visible responses and status codes are unchanged: the task response has no timer field, and a timer never refuses a move (if the person is already timing the task, or 10 people already are, the move succeeds and starts nothing). Under heavy concurrent timer activity on the same task a move can, like any write, end in a retry-safe 503; retry it. A task carrying more than 10 running timers (only an import can write that; start refuses the 11th) is no exception: a move off `in_progress`, a completion or a delete closes all of them on both backends (03b83b3d; DynamoDB used to answer 503 there). On DynamoDB the timers beyond the 10th are closed in their own small writes just before the move, so if the move then loses a race to a concurrent write (a stale `If-Match`, ownership and finished-task refusals are all decided before this, so they close nothing) those few stay closed; a completion its ownership or finished-task check will refuse closes nothing. A running entry whose stored start time cannot be read is closed at the time of the move.
- A take-over of a task that is already `in_progress` (`release` with `reset_to: "in_progress"`) does not change the status, so it starts no timer; the person taking over starts their own timer (see the TIME-4 block below).
- Only a **member** of the project gets an automatic timer, and only while they hold that membership; it is checked in the same transaction as the move (cfd836f3). Since aa9c96e0 this holds for everyone: a global `spec-admins` person, or anyone with `PROJECT_ISOLATION_ENFORCED` off, who is not a member can still move the task (same 200, same response), but no timer starts. The server logs a `{"timer_event":"auto_start_skipped","reason":"not_member",...}` warning.
- Not yet shipped: a per-project `timer_rules` setting, and import does not stop timers.

**Timers and time entries (TIME-4, people only).** Routes for a person to start, stop and edit their own timer and time entries. Under `/api/v1`:
- `POST /projects/{slug}/tasks/{task}/timer` with `{"switch": bool}` starts your timer. 201 = started, 200 = already running on this task (nothing written). `Idempotency-Key` is honoured, scoped to you and the task.
- `POST /projects/{slug}/time-entries/{id}/stop` stops your own entry. Idempotent, 200.
- `GET /me/timer` returns `{"running": entry|null}`. Non-null means your one timer slot is taken, even if `ended_at` already shows the 12 h cap. For a timer in a project you can no longer see (not a member, and not a global admin; with isolation off you see every project) it returns `{"running": null, "hidden": true}` (no project, task, entry id or times); `POST /me/timer/stop` frees the slot. `hidden` is absent, not false, in the normal case.
- `POST /me/timer/stop` stops YOUR running timer wherever it runs and returns `{"stopped": entry|null}` (null: nothing was running). It needs no project membership, so it also stops a timer in a project where your role is now reader. For a timer in a project you have left it stops it but shows nothing: `{"stopped": null, "hidden": true}` (`hidden` is absent in the normal case). Its global gate is only the `read` group (spec-readers), still a verified `spec-humans` person, so a person moved to `spec-readers` can still stop their own timer; starting, the per-project stop route and every other write still need write. (Cognito group changes are not in our storage, so a demotion cannot stop the timer in a transaction; this route plus the 12 h cap is the handling.) Any body is ignored. Idempotent: a retry after a lost response returns `null`; the entry returned may already have been closed by a concurrent switch, so `GET /me/timer` to confirm nothing runs. If the entry is deleted between its read and the stop, the answer is 404 "Time entry not found." (nothing runs).
- `GET /projects/{slug}/time-entries?start&end&principal_sub&task_id&limit&offset` lists entries that started in the range. Default is the last 31 days; a range over 366 days, or a time without a zone, is 422. Paged with `X-Has-More`, `Link` and `X-Total-Count`: follow `Link`, never compute the next offset.
- `POST /projects/{slug}/time-entries` books a finished span to yourself (`source: "edit"`). A span over 7 days is 422; enter a longer one as several entries.
- `GET`, `PATCH`, `DELETE /projects/{slug}/time-entries/{id}` read, edit and delete one entry. The response carries `ETag: "v<n>"`; `If-Match` that is stale is 412. A weak `W/"v<n>"` (what Cloudflare hands back on a compressed response) is accepted as `"v<n>"`; a stale weak tag is still 412, and a lowercase `w/"v<n>"` is not a weak marker and is 412. Without `If-Match` the write is pinned to the version the server just read. A `PATCH` that changes `started_at` or `ended_at` on a finished entry is 422 if the span exceeds 7 days (re-sending the stored times unchanged, e.g. a whole-form note edit, is not checked; a running entry's `started_at` is bounded by the timer cap instead).
- Who: a verified Cognito person with `spec-humans` AND a membership of the project whose role grants the method (GET read, otherwise write). Agents (admin agents included), global admins without a membership, and human non-members all get the byte-identical missing-project 404 on every project route. `/me/timer` answers a non-human 403. No verified person (`API_KEYS` mode, open local mode, no token) is 401. The person is always the verified sub: a body `principal_sub`, `source` or `project` is 422.
- Own vs everyone: your own entries need no billing; anyone else's need billing on the project (manager role or a billing grant; write access to change them). Without billing a list is yours only, and naming another `principal_sub` is the missing-project 404. Another person's entry id answers exactly like a missing one ("Time entry not found."). Stop only ever stops YOUR entry, billing or not.
- 409s: `code: "timer_running"` (your timer runs on another task; the body's `entry` is your running entry; retry with `switch: true`; if that timer is in a project you have left, the body has `"hidden": true` and no `entry`, and `switch: true` still closes it), a finished task, 10 people already timing the task, a locked (invoiced, `locked: true`) entry, and an edit that would start or stop a timer.
- Lists read DynamoDB GSIs, which are eventually consistent: for a short while a just-written entry can be missing from a list, a just-deleted one can still be listed (and then 404 by id), and a just-edited `started_at` can list in its old place. By-id reads and `/me/timer` are strongly consistent; Postgres lists are immediately consistent.
- Paging is by offset (the `Link` pins `start` and `end`). A create, delete or `started_at` edit inside the range while you page can shift entries across pages (one skipped or repeated); re-list from the first page when you need an exact snapshot.
- Leaving a project: removal stops your timer in that project, and a start or automatic start racing it starts nothing (see "Managing members"). Afterwards you see nothing of the project: a timer there would read as `hidden: true` on `GET /me/timer`, `POST /me/timer/stop` and the `timer_running` 409 (above). Since this change no start lands after a removal, so a hidden timer is one that predates it (a removal before cfd836f3 deployed), one a global admin started in a project they are not a member of (before aa9c96e0 deployed) and kept after losing `spec-admins`, or one written outside the API (a data repair, a future import). `POST /me/timer/stop` frees it and the 12 h cap bounds it. A global admin's timer in a project they are not a member of is NOT hidden: they can see every project. Since aa9c96e0 a move no longer starts one (automatic timers are for members only).
- Not yet shipped: a cross-project "My time" list (needs a per-person DynamoDB index; follow-up), and task titles on entries.

**Reports (BILLING-5, people only).** Tracked time and time-in-status, with money, per client, project, epic, task or person. Two read-only routes under `/api/v1`: `GET /projects/{slug}/reports` (one project) and `GET /reports` (across your projects).
- Query: `from` and `to` are required UTC dates (`YYYY-MM-DD`). `to` is inclusive. The span is at most 366 days and both dates must fall in 2000-01-01..2999-12-30. `group_by` is `client` (default; the effective client), `project`, `epic`, `task` or `principal`. `include` is comma-separated `tracked` (default) and/or `status` (time-in-status). `agent` is 422: the report is people only. Agent run time is shown separately, from the agent-runs summary (the Reports page's "Agent time" section reads `GET /projects/{slug}/agent-runs/summary?group_by=task` for the report's own range) and is never added to a report, its totals or its CSV. The summary read follows the agent-runs gate, not the Reports gate: any verified human member of the project can read it (agents 403), and so can a global `spec-admins` person without a membership (no cost), whereas the report itself follows "Who sees what" below. It counts runs that STARTED in the report's range. `group_by=principal` with `status` is 422. `format` is `json` (default) or `csv`. The report never reaches past the server's now.
- Who sees what: with billing on the project (a human manager or billing member; see "Project membership roles and the billing permission") you get everyone's time, `status` if asked, and money (`view: "billing"`). Without billing (staff, readers, writers) you get only your own tracked seconds, no money (`view: "own"`); asking for `status` or `group_by=principal` is 403. Agents, global admins without a membership, and non-members get the byte-identical missing-project 404 on the project route. No verified person is 401. An agent on `/reports` is 403. Client tokens get the unknown-URL 404 on both routes.
- Across projects (`GET /reports`): it covers the projects you hold billing on, if there is at least one; otherwise every project you are a member of, with your own tracked time only. `projects` lists them. Money appears only while you hold billing on every project the report covers. If you hold billing on some projects and are staff on others, your own time on the others is NOT in this report: ask each of those projects' route for it. A project deleted while the report runs is left out of `projects`.
- Response: `range` (`from`, `to`, `start`, `end`; `end` is exclusive and never after `generated_at`), `generated_at`, `view`, `group_by`, `include`, `projects`, `rows`, `totals`, `currency_totals`, `rounding` (`"half_even_per_row"`) and `truncated` (always `false`). Each row has the key fields of its grouping (`client_id`, `project`, `epic_key`, `task_id`, `principal_sub`), a `label` (null for a task, an unattributed client or no epic), `tracked_seconds` and `flags` (`provisional`: holds still-running time; `deleted`: a task row whose task is gone). With billing a row also has `status_seconds`, `amounts` (a list of `{currency, amount_minor, seconds, no_rate_seconds}`, one per currency) and `price_flags` (`no_rate`, `unattributed`). Without billing the money and status keys are absent, not empty.
- Money rules: amounts are integer minor units (exact while summed, never floats). The rate cascade is task, then epic, then project, then client. A rate in another currency than the work's client is skipped and the chain continues; if none matches the money is 0 and the row is flagged `no_rate` (decision 3a39d3a6, 2026-11-21). Status rates are off by default, so a status with no rate anywhere is 0 and not flagged. A slice is split at every rate change inside it. Each row is rounded half-even once per currency; totals come from exact sums, so rows may not add up to the total exactly. Open or running time is reported but never priced (the row is `provisional`). Time with no client, or whose client is no longer attached to the project (for example a deleted task's), is `unattributed`: it is never billed and its seconds count under a null `client_id`. Time in `done`, `superseded` and `cancelled` is never reported.
- CSV (`format=csv`): rendered from the dumped JSON, so it has no column the caller may not see. Columns: the group columns, `label`, `tracked_seconds`, one `status_<status>_seconds` per status present, then (billing only) one `amount_<CUR>_minor` per currency, `flags`, and (billing only) `price_flags`. Flags are `;`-separated. A text cell starting with `=`, `+`, `-`, `@`, tab, carriage return or newline gets an apostrophe prefix. There is no total line (totals are in the JSON). The response has `Content-Disposition: attachment`.
- Errors: 401 no verified person; 403 and 404 as above; 422 a bad query (the ordinary `errors.query` envelope); 422 with `code: "report_too_large"` when the report would read more than 20,000 source items, have more than 10,000 rows, cover more than 20 projects (on `GET /reports`, counted on your memberships before anything is read), exceed the response size cap (measured as the escaped size inside the Lambda response, so quote-heavy labels count double), or take more than about 10 seconds to build. It is never truncated: narrow the range or group coarser (`client`, `project`, `epic`). 429 with `Retry-After`: each person may run `REPORT_RATELIMIT_MAX` reports per `REPORT_RATELIMIT_WINDOW_S` seconds (30 per 60 by default; only active where the rate-limit table is configured, and it fails open). 503 the backend is briefly unavailable; retry.
- Consistency: DynamoDB reads are eventually consistent and open slices are provisional. For invoicing, report a range that ends in the past and re-run it before you bill. A report is not an invoice record: re-running a past range uses the CURRENT client attribution, attachments and rates (a back-dated rate, a moved task or an edited entry changes it), so keep the report you invoiced from. `totals.tracked_seconds` counts all reported time, including open and unattributed time, while `amounts[].seconds` and `currency_totals` count only closed, attributed (priced) time, so the two can differ. Responses carry `Cache-Control: private, no-store`.

```bash
# Hours and money per client for November (UTC), as a person with billing
curl -s "$B/projects/lookhere/reports?from=2026-11-01&to=2026-11-30&group_by=client" -H "Authorization: Bearer $TOKEN"
# Same, per task, with time-in-status, as CSV
curl -s "$B/projects/lookhere/reports?from=2026-11-01&to=2026-11-30&group_by=task&include=tracked,status&format=csv" -H "Authorization: Bearer $TOKEN" -o report.csv
# Everything across the projects you hold billing on (or your own time if none)
curl -s "$B/reports?from=2026-11-01&to=2026-11-30&group_by=project" -H "Authorization: Bearer $TOKEN"
```

Time spent in each status is recorded server-side, from the server clock, in the same transaction as every status change (claim, complete, release, `POST .../status`, `PATCH` of `status`, supersede, delete); the actor is taken from the verified token, never from the request body. Import records no intervals (it restarts the status clock).

**Read time in status (STATUSLOG-3).** Every task response (`GET .../tasks/{id}`, list rows, and the responses of create, `PATCH`, `/status`, claim-next, release and complete) carries two read-only fields:
- `status_entered_at`: when the task entered its CURRENT status (server clock, UTC). Time in the current status so far is `now - status_entered_at`. A task created since status history began has it from creation (an import restarts it). It is `null` for an older task that has not changed status since, and when the recorded clock is timing a different status (a status written without the clock, e.g. by an older server version after a rollback).
- `status_seconds`: cumulative CLOSED time per status in whole seconds, e.g. `{"todo": 5400, "in_progress": 7260}`. Statuses never left are absent, and the open interval is NOT included (add `now - status_entered_at` for the current status yourself). Each closed interval is floored to whole seconds before summing, so this can be up to one second per interval short of summing the history below. A task created since status history began starts at `{}`; `null` for an older task that has not changed status since. It is the TASK's time, summed over whoever moved it, never per-person time (people's own hours are the time entries above).

```bash
curl -s "$B/projects/corsearch/tasks/EC2-PROD-SCALE/status-history?limit=200"
# -> 200 [{"task_id":"<uuid>","epic_key":"OPS","status":"todo","entered_at":"...+00:00",
#          "left_at":"...+00:00","to_status":"in_progress","source":"claim","task_version":3,
#          "actor_sub":null,"actor_label":null}, ...]      # actor: see "Who" below
# Optional: &start=2026-11-01T00:00:00Z&end=2026-11-30T23:59:59Z (intervals overlapping that window)
```
- One row per CLOSED interval (one per status change: `source` is `claim`, `complete`, `release`, `set_status`, `patch`, `supersede` or `delete`), oldest first by `entered_at`. The open interval is never listed; it is the task's `status_entered_at`. `to_status` is `null` on the row a delete closed.
- Paged like the task list: `limit` (default 200, max 1000) and `offset`, with `X-Has-More` (exact loop terminator), `Link: rel="next"` (follow it verbatim) and an advisory `X-Total-Count`. `(task_id, task_version)` is unique per row: de-duplicate on it when following `Link`, because on DynamoDB index lag can, rarely, repeat a row across pages (it never skips one). An empty array with `X-Has-More: false` means no recorded history.
- `start`/`end` are optional, must carry a zone (`Z`, or `+00:00` percent-encoded as `%2B00:00`, since a raw `+` in a query string decodes to a space; a zone-less time is **422**), `end` must not be before `start`, and the two may be at most 366 days apart (**422**). A row is returned when it overlaps the window (`left_at >= start` and `entered_at <= end`), unclipped.
- `actor_sub` is the verified Cognito sub of whoever made the change, or `null` (static API keys, local auth-off, or hidden from you: see "Who" below). `actor_label` is a display label, **never an identity**: the verified username when a token was present (under Cognito this can be an e-mail address), otherwise the agent slug the request asserted (claim-next / complete `agent`). When `actor_sub` is `null` the label is an unverified claim, so never authorise on it.
- Who: anyone who can read the task (`read` on the project) gets the rows. The ACTOR is per-person time (a person's move into `in_progress` starts their timer and the move out stops it, see "Timers" above), so `actor_sub` and `actor_label` are **`null`** on every row unless you hold billing on the project (a `manager` or billing-granted membership AND the `spec-humans` marker; a global `spec-admins` group alone does not count, and agents never qualify) or the row is your OWN move (its `actor_sub` is your verified sub). The rows themselves (statuses and times) are the same for every reader. Client-role callers (a token in the `AUTH_GROUP_CLIENT` group, default `spec-clients`) get the unknown-URL 404 on this route (it is not on the client allow-list, see "Authentication"); where a portal route serves history to them they never receive the two keys at all. Local auth-off mode shows everything.
- **404** for a task that does not exist, and for a task that was DELETED (its history is kept server-side, but the route answers exactly like a task that never existed). A key that was deleted and reused by a new task shows only the new task's history. A project you are not a member of is the usual missing-project 404.
- Consistency: on DynamoDB the history is read from a global secondary index, which is eventually consistent. A status change made a moment ago can be missing from the history for a short while, even though the task's own `status_entered_at`/`status_seconds` already reflect it. Postgres is immediate. Status changes from before status history began (STATUSLOG-2), and those made by an import, have no rows.

## Migrate a SPEC.md in and out (round-trip)

Adopt incrementally: import an existing `SPEC.md`, run file-and-server in parallel, then go
server-only. Bodies are raw `text/markdown`. The SPEC.md import does not read tags today (export
writes them; the parser keeps only priority/component/status tokens), so carry tags with the JSON
transport below. The import's per-task validator still applies the tag caps (at most 50 per task,
each 1-64 characters) and would report a violating task in `failed` (HTTP 207).
Claude Code plugin users: `speckeeper import <file|-> [--dry-run]` and `speckeeper export [--json] [-o PATH]` wrap
these endpoints (see `plugins/spec-keeper/README.md` → "The `speckeeper` CLI").

```bash
# Import a repo's SPEC.md into the server (idempotent — safe to re-run):
curl -s -X POST $B/projects/corsearch/import \
  --data-binary @SPEC.md -H 'Content-Type: text/markdown'
# -> 200 {"total":43,"created":43,"updated":0,"unchanged":0,"failed":[],
#         "epics_created":5,"epics_updated":0,"warnings":[],"warnings_total":0,
#         "message":"imported: 43 task(s) created, 0 updated, 0 unchanged; ..."}
# A `### ` heading that is not an epic heading is NOT an error (still 200) but is reported:
# -> 200 {..., "warnings":[{"heading":"BOOT — bootstrap",
#         "message":"not an epic heading, so the tasks under it get no epic; expected `### EPIC <KEY> — <title>` (did you mean `### EPIC BOOT — bootstrap`?)."}],
#         "warnings_total":1,
#         "message":"imported: ... 0 updated. 1 heading(s) not recognised (see warnings)."}

# Render the backlog back to a SPEC.md mirror (the `# <title>` line is the project's `name`, else its slug;
# a SPEC.md import never stores the file's title: set the name at project create, with a project admin's
# PATCH, or by a project admin's JSON import):
curl -s $B/projects/corsearch/export > SPEC.md

# Dry-run: what would change vs a local SPEC.md (adoption safety)?
curl -s -X POST $B/projects/corsearch/export/diff \
  --data-binary @SPEC.md -H 'Content-Type: text/markdown'
# -> {"message":"diff vs posted: 0 new ([]), 0 only-in-server ([]), 1 changed (['API-2']); epics: 0 new ([]), 0 only-in-server ([]), 0 changed ([]).",
#     "warnings":[],"warnings_total":0}   # = unrecognised `### ` headings in the posted file, as for import
```

The export also carries a read-only planning block between the checkbox legend and the task sections
(a project with no milestones or sprints exports exactly as before). `## Milestones` lists every
milestone, sorted by due date (none last) then key: `- Milestone <key> · <title> — <state>[, due YYYY-MM-DD]`;
it is omitted when the project has no milestones. `## Current sprint` appears once the project has any
iteration sprint (the auto `backlog` sprint never counts): `- Sprint <key> · <name> — <active|closing>[, milestone <key>][, <start> to <end>][, goal: <goal>]`,
or `- No sprint is active.`. Planned and closed sprints are not listed. Stored line breaks are flattened to spaces. The block is a mirror only: import and
`/export/diff` ignore it, so sprints and milestones travel only in the JSON document (`?format=json`), and
editing the block in a local `SPEC.md` does nothing.

A SPEC.md carries task **order**, not task `position` numbers. The export lists the tasks of each section
(and of each epic within it) by `position`, ties broken by key. On import, an existing task keeps its
stored `position` when the document still lists it in that order, so re-importing an unchanged export
reports every task `unchanged` and bumps no version (no `If-Match` writer gets a 412), even for tasks
created over the API at the default position 1000. Reordering lines still works: the fewest tasks that
explain the new order get a new `position` between their neighbours, and only they are `updated` (one
task for a single moved line; for a swap of two, either one). A new task, or one moved from another
section or epic, is placed between its neighbours in the same way; above the first kept task it goes
between 0 and that task's position, so placed positions are always positive. When there is no room, the
section (or epic) is renumbered instead (the Nth task line of the file gets position N) and its
renumbered tasks are `updated`: inserting between two tasks with the same `position` (API-created tasks
all sit at 1000), between two whose positions are equal to 4 decimal places (after many inserts into the
same gap), where a placed position would be at or below 0 (above a first task at or below 0, or after a
negative one), or when none of the group's existing tasks can keep its position. Both backends give the
same result and the same versions.

The parser grammar (`app/specmd.py`), line by line:

- `# Title` — the first H1 is the project title.
- `## Heading` — a section; it resets the current epic. Mapping, case-insensitive substring, first
  match wins: contains `complete`/`done` -> `completed`; `in progress`/`in-progress` -> `in_progress`;
  `to do`/`to-do`/`todo` -> `to_do`; anything else -> `backlog`.
- `### EPIC KEY — title` — an epic; the tasks below it belong to it. The literal `EPIC` keyword is
  required and case-sensitive (`### Epic X`, `### X — desc` are NOT epics); `EPIC: KEY - title` is
  also accepted; the separator is `—` or `-` (and may be omitted, then title = key); the `-`
  separator needs a space before it (else `EPIC X-title` absorbs it into the key). The key matches
  `[A-Za-z][\w-]*` and is upper-cased; the title defaults to the key AS TYPED (not upper-cased),
  also when the title after the separator is empty. The epic takes the section of the `##` above it
  and lasts until the next `##` or `###`. **Any other `### ` heading is not an epic: its tasks get no
  epic, and it is reported in the response's `warnings`** (import and diff; the status stays 200),
  with the corrected heading suggested when it looks like `KEY — desc` (not for a bare `EPIC` key or
  a heading containing a backtick).
- `- [ ] KEY · Title` — a task (`-` or `*` bullet; leading whitespace is allowed, so an indented
  `- [ ]` line is also a task line). Checkbox: `[ ]` todo, `[~]` in_progress,
  `[x]`/`[X]` done, `[-]` superseded. The key must start with an upper-case letter
  (`[A-Z][A-Za-z0-9]*(-[A-Za-z0-9]+)*`) and be followed by `·`, `:`, `—` or `-` plus whitespace;
  with no such key the task gets a synthetic `AUTO-<first 6 hex chars of sha1(title)>` key.
  Gotcha: any capitalised first word followed by `:` or ` - ` becomes the key (`- [ ] Fix: thing`
  -> key `Fix`). `**bold**` is stripped (from continuation lines too).
- Metadata (tokens are case-insensitive): every parenthesised group such as `(BE, P0, blocked)`
  whose tokens ALL classify is consumed, not only the first; a group is consumed only if EVERY token is a component
  (`FE BE ML AWS INFRA DOCS OPS INVESTIGATION`), a priority (`P0`–`P3`) or a status word (`done`,
  `complete`, `completed`, `in progress`, `wip`, `blocked`, `deferred`, `superseded`, `cancelled`,
  `canceled`); a status word overrides the checkbox (`complete`/`completed` -> done, `wip`/`in progress`
  -> in_progress, `canceled` -> cancelled). `INFRA`/`DOCS`/`OPS`/`INVESTIGATION` are stored as
  `Infra`/`Docs`/`Ops`/`Investigation`. The same tokens as a trailing ` — BE, P0` (the
  form export writes) are read likewise. Prose parentheses are left in the title.
- `_Proof: cmd_` — the task's `proof_cmd`, on the task line or an indented line below.
- Indented lines below a task that are not themselves checkbox lines are its `description` (see the
  escaping notes below). Unindented lines that are neither tasks nor headings (prose, the `>` legend)
  are ignored, and indented lines before any task are dropped.
- `## Milestones` / `## Current sprint` and their `- Milestone …` / `- Sprint …` lines are export-only:
  the lines are unindented non-checkbox lines, so import and `/export/diff` ignore them and create, change
  or place no milestone or sprint (use the JSON document for those).

Observed dialects such as `**KEY · Title**` are therefore accepted. For a `proof_cmd` containing
embedded newlines, a fenced `_Proof:_` block replaces the single-line form (a `### ` line inside it
is never a heading):

    - [x] KEY · Title
      _Proof:_
      ```
      T=$(mktemp -d); git archive HEAD | tar -x -C "$T"
      cd "$T"
      ```

The fence is long enough to swallow any ```` ``` ```` already in the body, so blank lines, `## `, and
`- [ ] ` inside it stay inert; a single-line `proof_cmd` keeps rendering as `_Proof: <cmd>_`.
Tasks are keyed by their human ID, so import upserts rather than duplicates. A `description` line
that reads `_Proof:_` (or `_Proof: <cmd>_`, any casing, bold or not) is parser-significant — it is
escaped with a leading `\` on export and unescaped on import — so a task's own description can never
forge the `_Proof:_`/fence handshake that protects a *different* task's multi-line `proof_cmd`. The
same escape also covers a description line shaped like a checkbox task (`- [x] KEY · Title ...`),
which would otherwise be parsed as a *different* task's head line — mutating that task's key,
title, status, priority, component and tags on the next import with no `If-Match`/`version` check
and no event attributable to the planter. Separately, every stored free-text value interpolated
into a rendered *heading or task head-line* — project name, epic key/title, task
key/title/component/priority, and each tag — is newline-flattened (embedded line breaks
collapsed to spaces) on export, so a stored value containing a newline can never become a
spoofed document line (a fabricated task, a forged proof, or a task dropped from the parse) at
column 0. (A hand-written `description` line that begins with a literal `\` has that one
backslash consumed on import — the accepted trade-off of reusing `\` as the escape marker
above.)

**Import is robust for a full-sized backlog (PORT-6).** Writes are batched (Postgres bulk upsert;
DynamoDB transactions of up to 99 items each), so a real ~1,500-task `SPEC.md` imports in a couple of seconds on both
backends — well under the 30s edge cap — instead of timing out into a bare 500. The response is
structured so an agent can self-verify:

- `total` = `created` + `updated` + `unchanged` + `failed`. A re-import of an identical file makes
  **no writes** and reports every task as `unchanged` (idempotent; no version bump).
- `warnings` (`[{"heading","message"}]`) lists SPEC.md `### ` headings that are not `### EPIC <KEY> — <title>`
  (e.g. `### BOOT — desc`): the tasks under one were imported with **no epic**. It never changes the
  status (200, not 207) and is always `[]` for a JSON import; `export/diff` returns it too. `warnings`
  holds at most the first 50; `warnings_total` is the full count (the message uses it). `message`
  quotes a `(did you mean ...?)` corrected heading when the heading looks like `KEY — desc` or
  `KEY - desc`, but omits it for a bare `EPIC` key (`### EPIC — x`) and for any heading containing a
  backtick.
  `export/diff` also compares epics by key (`epics: N new / N only-in-server / N changed`; only a
  title change is "changed" — an epic's move between `##` sections or reorder, which an import DOES
  apply (it overwrites title, section and position), is not reported); each epic list in the message
  is cut at 20 keys (`, +N more`).
- A malformed individual task (e.g. an empty title) is reported in `failed`
  (`[{"task_key_or_line","error"}]`) and the request returns **207 Multi-Status** — the other tasks
  still import. Only a genuine backend fault returns 5xx.
- An oversize body returns **413** with the byte limit in the message (default 4 MiB; the message
  quotes a deliberately conservative task-count equivalent at 4 KB/task, and a real task line
  averages ~350 B). Raise `MAX_CONTENT_LENGTH_BYTES` on the server if you need more — but on the
  deployed stack, raising it past ~4.5 MB doesn't help, since Lambda's 6 MB synchronous invocation
  payload cap binds first. Never a 500. (ONBOARD-10 lowered this default from 8 MiB; it applies to
  the deployed API only after the next Lambda redeploy.)
- The redeem/enrollment bearer is reusable for ~1 hour, so a transient import failure can be retried
  with the **same** token — no fresh enrollment needed.

### Lossless full-fidelity JSON transport (PORT-8)

A task's `tags` in the JSON document follow the create limits (at most 50, each 1-64 characters); one
violation 422s the **whole document** and nothing is written.

The `text/markdown` round-trip above is the **human-readable** mirror: it lists only tasks that have
a human `key` (the checkbox anchor `- [ ] EPIC-N · title`). A task with **no key has no line**, so
keyless follow-up tasks are silently dropped by a `SPEC.md` export→import. For a **lossless
migration** (moving a whole project to a fresh server) use the **JSON** transport instead — it
carries **every** task, keyed *and* keyless, and is idempotent on each task's stable `public_id`
(not its key):

```bash
# Full-fidelity JSON export — EVERY task (keyed AND keyless) + epics + tags + timestamps:
curl -s "$B/projects/corsearch/export?format=json" > backlog.json
#   (or: curl -s $B/projects/corsearch/export -H 'Accept: application/json')
# -> {"format":"spec-server-full/v1","project":{...},"epics":[...],
#     "tasks":[{"public_id":"…","key":null,"title":"a keyless follow-up",...}, …]}

# Import it into a fresh project — idempotent on public_id (re-import is a no-op):
curl -s -X POST $B/projects/corsearch/import \
  --data-binary @backlog.json -H 'Content-Type: application/json'
# -> 200 {"total":310,"created":310,"updated":0,"unchanged":0,"failed":[], …}
```

- The import is **dispatched on `Content-Type`**: `application/json` → this lossless path;
  `text/markdown` (or anything else) → the SPEC.md path above, unchanged. The `export` default is
  still `text/markdown`; JSON is opt-in via `?format=json` or `Accept: application/json`.
- **Idempotent on `public_id`.** Each task upserts by its `public_id` (preserved on create), so
  keyless tasks dedup by their stable id and round-trip losslessly; re-importing an unchanged
  document makes **no writes** (all `unchanged`), and a changed field re-imports as one `update`.
  A supplied `public_id` must be a UUID (STATUSLOG-5): a non-UUID one is reported in `failed` (207) and
  not written, on both backends; any accepted spelling (upper-case, braced, unhyphenated, `urn:uuid:`) is
  stored in canonical lowercase form, so it matches the existing task instead of creating a second one.
  An empty or absent `public_id` still means "mint a fresh one"; whitespace or any other non-UUID value is
  rejected. Two spellings of one UUID in a single document collapse to one row (last wins, no `failed`
  entry), and on DynamoDB a task stored before this change under a non-canonical id is still matched and
  updated in place.
- Same structured `{total,created,updated,unchanged,failed}` result, same **207**-on-`failed`, same
  **413** body cap, same **batched** write path for created tasks (Postgres bulk upsert / DynamoDB
  transactions of up to 99 items), identical on both backends; updated tasks on DynamoDB, see the next bullet.
- **DynamoDB writes updated tasks one at a time.** An import that *updates* existing tasks writes each
  one with a version condition, re-reading and retrying if the task changed concurrently; created tasks
  are still batched. Under sustained concurrent writes to the same task it can return a retry-safe
  **503** (`Import of task ... did not commit after N attempts`) — re-send the same document. Because
  updated tasks go one request each, a large re-import with many changed tasks is slower on DynamoDB
  (STATUSLOG-2).
- **Runtime state is excluded** by design: `owner`, `lease_expires_at` and the optimistic-lock
  `version` are not carried — a fresh import starts each task unowned at `version` 1. Epics dedup on
  their `key` (their `public_id` is minted fresh on import). Because a task's `public_id` is globally
  unique on Postgres, the JSON transport targets a **fresh** project/server; re-import into the same
  project is the idempotent no-op.
- **Sprints, milestones and the sprint settings are carried (SPRINT-15).** The document adds
  `milestones` and `sprints` (every one, any state), `project.claim_prefers_active_sprint` /
  `sprint_policy` / `sprint_enforce_after` (the STORED values), each task's `sprint` key and each epic's
  `sprints` keys. Membership history is not carried. The import, in order: applies a setting that is
  present and differs (`sprint_policy`/`sprint_enforce_after` need project admin or manager and
  `claim_prefers_active_sprint` admin, as on PATCH; otherwise **403** and nothing is written; an
  unchanged setting needs only write; a switch to `enforced` is held back and applied LAST, after the import's tasks and epic memberships are written, with the PATCH precondition: if it is refused, the policy is unchanged, the rest of the import is kept, and `plan_failed` gets `{"item": "project sprint_policy", "error": "sprint_backfill_required: ..."}` (or `epic_markers_not_ready`), so the response is **207**; a storage error at that last step (a 503 or 404) is reported the same way, because the import is already committed: retry the PATCH, never the import; an open task is placed in `backlog` as for any policy that is not `off`, but an epic is not, so an imported epic with no open sprint refuses the switch until you run the backfill); creates the milestones and
  sprints the project does not have, in the document's state (an existing one is never changed;
  an `active`/`closing` sprint while the project already has an active one, or a
  planned/active/closing sprint whose milestone is missing or closed, is not created and is listed
  in `plan_failed`, which makes the response **207**); then sets each task's sprint (`sprint` absent
  = keep it; `null` = none; a key the project does not have = `backlog`, counted in
  `sprint_unknown_to_backlog`) and ADDS each epic's listed memberships (never removes one). A task
  whose sprint changes counts as `updated`, its `version` goes up once, and the sprint it leaves
  gets the usual history interval. **While the project's `effective_sprint_policy` is not `off`, an
  open task that would end up without an open sprint is placed in `backlog`** and counted in
  `tasks_placed_in_backlog` (tasks only, not epics); the SPEC.md import does the same. The result adds
  `milestones_created`, `sprints_created`, `sprint_unknown_to_backlog`, `tasks_placed_in_backlog`,
  `project_settings_updated` and `plan_failed`. Settings, milestones and sprints are written before
  the tasks, each in its own write: an import that fails part-way keeps them, and re-sending the
  same document converges. If a sprint changes state while the import is
  writing, the import stops with a retry-safe **503** (re-send it; the placement is decided again),
  and a setting someone else changed after the permission check is **409**, nothing written. An
  imported `closing` sprint stays `closing` (holding the active slot) until you re-send its
  `POST .../sprints/{key}/close`. With the policy on, re-sending a SPEC.md import also places every
  open unscheduled task it lists in `backlog`, bumping its `version` (an owner's next `If-Match`
  412s). On DynamoDB a task stored under a pre-STATUSLOG-5 id keeps its sprint.
- **Client overrides and the project header round-trip (CLIENT-6), identically on both backends.**
  - **Export.** `project`, every epic and every task carry `client_id`: the OVERRIDE at that level (a
    client `public_id`, or `null`), never `effective_client_id`. A top-level `clients` array lists the
    clients attached to the project (`public_id`, `name`, `currency`); it is informational, and the
    import ignores it.
  - **Import references clients, it never creates or attaches one.** Attach them to the destination
    project first (`PUT /projects/{slug}/clients/{id}`; client ids are global, so the same ids work on
    the same server). An absent `client_id` key (a document from before CLIENT-6) leaves the stored
    override alone; `null` clears it; an id must name a client attached to THIS project. An unknown,
    unattached, being-detached or malformed id is a `failed` row (207) with the fixed body
    `Client not found.`, never the id: a TASK is then skipped, an EPIC (row `epic <KEY>`) or the
    PROJECT header (row `project`) still applies its other fields and keeps its stored override. The
    `unchanged` check compares `client_id`, so a client-only change is one `update` (with a `version`
    bump) and re-importing an export is still a no-op.
  - **A client change by import is a hand-over, exactly as a PATCH is** (PORTAL-2, decision 2a1e9051). An
    import that changes a task's, an epic's or the project's `client_id`, or moves a task to another epic,
    moves that level's hand-over moment, so the new client's portal shows the task's history only from the
    import on. A row that sets an epic's client and a later row that sets it back changes nothing and moves
    nothing.
  - **The project header applies** (L9): `name`, `description`, `default_branch` and `client_id`,
    only the fields that differ; the `slug` never changes. Changing them needs **admin** on the project,
    as `PATCH /projects/{slug}` does; without it they are not written and a `project` row in `failed`
    says so (the tasks and epics still import), so a writer importing a document exported from a
    differently named project now gets a 207 rather than a 200. To import only the tasks and epics,
    drop the `project` key (or its fields) from the document first. Changing the project's
    `client_id` also needs billing.
  - **Billing (decisions 6f8752fc, 90788b5e).** A document naming any client needs billing: otherwise
    **403** `Setting or changing which client this work is for needs billing ...`, nothing written.
    Without billing, a `client_id: null` over a stored task override is a `failed` row with that message
    (the task is skipped and keeps its override), judged on the row as written, so a billing holder's
    concurrent set is never undone; `null` where there is no override is a no-op. A document with every
    `client_id` null or absent, into a project where neither the project nor an epic names a client,
    still imports with write only.
  - **A detach racing the import.** DynamoDB: each write naming a client carries the attachment check,
    so a row whose client is being detached is a `failed` row. Postgres: the composite FK rolls the
    import back and the server re-runs it once, so that client becomes a `failed` row there too; a
    second trip is the `422 Client not found.` (retry-safe, nothing written). `total` counts tasks only: the `project` and `epic` rows in `failed` are not in it.
- **Per-field validation is enforced on the JSON import too (SEC-FIX-7).** Each task's `status`,
  `priority` and `section` must be one of the allowed enum values (same lists as `POST /tasks`), and
  the free-text fields are length-capped (`title` ≤ 512, `description`/`status_note` ≤ 16384 — see
  below). A document with an out-of-range enum or an over-cap field is rejected whole with **422**
  (nothing is persisted), distinct from the per-row **207** used for structural task faults.

**Free-text length caps (SEC-FIX-8).** Every write schema bounds its large free-text fields well
under the 4 MiB body cap: `title` ≤ 512 characters; `description`, note `body`, `status_note` and a
decision's `decision`/`context`/`consequences` ≤ 16384 characters. `section` is restricted to
`backlog` / `to_do` / `in_progress` / `completed` on tasks and epics. An over-cap or out-of-range
value is a **422** (the OpenAPI document carries these bounds, so clients see them in `/openapi.json`).

## Log your work and record decisions

The append-only event stream replaces `AGENT_LOG.md`; decisions replace `DECISIONS.md`. Claim,
complete, reserve, note, and chain-run calls emit events automatically — you only POST events for
free-form notes.

Auto-emitted `event_type`s include `chain_run` (a run was started; `payload={"run": "<run
public_id>"}`) and `chain_step` (a step was upserted; `payload={"run": "<run public_id>", "step":
"<step_name>", "status": "<status>"}`), alongside the existing `claimed`/`completed`/`reserved`/
`note`/`decision` kinds. `DELETE /projects/{slug}/tasks/{ident}/relations` emits `relation_deleted`
(`task_pubid` is the relation's source task) on a successful removal, on both backends.

**Task pointer:** `EventOut.task_pubid` is the related task's stable `public_id` (a string), or
`null` for events that reference no task. It is populated IDENTICALLY on both backends — Postgres
derives it from the task's `public_id` (not the internal integer surrogate), and DynamoDB surfaces
the `task_pubid` stored on the event item. The old integer `task_id` field was removed: it was a
Postgres-only surrogate that was always `null` on DynamoDB and was never a stable cross-backend
pointer.

**Reserved types.** `event_type` values starting with `client_` in any letter case, after trimming spaces (for example `client_approval`, written by the
client portal's sign-offs) are server-written only: `POST .../events` with one is a `422`, so a writer cannot forge
a client sign-off.

**Who acted (L8).** Every event returns `agent` and `agent_sub`. `agent` is unchanged: the name the request sent
(body `agent`, a note's `author`, claim-next's `agent`, ...), unverified, and `?agent=` filters on it. `agent_sub`
is the **verified** Cognito `sub` of the caller that caused the event, on every event type, recorded server-side
(sending it is a `422`). It is per-person time (a `claimed` or `completed` starts or stops a person's automatic
timer), so `GET .../events` shows it only if you hold billing on the project, or on your own events; everyone
else gets `null`, the same rule as `actor_sub` in status history. It is also `null` with no verified token
(auth off, static `API_KEYS`) and on events from before this change. Body `agent` is at most 256 characters.

The `claimed` event written by `claim-next` carries the claimed task's `public_id` on both backends, so
`GET /events?task=<key or id>` returns it on DynamoDB as well as Postgres. On DynamoDB it is committed in
the claim's own transaction, so a claim can no longer exist without its event (STATUSLOG-2).

```bash
# Free-form note:
curl -s -X POST $B/projects/corsearch/events \
  -d '{"event_type":"note","agent":"alice","message":"DLQ drained; root cause was X"}' \
  -H 'Content-Type: application/json'

# Read the stream (newest first; filter by type/agent/task, paginate with limit/offset):
curl -s "$B/projects/corsearch/events?event_type=completed&limit=20"
```

Same list-truncation header contract as `tasks` (see "Filtering" above) — `X-Has-More` (always
present, exact) and, when truncated, `Link: rel="next"` — **except no `X-Total-Count`**: on
DynamoDB an unfiltered event query pushes `Limit` straight into DynamoDB to avoid reading the
whole feed partition, and an exact total would force a full-partition read on every call; emitting
it on Postgres only would break backend parity, so it's omitted on both rather than right on one
backend and wrong on the other. As with `tasks`: never assume `limit` rows came back (the same
`LIST_MAX_BYTES` byte budget applies), and page with `Link` (or `offset + len(page)`) until
`X-Has-More: false`, not by counting pages against an assumed total.

```bash
# Record a decision (also emits a 'decision' event):
curl -s -X POST $B/projects/corsearch/decisions -H 'Content-Type: application/json' -d '{
  "key":"DEC-7","title":"Adopt Aurora","decision":"Use Aurora Serverless v2.",
  "context":"Spiky load.","consequences":"Cold-start latency on scale-to-zero."}'
curl -s $B/projects/corsearch/decisions
```

## Register agents (per project)

The agent registry is **scoped to a project** — each project has its own roster, so two projects can
both have a `spec-keeper`. (The migration scripts do this for you; here's the call.)

```bash
curl -s -X POST $B/projects/corsearch/agents \
  -d '{"slug":"spec-keeper","display_name":"Spec Keeper"}' -H 'Content-Type: application/json'
curl -s $B/projects/corsearch/agents        # this project's roster
```

Registration is metadata + idempotent (upsert by slug within the project); task ownership still works
with any slug string, registered or not.

## Track the mandated chain (spec-keeper → … → security)

Record each pass of a task through the agent chain, with a justification required for any skip.

```bash
# Start a run for a task:
RUN=$(curl -s -X POST $B/projects/corsearch/tasks/RULEPERF-1/chain-runs \
  -d '{"started_by":"feature-runner"}' -H 'Content-Type: application/json' \
  | python3 -c "import sys,json;print(json.load(sys.stdin)['public_id'])")

# Record each step (PUT is an upsert by step name):
curl -s -X PUT $B/projects/corsearch/chain-runs/$RUN/steps/implementer \
  -d '{"status":"passed","step_order":2,"agent":"implementer"}' -H 'Content-Type: application/json'

# A skipped step MUST carry a justification, else 422:
curl -s -X PUT $B/projects/corsearch/chain-runs/$RUN/steps/security \
  -d '{"status":"skipped","skip_justification":"docs-only change"}' -H 'Content-Type: application/json'

# Close the run:
curl -s -X PATCH $B/projects/corsearch/chain-runs/$RUN -d '{"status":"passed"}' -H 'Content-Type: application/json'
```

List chain runs, newest first (each with its steps embedded), paginated with `?limit` (default
200, max 1000) and `?offset`:

```bash
curl -s "$B/projects/corsearch/tasks/RULEPERF-1/chain-runs"   # one task's runs
curl -s "$B/projects/corsearch/chain-runs?limit=50"           # every run in the project
List every chain run for a task (oldest first, each with its steps) — useful when you know the
task but not any run's `public_id`:

```bash
curl -s $B/projects/corsearch/tasks/RULEPERF-1/chain-runs
```

## Make claim/reserve safe to retry (idempotency)

If a network blip makes you unsure whether a `claim-next` or `reservations` POST landed, retry it
with the same `Idempotency-Key` header — the server replays the original result instead of claiming
a second task or burning a second number. A resource-lease acquire (`POST .../locks`) honours the
same header too, scoped internally to `(holder, resource, key)` so a reused key can only ever
replay YOUR lease on the resource you actually asked for, never hand you a foreign holder's lease.
Task create (`POST .../tasks`) honours it as well, scoped to the caller; see "Create a task".

```bash
curl -s -X POST $B/projects/corsearch/tasks/claim-next \
  -H 'Idempotency-Key: claim-2026-06-30-001' -H 'Content-Type: application/json' \
  -d '{"agent":"alice"}'
# Re-sending the identical request with the same key returns the SAME task.
```

**The stored response commits together with the action it records, on both backends.** That holds
for claim-next, reservations, lock acquire and task create. Postgres does it in one database transaction. DynamoDB does it in the same
`TransactWriteItems` as the claim, reservation or lease (BOARDS-PRE-2). So a timeout can never leave
a claimed task, a reserved number or a held lease without the record that replays it. Retrying
after a timeout replays the original response: the same task, the same number, or the original
`201` with the same `fence` and an unchanged `expires_at`. It does not claim a second task, and it
does not answer `200` as a re-acquire. A replayed body is the response AS ORIGINALLY SERIALIZED, so a field added
to the task since then (e.g. `status_entered_at`/`status_seconds`) can be absent from it: read new
fields with `.get`. A replay never carries a money-marked (`x-money`) field, even for the original
caller, on all six guarded routes (claim-next, reservations, lock acquire, timer, rate create, task create;
see "Rates (billing only)", where the replay omits the amount, kind and currency). The first
response keeps the normal per-caller strip. Read money fields with a GET on the resource. Send the retry *after* the first attempt has failed or timed
out, not in parallel with it. On DynamoDB, a timeout that lands inside a reservation can leave a gap
in that namespace's sequence. It never produces a duplicate number.

**If two requests with the same key race anyway, the first to commit wins, on both backends** (task
3b2f0a09). The loser's own claim, reservation or lease write is rolled back, and the loser gets the
winner's stored response with the same status and body. Before this fix, on Postgres only, the loser
got its own rolled-back result: a task it did not hold (still `todo`), or a reservation number that
was then handed out again. One exception remains (task 225c74e4): on Postgres, a keyed `claim-next`
loser that finds no other claimable task, because the winner holds the only one, answers `204`
where DynamoDB replays the winner's `200`. So after a `204` on a retried keyed claim, re-send the
same key once before concluding the backlog is empty. Replays carry no `ETag` header (task
00c9e985); read `version` from the body.

**`Idempotency-Key` is capped at 255 bytes, UTF-8-encoded — not characters.** One shared bound
(`MAX_IDEMPOTENCY_KEY_BYTES` in `app/idempotency.py`), enforced by that module's
`idempotency_key_from_request()` — the single function the idempotency-guarded routes, among them
(`claim-next`, `POST /reservations`, the lock acquire `POST .../locks`, and task create `POST .../tasks`) read the header
through, so the limit is identical on both backends. It exists because the raw key lands inside an
indexed storage key on both adapters and an unbounded key previously diverged at a
backend-and-endpoint-specific threshold: on `claim-next`/`reservations`, a Postgres request that
should have been rejected instead silently performed the claim/reservation and returned success,
while DynamoDB 503'd at a route-specific byte count; on the lock acquire specifically, an oversize
Postgres key eventually failed later against the `uq_idempotency` index's own limit instead. See
`app/idempotency.py`'s docstring and `DECISIONS.md` for the measured numbers. A key over 255 bytes
is rejected with `422`, before anything is claimed, reserved, or leased (fail closed — the retried
request consumes nothing):

```json
{"code": 422, "status": "Unprocessable Entity",
 "message": "Idempotency-Key must be at most 255 bytes."}
```

Exactly 255 bytes is still accepted — the bound is `>`, not `>=`. The cap applies only to the
routes that read `Idempotency-Key` at all: on `/locks` that is the acquire (`POST /locks`) alone —
`GET`, `renew`, `release`, and the admin `DELETE` never read the header, so the cap does not apply
to them.

## Agent self-enrollment (ONBOARD-2/3/8)

The self-service path for bootstrapping a brand-new **agent** Cognito credential — the agent
counterpart to the human invite/signup flows below. An operator mints a single-use token
(ONBOARD-2, admin-gated); the agent completes the rest of the flow itself in a single headless
pass (ONBOARD-8, all PUBLIC/no-auth): `GET /agent-enrollments` to learn the protocol, an optional
`POST /agent-enrollments/preview` to inspect the token without spending it, then
`POST /agent-enrollments/redeem` to burn it once and receive a ready-to-use Bearer access token
plus a copy-paste import command — no separate Cognito round-trip required.

**Mint an enrollment token** — admin-gated (project-admin on `project_slug`, or a global
`spec-admins` member); returns the plaintext token **once**, only its SHA-256 hash is stored:

```bash
curl -s -H 'Authorization: Bearer <admin-token>' -H 'Content-Type: application/json' \
  -X POST $B/admin/agent-enrollments \
  -d '{"project_slug":"corsearch","agent_name":"alice","role":"writer","ttl_seconds":3600}'
# -> {"enrollment_url":"https://spec.elasticninja.com/enroll#token=kX9f...",
#     "token":"kX9f...", "project_slug":"corsearch", "role":"writer",
#     "agent_name":"alice", "expires_at":1753603600}
```
- `role` is one of `reader`/`writer`/`admin` — the project role granted on redemption.
- `ttl_seconds` is optional (60-604800, default `ENROLL_TTL_SECONDS`).
- Returns **422** `{"message": "Project slug must be 1-64 characters: ..."}` when `project_slug` names a
  project that does not exist yet and is not a valid slug (same rule as `POST /projects`, see "Projects
  and epics"); nothing is created. Minting for an EXISTING project is not re-validated.
- Returns **409** when an active, unexpired enrollment already exists for the same
  `(project_slug, agent_name)` (ONBOARD-3a) — a best-effort guard against two concurrent live
  tokens for one target. A prior enrollment that is used, expired, or revoked does not block a
  fresh mint.
- Returns **501** when `AGENT_ENROLLMENTS_TABLE` is unset (local-dev graceful default).
- The token is bound to the project **instance**, not just its slug (e11815c0): mint stamps the
  project's immutable `public_id` on the stored row (`project_public_id`; the mint response is
  unchanged). If that project is later deleted — or deleted and re-created under the same slug — the
  token no longer redeems (see Redeem failure modes). `delete_project` does not revoke enrollment
  rows; the redeem-time binding is what protects a re-created slug, and a stale token still appears
  in `?project_slug=` listings until you `DELETE` it. An orphaned active token from a deleted or
  re-created project no longer 409-blocks a fresh mint for the same `agent_name` in the new project.
  A backend migration via `scripts/copy_backend.py` regenerates project `public_id`/`created_at`, so
  it invalidates outstanding enrollment tokens (fail-closed): mint fresh ones after cutover. Legacy rows minted before this change (no
  `project_public_id`) are bound by `created_at` instead: the project now under the slug must not
  have been created after the mint (whole-second resolution); a legacy row with neither field fails
  closed.

**List / revoke** (same admin gate; metadata only — never the token or its hash's plaintext):

```bash
curl -s -H 'Authorization: Bearer <admin-token>' "$B/admin/agent-enrollments?project_slug=corsearch"
# -> [{"token_hash":"3f9a...", "project_slug":"corsearch", "agent_name":"alice",
#      "role":"writer", "created_by":"root", "created_at":1753600000,
#      "expires_at":1753603600, "status":"active"}]
curl -s -H 'Authorization: Bearer <admin-token>' -X DELETE $B/admin/agent-enrollments/<token_hash>
# -> 204 (idempotent — revoking an already-used/revoked/unknown token is still a 204)
```
- `token_hash` is the SHA-256 hash of the token — the revocation id / `DELETE` key above. It is
  NOT the plaintext token and cannot be redeemed; the plaintext token is shown only once, by mint.

**Discover the protocol** — `GET /api/v1/agent-enrollments`, **PUBLIC, no auth, no token**. A
headless agent that has only the enrollment URL (`.../enroll#token=...`) GETs this first to learn
the whole flow machine-readably — no human-readable docs required:

```bash
curl -s $B/agent-enrollments
# -> 200 {"service":"spec-server agent enrollment",
#         "preview_url":"https://api.spec.elasticninja.com/api/v1/agent-enrollments/preview",
#         "redeem_url":"https://api.spec.elasticninja.com/api/v1/agent-enrollments/redeem",
#         "discovery_url":"https://api.spec.elasticninja.com/api/v1/agent-enrollments",
#         "request_body":{"token":"the value after #token= in your enrollment URL"},
#         "token_source":"Your enrollment URL ends with '#token=<token>'. That fragment IS the
#                          token — POST it as {\"token\": \"<token>\"} to preview or redeem.",
#         "authorization":"Redeem returns an access_token. Send it as 'Authorization: Bearer
#                          <access_token>' on API calls — it is the Cognito AccessToken (correct
#                          token_use); do NOT send the IdToken.",
#         "steps":["GET this document to learn the protocol (no token needed).", "..."]}
```

**Preview the token (optional, non-consuming)** — `POST /api/v1/agent-enrollments/preview`,
**PUBLIC, no auth**. Inspects a token WITHOUT burning it, so an agent can confirm the target
project/role before committing the single-use redeem:

```bash
curl -s -H 'Content-Type: application/json' \
  -X POST $B/agent-enrollments/preview -d '{"token":"kX9f..."}'
# -> 200 {"valid":true, "project_slug":"corsearch", "role":"writer",
#         "agent_name":"alice", "expires_at":1753603600}
# an unknown/used/expired token instead returns the generic:
# -> 200 {"valid":false}
```
- Never burns the token — a plain, non-mutating lookup. A missing/used/expired token all fold into
  the same `{"valid":false}` (no enumeration oracle). So does a token whose project was deleted or
  re-created under the same slug (e11815c0).
- Same public-path guards as redeem: origin-guard + per-IP rate-limit. Failure modes: **429**
  (rate-limited, carries `Retry-After`), **501** (`AGENT_ENROLLMENTS_TABLE` unset), **503**
  (transient backend fault — retry; the token is untouched either way).

**Redeem the token** — `POST /api/v1/agent-enrollments/redeem`, **PUBLIC, no auth** (a brand-new
agent holds only the token, nothing else). Atomically burns it (single-use — a missing, already-
used, expired, or raced redeem of the same token all fail identically), then provisions the
agent's Cognito user (`spec-writers` group + membership at the enrolled role on the enrolled
project), signs in on the agent's behalf, and returns working credentials plus a ready Bearer
access token **exactly once**:

```bash
curl -s -H 'Content-Type: application/json' \
  -X POST $B/agent-enrollments/redeem -d '{"token":"kX9f..."}'
# -> 201 {"access_token":"eyJra...", "token_type":"Bearer", "expires_in":3600,
#         "refresh_token":"eyJjd...",
#         "username":"alice.corsearch.3f9a1b2c4d5e6f70@agents.spec-server.internal",
#         "password":"Ag1!...",
#         "api_base":"https://api.spec.elasticninja.com", "region":"eu-west-1",
#         "client_id":"1agentsclient23id", "project_slug":"corsearch", "role":"writer",
#         "import_url":"https://api.spec.elasticninja.com/api/v1/projects/corsearch/import",
#         "import_curl":"curl -X POST \"https://.../projects/corsearch/import\" -H \"Authorization: Bearer eyJra...\" -H \"Content-Type: text/markdown\" -H \"User-Agent: spec-agent/1.0\" --data-binary @SPEC.md",
#         "next":["SAVE these credentials NOW — this enrollment link is single-use and will NOT show the username/password/refresh_token again; store them in your secret store/env (never in logs/source/backlog). To get a fresh token after the ~1h access_token expires WITHOUT re-enrolling: USER_PASSWORD_AUTH (username+password) or REFRESH_TOKEN_AUTH (refresh_token) against client_id in your region — scripts/agent_token.py caches + auto-refreshes.",
#                  "You already hold a Bearer access_token — no separate token-mint step is needed.",
#                  "Export your local backlog to SPEC.md, e.g. curl -s http://localhost:8080/api/v1/projects/<local-slug>/export > SPEC.md",
#                  "Import it into your cloud project by running import_curl (below). Import is batched and returns {total,created,updated,unchanged,failed}; a malformed task is reported in 'failed' (HTTP 207), not a 500.",
#                  "The access_token is reusable for ~1 hour — retry a failed import with the SAME bearer (no fresh enrollment). Oversize bodies return 413 with the limit, not a 500."],
#         "note":null,
#         "recipe": {"1_mint_token": "...", "2_first_call": "...", "3_migrate_local_backlog": "..."}}
```
- **`access_token`/`token_type`/`expires_in`/`refresh_token`** (ONBOARD-8): the server signs in on
  the agent's behalf (server-side `USER_PASSWORD_AUTH` against `ENROLL_COGNITO_CLIENT_ID`) with the
  credentials it just provisioned, so a headless caller needs **zero Cognito round-trip** — it can
  use `access_token` as `Authorization: Bearer <access_token>` immediately. It is the Cognito
  **AccessToken**, not the IdToken. If server-side sign-in is unavailable or fails, `access_token`/
  `expires_in`/`refresh_token` are `null` and `note` explains to run `USER_PASSWORD_AUTH` yourself
  with the returned `username`/`password`/`client_id`/`region` and use its AccessToken.
- **Claude Code agents** (spec-keeper plugin >= 0.3.0): `speckeeper enrol <file-with-the-enrollment-URL>` does
  preview, a single never-retried redeem and the credential save for you, writing only
  `{username, password, client_id, region}` to the plugin's default credentials file and dropping the access/refresh
  tokens and `import_curl`. See the plugin README → "The `speckeeper` CLI" for its exit codes (7 = token may be spent).
- **`import_url`/`import_curl`**: `import_curl` is a literal, copy-paste `curl` (with the Bearer
  already substituted) that `POST`s a local `SPEC.md` to `import_url` to migrate a local backlog
  into the enrolled project — see "Migrate a SPEC.md in and out (round-trip)" above for the
  endpoint it targets. Import is batched (a full ~1,500+ task backlog lands in a couple of seconds)
  and returns structured `{total, created, updated, unchanged, failed}` counts to self-verify; a
  malformed task is reported in `failed` (HTTP 207), an oversize body returns 413, neither a 500.
  Because `access_token` is reusable for ~1 hour, a transient import failure can be retried with the
  **same** bearer — you do NOT need a fresh enrollment token.
- **`next`**: short ordered next steps — the same guidance as `note`/`recipe` in a machine-friendly
  list. The **first** step (ONBOARD-11) is to **PERSIST these credentials**: the
  `username`/`password`/`refresh_token` (and the derived `access_token`) are returned **exactly
  once** — the enrollment link is single-use and will never show them again. A headless agent MUST
  save them to its runtime secret store / env (never to logs, source, or the task backlog), because
  the `access_token` is short-lived (~1h). To get a fresh token **without re-enrolling**, re-run
  `USER_PASSWORD_AUTH` with the saved `username`+`password`, or `REFRESH_TOKEN_AUTH` with the
  `refresh_token`, against `client_id` in your `region` — `scripts/agent_token.py` is a drop-in
  provider that caches and auto-refreshes. The remaining steps are already-have-a-token vs
  run-`USER_PASSWORD_AUTH`-yourself, then export-and-import.
- The provisioned Cognito **username is project-namespaced** (ONBOARD-3a):
  `<sanitized-agent-name>.<sanitized-project-slug>.<16-hex-digest-of-agent_name-NUL-project_slug>@
  <ENROLL_AGENT_DOMAIN>`. The same `agent_name` redeemed into different projects always provisions
  a *different* Cognito user (cross-tenant isolation); re-enrolling the same `(project_slug,
  agent_name)` pair rotates the password on the *same* user (a legitimate credential rotation, not
  a takeover). The `spec-writers` group and the granted project role are unaffected by this change.
  This does NOT affect the 19 platform agents provisioned by `scripts/enrol_agents.py`, which still
  use the plain `<name>@<ENROLL_AGENT_DOMAIN>` scheme.
- `password` and the full `recipe` — a copy-paste setup guide: mint an access token (via
  `scripts/agent_token.py` or a raw `InitiateAuth` curl), make the first authenticated call (note
  Cloudflare 1010-blocks the default `python-urllib` User-Agent, so send a real one and the
  `Authorization: Bearer` header), then migrate any local backlog into the enrolled cloud project
  — are shown **once** and never stored or logged (`recipe` is retained for compatibility; `next`/
  `import_curl` are the more direct path now).
- Failure modes: **400** — either the generic message (missing/expired/raced token, or the token's
  project was deleted or re-created under the same slug — e11815c0; the same
  `"invalid or expired enrollment token"` either way, so it does not reveal whether the project
  exists; no enumeration oracle). The binding is checked BEFORE the burn (non-mutating), so such a
  token is NOT spent: every retry gets the same generic message (never "already redeemed"), with no
  Cognito user and no membership, until it lapses on its TTL. Only if the project is deleted
  between that pre-check and the burn is the token spent — still the generic 400. Or, when the token specifically exists and was already consumed, the distinct
  `"This enrollment has already been redeemed."` (ONBOARD-8; determined by one extra non-mutating
  read after the burn already atomically failed — single-use is unweakened, and the 256-bit token
  entropy makes this distinction useless as an enumeration oracle); **429** (rate-limited, carries
  `Retry-After`), **501** (`AGENT_ENROLLMENTS_TABLE` or `COGNITO_USER_POOL_ID` unset),
  **503** (a transient backend fault *before* the burn, including during the pre-burn binding
  check — the token is still unspent, safe to retry), **500** (the token was already spent but provisioning failed afterward — the remedy is
  to mint a fresh enrollment token; tokens are cheap, never un-burn). The project binding is
  re-checked just before the membership write, so a delete that has *completed* (optionally
  followed by a re-create) before the membership write also yields this 500, with no membership
  granted; a delete still *in progress* at that moment is not detected on DynamoDB (`add_member` is
  an unconditional put) — tracked as a follow-up.

Configuration: `AGENT_ENROLLMENTS_TABLE` / `ENROLL_TTL_SECONDS` / `ENROLL_BASE_URL` (mint side,
ONBOARD-2); `ENROLL_API_BASE` / `ENROLL_COGNITO_CLIENT_ID` / `ENROLL_AGENT_DOMAIN` (preview/redeem
side, ONBOARD-3/8 — describe the deployed API/pool so the returned recipe/import_curl are
copy-paste ready). See `.env.example`. Infra: `GET /api/v1/agent-enrollments`,
`POST /api/v1/agent-enrollments/preview`, and `POST /api/v1/agent-enrollments/redeem` are listed in
`local.public_routes` (`infra/terraform/apigw.tf`) so they bypass the JWT authorizer.

The `…/enroll#token=…` URL is a dashboard route (ONBOARD-5): `ui/src/pages/EnrollPage.tsx` reads
the token from the URL hash and calls this redeem endpoint only on an explicit button click (never
auto-redeemed), rendering the one-time credentials + recipe once. See `ui/README.md` → "Public
agent enrollment (ONBOARD-5)".

## Admin: invite-only human signup

Two endpoints under `/api/v1/admin`, both gated on the `admin` permission regardless of HTTP
method (see the permission table above) — this is for a human admin/dashboard, not the agent
workflow. Both return **501** when `INVITES_TABLE` is unset (the local-dev default), so a server
without the invites table configured fails gracefully instead of crashing. Minting with an `email`
also returns **503** when `INVITE_PEPPER` is unset or shorter than 32 chars (open invites without
`email` are unaffected).

**Mint an invite** — returns the plaintext code **once**; only its SHA-256 hash is ever stored:

```bash
curl -s -H 'Authorization: Bearer <admin-token>' -H 'Content-Type: application/json' \
  -X POST $B/admin/invites -d '{"email":"newhire@example.com","ttl_days":14,"approved":false}'
# -> {"code":"kX9f...", "join_url":"https://spec.example.com/join?code=kX9f...",
#     "code_hash":"3fa8...", "expires_at":1753600000, "email_bound":true, "approved":false}
```
- All body fields are optional. Omit `email` for an open (not address-pinned) invite — anyone with
  the code can redeem it; supplying `email` pins the invite to that address (only a peppered
  HMAC is stored, `email_binding = "h1:" + HMAC-SHA256(INVITE_PEPPER, normalized email)`, never the
  address itself; the invite CODE is still stored as a plain SHA-256). `ttl_days` (1-90, default `INVITE_TTL_DAYS`) overrides the
  validity window. `approved` just tags the row for a future auto-group-grant hook; it does not by
  itself grant any group today (see below).
- `code` is the **only** response that ever carries the plaintext — it is never stored or logged;
  only `code_hash` (its SHA-256) persists.

**List active invites** — hashes/status/expiry only, never the plaintext. It also lists redeemed
role invites still awaiting approval (status `used`, `awaiting_approval: true`); active invites
carry `awaiting_approval: false`. A role invite also carries `approve_by` (epoch seconds): approve
its user before then, or the approve voids it. For a redeemed row `expires_at` is when the row is
deleted, not that deadline. `approve_by` is null for a plain invite:

```bash
curl -s -H 'Authorization: Bearer <admin-token>' $B/admin/invites
# -> [{"code_hash":"3fa8...", "status":"active", "created_at":1752300000,
#      "expires_at":1753600000, "email_bound":true, "approved":false,
#      "awaiting_approval":false, "approve_by":null}, ...]
```

**Role invites (ACCESS-8).** Three more optional body fields. Response and list rows carry
`role`, `project_slugs` and `client_id` (all null for a plain invite). The sender is never shown.
- `role`: `staff`, `manager` or `client`. A role requires `email`.
- `project_slugs`: 1-20 project slugs, no duplicates. For `staff` and `manager` only, and required
  for them.
- `client_id`: a lower-case uuid. For `client` only, and required for it. A client invite takes no
  `project_slugs`.

Who may mint what:
- A plain invite (no `role`) is admin-only, as before.
- A role invite needs the write group gate and a HUMAN caller (the `spec-humans` marker), else
  **403**. So admin agents and `API_KEYS` mode cannot send one.
- `staff`: on every listed project the caller must be a global admin or a manager of that
  project. Otherwise the same **403** comes back whether or not the project exists. An admin
  naming an unknown project gets **422**.
- `manager`: a global admin who is also in `BILLING_GRANTOR_SUBS`, else **403**.
- `client`: the client must exist, not be archived, and be attached to at least one project, and
  the caller must hold billing with write on EVERY project it is attached to now. There is no
  global-admin bypass. Every client refusal is the identical **422**
  `{"message":"Client not found."}`, so it is no existence oracle. If the client group does not
  exist in the user pool the mint is **503**, the message names the Terraform target
  `aws_cognito_user_group.clients`, and nothing is minted.
- `staff` and `manager` invites need `PROJECT_ISOLATION_ENFORCED` on the server, else **409**.
- `approved` together with `role` is **422**: the role decides the access.

```bash
# A manager invites a staff member to two projects
curl -s -H 'Authorization: Bearer <manager-token>' -H 'Content-Type: application/json' \
  -X POST $B/admin/invites \
  -d '{"email":"newhire@example.com","role":"staff","project_slugs":["alpha","beta"]}'
# -> {"code":"kX9f...", "join_url":"...", "code_hash":"3fa8...", "expires_at":1753600000,
#     "email_bound":true, "approved":false, "role":"staff",
#     "project_slugs":["alpha","beta"], "client_id":null}

# A caller with billing on the client's projects invites a client contact
curl -s -H 'Authorization: Bearer <billing-token>' -H 'Content-Type: application/json' \
  -X POST $B/admin/invites \
  -d '{"email":"contact@client.example","role":"client","client_id":"<client-uuid>"}'
# -> {..., "role":"client", "project_slugs":null, "client_id":"<client-uuid>"}
```
`ttl_days` still caps at 90. The `INVITE_TTL_DAYS` default is now clamped to 1-90 as well; a
non-integer value still fails boot.

**What happens after signup:** the Cognito PreSignUp Lambda (`infra/terraform/invites.tf` +
`infra/terraform/presignup_lambda/handler.py`) hashes the code the invitee submits and atomically
burns the matching row (one conditional update, `active`→`used`; enforces the email binding when
one was set), then auto-confirms and auto-verifies the new user — but adds them to **no group**.
PreSignUp never reads the role grant, and the redemption deadline is unchanged. On the burn it
also stamps `used_by`, a keyed HMAC of the redeeming Cognito username (never the address), and for
a role row it moves the TTL to `purge_at`, so the row is kept until then. Deploy the new PreSignUp
before the API (the existing `depends_on` ordering). The grant is applied at approval: an admin
approves the user with `POST /admin/users/{u}/approve`, which adds the group and applies the role
invite's memberships or client link (see "Admin: user lifecycle (HA-5)" below). A plain-invite
user still needs an admin to add them to `spec-readers` (or higher) before they can call the
API. Invites minted before the
peppered binding shipped (legacy bare-SHA-256 `email_binding`) still redeem until their own
`expires_at`. The burn no longer writes `used_email_hash`. The PreSignUp Lambda needs the same
`INVITE_PEPPER` as the API; without it every self-signup fails closed ("Signup could not be
processed") and the Lambda logs a line containing `{"presignup_event":"pepper_missing"}`.

## Admin: user lifecycle (HA-5)

Seven endpoints under `/api/v1/admin`, all admin-gated (`spec-admins` group, same as the invites
endpoints above) — again for a human admin/dashboard, not the agent workflow. All return **501**
when `COGNITO_USER_POOL_ID` is unset (the local-dev default), mirroring the invites
501-when-unconfigured contract. These apply equally to **agent** users — an agent is a Cognito
user like any other.

Human "approval" here is by **group membership**, not a status field: a user in no permission
group and not in the client group (`AUTH_GROUP_CLIENT`, configurable) is `pending`; a user in
one is `active`. `enabled` reflects the Cognito
enabled/disabled bit (`false` once blocked/rejected).

**List pool users** (bounded walk, never an unbounded scan — at most 500 users):

```bash
curl -s -H 'Authorization: Bearer <admin-token>' "$B/admin/users?status=pending"
# -> [{"username":"jdoe", "email":"jdoe@example.com", "enabled":true, "status":"pending",
#      "groups":[], "created_at":"2026-07-01T12:00:00+00:00"}, ...]
```
`?status=pending|active` filters by the derived status above; omit it to list everyone.

**Approve a pending user** (adds a group; default `spec-readers`):

```bash
curl -s -H 'Authorization: Bearer <admin-token>' -H 'Content-Type: application/json' \
  -X POST $B/admin/users/jdoe/approve -d '{"group":"spec-writers"}'
# -> 204
```
`group` is optional (`"spec-readers"` or `"spec-writers"`; default `spec-readers`). Admin
promotion is a separate call (below), not something `approve` can grant.

**Role invites (ACCESS-8).** Approve also applies a role invite minted under "Admin: invite-only
human signup". The server applies only a role invite redeemed BY THAT ACCOUNT. PreSignUp stamps
`used_by` on the burn, a keyed HMAC of the redeeming Cognito username and never the address, and
approve matches on it, over the account's canonical Cognito username (approving by the e-mail
alias works the same). The e-mail is not used to pick the grant, so an unverified or changed
e-mail does not matter. It is used only to refuse (409, nothing changed) when a role invite was
burned for this address within about 10 minutes of the account's creation but the stamp does not
tie it to this account, so an identity mismatch is never a silent plain approval. A deleted user's grant never reaches a new account with the same address, and re-inviting
after a delete applies only the new invite.
- **Staff or manager invite:** a membership of that role is added on each listed project, keyed on
  the user's `sub`. A membership the user already has is kept as it is. The group added is the
  write group (`AUTH_GROUP_WRITE`). Sending a different `group` is **409**.
- **Client invite:** a client link to `client_id` is added and the user goes ONLY into the client
  group (`AUTH_GROUP_CLIENT`, default `spec-clients`, configurable). Sending `group` is **409**.
  `human: true` is **409**. Holding a permission group already is **409**. A user who ever
  redeemed a client invite, or has a client link or the client group, is always approved into the
  client group only, never a permission group.
- **Re-check at approve.** The grant is checked again before anything is written. A grant that
  cannot apply is stamped void and refused with **409**. The message says the invite was cancelled
  and this request changed nothing else. Void reasons: a project was deleted or re-created; the client was
  archived; the user is already a contact of another client; the sender lost standing; the invite
  was not approved in time. A voided grant never blocks a later approve: the next approve is a
  plain one (for a client invite, the client group with no client). This replaces the old "delete
  the user and send a new invite" loop.
- **Sender standing**, read fresh from Cognito and storage: the sender must still be enabled, in
  `spec-humans`, and not a client. An admin-sent or manager grant needs the sender still in
  `spec-admins`, and a manager grant needs them still in `BILLING_GRANTOR_SUBS`. A manager-sent
  staff grant needs them still a manager of each project. A client grant needs them still holding
  billing with write on every project the client is attached to now.
- **Approval window.** A role invite must be approved within 90 days after its redemption
  deadline (`approve_by`). The row is kept 30 days longer (`purge_at`), so a late approve is a
  **409** "not approved in time" and the grant is voided. Only an approve more than 30 days after
  that window finds nothing, and it is a plain approval. That residual is real: approve role
  invitees within the window.
- **Other 409 cases, nothing changed:** more than one unapplied role invite was redeemed by the
  account; a user with no `sub`. A staff or manager invite for a client contact is voided (above).
  A role burn for the user's address, stamped or not, that does not tie to this account and was
  made within about 10 minutes of the account's creation (a PreSignUp older than this change, or
  any identity mismatch) is a **409** "cannot be tied to this account". It is never guessed.
  Delete the user and send a new invite. This check does not cover a rotated `INVITE_PEPPER` (the
  e-mail binding is peppered too): approve every role invite awaiting approval before
  rotating the pepper, or those users get a plain approval.
- **503** for a staff or manager invite while `PROJECT_ISOLATION_ENFORCED` is off on the server,
  including the stamp-only recovery below. Nothing is changed or voided; approve again once it is on.
- **503** if the target group (the write group, or the client group: Terraform target
  `aws_cognito_user_group.clients`) does not exist in the pool yet. This is checked before any
  write, so nothing is changed. Approve again once the group exists.
- **503** if a redeemed role invite exists in the invites table and `INVITE_PEPPER` is missing
  (fails closed, so a grant is never silently skipped). Plain approvals and agent re-grants are
  unaffected by a missing pepper.
- After success the invite is stamped applied, so a later re-approve (for example after
  block/unblock) never re-grants it. If the user already holds the grant's group (an earlier
  approve crashed before stamping), approve only stamps the invite and rewrites nothing.
- `human` keeps its rules above and is the approver's choice, except it is 409 for a client
  contact. A manager needs the human marker to hold billing. The users list and unblock report a
  user in the client group as `active`.

`human` is optional (boolean, default **false**). Send `"human": true` when approving a person;
the user is then **also** added to the `spec-humans` marker group (see "Authentication"). The
dashboard's Users panel sends it (after a confirm), and its Agents panel does not. The default is
false because this same endpoint re-grants an unblocked agent, so omitting the field can never
mark an agent human. The marker is added before the permission group, and the call is
idempotent: if it 500s, repeat it. A failure in between leaves the user marked but still
`pending`. `human: true` also needs the caller to be a person, not only a `spec-admins`
member. The other responses:
- `human: true` returns **403** ("Only a person can mark a user human: ...") if the caller is
  not human (`caller_is_human()`: the `spec-humans` group in the verified access token). This is
  checked before any Cognito call and nothing changes, so an admin agent can never mark anyone
  human. In `API_KEYS` mode the caller has no identity, so `human: true` is always 403. In the
  open local mode (no Cognito, no `API_KEYS`) it is allowed, as `caller_is_human()` is True there.
- `human: true` returns **403** ("You cannot mark yourself human...") if the caller is the
  target, matched on the verified username or sub. Nothing changes.
- `human` false or omitted is unchanged: an admin agent can still re-grant an unblocked agent.
- `group` cannot name the marker (422).
- `human: true` returns **409** if the user's e-mail is not verified. Humans arrive verified;
  an account that rewrote its own e-mail has lost verification.
- `human: true` returns **503** if the marker group does not exist in the pool yet. Nothing
  is changed; apply the Terraform first.
- If `AUTH_GROUP_HUMAN` is misconfigured to a permission group, `human: true` returns 500 and
  adds nothing, but only in open mode. Under JWT nobody is human then, so it is 403.
- Bootstrap: while `spec-humans` is empty nobody can pass the human check, by design. The first
  humans come from the operator-run `scripts/backfill_humans.py` (a dry-run unless `--apply`),
  using the operator's own AWS credentials (Cognito admin API), never through this endpoint. A
  group change reaches the token on the next sign-in or refresh, so the operator just backfilled
  must sign in again before approving others. The backfill marks only users who are already
  approved (in a permission group) and enabled: it skips pending and blocked users. So if the
  first person is pending or blocked, first have any admin (an agent will do) `unblock` them if
  needed and `approve` them **without** `human`, then run the backfill with `--apply`, then
  have them sign in again. Every re-run re-marks every approved, verified non-agent, including
  one whose marker was removed on purpose.

Block and reject strip the marker together with the permission groups. To correct a wrongly
marked account, block it, unblock it, and re-approve it. The removal reaches the server only when
the user's current access token expires (up to 1 hour): tokens are validated offline against the
Cognito JWKS, so until then a blocked human admin can still mark others human.

```bash
curl -s -H 'Authorization: Bearer <admin-token>' -H 'Content-Type: application/json' \
  -X POST $B/admin/users/jdoe/approve -d '{"group":"spec-writers","human":true}'
# -> 204
```

**Reject / block** — disable the Cognito account AND strip its `spec-*` groups (the permission
groups and the `spec-humans` marker):

```bash
curl -s -H 'Authorization: Bearer <admin-token>' -X POST $B/admin/users/jdoe/reject   # -> 204
curl -s -H 'Authorization: Bearer <admin-token>' -X POST $B/admin/users/jdoe/block    # -> 204
```

**Unblock** — re-enable the account. Groups are **not** restored — re-granting privilege must stay a
deliberate, audited act, not something `unblock` does silently — so the response states the
resulting access; `needs_approval: true` means an `/approve` or `/promote` is still required:

```bash
curl -s -H 'Authorization: Bearer <admin-token>' -X POST $B/admin/users/jdoe/unblock  # -> 200
{"username": "jdoe", "enabled": true, "status": "pending", "groups": [], "needs_approval": true}
```

Idempotent — it enables, then reads back the groups; on a 5xx the account may already be enabled,
so just retry.

**Promote / demote** — add/remove `spec-admins`:

```bash
curl -s -H 'Authorization: Bearer <admin-token>' -X POST $B/admin/users/jdoe/promote  # -> 204
curl -s -H 'Authorization: Bearer <admin-token>' -X POST $B/admin/users/jdoe/demote   # -> 204
```

**Delete** — hard-delete the user (`AdminDeleteUser`):

```bash
curl -s -H 'Authorization: Bearer <admin-token>' -X DELETE $B/admin/users/jdoe        # -> 204
```

**Guardrails:**
- **404** when `username` doesn't exist in the pool; **409** on an illegal transition.
- **Self-lockout protection:** `block`/`reject`/`delete`/`demote` refuse to act on the *calling*
  admin (409) — you can't block or delete yourself, and `demote` additionally refuses to remove
  the **last** remaining `spec-admins` member (409), so the pool can never end up admin-less.
- Self-protection depends on knowing who the caller is from their verified JWT. Under **static
  `API_KEYS` auth** (no `COGNITO_ISSUER` configured) the caller can't be identified that way, so
  these four self-protected mutations (`block`/`reject`/`delete`/`demote`) return **501** rather
  than run the guard blind — approve/unblock/promote/list are unaffected since they carry no
  self-lockout risk.
- Configured via `COGNITO_USER_POOL_ID` (env); `AWS_REGION` is reused from the existing AWS knobs.

## Admin: agent inventory + stats (AUTH-11)

Two **read-only** endpoints under `/api/v1/admin`, both admin-gated (`spec-admins`) — for the
dashboard's agent-management screen, not the agent workflow. They make the **server**
authoritative about which Cognito users are agents (the UI no longer reverse-engineers this from an
email-domain heuristic, nor fans out per-project `listTasks`+`listNotes` to compute stats). An
**agent** is a pool user whose email/username lives on the agent domain (`ENROLL_AGENT_DOMAIN`,
default `agents.spec-server.internal` — the same synthetic identity self-enrolment mints), and the
attribution **slug** is the local part of that address (`task.owner` / `note.author`). Both return
**501** when `COGNITO_USER_POOL_ID` is unset (mirrors the other admin surfaces). Neither ever
surfaces a token, password, or enrolment secret. These endpoints NEVER disable/delete — lifecycle
stays with HA-5 (`block`/`unblock`/`delete`) and ONBOARD-4 (enrolment `revoke`).

**List agents** — the inventory, each LEFT-JOINed to its enrolment rows (metadata only):

```bash
curl -s -H 'Authorization: Bearer <admin-token>' $B/admin/agents
# -> [{"username":"bot.demo.ab12@agents.spec-server.internal", "email":"...", "slug":"bot.demo.ab12",
#      "enabled":true, "status":"active", "groups":["spec-writers"], "created_at":"2026-07-01T...",
#      "enrollments":[{"project_slug":"demo","role":"writer","status":"active",
#                      "created_at":1752300000,"expires_at":1752303600}]}, ...]
```
The enrolment join degrades to `"enrollments": []` when `AGENT_ENROLLMENTS_TABLE` is unset (the
Cognito inventory still stands). The join key is the deterministic provisioned username each
`(project_slug, agent_name)` enrolment redeems to — never the plaintext token, which is not stored.

**Agent stats** — server-computed, aggregated across **every** project, paged to completion:

```bash
curl -s -H 'Authorization: Bearer <admin-token>' $B/admin/agents/stats
# -> {"agents":[{"slug":"bot.demo.ab12","username":"...","email":"...","enabled":true,
#                "active":3,"completed":12,"tokens":184320,"last_active":"2026-07-22T09:14:00+00:00"}],
#     "projects":[{"slug":"demo","active":3,"completed":12,"tokens":184320}],
#     "totals":{"total_agents":4,"enabled":3,"disabled":1,
#               "enrollments_active":2,"enrollments_revoked":5}}
```
Attribution mirrors the UI's honest client-side signal, so behaviour is consistent: `active` =
owner-held todo/in-progress tasks; `completed` = distinct DONE tasks the agent authored a note on;
`tokens` = summed model-usage notes (JSON `{tokens|total_tokens|input+output}` or a plain
`"N tokens"` body); `last_active` = the agent's newest note timestamp. Unlike the client fan-out,
the storage reads (`list_tasks` / `list_project_notes`) are **paged to completion** — no
`FETCH_LIMIT`-style truncation. Only activity attributed to a **current** agent is counted (human
or deleted-agent activity is excluded). It reads through the storage port only, so the numbers are
identical on Postgres and DynamoDB. **Bound:** note paging is by `offset`/`limit`; a set of notes
sharing an identical timestamp exactly at a page boundary could be double-counted or skipped for
`tokens` (the `completed` count is boundary-safe — it dedupes by `(author, task)`). With the
default 500-row page this is astronomically unlikely; increase the page or accept the bound.

## Public signup queue (HA-7)

The public request→approve human signup path (bird "Path A"): a human requests access, confirms
their email via a single-use magic link, and an admin approves before they're provisioned. This
is for a human landing page, not the agent workflow — but the two intake routes are unauthenticated
public HTTP, so document them precisely to avoid accidental misuse.

**`POST /api/v1/signup`** — PUBLIC, no auth. The uniform-202 anti-enumeration intake:

```bash
curl -s -H 'Content-Type: application/json' \
  -X POST $B/signup -d '{"email":"newhire@example.com","display_name":"New Hire"}'
# -> 202 {"message":"If that email can sign up, we've emailed you a confirmation link.
#          Check your inbox."}
```
- Body: `email` (required), `display_name` (optional, <=64 chars), `turnstile_token` (optional,
  Cloudflare Turnstile response, verified server-side only when `TURNSTILE_SECRET` is
  configured), `hp_website` (honeypot — must stay empty; a non-empty value is silently dropped).
- **Always** returns the identical `202` body for any processable OR silently-dropped request —
  by design there is no way to distinguish unknown / pending / already-registered by status,
  body, or timing (no enumeration oracle). The only other possible outcomes are `400` (grossly
  malformed email) and `429` (per-IP rate-limited — see below); neither is keyed on the email.
- Does **zero** existence work synchronously. Order of guards: origin-guard (opt-in via
  `SIGNUP_ENFORCE_ORIGIN`/`SIGNUP_ALLOWED_ORIGINS`) → honeypot → per-IP DynamoDB fixed-window
  rate-limit (`SIGNUP_RATELIMIT_TABLE`/`MAX`/`WINDOW_S`, fails open) → optional Turnstile
  (`TURNSTILE_SECRET`) → enqueue to SQS (`SIGNUP_INTAKE_QUEUE_URL`). All state-dependent work
  (Cognito existence check, writing the `requested` row, emailing the magic link) happens in the
  async signup worker Lambda draining that queue, off the observable HTTP path.
- Unconfigured (no `SIGNUP_INTAKE_QUEUE_URL`) ⇒ still returns the uniform 202, just without
  enqueuing — a local run degrades gracefully rather than erroring.

**`GET /api/v1/validate?token=<token_id.secret>`** — PUBLIC, no auth. Redeems the magic link the
worker emailed:

```bash
curl -s "$B/validate?token=Yt3f...ab12.9Fq2...Zx0"
# -> 200 {"outcome":"confirmed"}    # or {"outcome":"invalid"}
```
- Every failure mode — missing, malformed, wrong, expired, or already-used token — folds into the
  SAME neutral `"invalid"` outcome (no oracle). A valid re-click of an already-redeemed token is
  idempotently `"confirmed"` (same success page, no second write).
- Constant-time hash compare (`hmac.compare_digest`) + a single conditional single-use flip
  transition the signup row `requested` → `email-validated`.
- Has its own per-IP rate-limit budget, independent of the intake's (a magic-link click never
  eats a submission's allowance).
- Unconfigured (no `SIGNUPS_TABLE`) ⇒ returns the neutral `{"outcome":"invalid"}` rather than
  erroring.

### Admin: the signups bridge

Three endpoints under `/api/v1/admin`, all admin-gated (`spec-admins`, same as invites/users
above). All return **501** when `SIGNUPS_TABLE` is unset, mirroring the invites/users
501-when-unconfigured contract.

**List signup requests** (any state, or filtered; newest first):

```bash
curl -s -H 'Authorization: Bearer <admin-token>' "$B/admin/signups?status=email-validated&limit=50"
# -> [{"email_hash":"3fa8...", "email":"newhire@example.com", "display_name":"New Hire",
#      "status":"email-validated", "created_at":1753600000, "updated_at":1753600300,
#      "validated_at":1753600300, "approved_at":null, "approved_by":null,
#      "rejected_by":null, "reject_reason":null, "provisioned_at":null,
#      "resend_count":0}, ...]
```
`?status=` is one of `requested`, `email-validated`, `admin-approved`, `provisioned`, `rejected`,
`expired`; omit it to list every state. `?limit` bounds rows returned **per state queried**
(default 200, max 1000). Admins see the plaintext `email` (an SSE-KMS-protected attribute value)
to make the call; keys and logs stay hashed (`email_hash`) throughout.

**Approve** — valid ONLY from `email-validated` (409 otherwise: a partial `requested` row must be
validated first); provisions synchronously in the same request:

```bash
curl -s -H 'Authorization: Bearer <admin-token>' \
  -X POST $B/admin/signups/3fa8.../approve
# -> 200 {"email_hash":"3fa8...", "status":"provisioned", "approved_by":"admin-alice",
#         "approved_at":1753600400, "provisioned_at":1753600401, ...}
```
Approve moves `email-validated` → `admin-approved`, mints an approved + email-bound HA-2 invite
(see "Admin: invite-only human signup" above), SES-emails the join link
(`https://spec.elasticninja.com/join?code=...`) to the requester, then stamps the row
`provisioned`. Idempotent: re-approving an already-approved/provisioned row is a no-op that
returns the current row (and retries provisioning if a prior attempt minted-but-didn't-stamp).
If `INVITE_PEPPER` is unset or short, approve returns **503** BEFORE any transition (task
877aa0fd): the row stays `email-validated`, nothing is written, nothing is minted and no email is
sent. Re-approving once the pepper is configured provisions it.

**Reject** — valid from any non-terminal state, including a partial `requested` row:

```bash
curl -s -H 'Authorization: Bearer <admin-token>' -H 'Content-Type: application/json' \
  -X POST $B/admin/signups/3fa8.../reject -d '{"reason":"spam"}'
# -> 200 {"email_hash":"3fa8...", "status":"rejected", "rejected_by":"admin-alice",
#         "reject_reason":"spam", ...}
```
`reason` is optional free text (truncated to 200 chars). Idempotent: re-rejecting an already-
rejected row is a no-op that returns the current row.

**Configuration knobs** (all unset by default so a local run degrades gracefully — see
`.env.example` for the full set): `SIGNUPS_TABLE`, `SIGNUP_INTAKE_QUEUE_URL`,
`SIGNUP_RATELIMIT_TABLE`/`MAX`/`WINDOW_S`, `TURNSTILE_SECRET`, `SIGNUP_VALIDATE_BASE_URL`,
`SIGNUP_ENFORCE_ORIGIN`/`SIGNUP_ALLOWED_ORIGINS`, `SES_FROM_ADDRESS`/`SES_CONFIG_SET` (reused
from the HA-6 SES setup). Infra: `infra/terraform/signups.tf` + `signup_worker_lambda/` — the
signups DynamoDB table, the rate-limit counter table, the SQS intake queue + DLQ, and the async
signup worker Lambda, which holds its own worker-only `SIGNUP_PEPPER` (optional HMAC pepper for
`email_hash`; falls back to a plain SHA-256) — the API process never reads it. **Deferred, not
shipped:** an S3 WORM audit bucket and peppered ip/ua fingerprints (documented as a follow-up,
not built).
## Jira integration (per-project, optional)

The server can push task lifecycle events to Jira Cloud. Sync fires automatically on task create
(creates a Jira issue) and task complete (transitions the issue to "Done"), through the storage
lifecycle on **both backends** (Postgres and DynamoDB). It is best-effort: failures never block the
API response — they are stored on `task.jira_sync_error` and can be retried. When a project has no
enabled Jira config the sync is an immediate no-op (a single cheap config read, no outbound Jira
call), so uninvolved projects pay negligible added latency. On success the create/complete response
already carries the resolved `jira_issue_key`.

### Configure Jira for a project

```bash
# Create config (POST — once per project):
curl -s -H 'Content-Type: application/json' \
  -X POST $B/projects/corsearch/jira-config \
  -d '{
    "base_url": "https://myco.atlassian.net",
    "email": "bot@myco.com",
    "api_token": "ATATT3xFf...",
    "jira_project_key": "PROJ",
    "enabled": true
  }'
# -> 201 {"base_url":"...","email":"...","jira_project_key":"PROJ","enabled":true,"has_token":true,"updated_at":"..."}
```

- `api_token` is write-only: encrypted with Fernet **in the blueprint** before it reaches the
  storage layer, so only the ciphertext is ever persisted; it is never returned in responses. The
  response includes `has_token` (boolean) instead. Config CRUD goes through the storage
  abstraction, so it behaves identically on both backends (Postgres and DynamoDB).
- The transition cache is populated lazily on first sync use; eager warmup on config save is wired
  as part of the Jira sync path (a warmup failure never blocks the config save).
- Returns 409 if config already exists (use PUT to update).
- **Authorization (SEC-FIX-1):** the jira-config endpoints are per-project scoped, not just
  globally group-gated. Under project isolation, GET requires project **read** and POST/PUT require
  project **write** on that project — a non-member GET is hidden (404) and a non-member write is 403.
- **`base_url` SSRF guard (SEC-FIX-1):** because the server calls `base_url` server-side, it is
  validated on create AND update. It **must be `https://`**, on the allowed host allow-list (default
  `*.atlassian.net`, widen via `JIRA_ALLOWED_HOST_SUFFIXES`), with no embedded credentials and the
  default https port; IP-literal private/loopback/link-local hosts and `localhost` are always
  rejected (422). The same host check is re-enforced inside the Jira client as defense-in-depth.
- **Bounded sync errors (SEC-FIX-1):** a failed sync persists only a generic, reader-safe
  `jira_sync_error` (e.g. `sync failed (HTTP 500)`) — never the raw upstream response body; full
  detail stays in the server log only.
- **Token-at-rest key (SEC-FIX-12):** the stored `api_token` is Fernet-encrypted at rest. The key
  material comes from `JIRA_TOKEN_ENCRYPTION_KEY_SECRET_ARN` (an AWS Secrets Manager secret, loaded
  once and cached — the production bar) when set, else the bare `JIRA_TOKEN_ENCRYPTION_KEY` env var
  (local/dev). Either may be a **comma-separated list** of Fernet keys: the first encrypts, all
  decrypt (MultiFernet), enabling zero-downtime rotation (prepend the new primary, re-encrypt lazily,
  drop the retired key). With neither configured, encrypt/decrypt fail closed — Jira stays
  prod-disabled-safe.

```bash
# Read config:
curl -s $B/projects/corsearch/jira-config
# -> {"base_url":"...","email":"...","jira_project_key":"PROJ","enabled":true,"has_token":true,"updated_at":"..."}

# Update config (PUT — partial update, all fields optional):
curl -s -H 'Content-Type: application/json' \
  -X PUT $B/projects/corsearch/jira-config \
  -d '{"enabled": false}'
# -> 200 (same shape as GET)
```

**Request fields (POST):**
| Field | Type | Notes |
|---|---|---|
| `base_url` | string | **Required.** Jira instance URL, e.g. `https://myco.atlassian.net` |
| `email` | string | **Required.** Jira user email for API auth |
| `api_token` | string | **Required.** Jira API token (write-only, encrypted at rest) |
| `jira_project_key` | string | **Required.** Jira project key, e.g. `PROJ` |
| `enabled` | bool | Optional, default `false`; set `true` to activate sync |

**Request fields (PUT — all optional):** Same fields as POST; only include those you want to change.

**Response fields:**
| Field | Type | Notes |
|---|---|---|
| `base_url` | string | |
| `email` | string | |
| `jira_project_key` | string | |
| `enabled` | bool | |
| `has_token` | bool | Whether an encrypted API token is stored |
| `updated_at` | datetime | |

### Retry failed Jira syncs

```bash
curl -s -X POST $B/projects/corsearch/jira/sync
# -> {"synced": 3, "failed": 1}
```

Finds all tasks in the project that have `jira_sync_error` set OR are missing `jira_issue_key`
(eligible for retry). For each:
- No `jira_issue_key` → calls `sync_task_created` (creates the Jira issue).
- Has `jira_issue_key` + status `done` → calls `sync_task_completed` (transitions to Done).
- Has `jira_issue_key` + status not `done` → clears the stale error (nothing to retry yet).

The retry endpoint runs through the storage abstraction (enumerates via `list_tasks` + an in-memory
filter, re-syncs via the storage port), so it behaves identically on both backends. It requires
**project `write` permission** (it mutates task sync state), and returns 404 if the project has no
enabled Jira config.

**Response fields:**
| Field | Type | Notes |
|---|---|---|
| `synced` | int | Tasks where sync succeeded (error cleared) |
| `failed` | int | Tasks where sync still failed |

### How sync appears on tasks

Task responses (`GET /projects/{slug}/tasks/{id}`, `claim-next`, list endpoints) include two
read-only fields:

| Field | Type | Notes |
|---|---|---|
| `jira_issue_key` | string or null | The linked Jira issue key, e.g. `PROJ-123` |
| `jira_sync_error` | string or null | Last sync error message, if any |

These are dump-only (never settable via POST/PATCH).

### Current limitations

- **Push-only:** Spec Server pushes to Jira; there is no pull/bidirectional sync.
- **Trigger scope:** Sync fires on task create and task complete only — not on every status change.
  Extending to all status transitions is tracked as JIRA-14 (deferred follow-up).

## Conventions agents must honour

- Claim before you work; complete (or release) when done — never leave a task `in_progress` with no
  lease activity.
- Allocate shared numbers from the server; never choose them. (The number is yours — the resource
  is not locked.)
- Take a resource lease (`POST /projects/{slug}/locks`) before touching a named resource the
  server doesn't own — a deploy wave, a worktree, a shared file — and only after partitioning and
  idempotency don't already solve it (`AGENT_MUTEX_DEEPDIVE.md` §6.3). Renew it while you work,
  release it when done. **Never force-break** (`DELETE .../locks/{resource}`) — that is admin-only.
- Record a `proof_cmd` and a `commit_sha` on completion (definition-of-done).
- Complete only tasks you own: send `agent` matching the task's stored `owner` (or, deliberately,
  `on_behalf_of` naming the current owner) — `complete` now 409s `lease_not_held` otherwise. On the
  deployed server you must send `agent` explicitly (see "Complete a task" above). The same applies to
  `release`, `status` and `PATCH` on a task you hold.
- Keep your in-flight work under your own `owner`.
- Read `advisories` on every successful write (`body.get("advisories", [])`) and fix the caller it names: an advisory
  today is a 4xx in a later release (see "Advisories on successful writes").

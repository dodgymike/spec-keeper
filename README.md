# Spec Server

A local, concurrency-safe **task/spec management server for AI coding agents**. It replaces the
fragile flat-`SPEC.md` workflow (manually picking the next unchecked box, hand-reserving migration
numbers) with a small REST API backed by PostgreSQL. It does **not** provide file locking in the
literal sense — for coordinating exclusive access to a named resource outside the server (a deploy
wave, a git worktree, a shared file) it offers an advisory resource lease; see
`AGENT_MUTEX_DEEPDIVE.md` for what the server does and does not coordinate.

Built with **Python + Flask (flask-smorest) + SQLAlchemy + PostgreSQL**, runs in **Docker**, and
auto-publishes an **OpenAPI 3** contract that agents consume directly. The storage layer is
pluggable (`STORAGE_BACKEND=postgres|dynamodb`, default `postgres`); the public API is identical
either way — see "Architecture" below.

## Why it exists

Multiple agents working one repo through a `SPEC.md` file hit recurring races:

1. **Two agents pick the same "next task."** Solved by `POST /tasks/claim-next` —
   `SELECT ... FOR UPDATE SKIP LOCKED` hands each caller a *distinct* task.
2. **Two agents grab the same migration/table number** (the real "LOC-10 and FLEET-9 both grabbed
   024" bug). Solved by `POST /reservations` — an `INSERT ... ON CONFLICT DO UPDATE RETURNING`
   atomic counter, with a `UNIQUE(project, namespace, value)` backstop.
3. **Two agents step on the same resource the server doesn't own** — a deploy wave, a preview
   environment, a git worktree, a shared file — where neither `claim-next` (per-task) nor
   `reservations` (per-number) has anything to say. Solved by `POST /projects/{slug}/locks` — a
   TTL'd, fenced advisory lease over an arbitrary named resource: acquire, renew, release,
   steal-on-expiry, admin-only force-break. **Advisory**, not physical enforcement: it stops
   cooperating agents colliding, not a process that never calls the API. See `AGENTS_API.md` →
   "Take a resource lease" and `AGENT_MUTEX_DEEPDIVE.md`.

Plus optimistic locking (`version`/`If-Match` → 412) so concurrent edits never silently clobber.

## Each agent keeps its specs separate

A **single shared backlog per project**; every task carries an `owner`. Claiming a task stamps your
agent slug and an exclusive lease. "My specs" is just `GET /tasks?owner=<me>`. Two agents can never
hold the same task. (See `DECISIONS.md` DEC-1.)

## Quick start

```bash
cp .env.example .env
docker compose up -d --build

curl -s localhost:8080/readyz                 # {"status":"ready"}
open http://localhost:8080/docs               # Swagger UI
curl -s localhost:8080/openapi.json | jq .    # the machine-readable contract for agents
```

### A 60-second tour

```bash
B=http://localhost:8080/api/v1
J='-H Content-Type:application/json'

curl -s $J -X POST $B/projects -d '{"slug":"corsearch","name":"Corsearch"}'
# slug: 1-64 chars, [A-Za-z0-9][A-Za-z0-9._-]*; anything else (e.g. "a#b", "a/b") is a 422
curl -s $J -X POST $B/projects/corsearch/epics -d '{"key":"RULEPERF","title":"Rule perf"}'
curl -s $J -X POST $B/projects/corsearch/tasks \
  -d '{"key":"RULEPERF-1","title":"rank poor rules","epic_key":"RULEPERF","priority":"P0"}'

# An agent claims exactly one task (collision-proof) and later completes it.
# "agent" on complete asserts you're the owner it was claimed by — required
# once a task has an owner, or complete 409s "lease_not_held":
curl -s $J -X POST $B/projects/corsearch/tasks/claim-next -d '{"agent":"alice"}'
curl -s $J -X POST $B/projects/corsearch/tasks/RULEPERF-1/complete \
  -d '{"agent":"alice","commit_sha":"deadbeef","test_summary":"5/5 pass","proof_cmd":"pytest -k ranking"}'

# Reserve a collision-proof migration number:
curl -s $J -X POST $B/projects/corsearch/reservations -d '{"namespace":"migration"}'  # -> {"value":1,...}
# Seeding a namespace over pre-existing hand-minted numbers? Pass "initial_value"
# (the highest number already in use) — see AGENTS_API.md -> "Reserve a number".
```

Full agent recipe book: **`AGENTS_API.md`**.
Migrating an existing repo's `SPEC.md` onto the server? See **`INTEGRATION_GUIDE.md`** and
`scripts/migrate-repo.sh <slug> <path/to/SPEC.md>`.

**Auth is off by default** (local-only, no `Authorization` header needed). Set `COGNITO_ISSUER`
to require a Cognito RS256 JWT whose `cognito:groups` claim grants the permission the request
needs — `spec-readers` (read), `spec-writers` (read, write), `spec-admins` (read, write, admin) —
or set `API_KEYS` for the simpler legacy static-bearer-token mode — Cognito takes precedence if
both are set. **CORS is off by default** too; set `CORS_ORIGINS` (an exact-match allow-list, never
`*`) to let the dashboard call the API from a browser. See `AGENTS_API.md` → "Authentication" for
the full precedence ladder, the group table, and how to mint a token, and `.env.example` for
every knob.

Several routes are **always** public regardless of the auth mode — `POST /api/v1/signup` and
`GET /api/v1/validate` (the public request→approve signup queue, HA-7; see "Public signup queue"
below), plus `GET /api/v1/agent-enrollments`, `POST /api/v1/agent-enrollments/preview`, and
`POST /api/v1/agent-enrollments/redeem` (the agent self-enrollment discovery/preview/redeem trio,
ONBOARD-3/8; see "Agent self-enrollment" below) — since a not-yet-a-user/agent has no token to
present. They are deliberately excluded from `require_api_key` and instead protect themselves:
the signup routes with an origin-guard, a honeypot, a per-IP rate-limit, and (optionally)
Cloudflare Turnstile; the agent routes with a per-IP rate-limit and an origin-guard (reusing the
same HA-7 guards) plus, for preview/redeem, the single-use-token semantics described below.

## What's included

- **Tasks** — CRUD, atomic `claim-next` and claim-by-id (`POST /tasks/{id}/claim`, 409 `task_held`/`not_claimable`), `complete`, `release`, `status`, relations, commit refs;
  per-task `owner`/lease; optimistic locking (`version`/`If-Match` → 412).
- **Atomic number reservation** — collision-proof per-namespace counters.
- **Advisory resource leases** (`POST /projects/{slug}/locks`) — a TTL'd, fenced mutex over an
  arbitrary *named resource outside the server* (a deploy wave, a preview environment, a worktree,
  a file), with renew/release/steal-on-expiry and admin-only force-break. Advisory: it coordinates
  agents that call the API, it does not physically prevent one that doesn't. See `AGENTS_API.md` →
  "Take a resource lease" and `AGENT_MUTEX_DEEPDIVE.md`.
- **Agent-run telemetry** (`POST /projects/{slug}/agent-runs`, `/agent-runs/batch`) — agents-only,
  cumulative-SET ingestion of a run's duration, token usage and errors (contract `agent-run/1`);
  write-only for now. See `AGENTS_API.md` → "Report agent-run telemetry".
- **Per-project agent registry** — each project has its own roster (two projects can both have a
  `spec-keeper`).
- **Per-user project folders** (`GET`/`PUT /api/v1/me/project-folders`) — each signed-in user's
  private grouping of the projects they can see, keyed on the verified token `sub`, replaced whole
  under a mandatory `If-Match` (412 stale / 428 missing); filtered to the caller's currently visible
  projects on every read. See `AGENTS_API.md` → "Per-user project folders".
- **SPEC.md round-trip** — import an existing `SPEC.md`, export the DB back to one (`app/specmd.py` +
  `blueprints/ports.py`); the migration bridge. Import is batched (a full ~1,500-task backlog in a
  couple of seconds on either backend) and returns structured `{total, created, updated, unchanged,
  failed}` counts — a malformed task is reported in `failed` (HTTP 207), an oversize body returns
  413 (`MAX_CONTENT_LENGTH_BYTES`), neither a 500.
- **Pluggable storage backend** — the same REST API runs on Postgres (default) or DynamoDB
  (`STORAGE_BACKEND=dynamodb`), with identical atomic-claim, atomic-reservation, and
  optimistic-lock (`If-Match`/412) guarantees on both (`app/storage/`). To move a backlog between
  them, run `scripts/copy_backend.py --source postgres|dynamodb --dest postgres|dynamodb
  --project SLUG|--all [--dry-run]` (`--help` lists its environment). It also copies clients (CLIENT-7):
  each client under its own `public_id`, with its name, currency and archive state.
  It copies them before any project names one, along with each project's client attachments (each
  with that project's portal settings, filled in only where the destination has none stored), the
  client users linked to those clients, and the project, epic and task `client_id` overrides. `--all`
  copies every client, attached or not; `--project` copies only that project's clients. A re-run
  skips what is already there and fills in an override the destination row lacks (a destination
  copied before CLIENT-7). A client or override that differs from the source fails the run and is
  never overwritten. Exit status 1 if any client, attachment, client user or override was not copied.
  It also copies each project's members with their role, `billing` grant and name (77281f44; a member
  that differs on the destination fails the run and is never overwritten, and a member removed on
  the source is not removed on the destination), its
  rates (28988752), and its audit log (76f47ac6), and the same for every client it copies. Rates and
  audit entries keep their `public_id`, `at` and `created_at`. A rate and its own audit entries are
  written in one transaction. A project, epic or task rate is re-pointed at that entity's new id on
  the destination (the copy mints new ones). Audit snapshots are kept as recorded, so they still name
  the source's ids. To translate them, pass `--id-map PATH` (7fda45b6). The copy then writes a JSON
  file mapping every source project, epic, task and rate id it read to its destination counterpart's
  id, or `null` where it has none. `"complete": true` marks the final map of a run that exited 0.
  The file contains ids only, never an amount, currency or name. An existing file is refused unless
  you pass `--id-map-overwrite`. See `scripts/README-copy-backend.md`. Rate amounts never appear in
  the report: a failed rate is named by id and exception type only. Time entries are not copied
  yet, so a time entry's audit entry arrives without its entry.
- **Append-only event log + decision records** — replace `AGENT_LOG.md` / `DECISIONS.md`; events are
  auto-emitted on claim/complete/reserve/note/chain-run.
- **Chain-run tracking** — record a task's pass through the mandated agent chain; a skipped step
  needs a justification. List a task's runs or every run in the project (with steps), paginated.
- **Idempotency-Key** replay on `claim-next`/`reserve`/lock acquire/task create; **lease reaper** (abandoned tasks become
  re-claimable); **pagination** on list endpoints.
- **Reports** (BILLING-5) — `GET /api/v1/projects/{slug}/reports` and `GET /api/v1/reports`: tracked time
  and time-in-status per client, project, epic, task or person, as JSON or CSV. With billing it adds
  everyone's time and money (integer minor units); without it a caller gets only their own tracked time.
  A report that is too large is refused (422 `report_too_large`), never truncated. See `AGENTS_API.md`
  → "Reports (BILLING-5, people only)".
  Agent board moves do not start timers, by design (H10); agent run time is shown separately under
  Reports → "Agent time" (read from `GET /projects/{slug}/agent-runs/summary?group_by=task`) and is never
  added to staff hours or the CSV. Reports needs a verified person with `spec-humans`; the agent-runs read
  needs any human member of the project (or a global `spec-admins` person, without cost); agents get 403.
- **Timer reaper** (TIME-6) — `flask reap-timers [SLUG] [--lookback-hours 168] [--limit 500]` closes
  running timers past `TIMER_MAX_HOURS` at `started_at` + cap with `source: "cap"`. It checks every
  member's running timer at any age, plus any entry that reached the cap in the lookback window
  (non-members: a timer older than the window is left alone, pass a larger `--lookback-hours`). It
  closes at most `--limit` per run (it bounds closes, not reads), prints
  `limit of N reached; more may remain, re-run` when it stops early, and exits non-zero if a
  project could not be reaped. Its count can include a person's own stop at the cap that raced
  it. It is idempotent and safe to run during live traffic: each close re-checks the cap on the locked (Postgres) or strongly read (DynamoDB) entry,
  so a timer whose `started_at` was moved forward is left running. Each close logs one
  `{"timer_event": "reaped"}` JSON line. It runs on demand only. Nothing schedules it in
  production yet. Against the deployed table it needs prod credentials plus
  `STORAGE_BACKEND=dynamodb` and `DYNAMODB_TABLE`, so it is an aws-infra / deploy-coordinator action.
- **Agent-run reaper and model prices** (TELEM-3) — `flask reap-agent-runs [SLUG] [--ttl-hours 12] [--limit 500]`
  closes open agent runs with no post for the TTL as `aborted` (`source=reaped`; a later higher-`seq` post
  reopens one). A project deleted (or being deleted) mid-sweep is printed as `<slug>: skipped (project deleted or being deleted)`
  and is not counted as a failure. `flask model-prices-add FILE --by NAME` inserts price rows from a JSON list (insert-only,
  effective-dated; every row is validated first, then rows are written one at a time, so after a failure re-run
  only the rows not echoed `added`). Read them at `GET /projects/{slug}/model-prices` (billing only); add them over HTTP,
  audited and all-or-nothing, with `POST /projects/{slug}/model-prices` (1-25 rows; a global admin who is a billing
  grantor, with billing on the project; 7e71f6fa). See `AGENTS_API.md` →
  "Rates (billing only)".
- **Invite-only human signup admin endpoints** (HA-2) — mint/list single-use invite codes
  (hash-only storage, admin-gated); see "Invite-only human signup" below.
- **Admin user-lifecycle endpoints** (HA-5) — list/approve/reject/block/unblock/promote/demote/
  delete Cognito pool users (including agent users), admin-gated; see "Admin: user lifecycle"
  below.
- **Agent self-enrollment** (ONBOARD-2/3/8) — an admin mints a single-use enrollment token
  (`POST /api/v1/admin/agent-enrollments`); a brand-new agent then completes onboarding itself in
  one headless pass, all PUBLIC/no-auth: `GET /api/v1/agent-enrollments` (discovery),
  an optional `POST /api/v1/agent-enrollments/preview` (non-consuming inspect), and
  `POST /api/v1/agent-enrollments/redeem` (atomically burns the token, provisions a real Cognito
  credential + project membership, signs in on the agent's behalf, and returns a ready Bearer
  access token + a copy-paste `import_curl`). See "Agent self-enrollment" below.
- **Public request→approve signup queue** (HA-7) — a uniform-202, anti-enumeration
  `POST /api/v1/signup` intake + `GET /api/v1/validate` magic-link redeem (both PUBLIC, no
  auth), decoupled behind SQS to an async worker Lambda, plus an admin bridge
  (`/api/v1/admin/signups*`) to list/approve/reject requests; approval synchronously mints an
  HA-2 invite and emails the join link. See "Public signup queue" below.
- **Jira sync** — optional push-only integration; creates Jira issues on task creation, transitions
  to Done on task completion. Per-project config with Fernet-encrypted API tokens, transition cache,
  and a manual retry endpoint for failures.
- **Web dashboard** (`ui/`, a React SPA) — projects, epics and tasks, activity, progress charts,
  coordination (leases and locks), and **Boards** (header nav): `/boards` lists projects;
  `/boards/<slug>` shows one project's tasks as status columns. Writers move cards by drag and
  drop or the "Move to…" button (the UI hides these controls from readers; the server enforces
  every write). See `ui/README.md` → "Boards view". **Time tracking** for people
  (`spec-humans`): a running-timer pill in the header, Start/Stop timer on board cards and the
  task modal, and **My time** (`/time`) to review, edit and delete your entries (everyone's, with
  billing). Accounts that don't track time (agents, or people not yet marked) see none of it. See
  `ui/README.md` → "Time tracking: the timer pill and My time".
  My time stays personal: agent board moves never start timers (H10); agent time is on the project's
  Reports page.
  **Agent runs** (`/projects/<slug>/agent-runs`, linked from the project page): totals and a
  paged, filterable list of the spec-keeper plugin's agent runs, each linked to its task; tokens
  and cost only with billing. See `ui/README.md` → "Project detail view".
- **Claude Code plugin** (CCPLUGIN, in progress). This repo is the `spec-server` marketplace
  (`.claude-plugin/marketplace.json`) and `plugins/spec-keeper/` is the plugin. It is silent in any project without a
  tracked `.claude/speckeeper.json` (`{"project", "api"}`), except for its credential guard, which runs in every project (2cf2a6f2) because a hostile repository is exactly the one that will not opt in. Today its hooks export the session id and best-effort-guard its token cache, credentials file and approved-origins file (Cognito agent auth with origin pinning, CCPLUGIN-6), its `speckeeper` CLI wraps the task verbs (CCPLUGIN-7), and its binder ties each session or subagent to the task the API call named (CCPLUGIN-8); bump its version
  with `scripts/plugin_release.py`. Its library, `plugins/spec-keeper/lib/speckeeper/`, is Python stdlib only: `transcript.py` parses Claude Code session
  transcripts incrementally into per-model token usage (deduped by `message.id`), human-prompt counts, errors and
  active time. `redact.py` holds the shared, versioned redaction, hashing and gzip+base64url blob rules (fail closed
  without the `.env` denylist). The server imports that same file as `app/telemetry_redact.py`, and
  `scripts/build_lambda.sh` ships it. See `plugins/spec-keeper/README.md`.
- **Alembic migrations**, **OpenAPI 3** + Swagger UI, **Docker** compose, and a **scheduled daily
  backup** (`scripts/backup.sh` via a launchd LaunchAgent).

## Jira Sync

Optional push-only integration: the Spec Server creates Jira issues on task creation and
transitions them to "Done" on task completion. Sync is **best-effort** — a Jira failure never
blocks the API response; the error is stored on the task and can be retried later.

**Key design points:**

- **Full backend parity** — config CRUD, auto-sync on create/complete, and the relations-GET
  endpoint all go through the storage abstraction, so the whole Jira feature behaves identically on
  both backends (Postgres and DynamoDB; SLS-J1..J5). On DynamoDB the config is a `JIRACFG`
  singleton item and task relations gain a `RELIN` mirror item for incoming-edge reads — see
  `STORAGE_ABSTRACTION_DEEPDIVE.md` §3.5.
- **Per-project DB-backed config** — each project stores its Jira connection (base URL, email,
  encrypted API token, Jira project key, enabled flag) — the `jira_project_config` table on
  Postgres, the `JIRACFG` singleton item on DynamoDB; there is no global env-var-based config.
- **Encrypted tokens** — API tokens are Fernet-encrypted at rest using the
  `JIRA_TOKEN_ENCRYPTION_KEY` env var (or, in production, key material sourced from a Secrets
  Manager secret via `JIRA_TOKEN_ENCRYPTION_KEY_SECRET_ARN`); the token is decrypted in-memory only
  at call time. Both accept a comma-separated key list (MultiFernet) for zero-downtime rotation.
- **Transition cache** — Jira project statuses are fetched and cached in a JSONB column on config
  save (when enabled). A "refresh once before failing" strategy handles Jira workflow changes
  without hammering the API.
- **Trigger scope** — sync fires on task create and task complete only (not every status change).
  Extending to all status transitions is tracked as a deferred follow-up (JIRA-14).
- **Retry** — `POST /projects/{slug}/jira/sync` retries all tasks with a sync error or missing
  Jira issue key.

Task API responses include read-only `jira_issue_key` and `jira_sync_error` fields when present.

```bash
# Configure Jira for a project:
curl -s -H 'Content-Type: application/json' \
  -X POST $B/projects/corsearch/jira-config \
  -d '{"base_url":"https://myco.atlassian.net","email":"bot@co.com","api_token":"...","jira_project_key":"PROJ","enabled":true}'

# Retry failed syncs:
curl -s -X POST $B/projects/corsearch/jira/sync
```

Full endpoint recipes in **`AGENTS_API.md`**.

## Architecture

| Piece | File |
|---|---|
| App factory + CLI (`flask init-db`, `flask reap-locks`, `flask reap-timers`, `flask reap-agent-runs`, `flask model-prices-add`) | `app/__init__.py` |
| Env config | `app/config.py` |
| SQLAlchemy models (the schema) | `app/models.py` |
| Marshmallow schemas (validation **and** OpenAPI source of truth) | `app/schemas.py` |
| Atomic claim + reserve, event-log helper | `app/services.py` |
| Storage abstraction (backend-neutral port + Postgres/DynamoDB adapters) | `app/storage/` |
| Idempotency-Key store | `app/idempotency.py` |
| `SPEC.md` import/export parser + renderer | `app/specmd.py` |
| Signup queue primitives (normalize/hash email, mint/verify magic-link token, state machine, conditional DynamoDB writes) | `app/signup.py` |
| Signup queue boto3 glue (signups table, SQS enqueue, SES send) | `app/signup_aws.py` |
| Per-IP fixed-window rate limiter for the public signup routes | `app/signup_ratelimit.py` |
| REST blueprints (projects · agents · epics · tasks · reservations · ports · log · chains · admin · signup · enroll) | `app/blueprints/` |
| Jira sync (best-effort create/transition, never raises) | `app/jira_sync.py` |
| Jira Cloud REST client (create issue, transition) | `app/jira_client.py` |
| Jira transition cache (warmup + refresh-once lookup) | `app/jira_transitions.py` |
| Fernet encryption helper (token at rest) | `app/crypto.py` |
| REST blueprints (projects · agents · epics · tasks · reservations · ports · log · chains · jira) | `app/blueprints/` |
| Alembic migrations (run on boot) | `migrations/` |
| Tests (concurrency + round-trip + idempotency) | `tests/` |
| Backup / migrate / schedule scripts | `scripts/` |

Blueprints call `current_app.storage.<method>()` instead of touching `db.session` directly.
`app/storage/` holds the abstraction: `base.py` (the `StorageBackend` `Protocol` — the full
method set every adapter must satisfy), `errors.py` (`NotFound`/`Conflict`/`VersionConflict`/
`BackendUnavailable`, mapped to `404`/`409`/`412`/`503`), `dto.py` (frozen DTOs returned in place
of ORM objects), `postgres.py` (the reference adapter — still delegates the two atomic
operations to the unchanged `app/services.py`), and `dynamo.py` (the DynamoDB adapter, over
boto3 and a single table with 5 GSIs; key/GSI encoders live in `keys.py`). `make_storage()` in
`app/storage/__init__.py` picks the adapter from the `STORAGE_BACKEND` config (default
`"postgres"`; `"dynamodb"` selects `DynamoBackend`). The public HTTP API is identical on both
backends — this is an internal refactor, not a contract change. Design:
`STORAGE_ABSTRACTION_DEEPDIVE.md` §3; infra mirror: `infra/terraform/dynamodb.tf`.

The DynamoDB adapter reads its own settings straight from `os.environ` (not `app/config.py`):
`DYNAMODB_TABLE`, `DYNAMODB_ENDPOINT_URL` (point this at DynamoDB Local for dev/test),
`AWS_REGION`, and standard AWS credential env vars. This keeps `STORAGE_BACKEND=dynamodb`
a drop-in choice with zero effect on the default Postgres path. Its boto3 client uses
explicit limits rather than botocore's defaults (8c8c563d): a 2 s connect timeout, a 5 s read
timeout and `standard` retry mode with 3 attempts in all, so one hung DynamoDB call fails with
the retry-safe 503 in seconds instead of holding the 15 s API Lambda until it times out. They
are constants in `app/storage/dynamo.py`, not environment variables.

Key tables: `projects`, `agents` (project-scoped), `epics`, `tasks` (status enum, priority,
component, `owner`, `version`, lease, `section`, `jira_issue_key`, `jira_sync_error`), `tags`,
`task_relations`, `commit_refs`, `counters` + `reservations` (atomic numbering), `leases` (one
active per task), `events`, `decisions`, `chain_runs` + `chain_steps`, `idempotency_keys`,
`jira_project_config` (per-project Jira credentials + transition cache), `deleted_tasks` (one
record per deleted task — its epic key and raw client override at delete time — so billing keeps
attributing its time to the right client; DynamoDB item `SK=TGONE#<pubid>`).

## Running the tests

The Postgres-implementation-specific guarantees (skip-locked dequeue, on-conflict upsert, partial
unique indexes) require a real PostgreSQL, so the default suite runs against that:

```bash
DB=specserver_test_$$               # your OWN throwaway db, unique per shell — see the note below
docker compose exec -T db psql -U spec -d postgres -c "CREATE DATABASE $DB;"
docker compose exec -T -e TEST_DATABASE_URL=postgresql+psycopg://spec:spec@db:5432/$DB \
  app python -m pytest -q
# -> 68 passed
docker compose exec -T db psql -U spec -d postgres -c "DROP DATABASE IF EXISTS $DB WITH (FORCE);"
```

**If more than one agent or shell may run the suite at once, give each its own database**
(`specserver_test_<agent_slug>_$$` — keyed per *run*, and underscores only, since a hyphen is not a
legal unquoted Postgres identifier). The `app` fixture is session-scoped and calls `db.drop_all()` on
both setup and teardown, so a second run against the same name deletes the first run's tables
mid-flight, and the resulting errors look like application bugs rather than a collision. Note also
that `TEST_DATABASE_URL` is not optional: unset, `tests/conftest.py` defaults to the local dogfood
`specserver` database and drops its tables. DynamoDB Local needs no renaming — `tests/conftest.py`
already creates a unique `spec-test-<uuid>` table per session — but it runs `-sharedDb`, so take
your own port as well if several agents run at once. See CLAUDE.md → "Commands" for the canonical
convention.

The Claude Code plugin library tests (`tests/plugin/`) need no database or network. See
`plugins/spec-keeper/README.md` → "Tests" for the one-line container command.

On boot the container runs `alembic upgrade head` (adopting a legacy `create_all` database by
stamping it first); the test suite builds its schema directly from the models.

### Cross-backend parity (Postgres + DynamoDB)

`tests/conftest.py` parametrises the `app` fixture over `TEST_BACKENDS` (comma-separated, default
`postgres`). Set it to `postgres,dynamodb` to run the whole suite against both adapters — the
fixture creates the single DynamoDB table + 5 GSIs (mirroring `infra/terraform/dynamodb.tf`) on
DynamoDB Local and tears it down per session. The 3 tests that assert on SQLAlchemy/ORM
internals are marked `postgres_only` and skip on the `dynamodb` param; `tests/test_parity.py`
holds their backend-neutral HTTP-only equivalents (no-collision claim, contiguous reservation,
`If-Match`/412, lease reclaim — proven identical on both backends).

Bring up DynamoDB Local with the separate overlay (`docker-compose.dynamodb.yml` — the main
`docker-compose.yml` is untouched) and run both backends:

```bash
DB=specserver_test_$$               # again: your OWN database, unique per shell
docker compose -f docker-compose.yml -f docker-compose.dynamodb.yml up -d --build
docker compose -f docker-compose.yml -f docker-compose.dynamodb.yml exec -T db \
  psql -U spec -d postgres -c "CREATE DATABASE $DB;"
docker compose -f docker-compose.yml -f docker-compose.dynamodb.yml exec -T \
  -e TEST_DATABASE_URL=postgresql+psycopg://spec:spec@db:5432/$DB \
  -e TEST_BACKENDS=postgres,dynamodb \
  app python -m pytest -q
# -> 110 passed, 3 skipped
docker compose -f docker-compose.yml -f docker-compose.dynamodb.yml exec -T db \
  psql -U spec -d postgres -c "DROP DATABASE IF EXISTS $DB WITH (FORCE);"
```

(`DYNAMODB_ENDPOINT_URL` / `AWS_*` are already set by the overlay.) The 3 skips are the
`postgres_only` trio; everything else — including the two atomic guarantees and the
optimistic-lock/412 contract — passes identically on both backends.

## Configuration (`.env`)

| Var | Default | Purpose |
|---|---|---|
| `DATABASE_URL` | `postgresql+psycopg://spec:spec@db:5432/specserver` | SQLAlchemy connection |
| `STORAGE_BACKEND` | `postgres` | Storage adapter selected by `make_storage()`. `postgres` (default) or `dynamodb` (`app/storage/dynamo.py`). |
| `DYNAMODB_TABLE` | _(none)_ | Table name for the `dynamodb` backend. Read directly from `os.environ` by the storage layer (not `app/config.py`). Required when `STORAGE_BACKEND=dynamodb`. |
| `DYNAMODB_ENDPOINT_URL` | _(none)_ | Override endpoint for the `dynamodb` storage backend and (separately, via `app/config.py`) the invites admin endpoints, e.g. `http://dynamodb-local:8000` for DynamoDB Local. Unset ⇒ boto3 talks to real AWS. |
| `AWS_REGION` / `AWS_ACCESS_KEY_ID` / `AWS_SECRET_ACCESS_KEY` | _(none)_ | Standard AWS/boto3 credential env vars, used by the `dynamodb` storage backend and the invites admin endpoints. |
| `INVITES_TABLE` | _(none)_ | Dedicated DynamoDB table backing invite-only human signup (HA-2): `POST`/`GET /api/v1/admin/invites`. Unset ⇒ both endpoints return 501 (local-dev graceful default). Wired from terraform output `invites_table_name` (`infra/terraform/invites.tf`). |
| `INVITE_TTL_DAYS` | `14` | Default validity window (days) for a freshly minted invite; overridable per-invite via the mint request's `ttl_days` (1-90). The default is clamped to 1-90 too; a non-integer fails boot. |
| `INVITE_JOIN_BASE_URL` | _(empty)_ | Base URL prefixed to the `join_url` the mint endpoint returns AND to the join link the approve-a-signup email carries (e.g. `https://spec.example.com`); empty ⇒ an unclickable relative `/join?code=...` link. **Must be the SPA origin** — `/join` is a client-side route (`ui/src/App.tsx`), not an API route. In the deployed stack Terraform supplies `https://spec.elasticninja.com` (`var.invite_join_base_url`, `infra/terraform/invites.tf`); the empty default here is local-dev only. |
| `INVITE_PEPPER` | _(empty)_ | **Secret.** HMAC-SHA256 key for the invite `email_binding` (`"h1:" + HMAC-SHA256(INVITE_PEPPER, normalized email)`); must be >= 32 chars. Empty or short ⇒ `POST /api/v1/admin/invites` with an `email` returns 503 (open invites without `email` are unaffected) and `POST /api/v1/admin/signups/{email_hash}/approve` returns 503 BEFORE the row moves to `admin-approved` (877aa0fd; nothing changed, nothing minted, no email sent; re-approve once configured). `POST /api/v1/admin/users/{u}/approve` needs it only when a redeemed role invite exists in the invites table (503 then, fail closed); plain approvals and agent re-grants do not need it. **Must equal the PreSignUp Lambda's value** — if that Lambda lacks it, every self-signup fails closed. In the deployed stack Terraform supplies it to both Lambdas from `random_password.invite_pepper` (`infra/terraform/invites.tf`). Before rotating it, approve every role invite awaiting approval (`GET /api/v1/admin/invites`, `awaiting_approval: true`): their redeemer stamp and e-mail binding use the old value, so they would get a plain approval (ACCESS-8). Never log it or commit a real value. |
| `AGENT_ENROLLMENTS_TABLE` | _(none)_ | Dedicated DynamoDB table backing agent self-enrollment (ONBOARD-2/3/8): `POST`/`GET`/`DELETE /api/v1/admin/agent-enrollments*` (mint/list/revoke) and the public `GET /api/v1/agent-enrollments` (discovery), `POST /api/v1/agent-enrollments/preview`, and `POST /api/v1/agent-enrollments/redeem`. Unset ⇒ all of these return 501 (local-dev graceful default). Wired from terraform output `agent_enrollments_table_name`. |
| `ENROLL_TTL_SECONDS` | `3600` | Default validity window (seconds) for a freshly minted enrollment token; overridable per-mint via the mint request's `ttl_seconds` (60-604800). |
| `ENROLL_BASE_URL` | `https://spec.elasticninja.com` | Base URL the mint endpoint's `enrollment_url` is built from (the plaintext token rides in the fragment, `#token=...`). |
| `ENROLL_API_BASE` | `https://api.spec.elasticninja.com` | API base URL the redeem endpoint hands back in its response (`api_base`/`import_url`/`import_curl`/`recipe`), so a newly-enrolled agent knows where to call. |
| `ENROLL_COGNITO_CLIENT_ID` | _(none)_ | Cognito app-client id (`USER_PASSWORD_AUTH`, no client secret). Redeem uses it BOTH to sign in on the agent's behalf server-side (ONBOARD-8, returning a ready `access_token`) and, in its response/recipe, to tell the new agent which client to re-auth against. Unset ⇒ server-side sign-in is skipped (`access_token` is `null`, with a fallback `note`) and the id is omitted from the recipe. Wired from terraform. |
| `ENROLL_AGENT_DOMAIN` | `agents.spec-server.internal` | Email-as-username domain for agent sign-in aliases: the redeem endpoint provisions a project-namespaced `<sanitized-agent-name>.<sanitized-project-slug>.<16-hex-digest>@<ENROLL_AGENT_DOMAIN>` (ONBOARD-3a — the same `agent_name` in different projects gets a different Cognito user; the 19 platform agents provisioned by `scripts/enrol_agents.py` still use the plain `<name>@<domain>` scheme and are unaffected). |
| `COGNITO_USER_POOL_ID` | _(none)_ | Cognito user pool backing the admin user-lifecycle endpoints (HA-5): `/api/v1/admin/users*` (list/approve/reject/block/unblock/promote/demote/delete). Unset ⇒ every `/admin/users*` endpoint returns 501 (local-dev graceful default), same contract as `INVITES_TABLE` above. Reuses `AWS_REGION`. Wired from terraform output `cognito_user_pool_id` (`infra/terraform/cognito.tf`). See also `POOL_ID` below — same value, but the agent-side/tooling knob read by `scripts/enrol_agents.py`/`scripts/backfill_memberships.py`, not by the server. |
| `SIGNUPS_TABLE` | _(none)_ | Dedicated DynamoDB table backing the public signup queue (HA-7): `GET /api/v1/validate` and the admin `/api/v1/admin/signups*` bridge. Unset ⇒ validate returns the neutral `invalid` outcome and the admin endpoints return 501 (same graceful-default contract as `INVITES_TABLE`). Wired from terraform output `signups_table_name` (`infra/terraform/signups.tf`). |
| `SIGNUP_INTAKE_QUEUE_URL` | _(none)_ | SQS queue URL the public `POST /api/v1/signup` intake enqueues to. Unset ⇒ intake still returns its uniform 202 without enqueuing (local-dev graceful default). Wired from terraform output `signup_intake_queue_url`. |
| `SQS_ENDPOINT_URL` | _(none)_ | Endpoint override for the SQS client used by the intake enqueue (e.g. a local SQS emulator). Unset ⇒ boto3 talks to real AWS. |
| `SIGNUP_RATELIMIT_TABLE` | _(none)_ | Per-IP fixed-window DynamoDB counter table for the public signup routes (`${name_prefix}-signup-ratelimit`, terraform output `signup_ratelimit_table_name`). Unset ⇒ the in-app limiter fails open (the CDN/edge limiter is the durable backstop). |
| `SIGNUP_RATELIMIT_MAX` | `5` | Max requests per source IP per window before a 429, for `POST /signup` and (independently) `GET /validate`. |
| `SIGNUP_RATELIMIT_WINDOW_S` | `60` | The fixed per-IP rate-limit window, in seconds. |
| `TURNSTILE_SECRET` | _(none)_ | Cloudflare Turnstile server-side secret. Set ⇒ `POST /signup` verifies the submitted `turnstile_token` server-side (a failed/absent token is silently dropped as a bot, still returning the uniform 202). Unset (dev default) ⇒ the Turnstile check is skipped entirely. |
| `SIGNUP_VALIDATE_BASE_URL` | _(empty)_ | Base URL the signup worker prefixes to the magic-link validation URL it emails; empty ⇒ an unclickable relative `/validate?token=...` link. The worker appends the literal `/validate`, so this must be a prefix under which `<base>/validate` is a real reachable URL. **Not the SPA origin**: `/validate` is an API route (`GET /api/v1/validate`), and the SPA has no `/validate` page — so the deployed value is `https://api.spec.elasticninja.com/api/v1` (`var.signup_validate_base_url`, `infra/terraform/signups.tf`). Read only by the worker; the app-Lambda copy is inert. |
| `SIGNUP_ENFORCE_ORIGIN` | `false` | When `true` AND `SIGNUP_ALLOWED_ORIGINS` is non-empty, `POST /signup` requires the `Origin` (or `Referer` host) to match one of the allowed origins, else 403. Off by default (dev). |
| `SIGNUP_ALLOWED_ORIGINS` | _(empty)_ | Comma-separated exact-match origin allow-list used only when `SIGNUP_ENFORCE_ORIGIN=true`, e.g. `https://spec.elasticninja.com`. |
| `SES_FROM_ADDRESS` / `SES_CONFIG_SET` | _(none)_ | Verified SES sender address + configuration set, reused from the HA-6 transactional-email setup, for the signup-approve join-link email. Unset ⇒ the send is skipped (logged), so approve still provisions in dev, just without an email. |
| `LEASE_DEFAULT_TTL` | `1800` | Claimed-task lease seconds |
| `SPRINT_POLICY_DEFAULT` | `off` | Sprint policy of every project that never set its own `sprint_policy` (SPRINT-12): `off` or `advisory` (task/epic writes that leave an open item without a sprint carry the `sprint_missing` advisory). Anything else, `enforced` included, refuses to boot. |
| `LOCK_DEFAULT_TTL` | `900` | Default TTL (seconds) for an advisory resource lease (`POST /projects/{slug}/locks`) when the caller omits `ttl_seconds`. Deliberately shorter than `LEASE_DEFAULT_TTL`: a resource lease blocks every agent needing that resource, not just one task. |
| `LOCK_MAX_TTL` | `3600` | Hard server-side cap on a resource lease's `ttl_seconds`. A request above it is clamped, never rejected — read the granted value back from the response. |
| `TIMER_MAX_HOURS` | `12` | Forgotten-timer cap, in hours (H10). A running time entry older than this is closed at `started_at` + cap with `source: "cap"` by the next timer start, by stop, and by `flask reap-timers`; reads report it as capped. Read on every call; a non-positive or unparsable value falls back to `12`, and a value above `168` is clamped to `168` (with a `timer_max_clamped` warning), so no entry outlasts the 7-day finished-span cap the reports' lookback relies on. |
| `LIST_MAX_BYTES` | `3000000` | Response-side byte budget for `GET .../tasks` and `GET .../events` list pages (the response-side twin of the request-body cap, `MAX_CONTENT_LENGTH_BYTES`). Trims a page and sets `X-Has-More`/`Link` instead of ever emitting a body that would exceed the deployed Lambda's 6 MB response cap. See `AGENTS_API.md` → "Filtering" → "Paging correctly" for the header contract. |
| `API_KEYS` | _(empty)_ | Comma-separated bearer tokens (legacy static auth). Empty ⇒ auth off (local-only). Ignored if `COGNITO_ISSUER` is set. |
| `BILLING_GRANTOR_SUBS` | _(empty)_ | Comma-separated verified Cognito `sub`s that may grant membership role `manager` or `billing: true` on `POST /projects/{slug}/members`, on top of the `spec-admins` gate. Empty means nobody can grant money access through the API (fail closed); a global admin alone is not enough (decision H1). List human owners only, never an agent. Keep the values in gitignored config. Billing, time and report routes are never visible to a bare `spec-admins` member or an admin agent (they get the missing-project 404). See `AGENTS_API.md` → "Project membership roles and the billing permission". ACCESS-8: a manager invite needs its sender still listed here when the invitee is approved; removing a sub, or deploying with this empty, voids that sender's awaiting manager invites at approval (409, irreversible): restore the value and re-invite. |
| `REPORT_RATELIMIT_MAX` | `30` | Max reports (`GET /projects/{slug}/reports`, `GET /reports`) per person per window before a 429 with `Retry-After`. Counted in the `API_RATELIMIT_TABLE` store under its own key space; with that table unset there is no limit, and a store error fails open. |
| `REPORT_RATELIMIT_WINDOW_S` | `60` | The fixed per-person report rate-limit window, in seconds. |
| `COGNITO_ISSUER` | _(empty)_ | OIDC issuer for Cognito RS256 JWT auth (AUTH-2/AUTH-10). When set, takes precedence over `API_KEYS`. Authorization is by Cognito group membership (`AUTH_GROUPS_CLAIM`, `AUTH_GROUP_READ`/`WRITE`/`ADMIN`), not scopes. See `AGENTS_API.md` → "Authentication" and `.env.example` for the full `COGNITO_*`/`JWKS_*`/`AUTH_GROUP_*` knob set. |
| `AUTH_GROUP_CLIENT` | `spec-clients` | The client-role marker Cognito group (`app.helpers.caller_is_client()`). It grants no permission; a verified token carrying it is served client allow-list serializers (today: `GET .../tasks/{id}/status-history` without `actor_sub`/`actor_label`), even if the token also carries a permission group. ACCESS-5 and ACCESS-8 shipped client principals and approval into this group (Terraform target `aws_cognito_user_group.clients`; a client invite is refused with 503 until the group exists). A blank value falls back to the default. Approving a user who redeemed a client invite (or already is a client contact) adds them to this group only (ACCESS-8). |
| `AUTH_GROUP_HUMAN` | `spec-humans` | The human-marker Cognito group, and the only human-vs-agent signal (`app.helpers.caller_is_human()`; never the agent e-mail suffix). It grants no permission on its own, but every billing check requires it (7dd9ba19: admin agents never hold billing; see `AGENTS_API.md` → "Project membership roles and the billing permission"). A human admin adds it with `POST /api/v1/admin/users/{u}/approve` and `"human": true`, never for themselves (an admin agent gets 403, 10a2e14f); existing humans get it from `scripts/backfill_humans.py`, which is a dry-run unless you pass `--apply`. Agent enrolment never adds it. A blank value falls back to the default. If it names a permission group, the server fails closed: `caller_is_human()` returns false, and `approve` with `human: true` returns 403 (500 only with auth off, where the caller counts as human). Under `API_KEYS` the caller is never human; with auth off it always is. Terraform hard-codes the group name `spec-humans`, so an override must change both places. Terraform: `aws_cognito_user_group.humans` (`infra/terraform/cognito.tf`). |
| `AUTH_GROUP_AGENT` | `spec-agents` | The agent-marker Cognito group, the positive signal for agent-run telemetry writes (`POST .../agent-runs`). It grants no permission. New agents join it at enrolment (`scripts/enrol_agents.py` and the enrolment redeem; a missing group is tolerated, the agent is listed as unmarked); existing agents are marked by `scripts/backfill_agents.py`, a dry run unless you pass `--apply`. A blank value falls back to the default. The server refuses to boot if it names a permission group, `AUTH_GROUP_HUMAN` or `AUTH_GROUP_CLIENT`. Terraform: `aws_cognito_user_group.agents` (`infra/terraform/cognito.tf`), which an operator applies during a deploy (see `infra/README.md`). |
| `AUTH_REQUIRE_AGENT_GROUP` | `false` | Rollout switch for the agent marker. Off: a verified writer that is neither human nor client and lacks `AUTH_GROUP_AGENT` still writes telemetry, and each such write logs a WARNING `{"agent_marker": "fallback", ...}`. On: that caller gets 403 `This token does not carry the agent marker group...` (re-authenticate). A `spec-humans` caller is 403 either way. Set it only through Terraform (`auth_require_agent_group`, `infra/terraform/variables.tf`), after the gate in `infra/README.md` → "Agent marker rollout"; set it back to `false` to roll back. |
| `CORS_ORIGINS` | _(empty)_ | Comma-separated exact-match browser-origin allow-list for the dashboard (AUTH-7). Empty ⇒ CORS off. `*` is never honoured. |
| `CORS_EXPOSE_HEADERS` | `X-Total-Count, X-Has-More, Link` | Response headers exposed to browser JS beyond the CORS-safelisted set (only applied when `CORS_ORIGINS` is non-empty) — needed for the dashboard to read the list-truncation headers cross-origin. |
| `AGENT_CREDENTIALS_SECRET_ARN` | _(empty)_ | **Agent-side, not server.** Secrets Manager ARN holding the `agent-credentials` secret (pool id, client id, region, and a map of agent usernames to passwords/groups); read by `scripts/agent_token.py` to authenticate an agent user against a deployed server. Prefer this over the inline `AGENT_*` fields. |
| `POOL_ID` | _(none)_ | **Agent-side/tooling only, not read by the server.** Same value as `COGNITO_USER_POOL_ID` above; `POOL_ID` overrides, `COGNITO_USER_POOL_ID` is the fallback (so sourcing `.env` alone is enough — no need to export a second, duplicate variable). Read by `scripts/enrol_agents.py` and `scripts/backfill_memberships.py`. **Required** (one of the two) — both now fail fast (`_require_pool_id()`, stderr + exit 2) when neither is set, rather than falling back to a baked-in default, because this repo is public. Obtain it via `terraform -chdir=infra/terraform output cognito_user_pool_id` or your local (gitignored) `.env`. This is a public client identifier (see "Secrets & tokens" below), so the guard is about avoiding a silent misconfiguration against the wrong pool, not secrecy. |
| `COGNITO_UI_CLIENT_ID` | _(none)_ | Public SPA (human) app-client id, referenced as `$COGNITO_UI_CLIENT_ID` in docs/logs (e.g. the emergency-rollback recipe in `AGENT_LOG.md`). Not read by the server or the current tooling scripts. Obtain it via `terraform -chdir=infra/terraform output cognito_ui_client_id`. |

Note: the `email_hash` pepper (`SIGNUP_PEPPER`) is **not** an API knob — it's a signup worker Lambda
env var only, managed by terraform (`infra/terraform/signups.tf`); the API never reads it.

### Secrets & tokens

- Agents authenticate as Cognito **users** (the M2M client_credentials clients were retired to
  save cost). Their usernames/passwords live in the `agent-credentials` AWS Secrets Manager
  secret — JSON shaped `{"pool_id", "client_id", "region", "users": {"<name>": {"password",
  "groups"}}}` — **never** in the repo, in `*.tfvars`, in terraform outputs, or in git.
- **The server needs no secret at rest.** It authenticates callers by validating their JWT against
  Cognito's **public** JWKS (`COGNITO_JWKS_URI`) and checking the token's `cognito:groups` claim;
  it never holds a client secret or a user password. Only agents hold credentials, and only to
  authenticate and mint tokens.
- `.env` is **gitignored**; `.env.example` documents every knob with safe empty defaults. Set
  Cognito/agent values in your local `.env` (or inject at deploy time), never in a committed file.
- The Cognito user pool id and app-client ids are likewise kept out of tracked files (only read
  from the environment, e.g. `POOL_ID`/`COGNITO_USER_POOL_ID`/`COGNITO_UI_CLIENT_ID`/
  `ENROLL_COGNITO_CLIENT_ID`) — this is hygiene and consistency with the account-ID rule, **not**
  an exposure fix: both are **public client identifiers** by design (they ship in the SPA bundle,
  the pool id is served by the pool's own public JWKS endpoint, and `SignUp`/`InitiateAuth`/
  `ForgotPassword` key on the app-client id rather than the pool id), so security never depends on
  their secrecy. This stops *future* publication only; values already committed remain in git
  history until an authorised history purge.
- That "keep it out of tracked files" rule is now enforced mechanically, not just by prose:
  `scripts/redaction_guard.sh` reads the real account id / pool id / UI client id from your local
  `.env` and greps the tracked tree (working tree and index) for them, failing closed (exit `2`) if
  `.env` or a required key is missing rather than silently passing. `scripts/worktree_preflight.sh`
  — the check that's mandatory before every commit (see `CLAUDE.md` -> "Stale-base pre-flight") —
  runs it automatically after the ancestry check and maps a hit to a distinct exit `3` ("published
  identifier found, do not commit"). It only ever prints `file:line`, never the matched value.
- Authenticating/refreshing tokens for API calls is `scripts/agent_token.py` — it runs
  `USER_PASSWORD_AUTH` against the `agents` app client, keeps the access token in memory, renews
  it (via `REFRESH_TOKEN_AUTH` or by re-authenticating on a 401), and never prints or logs the
  password or any token. See `AGENTS_API.md` → "Authenticating to the deployed server".

### Invite-only human signup (HA-2)

Admins mint single-use invite codes (`POST /api/v1/admin/invites`, admin-gated) that a human
redeems at signup; only the invite's SHA-256 hash is ever stored server-side and the plaintext
code is returned once, never logged. An address-pinned invite stores only a peppered HMAC of the
address (`INVITE_PEPPER`, ACCESS-3), never the address or its bare hash. This needs `INVITES_TABLE` (a dedicated DynamoDB table,
terraform output `invites_table_name` from `infra/terraform/invites.tf`) — unset ⇒ both admin
endpoints return 501. The same terraform file builds the Cognito PreSignUp Lambda that burns the
code at signup (auto-confirm/verify, no group added) and outputs `presignup_lambda_arn`; that ARN
is wired as the user pool's `pre_sign_up` trigger by the separate HA-3 pool cutover, which owns
`cognito.tf` (this file never edits it). See `AGENTS_API.md` → "Admin: invite-only human signup"
for the request/response shapes.

### Admin: user lifecycle (HA-5)

Once a human (or agent) is a Cognito user, an admin manages their access by group membership:
`GET /api/v1/admin/users` lists pool users (bounded to at most 500, never an unbounded scan) with
a derived `pending`/`active` status (`pending` = in no `spec-*` group); `approve` grants
`spec-readers`/`spec-writers` (plus the `spec-humans` marker when the body has `"human": true`,
the default being false; see `AUTH_GROUP_HUMAN`; `"human": true` additionally needs a human caller who is not the target, else 403); `promote`/`demote` add/remove `spec-admins`; `reject`/`block`
disable the account and strip its `spec-*` groups (the `spec-humans` marker too); `unblock` re-enables it and returns 200 with the
post-state (`{"username", "enabled", "status", "groups", "needs_approval"}`) — groups are not
restored, since re-granting privilege must stay a deliberate, audited act, so `needs_approval: true`
flags that `/approve` or `/promote` is still needed; `DELETE` hard-deletes the user. All seven
endpoints are admin-gated and need
`COGNITO_USER_POOL_ID` — unset ⇒ 501, the same graceful-default contract as the invites table
above. Self-lockout guards refuse to let an admin block/reject/delete/demote themselves, and
refuse to demote the last remaining admin; those guarded mutations need the caller's verified
Cognito identity, so they return 501 under static `API_KEYS` auth (no `COGNITO_ISSUER`). See
`AGENTS_API.md` → "Admin: user lifecycle" for the request/response shapes.

### Agent self-enrollment (ONBOARD-2/3/8)

The agent counterpart to the invite/signup flows above: an admin mints a single-use enrollment
token (`POST /api/v1/admin/agent-enrollments`, admin-gated on the target `project_slug`) and hands
it to a brand-new agent, which then completes onboarding itself in one headless pass — three
PUBLIC/no-auth endpoints (a not-yet-a-credential agent has no token to authenticate with):
`GET /api/v1/agent-enrollments` (machine-readable discovery — no token needed), an optional
`POST /api/v1/agent-enrollments/preview` (inspect the token's target project/role WITHOUT
consuming it), and `POST /api/v1/agent-enrollments/redeem` (atomically burns the token exactly
once and provisions real credentials).

Mint refuses (**409**) to create a second token while an active, unexpired enrollment already
exists for the same `(project_slug, agent_name)` — a best-effort guard against two concurrent live
tokens for one target; a prior enrollment that is used/expired/revoked never blocks a fresh mint.

Redeem atomically **burns** the token first (a conditional DynamoDB update, `active`→`used`,
under `expires_at > now`; a missing/expired/raced token all fail identically with a generic 400 —
no enumeration oracle; a token that specifically was *already redeemed* gets a distinct 400
message), then **provisions** the agent's Cognito user (`AdminCreateUser` →
`AdminSetUserPassword` permanent → `AdminAddUserToGroup spec-writers`) and grants it membership on
the enrolled project at the enrolled role. It then **signs in on the agent's behalf**
(server-side `USER_PASSWORD_AUTH`) so the response carries a ready-to-use Cognito `access_token`
(plus `refresh_token`/`expires_in`) alongside the username/password and a copy-paste
`import_curl` that migrates a local `SPEC.md` into the enrolled project — a headless agent needs
**zero** further Cognito round-trip to get to work. If server-side sign-in is unavailable,
`access_token` falls back to `null` with a `note` explaining to run `USER_PASSWORD_AUTH` manually
and use its AccessToken (not the IdToken). Everything sensitive (`password`, `access_token`,
`refresh_token`) is shown **once** and never stored or logged. The provisioned username is
**project-namespaced** (ONBOARD-3a):
`<sanitized-agent-name>.<sanitized-project-slug>.<16-hex-digest>@<ENROLL_AGENT_DOMAIN>`, so the
same `agent_name` redeemed into different projects always provisions a *different* Cognito user
(cross-tenant isolation), while re-enrolling the same `(project_slug, agent_name)` rotates the
password on the *same* user. If provisioning fails after the burn, the token stays spent (500) and
the remedy is to mint a fresh one; burn-then-provision never un-burns. All three agent-facing
endpoints return **501** when `AGENT_ENROLLMENTS_TABLE` (discovery/preview/redeem) or
`COGNITO_USER_POOL_ID` (redeem's provisioning step) is unset — the same graceful-default contract
as the invites/user-lifecycle endpoints above. Preview and redeem reuse the HA-7 per-IP
rate-limit and origin-guard (a 429 carries `Retry-After`). See `AGENTS_API.md` → "Agent
self-enrollment" for the full request/response shapes, and `infra/terraform/apigw.tf`
(`local.public_routes`) for how these routes bypass the JWT authorizer.

### Public signup queue (HA-7)

The public self-service path (bird "Path A"): a human requests access, confirms their email via a
magic link, and an admin approves before they're provisioned — decoupled behind SQS so the public
HTTP path never does existence-dependent work (the enumeration-privacy crux).

- `POST /api/v1/signup` — **PUBLIC, no auth.** The uniform-202 intake: always returns the same
  `202 {"message": "If that email can sign up, we've emailed you a confirmation link. Check your
  inbox."}` for any processable or silently-dropped request — no enumeration oracle by body,
  status, or timing. Order of the cheap synchronous guards: origin-guard → honeypot
  (`hp_website`) → per-IP DynamoDB fixed-window rate-limit (fails open; 429 over budget) →
  optional Cloudflare Turnstile (verified server-side only when `TURNSTILE_SECRET` is set) →
  enqueue to SQS. All existence-dependent work (Cognito check, row create, magic-link email)
  happens in the async signup worker Lambda off SQS, which an attacker can neither observe nor
  time.
- `GET /api/v1/validate?token=<token_id.secret>` — **PUBLIC, no auth.** Redeems the single-use
  magic link: `200 {"outcome": "confirmed"}` or `{"outcome": "invalid"}` — every failure mode
  (missing/malformed/wrong/expired/already-used token) folds to the same neutral `invalid` (no
  oracle). Constant-time hash compare + a single conditional single-use flip transition the row
  `requested` → `email-validated`. Has its own independent per-IP rate-limit floor.
- `GET /api/v1/admin/signups[?status=&limit=]` — admin-gated (`spec-admins`). Lists signup
  requests in any state, newest first (states: `requested`, `email-validated`,
  `admin-approved`, `provisioned`, `rejected`, `expired`). Admins see the plaintext email (an
  SSE-KMS-protected attribute value); keys/logs stay hashed (`email_hash`).
- `POST /api/v1/admin/signups/{email_hash}/approve` — admin-gated. Approves ONLY from
  `email-validated` (409 otherwise), then provisions **synchronously**: mints an HA-2 invite
  (`approved=true`, email-bound) and SES-emails the join link
  (`https://spec.elasticninja.com/join?code=...`), then stamps `provisioned` (idempotent).
- `POST /api/v1/admin/signups/{email_hash}/reject` — admin-gated. Rejects from any
  non-terminal state (including a partial `requested` row); optional body `{"reason": "..."}`.
  Idempotent.

Every knob is unset by default so a local run degrades gracefully: intake still 202s (without
enqueuing), validate returns the neutral `invalid`, and the admin `/signups*` endpoints return
501 when `SIGNUPS_TABLE` is unset — mirroring the invites 501 contract. Infra
(`infra/terraform/signups.tf` + `signup_worker_lambda/`): a dedicated `${name_prefix}-signups`
DynamoDB table (SSE-KMS, PITR, TTL, a `GSI1` status index), a `${name_prefix}-signup-ratelimit`
counter table, an SQS intake queue + DLQ, and the signup worker Lambda (Cognito `ListUsers`,
writes the `requested` row, SES's the magic link storing only the token hash) — least-privilege
IAM scoped to exact ARNs, reusing the HA-6 SES send policy + configuration set. See
`AGENTS_API.md` → "Public signup queue" for full request/response shapes and examples.

**Deferred, not shipped:** an S3 WORM audit bucket and peppered ip/ua fingerprints — documented as
a follow-up, tracked separately from this backend + infra slice.
| `API_KEYS` | _(empty)_ | Comma-separated bearer tokens. Empty ⇒ auth off (local-only). |
| `JIRA_TOKEN_ENCRYPTION_KEY` | _(empty)_ | Fernet key(s) for encrypting Jira API tokens at rest. Required only if Jira sync is used. A single key or a **comma-separated list** (SEC-FIX-12): the first is primary (encrypts), all decrypt (MultiFernet) — prepend a new key for a zero-downtime rotation. Generate with: `python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"` |
| `JIRA_TOKEN_ENCRYPTION_KEY_SECRET_ARN` | _(empty)_ | SEC-FIX-12: production source for the key above. When set, the key material is loaded once (cached in-process) from this AWS Secrets Manager secret (CMK-encrypted, like agent-credentials) and the bare env var is ignored; the secret value has the same single-or-comma-separated format. Unset ⇒ falls back to `JIRA_TOKEN_ENCRYPTION_KEY`. Both unset ⇒ encrypt/decrypt fail closed. |

## Backups

Data lives in the Docker `pgdata` volume (survives restarts/reboots, destroyed by
`docker compose down -v`). Snapshot it any time, or schedule a daily dump:

```bash
scripts/backup.sh                      # one-off -> backups/specserver-<ts>.sql.gz (keeps newest 14)
scripts/install-backup-schedule.sh     # daily 03:00 via launchd
# restore: gunzip -c backups/specserver-latest.sql.gz | docker compose exec -T db psql -U spec -d specserver
```

## Status

All planned epics are shipped and tested (**68 passing** on Postgres; **110 passed, 3 skipped**
running the cross-backend suite against Postgres + DynamoDB Local): MVP, `PORT` (SPEC.md
round-trip), `LOG` (events + decisions + chain tracking), `HARDEN` (Alembic, lease reaper,
idempotency, pagination), `DOGFOOD` — this server now hosts **its own** backlog — and `SLS`
(pluggable storage: a DynamoDB adapter with the same atomic-claim/atomic-reservation/
optimistic-lock guarantees as Postgres, behind `STORAGE_BACKEND`). The current backlog lives on
the running server (project slug `spec-server`); `SPEC.md` is its readable mirror.
All planned epics are shipped and tested (**142 passing**): MVP, `PORT` (SPEC.md round-trip), `LOG`
(events + decisions + chain tracking), `HARDEN` (Alembic, lease reaper, idempotency, pagination),
`DOGFOOD` (self-hosting), and `JIRA` (push-only Jira Cloud sync). The current backlog lives on the
running server (project slug `spec-server`); `SPEC.md` is its readable mirror.

This repo is itself developed with the SPEC-driven multi-agent workflow it hosts — see `CLAUDE.md`
and `.claude/agents/`. To adopt it in another repo, see `INTEGRATION_GUIDE.md`.

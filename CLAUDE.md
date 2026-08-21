# Development Protocol

This project (the **Spec Server**) is itself built with the SPEC-driven, multi-agent
workflow it is designed to host. It bootstraps on `SPEC.md`, then migrates its own task
management to the running server (dogfooding).

Always follow the spec (`SPEC.md` for now; the Spec Server API once migrated — see
"Source of truth" below).
Always use your agents when changing code: planner → spec-keeper → implementer →
test-engineer → reviewer → security → documentation

Agent roster (`.claude/agents/`):
- **planner** — breaks large requests into an atomic, ordered implementation plan.
- **spec-keeper** — owns the task backlog; breaks work into atomic tasks and tracks status.
  It is the ONLY agent that mutates task state (via the Spec Server API, or `SPEC.md` pre-migration).
- **implementer** — writes the code for exactly one task.
- **test-engineer** — writes/improves automated tests and runs the narrowest check.
- **reviewer** — checks correctness, scope, and that exactly one task was done.
- **security** — audits for vulnerabilities, injection, and leaked secrets.
- **documentation** — updates README, `AGENTS_API.md`, and inline docs.
- **integrator** — the ONLY agent permitted to merge into `main`. Verifies gates returned, the base
  is current, nothing is silently reverted, and the suite is green AFTER the merge — then merges, or
  REFUSES with a reason. Never writes source, never deploys. Landing on `main` is not shipping.
- **feature-runner** — runs ONE task end-to-end through the mandated chain, code-only and
  parallel-safe. Use this INSTEAD OF a generic agent for any change touching app code.

Extended roster (adapted from the sibling bird-viz project for the AWS-deploy + UI + serverless
work — see the `AGENTS`, `SLS`, `AUTH`, `INFRA`, `UI` epics):
- **architecture-reviewer** — reviews component boundaries, the DynamoDB/Postgres data model, and the
  concurrency invariants. Read-only.
- **data-reviewer** — reviews the pluggable storage layer (Postgres + DynamoDB adapters), schema/
  migration discipline, key design, and adapter parity. Read-only.
- **performance-reviewer** — reviews latency hot paths, cold starts, query efficiency, and per-request
  cost. Read-only.
- **reliability-reviewer** — reviews failure modes, idempotency, multi-item atomicity, and the
  invariants under failure. Read-only.
- **ui-reviewer** — reviews the React/Vite dashboard's UI/UX, a11y, CSP-cleanliness, and copy.
  Read-only.
- **aws-infra** — the ONLY role that mutates AWS infra (Terraform durable, CLI transient); serverless
  stack (Lambda, DynamoDB, API Gateway, Cognito, CloudFront). Cost- and teardown-aware.
- **aws-cost-optimizer** — advisory: hunts AWS cost (Lambda/DynamoDB/logs/orphans). Read-only.
- **aws-teardown-enforcer** — owns the preview-env reaper; guarantees transient infra is torn down.
- **deploy-coordinator** — the ONLY role that deploys; runs the single coordinated deploy wave +
  mandatory unauthenticated-route smoke check.
- **deep-diver** — investigates a hard "why is X broken / how to build Y" question → a `_DEEPDIVE.md`.
- **report-writer** — maintains the self-contained HTML report (`report/report.html`), one tab per
  completed task, assembled from the task's Spec Server note journal.

Skill (`.claude/skills/`): **presentation-slides** — 16:9 matplotlib slides explaining the system.

For ANY code change the chain **spec-keeper → implementer → reviewer → security → integrator** is
MANDATORY; skipping a step requires an explicit one-line justification in `AGENT_LOG.md`.
For **UI** changes add **ui-reviewer**; for **storage-layer** changes (`app/storage/**`,
`app/models.py`, migrations) add **data-reviewer** and **reliability-reviewer**; for **AWS infra**
changes route through **aws-infra** (mutate) and **deploy-coordinator** (deploy) — never
`terraform apply` from a generic agent.

**The chain ends at the integrator, and only the integrator merges to `main`.** Every other agent
works on its own branch and stops when its gates return. This exists because merging is where this
project's failures actually happen: five silent reverts from stale worktree bases in one day, a
branch merged into itself, `main` left red because a merge "only touched `scripts/`", and rescued
work-in-progress that nearly landed as if it had been reviewed. The integrator refuses rather than
improvises, and **a refusal is a successful outcome.**

Landing on `main` is **not** shipping — deploying is a separate, explicitly authorised step.

## Source of truth

**The source of truth is now the DEPLOYED cloud Spec Server** (this project dogfoods its own
production deployment):

- **API (source of truth):** `https://api.spec.elasticninja.com` — Cloudflare-fronted API Gateway →
  Cognito-JWT-validated Lambda → DynamoDB (`eu-west-1`, account `$AWS_ACCOUNT_ID` — the real value
  lives in the gitignored `.env`, never in a tracked file; see `.env.example`). Backlog under
  project slug `spec-server`.
- **Dashboard:** `https://spec.elasticninja.com` (React SPA; humans sign in with Cognito passkeys /
  email-OTP via invite).
- **Auth (REQUIRED against the cloud):** every write needs a Cognito bearer token — agents mint one
  via `scripts/agent_token.py` (Cognito `USER_PASSWORD_AUTH`, creds in the `spec-server-dev/
  agent-credentials` Secrets Manager secret) and send `Authorization: Bearer <jwt>`; authorization is
  by `cognito:groups` (`spec-admins`/`spec-writers`/`spec-readers`). Locally (the `docker compose`
  dogfood on `:8080`, now SECONDARY) auth is off.
- Older phases: `SPEC.md` was the original flat-file source; then the local `docker compose` Spec
  Server (Postgres). Both are now mirrors/dev-only — the cloud DynamoDB instance is authoritative.
  `SPEC.md` is regenerated from the server as a readable mirror; spec-keeper talks to the API.

The whole point of this server is to replace fragile flat-file task management. The two
hard problems it solves — and which every agent must rely on rather than work around:

1. **Atomically claim exactly one task.** Never scan a file and "pick the next unchecked box"
   by hand — two agents racing both pick the same one. Call
   `POST /projects/{slug}/tasks/claim-next` with your agent slug; the server hands each caller
   a distinct task (`FOR UPDATE SKIP LOCKED`) or 204 when the backlog is dry.
2. **Allocate collision-free numbers atomically (a ticket dispenser, not a lock).** Never choose a
   migration/table/queue number by reading the max and adding one — that is exactly how "two agents
   both grabbed 024" happens. Call `POST /projects/{slug}/reservations` with a `namespace`; the
   server returns a unique, monotonically increasing value (`INSERT ... ON CONFLICT DO UPDATE
   RETURNING`). It guarantees the **number** is yours. It does **not** reserve, lock, or give you
   exclusive access to the resource you name with it.

A third primitive, the **advisory resource lease** (`POST /projects/{slug}/locks`), closes that gap
for a *named resource outside the server* (a deploy wave, a preview environment, a worktree, a
shared file): acquire, renew, release, steal-on-expiry, admin-only force-break. It is **advisory**
— it coordinates agents that call the API, it does not physically stop one that doesn't. See
"Concurrency invariants" and "Parallel-agent coordination" below, `AGENTS_API.md` → "Take a
resource lease", and `AGENT_MUTEX_DEEPDIVE.md` for the full design.

See `AGENTS_API.md` for the full recipe book and `README.md` for how to run the server.

## Each agent keeps its specs separate

Isolation model: a **single shared backlog per project**, with per-task **ownership**.
- When you claim a task, the server stamps it with your agent slug (`owner`) and a lease.
- "My specs" = `GET /projects/{slug}/tasks?owner=<me>`.
- Two agents never hold the same task: claim-next skips locked rows, and a partial unique index
  permits only one active lease per task.
- Hand off by releasing (`POST .../release`) or completing (`POST .../complete`).

## Work in atomic increments

1. Read the spec (claim a task via the API; pre-migration, read `SPEC.md`).
2. **Claim exactly one task** (`claim-next`) — never start work you didn't claim.
3. Restate the task in one sentence.
4. Make the smallest code change that completes only that task.
5. Run the narrowest relevant check (the affected `tests/test_*.py`, or `pytest -k <area>`).
6. Commit with a descriptive message + short tldr.
   - Work on a feature branch; **never commit to `main`** — that is the integrator's job alone.
   - **Run the stale-base pre-flight FIRST — it is mandatory before any commit** (see below).
7. **Complete the task** (`POST .../complete` with `commit_sha`, `test_summary`, `proof_cmd`) —
   this is the "flip the checkbox to [x]" operation. Add any discovered follow-up tasks
   (`POST .../tasks`). Pre-migration, mark `SPEC.md` instead.
8. Record decisions in `DECISIONS.md` if any were made.
9. Append an entry to `AGENT_LOG.md`.
10. **Tidy-up & git hygiene (definition-of-done — a task is NOT complete until ALL hold):**
    - `git status --porcelain` is EMPTY (clean tree). Every created/changed file is committed
      or covered by `.gitignore`. New files MUST be `git add`ed.
    - No scratch in the repo: temp goes under `/tmp` or an ignored `/scratch/`, never tracked.
    - The task is actually marked done in the backlog (server `status=done`, or `[x]` in `SPEC.md`)
      — not merely "suggested".
    - One logical commit per task, footer `Co-Authored-By: Claude Opus 4.8 <noreply@anthropic.com>`.
    - The mandated chain actually ran: reviewer AND security were invoked (or a recorded
      justification for skipping). A deferred `[SECURITY-REVIEW]` tag is NOT a substitute.
    - **The surface a consumer reads mentions the feature**, *next to the thing it relates to*: a
      dry-run beside the destructive operation it guards, a new error code inside the recipe for the
      endpoint that emits it. Prove it in `AGENT_LOG.md` — name the consumer file (e.g.
      `AGENTS_API.md`, `README.md`, the schema/response docstring, or for a workflow rule `CLAUDE.md`
      and the agent definitions that execute it; never a `*_DEEPDIVE.md`), the section that ALREADY
      existed there, and the line you added under it. A section of its own at the bottom, or
      documenting the feature only in `DECISIONS.md`/`AGENT_LOG.md`, does NOT satisfy this. A change
      with no consumer-facing surface records that one-line justification instead — but a new route,
      status code, response field, request parameter or header, env var, or CLI flag never qualifies.
11. Stop and report: files changed · test result · `git status` is clean · next recommended task.

### Stale-base pre-flight (required before every commit)

`git worktree add` resolves its start-point once, at creation. If the harness that launches an agent
passes a ref that has since moved, the worktree's HEAD sits at an **ancestor** of `main` instead of
its tip — and nothing looks wrong: the tree is clean, tests pass, and `git diff` shows exactly the
feature you wrote. The commit is nonetheless missing every commit that landed after that point, so
merging it **silently reverts them**; the diff disguises a partial revert as a feature. This has
produced four distinct failure shapes here, including a phantom duplicate backlog task. So before
you stage anything, prove your base is current — the check is one command and it must exit 0:

```sh
scripts/worktree_preflight.sh            # defaults to cwd; PREFLIGHT_BASE_REF overrides `main`
```

Exit `0` = `main` is an ancestor of HEAD, safe to commit; `1` = STALE, **do not commit** (rebase onto
`main` or recreate the worktree, as the failure message spells out); `2` = the check could not run
(not a worktree, base ref missing, or the redaction guard below could not verify) — treat that as a
stop, never as a pass; `3` = a **published identifier** reached a tracked file (see below). The
ancestry half of the script checks **ancestry only**, via `git merge-base --is-ancestor`. It deliberately does *not* use
`git merge-tree` as a conflict pre-check: that is unreliable and has cleared a merge here that then
failed, so a clean pre-flight is not a promise that the eventual merge is conflict-free.

Once ancestry passes, the pre-flight also runs `scripts/redaction_guard.sh`, which refuses to let the
AWS account id / Cognito user-pool id / Cognito app-client id reach a tracked file (the hard rule
under "Secrets & safety" below). It reads the real values from the **gitignored** `.env`, greps the
tracked working tree *and* the index, and prints only `file:line` — never the value, so the guard
cannot itself republish what it found. It **fails closed**: no `.env`, or a missing/empty key, exits
`2` rather than passing. `.env` is gitignored and so absent from every agent worktree, so the guard
falls back to the **main** worktree's `.env`; if you see exit `2`, populate that file from
`.env.example` rather than skipping the gate. (`PREFLIGHT_SKIP_REDACTION_GUARD=1` exists for
debugging the guard itself, not for getting a commit past it.)

Do not batch unrelated tasks. Do not refactor unless the task explicitly asks for it.
If the spec is wrong or incomplete, fix the spec first, then continue.
A task is not complete until all documentation is updated.

For actions needing permission multiple times, write a script and ask permission once.

## What this project is

A local **Flask + PostgreSQL** service (run via `docker-compose`) that exposes a concurrency-safe
REST API for managing task backlogs ("specs") for AI coding agents. It auto-generates an
**OpenAPI 3** document (served at `/openapi.json`, Swagger UI at `/docs`) that agents consume as
their interface contract.

Layout:
- `app/__init__.py` — the `create_app()` factory and CLI (`flask init-db`).
- `app/models.py` — SQLAlchemy schema (projects, agents, epics, tasks, tags, relations,
  commit refs, counters, reservations, leases, resource locks).
- `app/schemas.py` — Marshmallow schemas; the single source of truth for validation AND OpenAPI.
- `app/services.py` — the atomic operations: `claim_next_task` (skip-locked dequeue),
  `reserve_number` (on-conflict upsert), and `_next_lock_fence` (the same counter upsert under
  namespace `lock-fence`, backing the resource lease's fencing token).
- `app/storage/locks.py` — the resource-lease storage helpers shared by both adapters (effective
  state, TTL clamping, the `lock-fence` namespace constant); `app/blueprints/locks.py` — its HTTP
  surface.
- `app/blueprints/` — one flask-smorest Blueprint per resource (projects, agents, epics, tasks,
  reservations, locks) plus plain health probes.
- `tests/` — pytest, including the concurrency tests that prove no-collision claiming and
  collision-proof reservation. **Tests require a real PostgreSQL** (the guarantees are
  Postgres-specific): point `TEST_DATABASE_URL` at a throwaway database.

## Commands

- Run the stack: `docker compose up -d --build` → API at `http://localhost:8080`.
- Health: `curl localhost:8080/readyz`. OpenAPI: `curl localhost:8080/openapi.json`. Docs: `/docs`.
- Create the schema (idempotent): `flask init-db` (the container entrypoint runs this on boot).
- **Tests — every agent RUN gets its OWN Postgres database. Never share one, and never rely on the
  default.** Two things bite here:
  - `TEST_DATABASE_URL` is **not optional**. Unset, `tests/conftest.py` falls back to
    `.../specserver` — the local **dogfood** database — and the suite `drop_all()`s it.
  - The `app` fixture is session-scoped and calls `db.drop_all()` on setup *and* on teardown, so two
    runs pointed at one URL drop each other's tables mid-flight. The resulting "relation does not
    exist" / duplicate-key errors look exactly like application bugs, so they get investigated as
    product defects rather than as a collision.

  Name the database for the **run**, not just the role: several `feature-runner`/`test-engineer`
  instances run concurrently by design, so `specserver_test_<agent_slug>` alone still collides — the
  box already carries a `specserver_test_loglevel` *and* a `specserver_test_loglevel2`, which is that
  collision being worked around by hand. **Underscores only**: a hyphen is not a legal unquoted
  Postgres identifier (`feature-runner` → `feature_runner`).

  Run the block in a **single shell invocation** — shell variables do not survive between tool calls,
  and a split `$DB` silently expands to empty (`CREATE DATABASE ;` → syntax error, and a
  `TEST_DATABASE_URL` with no database name). If you must split it, substitute the literal name.

  ```bash
  AGENT_SLUG=feature-runner                    # your slug; a task-id prefix works just as well
  DB=specserver_test_${AGENT_SLUG//-/_}_$$     # _$$ = THIS SHELL — use one shell per run; if you
                                               # launch two runs from one shell, vary the suffix
  docker compose exec -T db psql -U spec -d postgres -c "DROP DATABASE IF EXISTS $DB WITH (FORCE);"
  docker compose exec -T db psql -U spec -d postgres -c "CREATE DATABASE $DB;"
  docker compose exec -T -e TEST_DATABASE_URL=postgresql+psycopg://spec:spec@db:5432/$DB \
    app python -m pytest -q
  docker compose exec -T db psql -U spec -d postgres -c "DROP DATABASE IF EXISTS $DB WITH (FORCE);"
  ```

  (The leading `DROP` makes the block re-runnable: Postgres has no `CREATE DATABASE IF NOT EXISTS`,
  so a reused name would otherwise fail at step 2.)

  Against a host Postgres rather than the compose `db` service, the same convention with the host
  URL (`TEST_DATABASE_URL=postgresql+psycopg://spec:spec@127.0.0.1:55432/$DB`), creating and dropping
  with `psql -h 127.0.0.1 -p 55432 -U spec -d postgres -c "CREATE DATABASE $DB;"` and
  `... -c "DROP DATABASE IF EXISTS $DB WITH (FORCE);"`. (`WITH (FORCE)` is PG13+ — fine on the
  `postgres:16` compose service; on an older host Postgres drop it and close your connections first.)
  A leftover database is harmless — sweep stale `specserver_test_*` occasionally — but a shared one
  is not, so when in doubt create a new one.
  **DynamoDB Local:** `tests/conftest.py` already names its table `spec-test-<uuid>` per session and
  deletes only that table, so table *names* never collide and there is nothing to rename. That is not
  a guarantee that one endpoint is safe to share under concurrent DDL — the service runs
  `-inMemory -sharedDb` (one store), and `AGENT_LOG.md` (2026-08-08) records parallel reviewers
  colliding — so if several of you run at once, take your own DynamoDB Local port too.

## Concurrency invariants (do not regress these)

Four guarantees hold on **both** backends (`STORAGE_BACKEND=postgres|dynamodb`) with identical
observable behaviour. Each is realised by a backend-specific primitive — the Postgres reference and
its DynamoDB equivalent are listed side by side. Never downgrade either to a read-then-write.
See `STORAGE_ABSTRACTION_DEEPDIVE.md` §4 for the full mapping and the "Backend parity (hard rule)"
section below for why divergence is a bug, not a "backend difference".

These four are the ONLY concurrency guarantees the server makes. The fourth (the resource lease) is
**advisory**: it coordinates agents that call the API before touching a resource; it cannot stop a
process that never calls it, or a paused holder that wakes after expiry and writes anyway. See
`AGENT_MUTEX_DEEPDIVE.md` §4.7 for exactly what it does and does not protect.

- **Optimistic locking on tasks.** `tasks.version` is the ETag; `If-Match: "v<n>"` on a mutation
  returns **412** on mismatch, and every task mutation increments `version`.
  - *Postgres:* the `version` column compared in the `UPDATE ... WHERE version = :expected`.
  - *DynamoDB:* a `ConditionExpression version = :expected` on the guarded `PutItem`/`UpdateItem`;
    a `ConditionalCheckFailedException` → `VersionConflict` → 412.
- **Atomic claim (exactly one winner).** `claim-next` hands each of N racing callers a distinct task.
  - *Postgres:* `SELECT ... FOR UPDATE SKIP LOCKED LIMIT 1`, then update.
  - *DynamoDB:* a GSI1 candidate `Query` (status+priority) + a conditional `UpdateItem`
    (`attribute_not_exists(owner) AND status = todo`), retrying the next candidate on
    `ConditionalCheckFailed`. Two racers never both win.
- **Atomic reservation (collision-proof numbering).** `reserve_number` returns a unique,
  monotonically increasing value per `(project, namespace)`.
  - *Postgres:* `INSERT ... ON CONFLICT (project_id, namespace) DO UPDATE SET current_value =
    current_value + 1 RETURNING`, backstopped by `UNIQUE(project_id, namespace, value)`.
  - *DynamoDB:* a per-item atomic `ADD current_value :1` on the counter item, backstopped by a
    conditional `PutItem` on a `UNIQUE(namespace, value)` guard item.
  - Do not replace either with read-max-plus-one.
- **Advisory resource lease (named-resource mutual exclusion).** `POST /projects/{slug}/locks`
  grants at most one live holder per `(project, resource)` with a TTL, a monotonic fence, renew,
  release, steal-on-expiry, and admin-only force-break. It is the third exclusivity primitive,
  distinct from both of the above: `claim-next` hands you WORK, `reserve_number` hands you a NAME,
  this hands you PERMISSION to touch something the server does not own (a deploy wave, a preview
  environment, a git worktree, a shared file). It is **advisory**: it coordinates cooperating
  agents that call the API before touching the resource; it does **not** physically prevent a
  non-participating process — a stray `terraform apply`, `git commit`, or editor session — from
  touching the resource anyway (`AGENT_MUTEX_DEEPDIVE.md` §4.7).
  - *Postgres:* one `resource_locks` row per `(project, resource)`, mutated in place —
    `INSERT ... ON CONFLICT (project_id, resource) DO UPDATE ... WHERE resource_locks.state <>
    'active' OR resource_locks.expires_at <= now() OR resource_locks.holder = :holder RETURNING` —
    zero rows returned ⇒ held-and-live ⇒ 409.
  - *DynamoDB:* a `PutItem` on `SK=LOCK#<resource>` with `ConditionExpression
    attribute_not_exists(PK) OR #state <> :active OR #exp <= :now OR #holder = :holder`; a
    `ConditionalCheckFailedException` → `Conflict` → 409.
  - The fence is a monotonic integer allocated from the SAME atomic counter primitive as
    reservations (namespace `lock-fence`, `app/services.py:_next_lock_fence`) — the same
    `_next_change_seq` upsert pattern, **never via `reserve_number()` itself** (that writes a
    `Reservation` audit row + an `Event` per call, which would pollute `GET /reservations` on
    every acquire) and **never read-max-plus-one**. Expiry is enforced INLINE by the conditional
    write on every acquire (steal-on-expiry); DynamoDB's `ttl` attribute is garbage-collection
    only, never the correctness mechanism (deletion can lag up to ~48h).
  - `holder` is derived server-side from the verified caller identity — never trusted from the
    request body when auth is on — so one agent can never release or renew another's lease by
    naming it. See `AGENTS_API.md` → "Take a resource lease" and `AGENT_MUTEX_DEEPDIVE.md` §4.

**Multi-item atomicity:** where Postgres relies on a single transaction to write several rows at
once — `complete` (task + commit + lease + event), `supersedes` (relation + destination-task flip) —
the DynamoDB adapter uses `TransactWriteItems` to keep the write all-or-nothing. Reservation's
audit-row + counter + event likewise commit in one `TransactWriteItems`.

## Backend parity (hard rule)

The storage backend is **switchable** (`STORAGE_BACKEND=postgres|dynamodb`), and the two backends
MUST always have **feature parity and identical observable behaviour**. This is non-negotiable:

- Every access pattern and every guarantee above (atomic claim, collision-proof reservation,
  optimistic locking / 412, task-lease semantics, advisory resource-lease semantics, idempotency,
  notes/relations/commits, import/export) must behave the **same** on both backends — same inputs →
  same outputs, same status codes, same error semantics. A behaviour that holds on one backend but
  not the other is a **bug**, not a backend "difference".
- **No feature lands on one backend only.** If you add or change anything in the storage layer,
  implement it in BOTH adapters (Postgres reference + DynamoDB) in the same task, or the task is
  not done.
- The **adapter-parity test suite** (SLS-8) is the enforcement mechanism: the concurrency and
  behaviour tests run against BOTH backends (Postgres + DynamoDB Local) and must pass on both.
  A change that can't pass on both backends is not mergeable — fix the adapter, don't skip the test.
- `data-reviewer` and `reliability-reviewer` explicitly check adapter parity; any divergence is at
  least a P1 finding.

## Secrets & safety (hard rules)

- Never commit real secrets. `.env` is gitignored; `.env.example` documents the knobs.
- **Never write the AWS account ID into a tracked file.** This repo is PUBLIC, and the account ID
  plus the region is what lets an outsider reconstruct a resource ARN (e.g. the cost-alerts SNS
  topic) with zero reconnaissance. Write `$AWS_ACCOUNT_ID` in docs/logs/deep-dives; the real value
  lives only in the gitignored `.env` (see `.env.example`). Terraform must derive it from
  `data.aws_caller_identity.current.account_id` (`infra/terraform/main.tf:38`), never a literal.
  Note: the ID remains in this repo's git HISTORY until a separate history-rewrite task; this rule
  stops FUTURE publication only. **This rule is now enforced mechanically**, not by prose alone: it
  regressed twice within hours of landing — once by the very commit whose message announced it — so
  `scripts/redaction_guard.sh` (run automatically by `scripts/worktree_preflight.sh` before every
  commit) greps the tracked tree for the real values out of the gitignored `.env` and exits non-zero
  on a hit.
- **Keep the Cognito user-pool id and app-client ids out of tracked files.** These are **public
  client identifiers** — they ship in plaintext in the SPA bundle, the pool id is exposed via the
  pool's own public JWKS endpoint (and is the `iss` claim of every token this system issues), and
  `SignUp`/`InitiateAuth`/`ForgotPassword` are keyed on the **app-client id**, not the pool id, so
  a pool id alone is not an auth surface. This rule is **hygiene and consistency** with the
  account-ID rule above, not a stronger rule than it — **security must never depend on either id's
  secrecy**. Write `$COGNITO_USER_POOL_ID` / `$COGNITO_UI_CLIENT_ID` in docs/logs/deep-dives; the
  real values live in the gitignored `.env` (`COGNITO_USER_POOL_ID`, `POOL_ID` — both read by
  `scripts/enrol_agents.py` / `scripts/backfill_memberships.py`, which now REQUIRE one of the two
  and refuse to run with no default rather than risk a silent misconfiguration against the wrong
  pool; `POOL_ID` takes precedence, `COGNITO_USER_POOL_ID` is the fallback). Genuinely secret
  values include the agent passwords in the `agent-credentials` Secrets Manager secret, the
  single-use invite codes, `TURNSTILE_SECRET` (`app/config.py:171`), `SIGNUP_PEPPER`
  (`app/signup.py:21,152`), and `API_KEYS` (`app/config.py:195`) — never those. As with the account
  ID above, this rule stops FUTURE publication only — the values remain in this repo's git history
  until the same authorised history purge.
- The optional `API_KEYS` bearer auth is for shared deployments; the default (empty) is local-only.
- Agents authenticate as Cognito **users** (via `USER_PASSWORD_AUTH`, no client secret) — the old
  M2M client_credentials clients were retired. Their usernames/passwords live in the
  `agent-credentials` AWS Secrets Manager secret (`{"pool_id", "client_id", "region", "users":
  {"<name>": {"password", "groups"}}}`), **never** in the repo, `*.tfvars`, terraform outputs, or
  git.
- **The server holds no secret at rest for JWT auth** — it validates tokens against Cognito's public
  JWKS (`COGNITO_JWKS_URI`) and checks the token's `cognito:groups` claim against `AUTH_GROUP_ADMIN`/
  `WRITE`/`READ`. Only agents hold credentials, to authenticate and mint tokens via
  `scripts/agent_token.py` (which never prints/logs the password or token). See README → "Secrets &
  tokens" and `AGENTS_API.md` → "Authenticating to the deployed server".
- SQL must stay parameterized (SQLAlchemy core / bound params) — never string-format user input
  into SQL. The security agent flags any raw f-string SQL with user data. (The DynamoDB adapter
  applies the same rule: values bind via `ExpressionAttributeValues`, never formatted into an
  expression string.)

## Parallel-agent coordination

The server coordinates **three** things, and it is important to know which three:
- **Claim work** with `claim-next` — no two agents get the same task. (A real exclusivity
  guarantee, over a task.)
- **Allocate names** with `POST /reservations` — no two agents get the same number. This is a
  **ticket dispenser, not a mutex**: it guarantees the *number* is unique, and confers **no
  exclusivity over the thing you name with it**, has **no TTL**, and has **no release**. Holding
  reservation `migration 25` does not stop another agent editing your file, running `terraform
  apply`, or deploying.
- **Take a resource lease** with `POST /projects/{slug}/locks` before touching a *named resource
  outside the server* — a deploy wave, a preview environment, a worktree, a shared file. Renew it
  while you work; release it when done. It is **advisory**: it stops cooperating agents from
  colliding; it cannot stop an agent that never calls the API. Prefer partitioning (your own
  worktree) or idempotency over a lease wherever you can — see `AGENT_MUTEX_DEEPDIVE.md` §6.3 for
  where a lease is the WRONG answer.
- **Keep your in-flight specs separate** via the `owner` field; hand off by release/complete.

Even with the lease, the following remain conventions the server does not enforce mechanically:
- Work in your OWN git worktree; never share a working tree with a parallel agent unless you also
  take a `worktree:<abs-path>` lease for it.
- `terraform apply` is genuinely mutex'd — by Terraform's own S3+DynamoDB state lock
  (`infra/terraform/backend.tf:86-105`), not by this server; do not also take a resource lease over
  terraform state (redundant, see `AGENT_MUTEX_DEEPDIVE.md` §6.3).
- `DECISIONS.md` and `AGENT_LOG.md` remain append-only local files; concurrent appends are made
  commutative by `merge=union` (`.gitattributes`), not serialised — a lease over an append-only log
  would serialise every agent's final write for zero gain.

## Deployed state and open items (as of 2026-08-21)

**This section is a snapshot and will go stale. The backlog on the deployed server is the source of
truth for every task id below — check the id, do not trust the summary here.** It exists because
"merged" and "deployed" are different states and nothing else in this repo records which is which
(that gap is itself filed, `002b8687`).

### Deployed

`main` @ `f62fc0f`, Lambda `spec-server-dev-api` `CodeSha256=OoVk5zwe...`, deployed 2026-08-21
20:34:09Z (wave 2; wave 1 shipped 09:46:58Z the same day). Verified live after the deploy:

- `GET /api/v1/projects/agent-bus/tasks?limit=1000` returns 782/782 in one page, `x-has-more: false`,
  no `Link` header. Before wave 1 the same call returned HTTP 500; after wave 1 it trimmed to 176
  rows per page.
- Task list rows no longer carry `notes`/`commits` — the keys are **absent**, not empty. Both remain
  on `GET /tasks/{id}`. Row size went 18,467 → 2,863 bytes. **This is a breaking response-shape
  change**; `row.get("notes", [])` is safe, `row["notes"]` raises.
- `access-control-expose-headers: etag,link,x-has-more,x-total-count`, so browser JS can read the
  truncation headers.
- The SNS `AllowCloudWatchAlarmPublish` statement and its `aws:SourceAccount` condition are intact,
  and `terraform plan -detailed-exitcode` returns 0 against the deployed stack.

### Open

1. **The relation DELETE endpoint is merged but NOT deployed.** Needs a deploy decision.
2. **`5582e608` — Cloudflare WAF 403s task bodies containing shell-shaped text.** BLOCKED: the fix is
   a rule change on public-facing infrastructure and needs explicit operator authorisation. Reproduced
   by three independent parties. The 403 is a Cloudflare HTML page with no JSON body, so it is
   indistinguishable from an auth failure — if a write fails on a body containing CLI flags, this is
   why, and it is not your token.
3. **`529bb4e9` priority is unresolved between gates** — security says P1, reliability-reviewer and
   data-reviewer say P2. Left at P1. A human decides; do not re-litigate it agent-side.
4. **`ea07734c`** — a malformed `SRC_DATABASE_URL` prints the DSN **including the password** in an
   uncaught traceback. Pre-existing, not fixed. The only known path where a real credential reaches a
   console.
5. **`cd876328` (P1)** — `copy_backend`'s exit code still does not count keyless-task children that
   are dropped, so exit 0 does not yet mean everything was copied.
6. **The response-size headroom is finite.** At ~2,863 bytes/row the 6 MB Lambda response cap is
   reached around **2,100 tasks**; `agent-bus` is at 782. The truncation headers are the durable fix —
   the projection bought headroom, not immunity. Never compute the next offset as `offset + limit`;
   follow the `Link` header until `X-Has-More` is false.
7. **`main` is 160+ commits ahead of `origin/main`, and the remote is unreachable from this machine.**
   Nothing recent has been published. This is why the identifier-redaction work (`SEC-REDACT-1`) could
   fix the values in place rather than needing a history rewrite — a rewrite was proposed and the
   operator **declined** it. Do not propose one again.
8. **Root-owned directories left by container test runs** need `sudo rm -rf` and cannot be removed by
   an agent: `/home/mike/source/wt-verify-dr`, `/home/mike/source/wt-verify-lp`,
   `/home/mike/source/wt-verify-lp-base`. Containers run as root and leave `.pytest_cache`/`__pycache__`
   behind; they are outside the repo and cannot affect `git status`.

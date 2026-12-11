# Development Protocol

This project (the **Spec Server**) is built with the SPEC-driven, multi-agent workflow it is
designed to host. It dogfoods its own production deployment.

A Flask + flask-smorest service over a **pluggable backend (PostgreSQL or DynamoDB)**, exposing a
concurrency-safe REST API for managing task backlogs ("specs") for AI coding agents. It
auto-generates an **OpenAPI 3** document (`/openapi.json`, Swagger UI at `/docs`) that agents
consume as their interface contract.

- `app/__init__.py` — `create_app()` factory and CLI (`flask init-db`).
- `app/models.py` — SQLAlchemy schema (projects, agents, epics, tasks, tags, relations, commit
  refs, counters, reservations, leases, resource locks).
- `app/schemas.py` — Marshmallow schemas; the single source of truth for validation AND OpenAPI.
- `app/services.py` — the atomic operations: `claim_next_task`, `reserve_number`, `_next_lock_fence`.
- `app/storage/` — `postgres.py` / `dynamo.py` adapters, `keys.py`, and `locks.py` (the
  resource-lease helpers shared by both adapters); its HTTP surface is `app/blueprints/locks.py`.
- `app/blueprints/` — one flask-smorest Blueprint per resource, plus health probes.
- `tests/` — pytest, including the concurrency tests that prove no-collision claiming and
  collision-proof reservation. **Tests require a real PostgreSQL** (the guarantees are
  Postgres-specific): point `TEST_DATABASE_URL` at a throwaway database.

## The agent chain

**spec-keeper is the ONLY agent that mutates task state.** Everyone else reads the backlog and
asks spec-keeper to claim, complete, or file.

The roster and each agent's purpose live in `.claude/agents/*.md` frontmatter, which the harness
already lists for you — this file does not restate it. What it defines is the **contract between
them**.

For ANY code change: **spec-keeper → implementer → reviewer → security → integrator** is
MANDATORY. reviewer and security are never skippable on a code change (T1 and up); skipping
anything else requires an explicit one-line justification in `AGENT_LOG.md`.

**Which gates run beyond those is TIERED by the change** — see `.claude/agents/_change-tiers.md`.
Every change used to run the same 5–8 gates, which is right for a storage adapter and wasteful for
a log-level tweak. The tier is **estimated** from the task text, then **measured** by the
implementer from the diff it actually produced (a `CHANGE PROFILE` block), and the measurement
wins:

| Tier | Floor trigger | Gates |
|---|---|---|
| **T0** | docs/comments/logs only — but NOT `CLAUDE.md` or `.claude/agents/**`, see T1 | reviewer |
| **T1** | any other change not confined to docs/comments/logs — the catch-all, including `infra/**`, CI, `CLAUDE.md` and `.claude/agents/**` | + security |
| **T2** | new/changed route, param, response field, status code, header, env var, CLI flag | + test-engineer + documentation |
| **T3** | `app/storage/**`, `app/models.py`, migrations, `app/services.py`, auth/signup, or any concurrency primitive in the diff | + data-reviewer + reliability-reviewer |

The floor is **objective** — recomputable from `git diff` by anyone. The implementer may raise the
tier, never lower it below the floor, and **a wrong tier is a finding that outranks whatever else a
gate found**, because an under-tiered change means the gate that would have caught the defect was
never spawned. No profile supplied ⇒ treat as T3. Two or more **surprises** (points where the brief
turned out to be wrong) force T3 regardless of paths; so does changing a test to make it pass, or
touching a file the brief did not name.

Independent of tier, **by path**: **UI** (`ui/**`) → ui-reviewer · **AWS infra** → aws-infra
(mutate) and deploy-coordinator (deploy); never `terraform apply` from a generic agent.

Use **feature-runner**, not a generic agent, for anything touching app code, `CLAUDE.md`, or
`.claude/agents/**` — otherwise a change authored directly by an orchestrator emits no CHANGE
PROFILE and spawns no gates, leaving the integrator as the only backstop. Skills live in
`.claude/skills/` (**presentation-slides** — 16:9 matplotlib slides explaining the system).

**Run independent gates concurrently** — reviewer, security, data-reviewer, reliability-reviewer
and ui-reviewer do not depend on each other. One message, multiple tool calls.

### Rules that exist because they were violated

- **Never poll for a subagent's result — you are woken when it finishes.** Spawning returns
  that agent's report to you, and a notification fires as each one completes. Do NOT `sleep`
  in a loop, do NOT re-read its output file, do NOT re-run `ListAgents` to check on it, and
  do NOT send it "are you done?". Every one of those costs tokens to learn nothing; the
  answer arrives on its own. Do work that does not depend on the result — and **do NOT end
  your turn until every agent you spawned has returned a verdict**; "dispatched" is not a
  status, and the integrator refuses on exactly that. **A wait loop is never the answer**:
  ```sh
  until [ -f /some/sentinel ]; do sleep 30; done      # WRONG — never do this
  ```
  That shell outlives you and waits forever on a file nothing creates. **85 accumulated in
  one session here**, until the machine carried 98 idle shells. If you must block on a
  genuinely external condition — a CI run, a container becoming healthy, never a sibling
  agent's report (a lease back-off under `_lease-protocol.md` is retrying an API call, not
  polling for a result) — run it as a background command under a hard `timeout N` and report the timeout as
  a failure.

- **A gate's verdict is the gate's to give.** A CHANGES-REQUESTED is closed by that gate
  re-verifying, never by the author asserting a fix, and never by adjudicating between gates that
  disagree. If gates contradict each other, report both and stop.
- **A fork of yourself is not an independent verdict.** Neither is a second instance sharing your
  environment: two agents on one broken DynamoDB Local reproduce the artefact, they do not
  confirm the defect.
- **Never report a verdict that has not arrived** — not as a prediction, not as a summary of what
  you expect. If a gate was killed, re-spawn it; do not end your turn with gates outstanding.
- **Gates do not re-run the full suite.** The owning runner supplies the test result and the exact
  command that produced it. Re-run only the narrowest slice your finding depends on. If you
  believe the suite is red, reproduce it on a code-identical tree of `main` BEFORE filing — two
  false "main is RED" reports came from a shared DynamoDB Local, not from the code.
- **A read-only agent must never leave the index staged.** One left a 575-line full reversal of
  the feature staged; committing then would have silently reverted it. Work from a standalone copy.
- **The chain ends at the integrator, and only the integrator merges to `main`.** Everyone else
  stops when their gates return. **A refusal is a successful outcome.**

Landing on `main` is **not** shipping. Deploying is a separate, explicitly authorised step.

## Source of truth

**The DEPLOYED cloud Spec Server**, not any file in this repo:

- **API:** `https://api.spec.elasticninja.com` — Cloudflare → API Gateway → Cognito-JWT-validated
  Lambda → DynamoDB (`eu-west-1`, account `$AWS_ACCOUNT_ID`). Backlog under project `spec-server`.
- **Dashboard:** `https://spec.elasticninja.com` (React SPA, Cognito passkeys / email-OTP).
- **Auth (REQUIRED):** every write needs a Cognito bearer token. Mint via `scripts/agent_token.py`
  (`USER_PASSWORD_AUTH`, creds in the `spec-server-dev/agent-credentials` secret); send
  `Authorization: Bearer <jwt>`. Authorization is by `cognito:groups`
  (`spec-admins`/`spec-writers`/`spec-readers`). Cloudflare 1010-blocks the default
  `Python-urllib` User-Agent — `agent_token.py`'s `authorized_request` already sends a real one;
  a hand-rolled `urllib` call will 403.
- `SPEC.md` and the local `docker compose` server on `:8080` are **mirrors / dev-only** (auth off
  locally). `SPEC.md` is regenerated from the server as a readable mirror.

See `AGENTS_API.md` for the recipe book, `README.md` for running the server.

The server exists to replace fragile flat-file task management. Rely on its primitives rather than
working around them:

1. **Claim exactly one task** — `POST /projects/{slug}/tasks/claim-next`. Never scan a file and
   pick the next unchecked box; two agents racing both pick the same one.
2. **Allocate numbers atomically** — `POST /projects/{slug}/reservations` with a `namespace`.
   Never read the max and add one; that is exactly how "two agents both grabbed 024" happens.
3. **Lease a named external resource** — `POST /projects/{slug}/locks`. See below.

### Ownership

A single shared backlog per project with per-task **ownership**. Claiming stamps your agent slug
(`owner`) and a lease. "My specs" = `GET /projects/{slug}/tasks?owner=<me>`. Two agents never hold
the same task. Hand off by releasing (`POST .../release`) or completing (`POST .../complete`).

## Work in atomic increments

1. Claim exactly one task (`claim-next`) — never start work you didn't claim.
2. Restate it in one sentence.
3. Make the smallest change that completes only that task.
4. Run the narrowest relevant check (the affected `tests/test_*.py`, or `pytest -k <area>`).
5. **Run the stale-base pre-flight — mandatory before any commit** (see below).
6. Commit on a feature branch; **never commit to `main`**.
7. **Complete the task** (`POST .../complete` with `commit_sha`, `test_summary`, `proof_cmd`).
   File discovered follow-ups (`POST .../tasks`), always with `sprint` (the sprint of the milestone the work
   delivers, usually the active one; `backlog` only if it is genuinely unplanned); read
   `advisories`, and on 422 `sprint_required` add the sprint and retry once. (The deployed server accepts `sprint` only
   after the sprint deploy, wave 28; an older one rejects the field with a 422.)
8. Record decisions in `DECISIONS.md`; append to `AGENT_LOG.md`.
9. Stop and report: files changed · test result · `git status` clean · next recommended task.

**Planning cadence.** The Spec Server is the single record of work: work becomes a task before it
starts, and a repo file or a chat is never its only record (`DECISIONS.md` → "planning cadence").
Regenerate the `SPEC.md` mirror from `GET .../export` after backlog changes.
- **Milestones** are outcomes a user or operator can verify, each with a `due_date` and a description
  of what "done" means. Work that fits no open milestone gets a new milestone first.
- **Sprints** are one-week `iteration`s, Friday → Thursday, each targeting exactly one open
  milestone. Every task is placed in one. Keep the next one or two `planned` (within the milestone's `due_date`, unless the user confirmed a re-plan; dated, milestone
  set, tasks placed), or milestone progress reads high.
- **Every Friday** spec-keeper rolls over (full procedure: `.claude/agents/spec-keeper.md`): close the old
  sprint with `carry_over_to` (prefer a planned sprint of the SAME milestone), start the next with `If-Match`, and
  close any milestone with nothing open and no open sprint. A `closing` sprint counts as current and its
  unfinished close (202, re-sent until 200) is finished first. If carry-over would cross milestones, re-plan explicitly (retarget the
  planned sprint, slip the due date, or, on the user's confirmation of that specific carry-over and never into
  backlog, close with confirm_cross_milestone) once the user confirms — the confirmation comes from the user in the
  orchestrating session and names the specific re-plan (a retarget names the fate of the milestone it empties:
  close it now, or keep it open with a new planned sprint, dates stated, created before the retarget), and a task
  note says why, names who relayed it and quotes it; otherwise the sprint stays active and the rollover is
  reported blocked.
- **Maintenance sprints.** In this rule, every 3rd sprint (`S3`, `S6`, `S9`...; iteration sprints only, never the backlog
  sprint) places at least 1/3 of its tasks on refactoring, tech debt, bugs and docs, tagged `refactor`,
  `tech-debt`, `bug` or `docs` (untagged: a `fix`/`docs`/`refactor`/`chore` title prefix). It still targets one
  milestone. spec-keeper checks the share while the sprint is `planned` and at the Friday rollover that starts
  it, and reports any shortfall; it moves nothing itself (detail: `.claude/agents/spec-keeper.md`).
- **A missed Friday is caught up by the first session afterwards**: the orchestrating session
  dispatches spec-keeper for this check on its first backlog action, which rolls over once per
  missed Friday. A session cron dies with its session. This is a convention; no hook enforces it.

Do not batch unrelated tasks. Do not refactor unless the task asks for it. If the spec is wrong,
fix the spec first. A task is not complete until documentation is updated.

For actions needing permission repeatedly, write a script and ask permission once.

### Definition of done — a task is NOT complete until ALL hold

- `git status --porcelain` is EMPTY. Every new file is `git add`ed or `.gitignore`d.
- No scratch in the repo: temp goes under `/tmp` or an ignored `/scratch/`, never tracked.
- The task is actually `status=done` on the server — not merely "suggested".
- One logical commit per task, with a descriptive message **+ a short tldr**, footer
  `Co-Authored-By: Claude Opus 4.8 <noreply@anthropic.com>`.
- reviewer ran, and **security ran on every T1-and-up change** (T0 = docs/comments/logs only, and
  never a file pinned T1 by `_change-tiers.md`). The tier determines the required set; it is NOT
  itself the justification for skipping a gate that tier requires. A deferred `[SECURITY-REVIEW]`
  tag is NOT a substitute.
- **The surface a consumer reads mentions the feature, next to the thing it relates to** — a
  dry-run beside the destructive operation it guards; a new error code inside the recipe for the
  endpoint that emits it. Prove it in `AGENT_LOG.md`: name the consumer file (`AGENTS_API.md`,
  `README.md`, a schema/response docstring, or for a workflow rule `CLAUDE.md` plus the agent
  definitions that execute it — never a `*_DEEPDIVE.md`), the section that ALREADY existed, and
  the line you added under it. A new section at the bottom does NOT satisfy this, nor does
  documenting it only in `DECISIONS.md`/`AGENT_LOG.md`. A change with no consumer-facing surface
  records a one-line justification instead — but a new route, status code, response field, request
  parameter or header, env var, or CLI flag never qualifies.

### Stale-base pre-flight (required before every commit)

`git worktree add` resolves its start-point once, at creation. If the harness passes a ref that has
since moved, the worktree's HEAD sits at an **ancestor** of `main` — and nothing looks wrong: clean
tree, passing tests, and a `git diff` showing exactly your feature. The commit is nonetheless
missing every commit that landed after that point, so merging it **silently reverts them**. This
has produced four distinct failure shapes here, including a phantom duplicate backlog task.

```sh
scripts/worktree_preflight.sh            # defaults to cwd; PREFLIGHT_BASE_REF overrides `main`
```

- `0` — `main` is an ancestor of HEAD, safe to commit.
- `1` — STALE. **Do not commit**; rebase onto `main` or recreate the worktree.
- `2` — the check could not run (not a worktree, base ref missing). A stop, never a pass.
- `3` — redaction guard: a tracked file contains a published identifier.

Once ancestry passes, the pre-flight also runs `scripts/redaction_guard.sh`, which refuses to let
the AWS account id / Cognito pool id / app-client id reach a tracked file (the "Secrets & safety"
rule below). It reads the real values from the **gitignored** `.env`, greps the tracked tree *and*
the index, and prints only `file:line` — never the value, so the guard cannot itself republish what
it found. It **fails closed**: no `.env`, or a missing/empty key, exits `2` rather than passing.
`.env` is absent from every agent worktree, so the guard falls back to the **main** worktree's
`.env`; on exit `2`, populate that file from `.env.example` rather than skipping the gate.
(`PREFLIGHT_SKIP_REDACTION_GUARD=1` exists for
debugging the guard itself, not for getting a commit past it.)

It checks **ancestry only**, via `git merge-base --is-ancestor`. It deliberately does not use
`git merge-tree` as a conflict pre-check — that is unreliable and has cleared a merge here that
then failed. A clean pre-flight is not a promise the merge is conflict-free.

## Commands

- Run the stack: `docker compose up -d --build` → `http://localhost:8080`.
- Health: `curl localhost:8080/readyz`. OpenAPI: `/openapi.json`. Docs: `/docs`.
- Schema (idempotent): `flask init-db` (the container entrypoint runs this on boot).

### Tests — every agent RUN gets its OWN database

Two things bite:
- `TEST_DATABASE_URL` is **not optional**. Unset, `tests/conftest.py` falls back to the local
  **dogfood** database and the suite `drop_all()`s it.
- The `app` fixture is session-scoped and `drop_all()`s on setup *and* teardown, so two runs on one
  URL drop each other's tables mid-flight. The resulting "relation does not exist" / duplicate-key
  errors look exactly like application bugs and get investigated as product defects.

Name the database for the **RUN**, not the role — several `feature-runner`/`test-engineer`
instances run concurrently by design. **Underscores only** (`feature-runner` → `feature_runner`).
Run the block in a **single shell invocation**; a split `$DB` expands to empty.

```bash
AGENT_SLUG=feature-runner
DB=specserver_test_${AGENT_SLUG//-/_}_$$     # one shell per run; vary the suffix if you launch two
docker compose exec -T db psql -U spec -d postgres -c "DROP DATABASE IF EXISTS $DB WITH (FORCE);"
docker compose exec -T db psql -U spec -d postgres -c "CREATE DATABASE $DB;"
docker compose exec -T -e TEST_DATABASE_URL=postgresql+psycopg://spec:spec@db:5432/$DB \
  app python -m pytest -q
docker compose exec -T db psql -U spec -d postgres -c "DROP DATABASE IF EXISTS $DB WITH (FORCE);"
```

(The leading `DROP` makes it re-runnable — Postgres has no `CREATE DATABASE IF NOT EXISTS`.)

Against a host Postgres, same convention with `-h 127.0.0.1 -p 55432`. (`WITH (FORCE)` is PG13+.)

**DynamoDB Local: take your own port too.** `conftest.py` names its table `spec-test-<uuid>` per
session, so table *names* never collide — but the service runs `-inMemory -sharedDb` (one store)
and parallel agents have collided on it. Agents have used :8000–:8052 concurrently.

**`TEST_BACKENDS` defaults to `postgres` only.** Setting `DYNAMODB_ENDPOINT_URL` is necessary but
NOT sufficient. Verify with `pytest --collect-only -q | grep -c '\[dynamodb\]'` and report the
number — a suite that passes with zero dynamodb params collected is a false green.

## Concurrency invariants (do not regress these)

Four guarantees hold on **both** backends with identical observable behaviour. Never downgrade any
to a read-then-write. Full Postgres↔DynamoDB mapping: `STORAGE_ABSTRACTION_DEEPDIVE.md` §4.

| Guarantee | Postgres | DynamoDB |
|---|---|---|
| **Optimistic locking** — `tasks.version` is the ETag; `If-Match: "v<n>"` → **412** on mismatch; every task mutation increments `version` | the `version` column in `UPDATE ... WHERE version = :expected` | `ConditionExpression version = :expected` on the guarded write; `ConditionalCheckFailed` → `VersionConflict` → 412 |
| **Atomic claim** — `claim-next` hands N racers N distinct tasks | `SELECT ... FOR UPDATE SKIP LOCKED LIMIT 1`, then update | GSI1 candidate `Query` (status+priority) + conditional `UpdateItem` (`attribute_not_exists(owner) AND status = todo`), retrying the next candidate on failure |
| **Atomic reservation** — unique, monotonic per `(project, namespace)` | `INSERT ... ON CONFLICT (project_id, namespace) DO UPDATE SET current_value = current_value + 1 RETURNING`, backstopped by `UNIQUE(project_id, namespace, value)` | per-item atomic `ADD current_value :1`, backstopped by a conditional `PutItem` on a `UNIQUE(namespace, value)` guard item |
| **Advisory resource lease** — at most one live holder per `(project, resource)`, with TTL, monotonic fence, renew, release, steal-on-expiry, admin-only force-break | one `resource_locks` row mutated in place: `INSERT ... ON CONFLICT (project_id, resource) DO UPDATE ... WHERE state <> 'active' OR expires_at <= now() OR holder = :holder RETURNING`; zero rows ⇒ held-and-live ⇒ 409 | `PutItem` on `SK=LOCK#<resource>` with `ConditionExpression attribute_not_exists(PK) OR #state <> :active OR #exp <= :now OR #holder = :holder`; `ConditionalCheckFailed` → 409 |

These four are the ONLY concurrency guarantees the server makes, and they are three *different*
kinds of exclusivity — do not substitute one for another:
- **`claim-next` hands you WORK.** A real exclusivity guarantee, over a task.
- **`reserve_number` hands you a NAME.** A **ticket dispenser, not a mutex**: it guarantees the
  *number* is unique and confers **no exclusivity over the thing you name with it**. No TTL, no
  release. Holding reservation `migration 25` does not stop another agent editing your file,
  running `terraform apply`, or deploying.
- **The lease hands you PERMISSION** to touch a named resource the server does not own — a deploy
  wave, a preview environment, a worktree, a shared file.

**The lease is advisory.** It coordinates agents that call the API before touching a resource. It
does NOT stop a process that never calls it, or a paused holder that wakes after expiry and writes
anyway (`AGENT_MUTEX_DEEPDIVE.md` §4.7).

Lease details that are easy to get wrong:
- The fence comes from the SAME atomic counter primitive as reservations (namespace `lock-fence`,
  `app/services.py:_next_lock_fence`) — **never via `reserve_number()`** (that writes a
  `Reservation` audit row + an `Event` per call, which would pollute `GET /reservations` on every
  acquire) and never read-max-plus-one.
- Expiry is enforced INLINE by the conditional write on every acquire (steal-on-expiry).
  DynamoDB's `ttl` attribute is garbage-collection only, never the correctness mechanism
  (deletion can lag ~48h).
- `holder` is derived server-side from the verified caller identity — never trusted from the
  request body when auth is on — so one agent can never release or renew another's lease by
  naming it. See `AGENTS_API.md` → "Take a resource lease" and `AGENT_MUTEX_DEEPDIVE.md` §4.

**Multi-item atomicity:** where Postgres uses one transaction for several rows — `complete` (task +
commit + lease + event), `supersedes` (relation + destination-task flip), reservation (audit row +
counter + event) — DynamoDB uses `TransactWriteItems` to keep the write all-or-nothing.

### Backend parity (hard rule)

The backend is switchable (`STORAGE_BACKEND=postgres|dynamodb`) and the two MUST have feature
parity and identical observable behaviour — same inputs → same outputs, same status codes, same
error semantics. A behaviour that holds on one backend but not the other is a **bug**, not a
backend "difference". This covers every guarantee above plus task-lease semantics, idempotency,
notes/relations/commits, and import/export.

**No feature lands on one backend only.** Implement in BOTH adapters in the same task or the task
is not done. The adapter-parity suite (SLS-8) enforces it: the concurrency and behaviour tests run
against both Postgres and DynamoDB Local and must pass on both. A change that can't pass on both
is not mergeable — fix the adapter, don't skip the test. data-reviewer and reliability-reviewer
check parity explicitly; any divergence is at least a P1.

## Parallel-agent coordination

Which primitive to reach for is above. What the server does **not** enforce mechanically:

- Work in your OWN git worktree, under `/mnt/sdb4/mike/mike/work/` — **never `/tmp`**. The snap
  Docker daemon has a private mount namespace and cannot see the host `/tmp`, so a bind-mounted
  worktree from there mounts EMPTY and pytest reports `no tests ran in 0.00s`, which looks exactly
  like a broken conftest. Never share a working tree with a parallel agent unless you also take a
  `worktree:<abs-path>` lease for it.
- Prefer partitioning (your own worktree) or idempotency over a lease wherever you can —
  `AGENT_MUTEX_DEEPDIVE.md` §6.3 covers where a lease is the WRONG answer.
- `terraform apply` is already mutex'd by Terraform's own S3+DynamoDB state lock
  (`infra/terraform/backend.tf:86-105`) — do not also lease terraform state (redundant).
- `DECISIONS.md`, `AGENT_LOG.md` and `*_DEEPDIVE.md` are append-only, made commutative by
  `merge=union` (`.gitattributes`) — not serialised. A lease over them would serialise every
  agent's final write for zero gain. **`CLAUDE.md` is NOT union-merged** — coordinate edits to it.
- Keep your in-flight specs separate via the `owner` field; hand off by release/complete.

## Secrets & safety (hard rules)

- **Never commit real secrets.** `.env` is gitignored; `.env.example` documents the knobs.
- **Never write the AWS account ID into a tracked file.** This repo is PUBLIC, and the account ID
  plus the region is what lets an outsider reconstruct a resource ARN (e.g. the cost-alerts SNS
  topic) with zero reconnaissance. Write `$AWS_ACCOUNT_ID` in docs/logs/deep-dives; Terraform
  derives it from `data.aws_caller_identity.current.account_id` (`infra/terraform/main.tf:38`),
  never a literal. **Enforced mechanically** by `scripts/redaction_guard.sh` via the pre-flight
  above — prose alone was not enough: it regressed twice within hours of landing, once by the very
  commit whose message announced it.
- **Keep the Cognito user-pool id and app-client ids out of tracked files.** Write
  `$COGNITO_USER_POOL_ID` / `$COGNITO_UI_CLIENT_ID`; the real values live in `.env`
  (`COGNITO_USER_POOL_ID`, `POOL_ID` — `POOL_ID` takes precedence; both are read by
  `scripts/enrol_agents.py` / `scripts/backfill_memberships.py`, which REQUIRE one and refuse to
  run with no default rather than risk a silent misconfiguration against the wrong pool). This is
  **hygiene and consistency** with the account-ID rule, NOT a stronger rule — these are public
  client identifiers: they ship in plaintext in the SPA bundle, the pool id is exposed via the
  pool's own public JWKS endpoint and is the `iss` claim of every token, and
  `SignUp`/`InitiateAuth`/`ForgotPassword` are keyed on the **app-client id**, not the pool id. So
  **security must never depend on either id's secrecy**.
- Both rules stop **FUTURE** publication only — the values remain in this repo's git HISTORY until
  a separate authorised history purge.
- **Genuinely secret:** the agent passwords in the `agent-credentials` secret, single-use invite
  codes, `TURNSTILE_SECRET` (`app/config.py:171`), `SIGNUP_PEPPER` (`app/signup.py:21,152`), and
  `API_KEYS` (`app/config.py:195`). Never those.
- **The server holds no secret at rest for JWT auth** — it validates tokens against Cognito's
  public JWKS (`COGNITO_JWKS_URI`) and checks `cognito:groups` against
  `AUTH_GROUP_ADMIN`/`WRITE`/`READ`. Only agents hold credentials, to mint tokens via
  `scripts/agent_token.py` (which never prints or logs the password or token). See README →
  "Secrets & tokens" and `AGENTS_API.md` → "Authenticating to the deployed server".
- Agents authenticate as Cognito **users** (`USER_PASSWORD_AUTH`, no client secret) — the old M2M
  `client_credentials` clients were retired. Credentials live in the `agent-credentials` Secrets
  Manager secret (`{"pool_id", "client_id", "region", "users": {"<name>": {"password",
  "groups"}}}`) — **never** in the repo, `*.tfvars`, terraform outputs, or git.
- **Known unfixed / operator-gated (the backlog is authoritative — check the id, not this list):**
  `ea07734c` — a malformed `SRC_DATABASE_URL` prints the DSN **including the password** in an
  uncaught traceback; the only known path where a real credential reaches a console. `5582e608` —
  the Cloudflare WAF 403s task bodies containing shell-shaped text; the fix is a rule change on
  public infrastructure and needs explicit operator authorisation. `529bb4e9` — priority disputed
  between gates; **a human decides, do not re-litigate it agent-side.** A git-history rewrite to
  purge the published identifiers was proposed and the operator **DECLINED** it
  (`DECISIONS.md` `DEC-SEC-HISTORY`) — do not propose one again.
- The optional `API_KEYS` bearer auth is for shared deployments; the default (empty) is local-only.
- **SQL must stay parameterized** (SQLAlchemy core / bound params) — never string-format user input
  into SQL. The security agent flags any raw f-string SQL with user data. The DynamoDB adapter
  follows the same rule: values bind via `ExpressionAttributeValues`, never formatted into an
  expression string.

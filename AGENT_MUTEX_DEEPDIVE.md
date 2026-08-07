# AGENT_MUTEX_DEEPDIVE.md — the reservation endpoint is a ticket dispenser, not a mutex

**Status:** investigation complete · design proposed · **no code or doc changed by this
investigation** (read-only + this file only).
**Date:** 2026-07-26 · **Author:** deep-diver · **Repo:** `/mnt/sdb4/mike/mike/source/spec-keeper`
**Deployed source of truth:** `https://api.spec.elasticninja.com`, project slug `spec-server`.

---

## 0. Scope, and what this investigation did NOT cover (no silent caps)

**Covered:** the full reservation/lease/claim code path on both backends; every
exclusivity-implying sentence in `CLAUDE.md`, `AGENTS_API.md`, `README.md`, `SPEC.md`,
`INTEGRATION_GUIDE.md`, `STORAGE_ABSTRACTION_DEEPDIVE.md`, and **all 19** files in
`.claude/agents/`; the full `git log` (~110 commits) including a programmatic scan of **every merge
across all refs** for dropped-parent-side files; `infra/terraform/` (dynamodb.tf, backend.tf,
reaper.tf, apigw.tf); `tests/conftest.py` + `tests/test_parity.py`.

**NOT covered — stated explicitly:**

- **No live AWS or deployed-API evidence.** `GET https://api.spec.elasticninja.com/api/v1/projects/
  spec-server/epics` returned **401** (auth required) and this sandbox has no usable
  `spec-server-readonly` / `spec-server-infra` credentials — `aws sts get-caller-identity` produced
  no identity and credential inspection was blocked by the permission classifier. The local
  `docker compose` mirror on `:8080` is **down** (`curl /readyz` → connection failure, code `000`).
  **Therefore: zero CloudWatch logs, zero DynamoDB `ConsumedCapacity`/throttle metrics, zero live
  backlog state in this document.** Every claim below is grounded in repo artifacts (source,
  terraform, git history, `AGENT_LOG.md`, `DECISIONS.md`) — which is sufficient here, because the
  question is a *design/doctrine* question, not a runtime incident. Where a claim would need
  runtime evidence, it is labelled a HYPOTHESIS.
- `AGENT_LOG.md` (1578 lines) and `DECISIONS.md` (907 lines) were **grepped exhaustively** across
  ~7 keyword families and **read in full only in selected regions**. Grep-only coverage:
  `AGENT_LOG.md` ~180-330, 620-730, 890-1125, 1165-1578; `DECISIONS.md` outside lines 1-60 and
  600-625. A prose incident using vocabulary none of the greps hit could have been missed.
- `ui/`, `app/blueprints/admin.py`, and the signup/enroll subsystem were not audited — out of scope.

---

## 1. Symptom

The doctrine written into `CLAUDE.md` (and propagated into `INTEGRATION_GUIDE.md`, `README.md`, and
four agent prompts) tells agents that the Spec Server is **the coordination layer** that replaced the
old "one writer at a time" convention, and that `POST /reservations` is how you "reserve **shared
identifiers**". Agents have been following that instruction. The correction from the prior design
turn is right, and the evidence is stronger than the correction claimed:

> *"the reservation endpoint turns out to be a ticket dispenser, not a mutex (no exclusivity, no TTL,
> no release), so the locking doctrine I wrote into CLAUDE.md overstates what it can enforce."*

The observable consequence: **the repo's own history contains a confirmed silent lost write and a
four-file clobber**, both on named resources (source files, an append-only doc) that no Spec Server
primitive can guard — and the project's mitigations were a git merge attribute and ~15 hand-written
prose file-ownership declarations, not a server call.

---

## 2. Evidence

### 2.1 What `reserve_number` actually is — CONFIRMED, both backends

**Postgres** — `app/services.py:94-124`:

```python
def reserve_number(project_id: int, namespace: str, reserved_by=None,
                   task_id=None, note=None) -> Reservation:
    """Atomically allocate the next number in ``namespace`` for the project."""
    stmt = (sa.text("""
            INSERT INTO counters (project_id, namespace, current_value)
            VALUES (:pid, :ns, 1)
            ON CONFLICT (project_id, namespace)
            DO UPDATE SET current_value = counters.current_value + 1
            RETURNING current_value
            """).bindparams(pid=project_id, ns=namespace))
    value = db.session.execute(stmt).scalar_one()
    reservation = Reservation(project_id=project_id, namespace=namespace, value=value, ...)
```

**DynamoDB** — `app/storage/dynamo.py:1242-1272`: an `UpdateExpression="ADD current_value :one"` on
`SK=COUNTER#<ns>` (`dynamo.py:1243-1251`), then a `TransactWriteItems` writing the audit row under
`attribute_not_exists(SK)` + the event (`dynamo.py:1269-1272`).

Backing model — `app/models.py:399-435`:

- `Counter` (`models.py:399-410`): composite PK `(project_id, namespace)`, one `current_value` int.
- `Reservation` (`models.py:413-435`): `namespace`, `value`, `reserved_by`, `task_id`, `note`,
  `created_at`, `UNIQUE(project_id, namespace, value)`. Its own docstring
  (`models.py:414-415`) says it plainly: *"Audit record of an allocated number."*

**There is no `expires_at`, no `state`, no `released_at`, no `holder`, and no resource key on
`Reservation`.** Contrast `Lease` (`app/models.py:441-464`), which has all of them — and is bound to
`task_id` only (`models.py:453-455`, FK to `tasks.id`), enforced by the partial unique index
`uq_one_active_lease` on `task_id WHERE state='active'` (`models.py:444-449`).

The HTTP surface confirms the shape: `app/blueprints/reservations.py` exposes exactly **two** GETs
and **one** POST (`reservations.py:18-54`). There is **no release, no renew, no TTL parameter, no
resource key**. The storage port declares the same three methods and nothing more —
`app/storage/base.py:116-121`. A repo-wide grep for a lock resource
(`grep -rn "class .*Lock\|locks" app/schemas.py app/storage/dto.py ui/src`) returns **zero** hits.

**Conclusion (CONFIRMED):** `reserve_number` allocates a unique, monotonically increasing integer per
`(project, namespace)` and writes an audit row. It confers **no exclusivity over anything**. Nothing
in the request or the response references a resource that is now "held". Two agents can each reserve
`migration 25` and `migration 26` and then both edit the same file, both run `terraform apply`, and
both deploy — the numbers are distinct and entirely beside the point.

### 2.2 The doctrine overstates it — verbatim, with `file:line`

Three phrases carry the overstatement. All others in the repo are accurate (notably
`AGENTS_API.md:168-170` *"use the returned `value` to **name** your resource"* and
`STORAGE_ABSTRACTION_DEEPDIVE.md:402-409`, which correctly scope the guarantee to
uniqueness/monotonicity of a number).

**(a) "replaces the one-writer-at-a-time convention" — the load-bearing overstatement.**

- `CLAUDE.md:226-227` — *"The server IS the coordination layer — this replaces the old "append-only
  shared file, one writer at a time" convention:"*
- `INTEGRATION_GUIDE.md:181` — *"## 4. Parallel-agent safety (now enforced by the server)"*
- `INTEGRATION_GUIDE.md:183` — *"The old "append-only shared file, one writer at a time" convention
  is replaced by DB guarantees:"*
- `INTEGRATION_GUIDE.md:188` — *"**Events/decisions** are append-only and concurrent-safe — no
  file-lock dance."*
- `README.md:3-5` — *"It replaces the fragile flat-`SPEC.md` workflow (manually picking the next
  unchecked box, hand-reserving migration numbers, **append-only file locking**)…"*
- `.claude/agents/feature-runner.md:23` — *"## Parallel safety — rely on the server, not file
  locks"* ← the imperative form: this instructs every code-touching agent to stop using file locks
  and rely on a server that has no file-lock substitute.

**(b) "Reserve shared identifiers" — the object of the verb drifts from *number* → *identifier* →
*resource*.**

- `CLAUDE.md:79` — *"2. **Reserve numbered resources atomically.**"* (the body at `:81-82` is exact;
  the heading is the seed)
- `CLAUDE.md:229` — *"- Reserve shared identifiers with `POST /reservations` (no two agents get the
  same number)."*
- `INTEGRATION_GUIDE.md:185` — *"- **Reserve** shared identifiers — two agents never get the same
  number."*
- `AGENTS_API.md:1016` — *"- Reserve shared numbers; never choose them."*
- `.claude/agents/spec-keeper.md:3` — *"…tracks status, **reserves numbered resources**, and flips
  tasks to done."*; `spec-keeper.md:27` — *"**Reserve numbered resources, never choose them.**
  Before anyone **creates** a new migration / table / queue number, reserve it"*
- `SPEC.md:133-134` — *"**Reserved identifiers:** reserve migration/table/queue numbers via `POST
  /reservations` **before use** — never choose one independently."*
- `STORAGE_ABSTRACTION_DEEPDIVE.md:569-571`, `:580` — extends reservation from numbers to
  *infrastructure identifiers* ("GSI/table identifier", "Reserve GSI index names").

**(c) Role-singularity presented as enforced coordination — backed by nothing in the server.**

- `.claude/agents/deploy-coordinator.md:8` — *"You take a wave of already-landed, code-only changes
  and ship them in ONE coordinated deploy. **You are the only role permitted to apply/deploy.**"*
- `.claude/agents/aws-infra.md:8` — *"**You are the only role permitted to mutate AWS
  infrastructure**, and you do so deliberately and reversibly."*
- `CLAUDE.md:40-41`, `CLAUDE.md:51` — the same rule in the roster and the chain section.

The only genuine mutual-exclusion primitive named anywhere in the docs is **Terraform's own**:
`.claude/agents/aws-infra.md:16` mentions *"remote state (S3 bucket + DynamoDB lock table)"*, and it
is real — `infra/terraform/backend.tf:86-105` provisions `aws_dynamodb_table.tfstate_lock`
(`name = "spec-server-tflock"`, `hash_key = "LockID"`, `prevent_destroy = true`), wired via
`backend.hcl.example:14` `dynamodb_table = "spec-server-tflock"`. **Terraform has the primitive the
Spec Server lacks.**

### 2.3 Real failure modes this gap allowed — from this repo's own history

#### INCIDENT A — CONFIRMED clobber: four source files, two parallel workstreams, one epic of rework

Merge `097130f` (2026-07-24 05:50) reconciled two origin PRs with the cloud branch. Verbatim from
the commit body:

```
- Conflicted app code (helpers.py, tasks.py, chains.py, tests/test_chains.py):
  KEEP the session versions — they use the storage abstraction
  (current_app.storage.*) + require_project_perm, which supersede origin's old
  direct-SQLAlchemy + require_api_key duplicates ...

FOLLOW-UP (deferred, filed separately): adapt the JIRA feature to the storage
abstraction — its auto-sync hooks (sync_task_created/completed) and the relations/
chain-runs GET were woven into the old SQLAlchemy task path and are NOT wired into
current_app.storage, so JIRA config/retry endpoints work on Postgres but the
auto-sync + those origin GET variants don't run on the deployed DynamoDB backend.
```

Verified independently: `git diff --stat 097130f^2 097130f -- app/blueprints/tasks.py
app/helpers.py app/blueprints/chains.py tests/test_chains.py` → 4 files, 565 insertions, 377
deletions relative to parent 2 — i.e. side 2's version of those files did not survive.

**Blast radius:** a shipped feature (JIRA auto-sync) was **silently dead on the production DynamoDB
backend** — an adapter-parity violation created by an uncoordinated concurrent edit. Remediation
took seven commits (`8072092`, then SLS-J1..J6 `8f223e4`/`7e112ec`/`86fd539`/`4058228`/`77548c7`/
`7701648`). `8072092`'s own body admits a second, nested loss: *"graft origin's jira_issue_key/
jira_sync_error dump-only fields onto TaskOut (**they were lost when I kept the session TaskOut**)"*.

**Classification: CONFIRMED-caused-by-missing-resource-lock.** Two writers, one named resource
(`app/blueprints/tasks.py` et al.), no primitive that could have serialised them.

#### INCIDENT B — CONFIRMED silent lost write on an append-only doc; damage still live today

Merge `1a7a95c` (2026-07-24 15:35), body: `# Conflicts:\n#\tSECURITY_DEEPDIVE.md`.

Verified: **`git diff --stat 1a7a95c^1 1a7a95c -- SECURITY_DEEPDIVE.md` is EMPTY** — parent 1 won
wholesale and the SEC-FIX-5 branch's edit vanished, undocumented in the merge message. The branch had
struck through its own finding as fixed. The damage is visible in the working tree **right now** —
`SECURITY_DEEPDIVE.md:74`:

```
| 1c | Signup/enroll per-IP limiter trusts spoofable headers | P2 | `app/blueprints/signup.py:61` | `_client_ip()` reads `CF-Connecting-IP` / `X-Forwarded-For` directly; forgeable on the raw path → limiter defeatable. |
```

…while `app/client_ip.py` exists and is the real home of that logic (`app/client_ip.py:24`,
`:36` — the origin-lock-gated `client_ip()`), i.e. the security register still cites stale evidence
for a fix that shipped.

**The timing is the punchline.** Two earlier append races on `AGENT_LOG.md` — merges `3a7f939`
(11:24) and `42f141c` (15:01), both carrying `# Conflicts:\n#\tAGENT_LOG.md` — were "fixed" 25
minutes later by commit `4cbf97b` *"chore: union-merge AGENT_LOG.md + DECISIONS.md (append-only
logs)"*, creating `.gitattributes:1-2`:

```
AGENT_LOG.md merge=union
DECISIONS.md merge=union
```

That is **git surrendering mutual exclusion and making concurrent appends commutative instead** —
applied to an allowlist of exactly two paths. **Nine minutes later**, a third append-only doc
(`SECURITY_DEEPDIVE.md`) — not on the allowlist — lost a write. A lease on a named resource would
have covered all three without an allowlist.

**Classification: CONFIRMED-caused-by-missing-resource-lock** (with the honest caveat that the
proximate mechanism is a git merge resolution; the root enabler is two agents writing one named
file with no serialisation).

#### INCIDENT C — NEAR-MISS: two feature-runners in ONE worktree, collision avoided by prose alone

`AGENT_LOG.md:744-747` (UI-DELTA-9's entry):

```
- **Scope guard honoured:** client full-resync only. Did NOT touch the multi-project batched head
  fan-out / `GET /projects` / server (that is UI-DELTA-10, running in parallel in the same worktree
  on branch `ui-delta-10-batched-heads`; its uncommitted `app/**` + `tests/**` edits are NOT mine and
  were left unstaged).
```

The mirror image, `AGENT_LOG.md:792-795` (UI-DELTA-10's entry):

```
- **Scope guard honoured:** did NOT touch the client full-resync fallback (UI-DELTA-9): its files
  (`useDeltaRefresh.ts`, `deltaCache.ts`/`.test`, `deltaSync.ts`/`.test`) were WIP in the shared
  worktree and were left entirely unstaged/untouched (they returned to committed state before my
  commit; only my files were staged).
```

Two agents, two branches, **one filesystem**, each seeing the other's uncommitted edits. Note *"they
returned to committed state before my commit"* — one agent's work-in-progress was momentarily
reverted underneath it. Nothing but instruction-following prevented a clobber.

#### INCIDENT D — the standing workaround: ~15 hand-written, unenforced prose file leases

Every one of these is an agent hand-declaring exclusive ownership of a path because the server offers
no way to do it:

- `AGENT_LOG.md:209` — *"NOT touched: infra/ (cognito.tf/apigw.tf/lambda.tf — parallel agent) and
  app/storage/."*
- `AGENT_LOG.md:294` — *"Edited lambda.tf to add COGNITO_USER_POOL_ID (**no parallel agent owns
  lambda.tf this wave**)."*
- `AGENT_LOG.md:302` — *"Did NOT touch ui/ (HA-4 owns it) or cognito.tf."*
- `AGENT_LOG.md:162-163` — *"README.md/AGENTS_API.md/CLAUDE.md/.env.example are **owned by a parallel
  docs agent** (per task constraint)"*
- `AGENT_LOG.md:338-340`, `:373-374` — *"The dirty ui/ + docker-compose + install-and-run.sh/
  restore_backup.py in the tree are **NOT mine**"*
- `AGENT_LOG.md:390-392` — a reviewer **BLOCKED** a task over it: *"reviewer PASS on logic (its BLOCK
  was pre-existing out-of-scope untracked files — ONBOARD-5 UI, docker-compose, install-and-run.sh,
  restore_backup.py — NOT this task; left untouched, no commit made)"*

#### INCIDENT E — the founding incident, and why it does NOT generalise

`AGENT_LOG.md:11-12`, the repo's very first log entry:

```
  - `reserve_number` via `INSERT ... ON CONFLICT (project_id, namespace) DO UPDATE ... RETURNING`
    with a `UNIQUE(project_id, namespace, value)` backstop — kills the "two agents grabbed 024" bug.
```

Correct, and correctly solved — **with a counter, not a lock**. That is precisely why it generalises
to nothing else. The endpoint was designed for the one collision that is genuinely a *naming*
collision, and the doctrine then over-generalised it to resource ownership.

#### Categories where I found NO incident — stated plainly

- **Two `terraform apply` runs racing / state-lock incident: NONE FOUND.** Zero log entries, zero
  decision records, zero commits. And this is expected — `infra/terraform/backend.tf:86-105` means
  terraform state is *genuinely* mutex'd already.
- **deploy-coordinator racing itself / double deploy: NONE FOUND.** Deploys appear only as merge
  annotations (`eb54c0c` *"…applied live"`). The "only one deployer" convention appears to have held.
  Do not claim an incident here.
- **A data migration that actually ran twice: NONE FOUND.** The project engineered around it instead:
  `scripts/backfill_relation_mirrors.py:28-29` — *"conditional put (`attribute_not_exists(PK) AND
  attribute_not_exists(SK)`) so re-runs never duplicate and never overwrite an existing mirror —
  fully idempotent"*; `scripts/backfill_memberships.py:25-26` — *"The endpoint is an idempotent
  upsert, so re-runs are no-ops"*. **This is the right answer and must not be replaced by a lock.**
- **The untracked Lambda source-hash gotcha** (`deploy-coordinator.md:14`) is a terraform-vs-CLI
  ownership split, **not** a concurrency race. Classified UNRELATED; do not use it as evidence.

---

## 3. Root cause(s)

### 3.1 CONFIRMED root cause

**A category error in the doctrine.** `reserve_number` is a *sequence generator*. The docs describe
it with the vocabulary of a *lock manager* ("reserve", "shared identifiers", "coordination layer",
"replaces one writer at a time"). The mechanism (`app/services.py:97-109`) and the schema
(`app/models.py:399-435`) contain no field that could express exclusivity, expiry, or ownership of
anything, so no amount of correct usage can produce mutual exclusion. Agents that followed the
doctrine were told to stop using file locks (`feature-runner.md:23`) and were given nothing in
return.

**Disproof test (falsifiable, and it would fail):** grep the `Reservation`/`Counter` models for a
holder, a resource key, or an expiry — `grep -n "expires\|holder\|resource\|released" app/models.py`
returns hits only inside `class Lease` (`models.py:441-464`), never inside `Counter`/`Reservation`.
If the doctrine were right, an exclusivity field would exist. It does not.

### 3.2 The correct three-way taxonomy

| # | Primitive | Question it answers | What it guards | Exists today? | Implementation |
|---|---|---|---|---|---|
| **(a)** | **Dequeue** — `claim-next` | *"Which unit of work is mine?"* | A **task the server owns**. Exactly one of N racing callers wins each task. | **YES** | `app/services.py:138-200` (`FOR UPDATE SKIP LOCKED`) / `app/storage/dynamo.py:854-978` (GSI1 Query + conditional `UpdateItem`) |
| **(b)** | **Ticket dispenser** — `reserve_number` | *"What shall I **call** this new thing?"* | **Nothing.** It guarantees the *name* is unique and increasing. | **YES** | `app/services.py:94-124` / `app/storage/dynamo.py:1242-1272` |
| **(c)** | **Mutex / lease over a named resource** | *"May I touch `<this thing>` right now?"* | An **arbitrary named resource outside the server**: a file path, a worktree, a git branch, terraform state, a deploy wave, a migration run, an AWS account/region. | **NO — this is the gap** | *(proposed in §4)* |

The one-line rule to put in every doc: **(a) hands you work, (b) hands you a name, (c) hands you
permission — and today the server only does (a) and (b).**

### 3.3 Ranked candidate contributing causes (with disproof tests)

1. **[RANK 1 — CONFIRMED] Doctrine/mechanism mismatch (§3.1).** Disproof: show an exclusivity field
   on `Counter`/`Reservation`. It does not exist.
2. **[RANK 2 — CONFIRMED] Parallel agents sharing one working tree.** `AGENT_LOG.md:744-747` and
   `:792-795` prove two feature-runners on two branches shared one filesystem. Disproof: show that
   each feature-runner got its own `git worktree`. It did not — and the only worktree today is the
   main checkout (`git worktree list` → a single entry), while `.claude/worktrees/` contains a stray
   `scratch_file_task.py`. **Note: for this cause, a lock is the *second-best* fix — see §6.3.**
3. **[RANK 3 — CONTRIBUTING] Long-lived merge divergence.** Incident A's parents diverged for days
   (`097130f` reconciles origin PRs built on base `048d8f3`). A lock would not have prevented it; only
   more frequent integration would. Disproof: check whether the two sides ever shared a recent base —
   they did not. **Do not attribute Incident A solely to the missing mutex.**
4. **[RANK 4 — HYPOTHESIS, unverified] Lease-expiry-driven double work.** `LEASE_DEFAULT_TTL=1800`
   (`app/config.py:33`) with **no renew/heartbeat endpoint anywhere** (`app/blueprints/tasks.py` has
   claim/complete/release/status/commits/notes/relations — no renew; a repo-wide grep for
   `renew|heartbeat` in `app/` finds nothing) means a task taking >30 min is silently reclaimable
   mid-flight by another agent, which then edits the same files. Disproof: query the deployed
   `/events` feed for a `claimed` event on a task already `in_progress` under a different owner.
   **I could not run this — no credentials (§0).** Labelled HYPOTHESIS.

---

## 4. The fix — design the missing primitive

### 4.1 Name and shape

**Resource lease** (`/locks` for brevity in the URL, "resource lease" in prose — never plain "lock",
so it is never confused with `If-Match` optimistic locking or the per-task lease).

```
POST   /api/v1/projects/{slug}/locks                  acquire (or steal an expired one)
GET    /api/v1/projects/{slug}/locks                  list active (?holder=, ?include_expired=1)
GET    /api/v1/projects/{slug}/locks/{resource}       read one
POST   /api/v1/projects/{slug}/locks/{resource}/renew heartbeat: extend the TTL
POST   /api/v1/projects/{slug}/locks/{resource}/release release (idempotent)
DELETE /api/v1/projects/{slug}/locks/{resource}       force-break (admin only)
```

**Acquire** — `{"resource": "deploy:prod", "ttl_seconds": 1800, "note": "SEC-FIX wave"}`

- `201` → `{"resource", "holder", "fence", "acquired_at", "expires_at", "ttl_seconds", "state":"active", "note"}`
- `409` → `{"code": "lock_held", "holder", "expires_at", "fence"}` + a `Retry-After` header.
- **`holder` is NOT taken from the request body.** It is derived server-side from the verified token
  via `current_identity()` (`app/helpers.py:344-354`), falling back to a required `holder` field only
  when Cognito auth is off (the local dev default). See the landmine in §4.9.
- **`wait` semantics: fail-fast only. No server-side blocking wait.** Rejected deliberately: the API
  runs on Lambda behind API Gateway (`wsgi_lambda.py`, `infra/terraform/apigw.tf`), where a blocking
  wait burns paid Lambda duration and hits the 29 s integration timeout. Clients back off (§6.4).
- **Steal-on-expiry is the same call.** Acquire succeeds when the resource is free **or** its
  `expires_at < now`. There is no separate "steal" verb, exactly mirroring how `claim-next` reclaims
  an abandoned task inline (`app/services.py:159-163`, `app/storage/dynamo.py:908-924`).

**Renew** — `{"ttl_seconds": 900}` + the caller's `fence`. `200` on success; `409
{"code":"lock_not_held"}` if the caller is not the holder, the fence is stale, or the lease already
expired. **Renew never resurrects an expired lease** — that would let a paused holder silently
reclaim a resource another agent already took.

**Release** — idempotent: `204` whether the lease was active or already gone. `409
{"code":"lock_not_held"}` if it is currently held by *someone else* (releasing another agent's lease
must fail loudly, not silently succeed).

**Force-break** — `DELETE`, requires the platform admin group via `caller_is_global_admin()`
(`app/helpers.py:357-368`). Always emits an event. This is the human escape hatch; agents must never
call it (§6.4).

### 4.2 Fencing tokens — YES, and the reservation counter IS the right generator

**Does it need a fence?** Yes, but for a narrower reason than the textbook one, and the doc must say
which.

The textbook argument (Kleppmann's fencing tokens): a TTL lease cannot stop a holder that was
*paused* — a Lambda freeze, a long GC, a network partition — from waking up after expiry, believing
it still holds the lease, and writing. Only a monotonically increasing **fence** stamped at each
acquisition, checked by the *protected resource*, closes that hole.

**Honest scoping for THIS project:** the resources being protected are `terraform apply`, `aws s3
sync`, a CloudFront invalidation, a git worktree, and a Markdown file. **None of them can check a
fence.** So the fence does **not** make the deploy safe. What it *does* buy, and this is real and
server-enforceable:

1. **Renew/release safety.** A stale holder's `renew` and `release` are rejected because its fence no
   longer matches — so a paused agent cannot extend or drop a lease that has already been re-acquired
   by someone else. This is the concrete correctness win and it is enforced entirely server-side.
2. **Forensics.** "Which acquisition wrote this?" becomes answerable: every event carries the fence.
   Incident B took a merge-diff archaeology session to reconstruct; a fence in the event stream makes
   it a query.
3. **Future-proofing.** When the protected resource *is* the Spec Server (e.g. a future
   server-side backlog-reconciliation sweep), the fence becomes a true safety guard for free.

**The elegant reuse — evaluated, and the answer is a qualified YES.** The fence should come from the
**existing atomic counter**, under a dedicated namespace `lock-fence`, **but from the counter
primitive directly, NOT from `reserve_number()`**:

- Reusing the counter is correct and already precedented. `_next_change_seq()`
  (`app/services.py:52-69`) does exactly this — the same `INSERT ... ON CONFLICT DO UPDATE ...
  RETURNING` under `CHANGELOG_NAMESPACE = "changelog"` (`app/storage/changelog.py:22`), with **no**
  audit row — and its DynamoDB twin is the same `ADD current_value :one`
  (`app/storage/dynamo.py:1307-1309`). Copy that pattern verbatim.
- **Do NOT call `reserve_number()` itself.** It writes a `Reservation` audit row + an `Event` per
  call (`app/services.py:111-122`; `dynamo.py:1254-1272`), so every lock acquire — including every
  *failed* acquire retry, if wired carelessly — would pollute `GET /reservations` and cost an extra
  2 WCU. It also inherits the documented contiguity gap (`dynamo.py:1229-1241`), which is harmless
  for numbering but pointless overhead here.
- **One project-global `lock-fence` namespace, not one per resource.** Fencing only requires the
  fence to strictly increase across successive acquisitions *of the same resource*; a project-global
  monotone counter trivially satisfies that. Per-resource namespaces would create an unbounded set of
  counter items and reservation namespaces for no added guarantee. Trade-off accepted: fences are not
  dense per resource (resource `A` may see fences 7, 19, 44) — irrelevant, since only ordering
  matters.

### 4.3 Reentrancy — deliberately NOT reentrant; idempotent re-acquire instead

No depth counter. Instead: **a re-acquire by the same holder before expiry returns `200` with the
SAME fence and an extended `expires_at`.** This makes retry-after-network-blip safe without the
release-imbalance failure mode a counted reentrant lock introduces (agent crashes at depth 2 → lease
never released → TTL is the only recovery anyway, so the counter bought nothing). It composes with
the server's existing `Idempotency-Key` machinery (`app/idempotency.py`,
`app/idempotency.py:idempotency_key_from_request` as used at `app/blueprints/reservations.py:40`).

Rationale in one line: agents here are single-threaded processes running one task
(`CLAUDE.md:75-78`); nested acquisition of the same resource is a bug, not a use case.

### 4.4 Lock hierarchy / deadlock avoidance

**Primary rule: hold at most ONE resource lease at a time.** With one lease, deadlock is impossible.
This is achievable for every consumer identified in §6.1.

Where two are genuinely unavoidable, acquire in **ascending rank** and release in descending:

| rank | class | example resource key |
|---|---|---|
| 0 | `deploy` | `deploy:prod` |
| 1 | `infra` | `preview-env:<branch>` |
| 2 | `migration` | `migration-run:prod` |
| 3 | `worktree` | `worktree:/abs/path` |
| 4 | `path` | `path:app/blueprints/tasks.py` |

**The resource key IS the lock identity — canonicalise it, or two spellings of the same resource
become two different locks.** The lease is keyed on the literal `resource` string with no
normalisation on the server side (it is an opaque `Text` column / DynamoDB sort-key suffix, matched
exactly). `file:report/report.html` and `path:report/report.html` are therefore two *unrelated*
locks over the *same* file: two agents each believing they hold "the lock" on that file would both
win, silently — precisely the collision this primitive exists to prevent, reintroduced by a naming
inconsistency rather than a missing acquire. (An earlier draft of this document had exactly this
bug — §6.1's report-writer row said `file:report/report.html` against this table's `path:` class;
corrected below.) The rule, stated once so it does not drift again:

- **One prefix per class, taken from this table** (`deploy` · `infra` · `migration` · `worktree` ·
  `path`) — never invent a synonym (`file:`, `res:`, `resource:`, …) for a class that already has a
  name here.
- **Keys are lowercase.** `Deploy:Prod` and `deploy:prod` are, again, two different locks.
- **Paths are canonical, and the convention differs deliberately by class:** `worktree:` keys are
  the **absolute** path (a worktree has no meaningful project-relative form — it may not even be
  inside this repo's checkout); `path:` keys are the **repo-relative** path with no leading `/`
  (matching the resource-name validator's rejection of a leading `/`, `app/schemas.py`
  `LOCK_RESOURCE_VALIDATORS`). Never mix the two conventions for the same class, and never lease
  the same file under both a relative and an absolute spelling.

**Enforcement: advisory (documented in the agent prompts), not server-enforced — for now.** The
server *could* reject an out-of-order acquire (it can list a holder's current leases in one query),
but that adds state and a new 409 class for a deadlock that has never occurred in this repo.
Recommendation: ship advisory; add server-side ordering checks only if a deadlock is actually
observed. Keep the primitive small.

### 4.5 TTL defaults and caps

| knob | default | rationale |
|---|---|---|
| `LOCK_DEFAULT_TTL` | **900 s (15 min)** | Deliberately *shorter* than `LEASE_DEFAULT_TTL=1800` (`app/config.py:33`): a task lease blocks only that task, a resource lease blocks *every* agent needing that resource. Short default + mandatory heartbeat is strictly better than a long default. |
| `LOCK_MAX_TTL` | **3600 s (1 h)** | Hard server-side cap; a request above it is clamped (not rejected) and the response reports the granted `ttl_seconds`. Prevents one runaway agent parking `deploy:prod` for a day. |
| renew interval | **TTL / 3** | Agent-side convention: two missed heartbeats before expiry. |
| `deploy:prod` | **1800 s** explicit | A full wave is build → apply → hash reconcile → migrate → S3 sync → invalidate → smoke (`deploy-coordinator.md:19-28`). |

### 4.6 Holder crash

The lease expires at `expires_at` and the next acquirer **steals it inline** via the same conditional
write, bumping the fence. **No reaper is required for correctness.** This is not a new rule — it is
the rule already written into the infrastructure, `infra/terraform/dynamodb.tf:196-199`:

```
  # TTL: garbage-collects expired lease-history items (`...#LEASE#<ts>`). NOTE:
  # per SLS-1 §3.3, TTL is GC-only — lease *reclaim* is done inline by the
  # claim's conditional write, never by TTL (TTL deletion can lag up to ~48h).
```

A reaper (§7, LOCK-7) exists only for **hygiene and observability**: mark expired leases, emit
`lock_expired`, and alarm on a resource that is repeatedly stolen (a signal that its TTL is too short
or a holder is wedged).

### 4.7 THE ADVISORY DISCLAIMER — what a TTL lease does and does not protect

This paragraph must be copied verbatim into `CLAUDE.md` and `AGENTS_API.md`. A TTL lease is
**advisory coordination, not a distributed-systems safety guarantee.**

**It DOES protect against:**

- Two *cooperating* agents — both of which call the API before touching the resource — starting work
  on the same named resource at the same time.
- A crashed or abandoned holder wedging the resource forever (TTL + steal-on-expiry).
- A *stale* holder corrupting the lease bookkeeping itself: its `renew` and `release` are rejected by
  the fence check.

**It does NOT protect against:**

- **An agent that does not call the API.** Nothing intercepts `terraform apply`, `git commit`, or an
  `Edit` tool call. This is a *convention enforced by prompts*, exactly like the existing "only
  deploy-coordinator deploys" rule (`deploy-coordinator.md:8`) — the lease makes the convention
  *observable and machine-checkable*, it does not make it *enforced*.
- **A paused holder that resumes after expiry and writes to the resource.** The second holder has the
  lease; the first still has file handles and AWS credentials. Only a fence *checked by the resource*
  closes this, and terraform/S3/git cannot check one (§4.2).
- **Clock skew.** Holders must never compute expiry locally; `expires_at` from the server is
  authoritative and must be re-read from every `renew` response.
- **A half-finished side effect from a crashed holder.** That needs idempotency or rollback
  (`scripts/backfill_relation_mirrors.py:28-29` is the model), not a lease.
- **Anything about *what* the holder did.** The lease says "you may proceed", never "your change was
  correct/durable".

### 4.8 Backend parity design (hard rule — `CLAUDE.md:186-201`)

**Postgres schema choice — two options evaluated:**

- **Option A1 (RECOMMENDED): one row per resource, mutated in place.** Table `resource_locks`, PK
  `(project_id, resource)`, columns `holder, fence, state, acquired_at, expires_at, released_at,
  ttl_seconds, note`. History lives in the existing `events` stream (`log_event`,
  `app/services.py:42-50`), which both backends already have. **Chosen because it is isomorphic to
  the DynamoDB single-item conditional write** — one row ↔ one item, one conditional statement ↔ one
  conditional API call — which makes parity nearly free rather than something to be argued about.
- **Option A2 (rejected): append history rows + a partial unique index `uq_one_active_lock ON
  (project_id, resource) WHERE state='active'`,** mirroring `uq_one_active_lease`
  (`app/models.py:443-450`). It matches house style, but the steal-on-expiry path becomes *two*
  statements (expire the old row, insert the new) requiring a transaction, whereas DynamoDB does it
  in one conditional `PutItem`. That asymmetry is exactly the kind of divergence that becomes a
  parity bug. Rejected on parity grounds.
- **Option B (rejected outright): `pg_advisory_lock`.** Disqualifying, three ways: (1) advisory locks
  are **session-scoped**, and this app runs request-scoped on Lambda (`wsgi_lambda.py`) over a
  connection pool — the lock would evaporate at the end of the request; (2) no TTL, no holder
  identity, no fence, no force-break, nothing observable from another connection; (3) **no DynamoDB
  analogue whatsoever**, so it cannot satisfy the parity rule. Documented here so nobody re-proposes
  it.

**The side-by-side table, in the house style of `STORAGE_ABSTRACTION_DEEPDIVE.md:506-517`:**

| Operation | Postgres primitive | DynamoDB primitive | Transaction? |
|---|---|---|---|
| **Acquire (free or expired)** | `INSERT INTO resource_locks (project_id, resource, holder, fence, expires_at, ...) VALUES (...) ON CONFLICT (project_id, resource) DO UPDATE SET holder=:h, fence=:f, acquired_at=now(), expires_at=:exp, state='active' WHERE resource_locks.expires_at < now() OR resource_locks.state <> 'active' RETURNING *` — **0 rows returned ⇒ held-and-live ⇒ `Conflict` → 409** | `PutItem` item `PK=P#<slug>, SK=LOCK#<resource>` with `ConditionExpression="attribute_not_exists(PK) OR expires_at < :now OR #state <> :active"` — `ConditionalCheckFailedException` ⇒ `Conflict` → 409 | No (single row/item is authoritative). Bundle the event via `TransactWriteItems` only if the audit must be atomic. |
| **Idempotent re-acquire (same holder)** | same statement, `WHERE ... OR resource_locks.holder = :holder` — returns the existing `fence`, extends `expires_at` | same condition `... OR holder = :holder` — conditional `UpdateItem` that does **not** touch `fence` | No |
| **Fence allocation** | the SAME counter upsert as `_next_change_seq` (`app/services.py:52-69`), namespace `lock-fence` | the SAME `UpdateExpression="ADD current_value :one"` on `SK=COUNTER#lock-fence` (`app/storage/dynamo.py:1243-1251`) | No — per-row/per-item serialised. **Never read-max-plus-one.** |
| **Renew (heartbeat)** | `UPDATE resource_locks SET expires_at = now() + :ttl WHERE project_id=:p AND resource=:r AND holder=:h AND fence=:f AND state='active' AND expires_at > now()` — 0 rows ⇒ `Conflict` → 409 | `UpdateItem` `ConditionExpression="holder = :h AND fence = :f AND #state = :active AND expires_at > :now"` ⇒ `Conflict` → 409 | No |
| **Release** | `UPDATE ... SET state='released', released_at=now() WHERE ... AND holder=:h AND fence=:f AND state IN ('active','expired')`; 0 rows + no live row ⇒ **204 (idempotent)**; 0 rows + live row held by another ⇒ **409** | `UpdateItem` `ConditionExpression="holder = :h AND fence = :f AND #state IN (:active, :expired)"`; on `ConditionalCheckFailed`, `GetItem` to distinguish gone (204) from other-holder (409) | No |
| **Force-break (admin)** | `UPDATE ... SET state='broken', released_at=now() WHERE project_id=:p AND resource=:r` (unconditional) + `log_event` | unconditional `UpdateItem`/`DeleteItem` + event item | Optional `TransactWriteItems` (break + event) |
| **Read one** | `SELECT * FROM resource_locks WHERE project_id=:p AND resource=:r` | `GetItem PK=P#<slug>, SK=LOCK#<resource>` (`ConsistentRead=True`) | No |
| **List** | `SELECT * WHERE project_id=:p AND state='active' [AND holder=:h]` | `Query PK=P#<slug> AND begins_with(SK, 'LOCK#')` + client-side holder filter. **NO NEW GSI** — low cardinality; see §8. | No |
| **Expiry GC** | reaper `UPDATE ... SET state='expired' WHERE expires_at < now() AND state='active'` (hygiene) | the **already-enabled** `ttl` attribute (`infra/terraform/dynamodb.tf:200-203`) — **GC ONLY, never correctness** (lag ≤ ~48 h, `dynamodb.tf:196-199`) | No |

**Release's allowlist (`state IN (active, expired)`), both backends, is deliberate (LOCK-release-expired,
`DECISIONS.md`):** a holder whose TTL lapsed while it was still working must still record a real
`released`/`released_at` regardless of whether the hygiene sweep (the row above) reached the row first —
previously that ordering decided whether the release was observable at all. `released` and `broken` stay
excluded from the allowlist: including `released` would turn a double release into a re-log/re-timestamp;
including `broken` would let a late release overwrite an admin force-break's audit record.

**New key encoders** (`app/storage/keys.py`, alongside `counter_sk`/`reservation_sk` at
`keys.py:129-138`):

```python
def lock_sk(resource: str) -> str: return f"LOCK#{resource}"
def lock_prefix() -> str:          return "LOCK#"
```

Same injection posture as the rest of the file (`keys.py:17-20`): these become key **values** bound
via `ExpressionAttributeValues`, never interpolated into an expression string.

**Storage-port method signatures to add** — `app/storage/base.py`, in a new
`# --- resource leases ---` block after the reservations block (`base.py:115-121`):

```python
def acquire_lock(self, slug: str, resource: str, *, holder: str, ttl_seconds: int,
                 note: str | None = None, idempotency_key: str | None = None,
                 serialize=None) -> IdempotentOutcome: ...       # Conflict when held-and-live
def renew_lock(self, slug: str, resource: str, *, holder: str, fence: int,
               ttl_seconds: int) -> LockDTO: ...                 # Conflict when not holder/stale
def release_lock(self, slug: str, resource: str, *, holder: str, fence: int) -> None: ...
                                                                 # idempotent; Conflict if other holder
def break_lock(self, slug: str, resource: str, *, broken_by: str,
               reason: str | None = None) -> None: ...           # admin; NotFound if absent
def get_lock(self, slug: str, resource: str) -> LockDTO | None: ...   # NotFound (project)
def list_locks(self, slug: str, *, holder: str | None = None,
               include_expired: bool = False) -> list[LockDTO]: ...
def reap_locks(self, slug: str, *, now=None) -> int: ...         # hygiene sweep; returns count
```

Plus a frozen `LockDTO` in `app/storage/dto.py` alongside `ReservationDTO`:
`resource, holder, fence, state, acquired_at, expires_at, ttl_seconds, released_at, note`.

**Error mapping** — reuse the existing types (`app/storage/errors.py:19-32`), no new HTTP codes:
`lock_held` and `lock_not_held` both raise `Conflict` → **409**, disambiguated by a machine-readable
`code` in the body. **Deliberately NOT 412:** `VersionConflict` → 412 is reserved for `If-Match`
optimistic locking (`errors.py:27-28`) and overloading it would blur two different contracts.

**How SLS-8 must exercise this** — new `tests/test_locks_parity.py`, driven **through the HTTP API
only** so the parametrised `app` fixture (`tests/conftest.py:104-146`) runs every case against
**both** backends, exactly like `tests/test_parity.py:1-17`:

1. `test_single_winner_acquire_across_threads` — N=8 threads acquire the same `resource`: exactly one
   `201`, seven `409`; all seven 409 bodies name the same `holder`. *(Mirrors
   `test_parity.py:124` `test_no_collision_claim_across_threads`.)*
2. `test_expired_lock_is_stealable` — acquire `ttl_seconds=1`, sleep, second holder acquires `201`,
   and its `fence` is **strictly greater**. *(Mirrors `test_parity.py:208`
   `test_expired_lease_reclaim`.)*
3. `test_renew_extends_and_rejects_non_holder` — `200` for holder+fence; `409 lock_not_held` for a
   different holder; `409` for a stale fence; renew on an *expired* lease → `409` (never resurrects).
4. `test_release_is_idempotent_and_holder_scoped` — release twice → `204`,`204`; release by a
   non-holder → `409` **and the lease is still held**.
5. `test_fence_is_strictly_monotonic` — K=10 sequential acquire/release cycles → strictly increasing
   fences on both backends.
6. `test_reacquire_by_same_holder_is_idempotent` — same holder re-acquires before expiry → `200`,
   **same fence**, later `expires_at`.
7. `test_force_break_requires_admin` — non-admin → `403`; admin → `204`; the old holder's subsequent
   `renew` → `409`.
8. `test_lock_response_shape_identical_across_backends` — the serialized JSON body has identical keys
   and types on both backends (the parity house test).

Plus a `@pytest.mark.postgres_only` pure-ORM concurrency test mirroring `tests/test_claim.py`, per the
existing split enforced by `_backend_guard` (`tests/conftest.py:149-161`).

Proof command:
`TEST_BACKENDS=postgres,dynamodb DYNAMODB_ENDPOINT_URL=http://localhost:8000 pytest -q tests/test_locks_parity.py`

**No feature lands on one backend only** (`CLAUDE.md:196-198`) — see the task split rationale in §7.

### 4.9 Latent landmines found along the way

1. **`reserved_by` is client-supplied and unverified.** `app/blueprints/reservations.py:37` reads
   `data.get("reserved_by")` straight from the body. Harmless for an audit field on a number
   dispenser; **catastrophic if copied for `holder`** — any writer could then release or renew
   anybody's lease by simply claiming their name. `holder` must come from `current_identity()`
   (`app/helpers.py:344-354`) whenever auth is on. *(This is a design landmine for the new code, not
   a live bug in the existing reservation endpoint.)*
2. **`reserve_number`'s DynamoDB contiguity gap.** `app/storage/dynamo.py:1229-1241` documents an
   accepted window where a crash between the counter `ADD` and the `TransactWriteItems` consumes a
   value with no audit row. Correct and harmless for numbering. **A fence generator built on
   `reserve_number()` would inherit it plus 2 extra WCU per acquire** — use the counter directly
   (§4.2).
3. **DynamoDB TTL lag ≤ ~48 h.** `infra/terraform/dynamodb.tf:196-199`. Any correctness that depends
   on the `ttl` attribute deleting an item is a bug. Expiry must be enforced inline in the
   `ConditionExpression`.
4. **`pg_advisory_lock` is session-scoped** and dies with the request under the Lambda/pooled
   deployment (§4.8 Option B).
5. **No renew/heartbeat exists for the EXISTING per-task lease either.** `LEASE_DEFAULT_TTL=1800`
   (`app/config.py:33`) and `app/blueprints/tasks.py` has no renew route. A task running >30 min is
   silently reclaimable mid-flight (`app/services.py:159-163` / `dynamo.py:908-924`). This is a
   pre-existing latent concurrency landmine, adjacent to but independent of this epic — **file it
   separately** (§7, LOCK-10).
6. **Per-principal API throttle: 120 requests / 10 s** (`app/config.py:212-213`,
   `API_RATELIMIT_MAX`/`API_RATELIMIT_WINDOW_S`). Naive lock polling would eat a legitimate agent's
   budget — hence the mandatory ≥5 s back-off floor in §6.4.

---

## 5. The doc fix — exact, quotable replacement wording

Two variants where it matters: **BEFORE** (safe to land today, independent of any code) and **AFTER**
(land with LOCK-4). Task LOCK-1 applies every BEFORE block; LOCK-8 swaps in the AFTER blocks.

> **`SPEC.md` is a GENERATED MIRROR — do not hand-edit it.** `SPEC.md:133-134` is corrected by
> updating the source text on the server / the renderer, never by editing the file.

### 5A · BEFORE (land immediately)

**`CLAUDE.md:224-232`** — replace the whole "Parallel-agent coordination" section:

> ```markdown
> ## Parallel-agent coordination
>
> The server coordinates **two** things, and it is important to know which two:
> - **Claim work** with `claim-next` — no two agents get the same task. (A real exclusivity
>   guarantee, over a task.)
> - **Allocate names** with `POST /reservations` — no two agents get the same number. This is a
>   **ticket dispenser, not a mutex**: it guarantees the *number* is unique, and confers **no
>   exclusivity over the thing you name with it**, has **no TTL**, and has **no release**. Holding
>   reservation `migration 25` does not stop another agent editing your file, running `terraform
>   apply`, or deploying.
> - **Keep your in-flight specs separate** via the `owner` field; hand off by release/complete.
>
> **What the server does NOT yet coordinate:** exclusive access to a *named resource outside the
> server* — a file path, a git worktree, a branch, terraform state, a deploy wave, a migration run.
> There is no lock over those. Until the resource-lease primitive ships (epic `LOCK`, see
> `AGENT_MUTEX_DEEPDIVE.md`), that exclusivity rests on convention only:
> - Work in your OWN git worktree; never share a working tree with a parallel agent.
> - Declare the files you own in your task report and touch nothing else.
> - `terraform apply` is genuinely mutex'd — by Terraform's own S3+DynamoDB state lock
>   (`infra/terraform/backend.tf:86-105`), not by this server.
> - `DECISIONS.md` and `AGENT_LOG.md` remain append-only local files; concurrent appends are made
>   commutative by `merge=union` (`.gitattributes`), not serialised.
> ```

**`CLAUDE.md:79-82`** — retitle item 2 and add the disclaimer:

> ```markdown
> 2. **Allocate collision-free numbers atomically (a ticket dispenser, not a lock).** Never choose a
>    migration/table/queue number by reading the max and adding one — that is exactly how "two agents
>    both grabbed 024" happens. Call `POST /projects/{slug}/reservations` with a `namespace`; the
>    server returns a unique, monotonically increasing value (`INSERT ... ON CONFLICT DO UPDATE
>    RETURNING`). It guarantees the **number** is yours. It does **not** reserve, lock, or give you
>    exclusive access to the resource you name with it.
> ```

**`CLAUDE.md:155-179`** — append one line to the "Concurrency invariants" preamble (after `:161`):

> ```markdown
> These three are the ONLY concurrency guarantees the server makes. In particular there is **no
> mutual exclusion over a named resource** (file, worktree, branch, terraform state, deploy wave);
> see `AGENT_MUTEX_DEEPDIVE.md`.
> ```

**`INTEGRATION_GUIDE.md:181-188`** — replace:

> ```markdown
> ## 4. Parallel-agent safety (what the server does and does not enforce)
>
> The server enforces two things, and only two:
> - **Claim** work — two agents never get the same task. *(Enforced.)*
> - **Reserve** a number — two agents never get the same number. *(Enforced — for the number. It is
>   a ticket dispenser, not a mutex: no exclusivity over the named thing, no TTL, no release.)*
> - **Owner + lease** — your in-flight tasks are yours; an abandoned task (expired lease) is
>   automatically reclaimable by the next `claim-next`. *(Enforced, per task.)*
>
> **Not enforced by the server:** exclusive access to a file, a worktree, a branch, terraform state,
> or a deploy. The old "one writer at a time" convention was **not** replaced — for
> `AGENT_LOG.md`/`DECISIONS.md` it was replaced by `merge=union` in `.gitattributes`, and everywhere
> else it still rests on agent discipline. Work in your own worktree.
> ```

**`README.md:3-5`** — replace the parenthetical:

> ```markdown
> A local, concurrency-safe **task/spec management server for AI coding agents**. It replaces the
> fragile flat-`SPEC.md` workflow (manually picking the next unchecked box, hand-reserving migration
> numbers) with a small REST API backed by PostgreSQL. It does **not** provide file locking — see
> `AGENT_MUTEX_DEEPDIVE.md` for what it does and does not coordinate.
> ```

**`.claude/agents/feature-runner.md:23-26`** — replace the heading and add two bullets:

> ```markdown
> ## Parallel safety — what the server gives you, and what it does not
> - Claim your task via `claim-next` (you get a distinct task; no two agents collide). *(Enforced.)*
> - Reserve any new migration/table/queue number via `POST /reservations` — never choose one. This
>   allocates a **number**; it does **not** give you exclusive access to any file or resource.
> - Keep your in-flight specs under your own `owner`; hand off by release/complete.
> - **The server does NOT lock files.** Work in your OWN git worktree — never edit in a tree a
>   parallel agent is using. If you must share a tree, touch only the files in your task's scope and
>   list them under FILES FOR COORDINATED COMMIT; leave every other dirty/untracked file alone.
> ```

**`.claude/agents/deploy-coordinator.md:8`** and **`.claude/agents/aws-infra.md:8`** — append after
the existing sentence:

> ```markdown
> This is a **convention, not an enforced lock** — nothing in the Spec Server prevents a second agent
> deploying (or mutating infra) concurrently. `terraform apply` alone is genuinely mutex'd, by
> Terraform's own DynamoDB state-lock table (`infra/terraform/backend.tf:86-105`); the rest of the
> wave (artifact build, `update-function-code`, data migrations, `s3 sync`, CloudFront invalidation)
> is not. Before starting, confirm no other wave is in flight.
> ```

**`.claude/agents/spec-keeper.md:3`** — `reserves numbered resources` → **`allocates collision-free
numbers`**. **`spec-keeper.md:27`** — `**Reserve numbered resources, never choose them.**` →
**`**Allocate numbers from the server, never choose them.** (This reserves the NUMBER, not the
resource.)`**

**`AGENTS_API.md:1016`** — `- Reserve shared numbers; never choose them.` → **`- Allocate shared
numbers from the server; never choose them. (The number is yours — the resource is not locked.)`**

**`STORAGE_ABSTRACTION_DEEPDIVE.md:569-571`, `:580`** — replace "Reserve … identifier / GSI index
names" with "**Allocate** the migration number and the GSI index number via `POST /reservations`
(namespaces `migration`, `dynamo-gsi`) so the *names* never collide."

**`SPEC.md:133-134`** *(via the server/renderer, never by hand)* — `**Reserved identifiers:** reserve
migration/table/queue numbers via POST /reservations before use` → **`**Allocated identifiers:**
obtain migration/table/queue NUMBERS from `POST /reservations` — never choose one independently. This
allocates the number only; it grants no exclusive access to the resource.`**

### 5B · AFTER (lands with LOCK-4)

**`CLAUDE.md:155-179`** — add a **fourth** invariant, in the existing side-by-side style:

> ```markdown
> - **Advisory resource lease (named-resource mutual exclusion).** `POST /projects/{slug}/locks`
>   grants at most one live holder per `(project, resource)` with a TTL, a monotonic fence, renew,
>   release, steal-on-expiry, and admin force-break. It is **advisory**: it coordinates cooperating
>   agents, it does not physically prevent a non-participating process from touching the resource.
>   - *Postgres:* `INSERT ... ON CONFLICT (project_id, resource) DO UPDATE ... WHERE expires_at <
>     now() OR holder = :holder RETURNING` — zero rows ⇒ 409.
>   - *DynamoDB:* `PutItem` with `ConditionExpression attribute_not_exists(PK) OR expires_at < :now
>     OR holder = :holder`; `ConditionalCheckFailedException` → `Conflict` → 409.
>   - The fence comes from the SAME atomic counter as reservations (namespace `lock-fence`) — never
>     read-max-plus-one. Expiry is enforced inline by the conditional write; DynamoDB `ttl` is GC
>     only.
> ```

**`CLAUDE.md` "Parallel-agent coordination"** — replace the "What the server does NOT yet coordinate"
paragraph from §5A with:

> ```markdown
> - **Take a resource lease** with `POST /projects/{slug}/locks` before touching a *named resource
>   outside the server* — a deploy wave, a preview environment, a worktree, a shared file. Renew it
>   while you work; release it when done. It is **advisory**: it stops cooperating agents from
>   colliding; it cannot stop an agent that never calls the API. Prefer partitioning (your own
>   worktree) or idempotency over a lease wherever you can — see `AGENT_MUTEX_DEEPDIVE.md` §6.3 for
>   where a lease is the WRONG answer.
> ```

---

## 6. Agent-workflow integration

### 6.1 Who takes which lease

| Agent | Take a lease? | Resource key | TTL | Justification |
|---|---|---|---|---|
| **deploy-coordinator** | **YES — highest value** | `deploy:prod` | 1800 s, renew @600 s | Its 8-step wave (`deploy-coordinator.md:19-28`) is a read-modify-write over prod. **Only step 3 (`terraform apply`) is already mutex'd** by `spec-server-tflock` (`backend.tf:86-105`). Steps 2, 4, 5, 6 — artifact build, `update-function-code`, DynamoDB data migrations, `s3 sync` + CloudFront invalidation — have **no** mutual exclusion at all. Take the lease at step 1, release after step 8. |
| **aws-infra** | **NO for terraform state** (redundant — Terraform already locks it, `backend.tf:86-105`); **YES for the transient path** | `preview-env:<branch>` | 900 s | The transient preview-env path is explicitly **CLI/boto3, NOT Terraform** (`aws-infra.md:17`) and therefore has no state lock whatsoever. |
| **spec-keeper** | **YES** | `sweep:backlog-reconcile`, `render:SPEC.md` | 300 s | A backlog reconciliation / `SPEC.md` regeneration is a read-modify-write over the **whole** backlog. **No per-task lease covers it** — that is the crisp illustration of §6.2. |
| **feature-runner** | **CONDITIONAL** | `worktree:<abs-path>` | 900 s, renew @300 s | Only when agents share a tree. **The correct fix is partitioning — one git worktree per task** (§6.3). Where sharing is unavoidable (as in Incident C), a coarse worktree lease is the honest stopgap. |
| **report-writer** | **YES (light)** | `path:report/report.html` | 600 s | A single shared file rebuilt wholesale, appended to once per completed task. Genuine last-writer-wins hazard. **Key corrected to the `path:` class (§4.4)** — an earlier draft used `file:`, which would have been a silently different, unrelated lock from every other `path:`-keyed file lease. |
| **aws-teardown-enforcer** | **NO** | — | — | Already a scheduled singleton (EventBridge Scheduler, `infra/terraform/reaper.tf:41-44`) and idempotent. Adding a lease adds a failure mode and no safety. |
| **data migrations / backfills** | **NO** | — | — | `scripts/backfill_relation_mirrors.py:28-29` and `scripts/backfill_memberships.py:25-26` are explicitly idempotent conditional writes. **Idempotency strictly dominates a lease** here: it survives crashes, retries, and partial runs, which a lease does not. |
| **`AGENT_LOG.md` / `DECISIONS.md`** | **NO** | — | — | Already solved correctly by `.gitattributes:1-2` `merge=union`. A lease would serialise every agent's final log write for zero gain. **Do extend the allowlist** to `SECURITY_DEEPDIVE.md` and the other `*_DEEPDIVE.md` files — that is Incident B's real fix (§7, LOCK-0). |

### 6.2 What the lease buys that the per-task lease does not

The per-task lease (`app/models.py:441-464`) keys on **a task the server owns**; the resource lease
keys on **an arbitrary string naming something outside the server**. They are orthogonal, and the gap
is structural:

> Two agents holding two **different** tasks is the *designed, correct* outcome of `claim-next`
> (`CLAUDE.md:75-78`) — and those two agents can still both need to write `app/blueprints/tasks.py`,
> both run `terraform apply`, and both deploy. **The lease is per-task; the conflict is
> per-resource. Nothing today connects the two.** Incident A is exactly this: two correctly-owned
> workstreams, one file, four files clobbered.

Second gap: `spec-keeper`'s backlog sweep touches *every* task. There is no task to lease. Only a
named-resource lease can express it.

### 6.3 Where a lease is the WRONG answer — do NOT over-apply mutexes

1. **Per-FILE locks. Reject.** High cardinality, deadlock-prone (agent 1 needs A then B, agent 2 needs
   B then A), and *unsound* — a `git checkout`/`git stash` touches every file at once, so a per-file
   lease gives false confidence. Correct answer: **one worktree per agent** (partitioning). Incident
   C is a partitioning failure, not a locking failure — `git worktree list` shows a single checkout
   today, and `.claude/worktrees/` holds only a stray `scratch_file_task.py`.
2. **Data migrations / backfills. Reject.** Idempotency already solves it and solves it better
   (`backfill_relation_mirrors.py:28-29`). A lease would let a crash *between* acquire and completion
   leave the lease held with the work half-done — strictly worse.
3. **Terraform state. Reject as redundant.** `backend.tf:86-105` already provides a real distributed
   mutex. Two mutexes over one resource create lock-ordering hazards for zero benefit.
4. **Append-only logs. Reject.** `merge=union` makes appends commutative — the strictly better
   answer than serialising writers. Fix the *allowlist*, not the mechanism.
5. **The task backlog itself. Reject.** `claim-next` already provides exactly-one-winner; a lease
   over "the backlog" would serialise all agents and destroy the whole point of skip-locked dequeue.
6. **Anything you can make idempotent, partition, or queue.** Rule of thumb for the prompts:
   *partition first, idempotency second, queue third, lease last.*

### 6.4 Protocol: what an agent does when it cannot get the lease

```
1. READ the 409 body: {code, holder, expires_at, fence}. Log it — this is the observability win.
2. If `expires_at` is already in the past → retry ONCE immediately (you will steal it).
3. Otherwise BACK OFF:
     - honour `Retry-After` if present;
     - else jittered exponential starting at 5s, capped at 60s;
     - NEVER poll faster than once per 5s — the per-principal throttle is 120 req / 10 s
       (app/config.py:212-213) and your polling must not starve another agent.
   Total budget: min(time until `expires_at`, 10 minutes).
4. DO NOT force-break. `DELETE .../locks/{resource}` is admin-only and is a HUMAN decision.
5. DO NOT proceed without the lease "just this once". That is the exact behaviour that produced
   Incident A.
6. On timeout: stop cleanly.
     - `POST /tasks/{id}/status` with `blocked` and a note naming the resource, the current holder,
       and `expires_at`; or `POST /tasks/{id}/release` to hand the task back.
     - Report: "BLOCKED on resource lease `<resource>`, held by `<holder>` until `<expires_at>`."
7. While you hold a lease: renew every TTL/3 and treat a 409 on renew as "you lost it" — STOP
   TOUCHING THE RESOURCE and report, do not re-acquire and continue.
8. Release in a finally-equivalent path. Never hold a lease across an interactive pause or a
   human-review step.
```

---

## 7. SPEC-ready epic — **`LOCK` · Advisory resource leases for parallel agents**

Epic key `LOCK` is free (no `LOCK-<n>` or `LEASE-<n>` appears in `AGENT_LOG.md`, `SPEC.md`, or
`DECISIONS.md`). **I did NOT create these on the server** — spec-keeper files them via
`POST /api/v1/projects/spec-server/tasks`.

> **Task-split rationale re. `CLAUDE.md:196-198` ("no feature lands on one backend only"):** LOCK-2
> adds only a Protocol declaration and a DTO — nothing observable, so there is no behaviour to be at
> parity. **LOCK-3 lands BOTH adapters in one task**, as the rule requires. LOCK-4 is the first task
> that makes anything observable over HTTP, and LOCK-5 proves parity before merge.

| # | Title | P | Acceptance criterion | Proof command |
|---|---|---|---|---|
| **LOCK-0** | Extend `merge=union` to every append-only doc (Incident B's real fix) | **P0** | `.gitattributes` covers `SECURITY_DEEPDIVE.md` and `*_DEEPDIVE.md` in addition to `AGENT_LOG.md`/`DECISIONS.md`; `SECURITY_DEEPDIVE.md:74`'s stale `app/blueprints/signup.py:61` evidence is corrected to `app/client_ip.py`. | `git check-attr merge -- SECURITY_DEEPDIVE.md` → `merge: union`; `grep -n "client_ip" SECURITY_DEEPDIVE.md` |
| **LOCK-1** | **Doc correction: reservations dispense numbers, they do not confer exclusivity** | **P0** | Every §5A replacement applied to `CLAUDE.md`, `INTEGRATION_GUIDE.md`, `README.md`, `AGENTS_API.md`, `STORAGE_ABSTRACTION_DEEPDIVE.md`, and the 4 agent prompts. **Docs only — zero code change.** `SPEC.md` corrected via the server/renderer, never by hand. | `git diff --stat` shows no `app/`, `tests/`, `infra/` files; `grep -rn "Reserve shared identifiers\|one writer at a time" CLAUDE.md INTEGRATION_GUIDE.md` → 0 hits |
| **LOCK-2** | Storage port: `LockDTO` + 7 resource-lease methods on `StorageBackend` | P1 | The 7 signatures from §4.8 declared in `app/storage/base.py`; frozen `LockDTO` in `app/storage/dto.py`; `lock_sk`/`lock_prefix` in `app/storage/keys.py`. No behaviour, no route. Both adapters still satisfy the `runtime_checkable` Protocol. | `TEST_BACKENDS=postgres,dynamodb pytest -q tests/test_parity.py` (unchanged, green on both) |
| **LOCK-3** | **BOTH adapters** + Postgres migration (`resource_locks`) + `lock-fence` counter | P1 | Postgres Option A1 (§4.8) **and** DynamoDB single-item conditional writes implemented in the SAME task; fence from the counter primitive (`_next_change_seq` pattern), never `reserve_number()`, never read-max-plus-one; `ttl` attribute set on the Dynamo item; expiry enforced **inline** in the `ConditionExpression`, never by TTL. ⚑ **Needs a migration number reserved via `POST /reservations {"namespace":"migration"}` (spec-keeper, not the implementer)**; ⚑ **registers the new reservation namespace `lock-fence`**; ⚑ **needs NO new GSI** (base-table `begins_with(SK,'LOCK#')` covers list) — so **no `dynamo-gsi` reservation**. | `TEST_BACKENDS=postgres,dynamodb pytest -q tests/test_parity.py tests/test_reservations.py` |
| **LOCK-4** | HTTP surface: `app/blueprints/locks.py` + Marshmallow schemas + registration | P1 | The 6 routes from §4.1 with 201/200/204/403/409; `holder` derived from `current_identity()` (`helpers.py:344`) when auth is on and **never trusted from the body** for release/break; force-break gated by `caller_is_global_admin()` (`helpers.py:357`); `ttl_seconds` clamped to `LOCK_MAX_TTL`; registered in `app/__init__.py:52-65`; routes present in `/openapi.json`. | `pytest -q tests/test_locks.py` · `curl -s localhost:8080/openapi.json \| jq '.paths\|keys[]' \| grep locks` |
| **LOCK-5** | **Adapter-parity suite** `tests/test_locks_parity.py` (SLS-8 enforcement) | **P0 for merge** | All 8 cases from §4.8 green on **both** backends, incl. the 8-thread single-winner race and strict fence monotonicity. Plus one `postgres_only` pure-ORM race test. | `TEST_BACKENDS=postgres,dynamodb DYNAMODB_ENDPOINT_URL=http://localhost:8000 pytest -q tests/test_locks_parity.py` |
| **LOCK-6** | Agent-prompt integration | P1 | `deploy-coordinator.md` takes `deploy:prod` at step 1 / releases after step 8; `aws-infra.md` takes `preview-env:<branch>` **and explicitly does NOT lease terraform state** (already locked by `backend.tf:86-105`); `spec-keeper.md` takes `sweep:backlog-reconcile`; `feature-runner.md` gets the §6.4 back-off protocol + the "partition first, lease last" rule. | `grep -rln "projects/spec-server/locks" .claude/agents/` → exactly those 4 files |
| **LOCK-7** | Stale-lease observability + hygiene reaper | P2 | `GET .../locks?include_expired=1`; `lock_acquired`/`lock_renewed`/`lock_released`/`lock_stolen`/`lock_broken` events via `log_event` (`services.py:42-50`) carrying old+new holder and both fences; a sweep reusing the EventBridge Scheduler pattern (`infra/terraform/reaper.tf:41-44`); docs state DynamoDB `ttl` is GC-only. ⚑ infra change → route via **aws-infra**, deploy via **deploy-coordinator**. | `pytest -q tests/test_locks_parity.py -k "reap or steal"` |
| **LOCK-8** | Docs for the shipped primitive (§5B AFTER wording) | P2 | `AGENTS_API.md` gains a "Take a lease on a named resource" recipe **including the §4.7 advisory disclaimer and the §6.4 back-off protocol**; `CLAUDE.md` gains the fourth invariant with the Postgres/DynamoDB pair; `README.md` feature bullet; `.env.example` documents `LOCK_DEFAULT_TTL`/`LOCK_MAX_TTL`. | `grep -n "resource lease" CLAUDE.md AGENTS_API.md README.md .env.example` |
| **LOCK-9** | Dashboard: active-leases panel | P3 | Active leases with holder / countdown to `expires_at` / fence; admin-only break button; CSP-clean. ⚑ UI → add **ui-reviewer** to the chain. | `npm run build` + ui-reviewer sign-off |
| **LOCK-10** | *(spun out — separate concern)* Task-lease heartbeat: `POST /tasks/{id}/renew` | P2 | A task lease can be extended by its owner on **both** backends; a task running >`LEASE_DEFAULT_TTL` is no longer silently reclaimable mid-flight (landmine §4.9.5). | `TEST_BACKENDS=postgres,dynamodb pytest -q tests/test_parity.py -k lease` |

**Ordering:** LOCK-0 and LOCK-1 are independent and land immediately. Then
LOCK-2 → LOCK-3 → LOCK-4 → LOCK-5 (strictly sequential; LOCK-5 gates merge). LOCK-6/7/8 after LOCK-5.
LOCK-9/10 independent.

**Reservations/migration numbers needed:** LOCK-3 only — one `migration` number **and** registration
of the `lock-fence` namespace. Note that Alembic revisions in this repo are hash-slugs
(`migrations/versions/2d783ead6088_…`, `g1changes_change_log.py`), so the reserved number is for
ordering/audit rather than the filename — reserve it anyway, per doctrine
(`spec-keeper.md:27`). **No `dynamo-gsi` reservation is needed** — the design adds no GSI.

---

## 8. Cost / risk / rollback

**Cost — negligible.** DynamoDB is `PAY_PER_REQUEST` (`infra/terraform/dynamodb.tf:38`).

| op | writes | ≈WCU |
|---|---|---|
| acquire | counter `ADD` + conditional `PutItem` + event | 3 |
| renew | 1 conditional `UpdateItem` | 1 |
| release | 1 conditional `UpdateItem` + event | 2 |
| poll (409) | 0 writes, 1 `GetItem` | 0.5 RCU |

At an estimated few hundred acquisitions/day (bounded by the number of deploys, waves, and sweeps)
this is **well under $0.01/month**. **No new table** (single-table design, `PK=P#<slug>`), **no new
GSI** (so no write amplification and no `dynamo-gsi` number). Postgres: one small table. Lambda
cold-start impact: one extra blueprint module — negligible, and no new dependency.
*(These are arithmetic estimates from the pricing model, not measured — I had no access to live
`ConsumedCapacity` metrics; see §0.)*

**Risks and mitigations.**

| Risk | Severity | Mitigation |
|---|---|---|
| A wedged holder parks `deploy:prod` and stalls all deploys | High | `LOCK_MAX_TTL=3600` cap; steal-on-expiry; admin force-break (`DELETE`); LOCK-7 alarm on repeated steals |
| Agents polling burn the per-principal throttle (120/10 s, `config.py:212-213`) | Medium | Mandatory ≥5 s back-off floor + 10 min budget (§6.4); fail-fast API (no server-side wait) |
| **False confidence** — an agent believes the lease makes it safe and skips idempotency | **High** | The §4.7 disclaimer is mandatory in `CLAUDE.md` + `AGENTS_API.md`; §6.3 "partition first, lease last" in the prompts |
| Fence built on `reserve_number()` pollutes the reservations audit + inherits the contiguity gap | Medium | §4.2 — use the counter primitive directly, `_next_change_seq` pattern |
| `holder` trusted from the request body → anyone can release anyone's lease | **High** | §4.9.1 — derive from `current_identity()`; **security agent must confirm this explicitly in LOCK-4** |
| Adapter divergence (the classic parity bug — Incident A's mechanism) | High | LOCK-3 lands both adapters in one task; LOCK-5 gates merge on both backends |
| Clock skew between agent and server | Low | `expires_at` is server-authoritative; agents re-read it from every renew response and never compute it locally |

**Rollback.** Fully additive and cheap to unwind:

1. **Surface:** remove one line from `app/__init__.py:52-65` — the routes vanish, the data is inert.
2. **DynamoDB:** `LOCK#` items are a new SK prefix in the existing table; nothing else queries them.
   Leave them, or let `ttl` GC them.
3. **Postgres:** `resource_locks` is a standalone table with no FK dependents; the Alembic revision
   downgrades cleanly.
4. **Docs (LOCK-0/LOCK-1) revert independently** of everything else — and are worth keeping even if
   the feature is abandoned, because the doctrine is wrong *today*.
5. **Agent prompts (LOCK-6)** revert independently; agents degrade to today's convention-only
   behaviour.

No coordinated deploy is required for LOCK-0/LOCK-1 (docs only). LOCK-3/4/5 need a normal code
deploy; **LOCK-7 is the only task requiring an infra change** (EventBridge schedule) and must route
through **aws-infra** → **deploy-coordinator**.

---

## 9. Confirmed vs. assumed — the honest ledger

**CONFIRMED (repo artifacts cited above):** `reserve_number` has no exclusivity/TTL/release on either
backend · no resource-lease primitive exists anywhere in `app/` or `ui/` · the per-task `Lease` is
bound to `task_id` alone · the three overstatement clusters in the docs · Incident A (four-file
clobber, `097130f`, verified by `git diff --stat` against parent 2) · Incident B (empty
`git diff 1a7a95c^1 1a7a95c -- SECURITY_DEEPDIVE.md`, damage live at `SECURITY_DEEPDIVE.md:74`) ·
Incident C (`AGENT_LOG.md:744-747`, `:792-795`) · `merge=union` as the append-race workaround
(`.gitattributes`, commit `4cbf97b`) · Terraform's own state lock (`backend.tf:86-105`) · DynamoDB
`ttl` already enabled and documented as GC-only (`dynamodb.tf:196-203`) · no renew/heartbeat for the
task lease.

**ASSUMED / HYPOTHESIS (needs runtime evidence I could not obtain — §0):** the estimated acquisition
volume and therefore the cost figures in §8 · that no *unlogged* terraform/deploy race has occurred
(absence of evidence in the log is not evidence of absence) · §3.3 RANK-4, that expired task leases
have caused mid-flight double-work (disproof test: query the deployed `/events` feed for a `claimed`
event on a task already `in_progress` under a different owner).

**DELIBERATELY NOT CLAIMED:** that a resource lease would have prevented Incident A on its own (the
branches had diverged for days — §3.3 RANK 3) · that any terraform race, double deploy, or
double-run migration has ever happened (searched; **none found**).

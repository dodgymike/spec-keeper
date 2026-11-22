# SPRINTS_DEEPDIVE — Agile iterations (sprints), milestones and membership history

Status: DESIGN ONLY, nothing implemented. Written 2026-11-21 by `deep-diver`, from `main@6ff4a9f`.
`file:line` references are against that commit. **(H)** marks a hypothesis that has not been verified in code or by
measurement. House style follows `BOARDS_DEEPDIVE.md`.

> **Before implementation starts, a human must confirm the decisions in §11.** Tasks that depend on those decisions are
> filed `blocked`, tagged `needs-human-H-S<n>`, with a `status_note` naming the decision. Tasks that wait only on other
> tasks are `blocked`, tagged `waits-dep`. Tasks that need nothing are `todo`, tagged `ready`. The backlog is in §14.

---

## 1. The request

The request, verbatim:

> add a feature to track Agile iterations (like Sprints). Every iteration needs to track against a milestone and should
> show how far it is to completing the milestone. Every epic and task should track the sprint(s) it is in and has been
> in. The migration path should be that agents using spec keeper will get an advisory message when creating or
> updating tasks and epics without a sprint. Then it will be enforced. Sprints are created by both humans and agents.

Who uses it (lookhere design, a design studio): designers/staff and managers on the dashboard, external clients through
the portal (in progress), and AI agents that claim work through `claim-next` and file it through spec-keeper.

Read as requirements:
- **R1** a per-project Sprint (iteration) entity; each iteration targets exactly ONE milestone.
- **R2** a Milestone entity, and a progress figure ("how far to completing the milestone") visible from the sprint.
- **R3** every task and epic knows its current sprint(s) AND every sprint it has been in, with timestamps; append-only.
- **R4** a two-phase migration: phase 1 advisory on create/update of a task or epic without a sprint; phase 2 enforced.
- **R5** humans and agents can both create sprints.

## 2. Current state (evidence)

| Area | What exists today | Evidence |
|---|---|---|
| Task fields | No sprint, milestone, iteration or estimate field of any kind | `app/storage/dto.py:111-151` |
| Epic fields | `public_id, key, title, description, section, position, client_id`. **No `version`, no status** | `app/storage/dto.py:70-82` |
| Epic optimistic locking | None: "Projects and epics carry no `version`/ETag and ignore `If-Match` (never 412) ... a read-modify-write of one field by several agents is not protected" | `AGENTS_API.md:1123-1125`, `app/blueprints/epics.py:38-46` |
| Epic key validation | `EpicIn.key` is a bare `fields.Str`, no regex, so it may contain `#` | `app/schemas.py:688-689` |
| Status history (model for R3) | STATUSLOG: one CLOSED interval per transition, append-only, written in the same transaction as the transition; the open interval lives on the task (`status_entered_at`). DynamoDB `SK=STINT#<left_at>#<pubid>#<version>`, per-task history via GSI1 `P#<slug>#STTASK#<pubid>` | `app/storage/keys.py:200-262,536-553`, `app/storage/dto.py:258-279`, `migrations/versions/i2stint_status_intervals.py` |
| DynamoDB indexes | GSI1 claim/status (+ STTASK, TTASK), GSI2 owner, GSI3 key (KEYS_ONLY), GSI4 feeds (ALL), GSI5 all-projects/clients, GSI6 membership, GSI7 change log. Task items set only GSI1/GSI2/GSI3 | `app/storage/keys.py:28-35`, `infra/terraform/dynamodb.tf:128-195`, `grep GSI[4-7]PK app/storage/dynamo.py` |
| DynamoDB task list | Reads the whole `TASK#` collection of the project and filters/sorts in memory | `app/storage/dynamo.py:3506-3546`, `app/storage/base.py:557-571` |
| claim-next filters | `epic`, `component`, `priority_max` are `FilterExpression`s on the GSI1 status query (DynamoDB) / `WHERE` clauses (Postgres) | `app/storage/dynamo.py:4111-4160`, `app/services.py:450` |
| Advisory / warning to the CLIENT | **None exists.** The only "accepted but warned" precedent, BOARDUI-5 step 1 (`reopen` flag), logs a server-side `reopen_without_flag` WARNING and returns nothing to the caller | `app/blueprints/tasks.py:516-520`, `app/storage/reopen.py:80` |
| Agent HTTP client | `authorized_request` returns `(status_code, body_bytes)`: **response headers are dropped** | `scripts/agent_token.py:265-300` |
| CORS exposed headers | Two copies that must agree: app `CORS_EXPOSE_HEADERS` and API Gateway `expose_headers` | `app/config.py:412-413`, `infra/terraform/apigw.tf:126-156` |
| Error envelope | `{"code", "status", "message"}`; `code` is an int for marshmallow 422s, a string for domain errors (`lease_not_held`, `lock_held`) | `app/__init__.py:421-515` |
| Roles | `reader`/`writer`/`admin`/`staff`/`manager`; staff and manager grant `read`+`write`; manager adds staff management and billing | `app/helpers.py:55-79` |
| Client confinement | `spec-clients` tokens are fail-closed to `CLIENT_ALLOWED_ENDPOINTS`; any new route is denied to clients by default | `app/__init__.py:386-395` |
| Reports | `group_by` ∈ `client, project, epic, task, principal` | `app/schemas.py:2564-2568` |
| Change log | `ENTITY_TYPES = {task, epic, note, commit, relation, project}` | `app/storage/changelog.py:29` |
| Migration head | `n9deletedtasks` (down `n8rates`) | `migrations/versions/n9deletedtasks_deleted_tasks.py:33-34` |

## 3. Latent landmines found along the way

These shape the design. None is a live bug that needs fixing before this work, except where marked.

- **L1 — epics have no optimistic locking (`AGENTS_API.md:1123`).** If epic sprint membership were a list field set by
  `PATCH /epics/{key}`, two agents adding the epic to different sprints would lose one update silently. **Design
  consequence:** epic membership is changed only through dedicated, idempotent add/remove calls (set semantics), never
  by PATCHing an array. Adding `version` to epics is NOT required by this design and is not filed.
- **L2 — agents cannot see response headers (`scripts/agent_token.py:276,292`).** Every agent that uses the house client
  would be blind to a header-only advisory. **Design consequence:** the advisory is authoritative in the response
  BODY; the header is a mirror for logs and curl users.
- **L3 — there is no client-visible advisory precedent (`tasks.py:516-520`).** BOARDUI-5 step 1 warned only in server
  logs, so no agent has learned about `reopen` before it becomes required. **Recommendation:** the generic advisory
  mechanism (SPRINT-1) also carries `reopen_without_flag`, so that enforcement does not hit agents cold either.
- **L4 — a new response header is invisible to the browser unless it is added in TWO places** (`config.py:412`,
  `apigw.tf:156`), and the second one is infrastructure. Keeping the advisory in the body avoids an infra change.
- **L5 — epic keys are unvalidated (`schemas.py:689`)** and may contain `#`. Every DynamoDB key in this design that
  points at an epic uses the epic `public_id` (a canonical uuid, `_require_uuid`), never its key. Sprint and milestone
  keys get a strict regex from day one.
- **L6 — the DynamoDB task delete sweeps only the `TASK#<pubid>` collection** (`dynamo.py:3778`). Any sprint item that
  lives outside it (the membership pointer, §4.4) must be removed explicitly in the same transaction, exactly as
  `TGONE#` was handled in faffc225. A missed pointer is a ghost member that inflates progress.
- **L7 — DynamoDB import is `batch_writer`, not transactional** (`dynamo.py:6816`, `7025`). A partial import can leave a
  task with `sprint_key` set and no pointer, or the reverse. Needs a reconcile pass, the same shape as
  `scripts/reconcile_ghost_relations.py`.
- **L8 — a GSI is eventually consistent; Postgres is not.** Serving "items in a sprint" or milestone progress from a GSI
  would make DynamoDB return stale counts right after a write while Postgres returns fresh ones: an observable parity
  break. **Design consequence:** membership pointers live in the BASE table and are read with `ConsistentRead`.

## 4. Data model

### 4.1 Milestone

A milestone is a per-project target: "Client X brand refresh v1", "Spec Server 1.0".

| Field | Type | Notes |
|---|---|---|
| `public_id` | uuid | stable id |
| `key` | str | `^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$`, unique per project, **immutable** (no `#`, L5) |
| `title` | str | required |
| `description` | str? | |
| `due_date` | date? | informational; nothing flips on it |
| `state` | `open` \| `closed` | a closed milestone cannot be the target of a new sprint |
| `version` | int | ETag, `If-Match` → 412 |
| `created_at`, `updated_at`, `created_by_sub`, `created_by_label` | | actor from the verified identity |

**No DELETE in v1.** Close it instead. This removes a whole race class (deleting a milestone while a sprint is being
created against it) without a reference counter. Project delete still removes everything.

**Progress (R2)** is computed on read, never stored:
- **Scope (recommended, H-S1 option A):** every task whose *current* sprint targets the milestone. A task completed in
  a closed sprint keeps that sprint as its current sprint (§6.3), so done work stays in scope. A task carried over to a
  sprint of a different milestone, or moved to the backlog, leaves scope: that is "descoped", which is correct.
- **Counts:** `total` (in scope), `done`, `excluded` (`cancelled` + `superseded`, removed from the denominator), `open`
  (everything else, broken down by status), and `percent_done = done / (total - excluded)`, or `null` when the
  denominator is 0.
- **Weighting (H-S2):** count only in v1. Points need a new field and a new advisory; add them later if asked.
- **Known limit of option A:** work that is planned but not yet in any sprint is invisible, so progress reads high early
  on. Mitigation: a milestone may have several `planned` sprints that hold future work. Option B (epics target a
  milestone directly) fixes this but is a second assignment surface to keep consistent; see H-S1.

### 4.2 Sprint (iteration)

| Field | Type | Notes |
|---|---|---|
| `public_id` | uuid | |
| `key` | str | same regex as milestones, unique per project, immutable. `backlog` is RESERVED (§4.3) |
| `name` | str | display name, e.g. "Sprint 12" |
| `goal` | str? | |
| `start_date`, `end_date` | date | `end_date >= start_date`; planning data only, nothing auto-flips on dates |
| `state` | `planned` → `active` → `closing` → `closed`; `planned` → `cancelled` | explicit actions, §5.2 |
| `kind` | `iteration` \| `backlog` | |
| `milestone_key` | str | **required** for `kind=iteration` (R1), null for `kind=backlog` |
| `carry_over_to` | str? | recorded when close starts, so a retry resumes with the same target |
| `closed_at` | ts? | |
| `version` | int | ETag |
| `created_at`, `updated_at`, `created_by_sub`, `created_by_label` | | |

- **At most one `active` (or `closing`) iteration per project** (recommended, H-S4). Studios that run parallel teams
  would want several; that changes claim-next preference and the board, so it is a human call.
- **Dates may overlap** between planned sprints. Only the active-slot rule is enforced.
- **No DELETE.** A planned sprint is `cancel`led; its members move to the carry-over target exactly as on close. This
  avoids an emptiness check that would need a hot per-sprint counter on DynamoDB.

### 4.3 "Without a sprint": the backlog pseudo-sprint (H-S5)

Recommended: each project gets exactly one sprint with `key=backlog`, `kind=backlog`, no milestone, created lazily on
first use and never closed. Assigning `sprint: "backlog"` is the explicit "nobody has scheduled this" answer.

- "Without a sprint" then means exactly one thing: `sprint_key` is null (task) or the epic has no current membership.
- Backlog time is recorded in membership history like any other sprint, which answers "how long did this sit
  unscheduled" for free.
- It is not an iteration: it does not need a milestone and is never counted in milestone progress.
- The alternative, an `unscheduled: true` opt-out flag, puts a second "no sprint" state next to null. Agents would then
  have to learn both.

### 4.4 Current membership and history (R3)

**Cardinality (H-S3, recommended):**
- a **task** is in at most ONE sprint at a time (`sprint_key` on the task);
- an **epic** may be in SEVERAL sprints at once, because an epic normally spans iterations. It is a set of
  `(epic, sprint)` memberships.

**Current state** is stored on, or next to, the entity:

| | Postgres | DynamoDB |
|---|---|---|
| task's current sprint | `tasks.sprint_id` FK → `sprints.id` (RESTRICT; sprints are never deleted), `tasks.sprint_entered_at` | attributes `sprint_key`, `sprint_entered_at` on the `TASK#<pubid>` item |
| items in a sprint | index `tasks(sprint_id)` | **pointer item** `PK=P#<slug>`, `SK=SPITEM#<sprint_key>#T#<task_pubid>`, written/deleted in the SAME `TransactWriteItems` as the task change |
| epic's current sprints | table `epic_sprints(epic_id, sprint_id, joined_at, PK(epic_id, sprint_id))` | pointer item `SK=SPITEM#<sprint_key>#E#<epic_pubid>`, plus a string-set attribute `sprint_keys` on the `EPIC#<key>` item updated with set `ADD`/`DELETE` in the same transaction |

- Pointers live in the base table, so "items in sprint S" is a `ConsistentRead` `Query begins_with SPITEM#<S>#T#`.
  That is a targeted query, not a scan, and it is strongly consistent (L8).
- The pointer item carries only keys and `joined_at`; status is read from the task item (§4.6). A status change
  therefore never touches the pointer: there are 9 status-changing paths (BOARDS §4) and none of them gains a write.
- `SPITEM#` shares no prefix with any existing SK under `P#<slug>` (`STINT#`, `TASK#`, `TGONE#`, `PCLIENT#`, ...).
  data-reviewer must confirm against the full key list in `keys.py`.

**History** is append-only closed intervals, the STATUSLOG pattern: when an entity leaves a sprint, one interval row is
written for its time in that sprint, in the same transaction as the move. The open interval is the current state above.
Rows are never updated or deleted, except by project delete.

| Field | Notes |
|---|---|
| `entity_type` | `task` \| `epic` |
| `entity_pubid` | stable pointer; outlives the entity |
| `entity_key` | display only, as of the move |
| `sprint_key`, `sprint_pubid` | |
| `joined_at`, `left_at` | fixed-width UTC via `keys.interval_ts` |
| `left_reason` | `moved` \| `carried_over` \| `sprint_cancelled` \| `removed` \| `deleted` \| `backfill` |
| `to_sprint_key` | null for `removed`/`deleted` |
| `actor_sub`, `actor_label` | verified caller or null; label is display only |
| `entity_version` | task version BEFORE the move; null for epics (no version, L1) |

| | Postgres | DynamoDB |
|---|---|---|
| table / item | `sprint_memberships(id, project_id FK CASCADE, entity_type, entity_pubid, entity_key, sprint_id FK, sprint_key, joined_at, left_at, left_reason, to_sprint_key, actor_sub, actor_label, entity_version)` | `PK=P#<slug>`, `SK=SPHIST#<T\|E>#<entity_pubid>#<interval_ts(joined_at)>#<uid>`; `Put` with `attribute_not_exists(PK)` only |
| entity's history | index `(entity_pubid, joined_at)` | `Query begins_with SPHIST#T#<pubid>#`, ConsistentRead, ascending |
| sprint's past members | index `(sprint_id, left_at)` | GSI1 `GSI1PK=P#<slug>#SPHIST#<sprint_key>`, `GSI1SK=<left_at>#<T\|E>#<pubid>` (GSI1 projects ALL, `dynamodb.tf:131`) |
| append-only enforcement | no UPDATE/DELETE path in the adapter; data-reviewer decides whether to add a `BEFORE UPDATE OR DELETE` trigger that raises | conditional `Put` only; no `UpdateItem`/`DeleteItem` path names the prefix |

The sprint's-past-members read on DynamoDB uses a GSI and is therefore eventually consistent. That is the same accepted
trade-off as the STATUSLOG per-task history (`keys.py:536-553`). It is a history view, never an input to a guarantee or
a count. data-reviewer should confirm it is acceptable, or move it to a base-table duplicate.

`GET .../sprint-history` returns the closed rows plus a synthesized open row from the current state (`left_at: null`),
built identically by both adapters, like `status_clock.read_clock`.

### 4.5 DynamoDB item and key summary (no new GSI, no Terraform change)

| Item | PK | SK | GSI |
|---|---|---|---|
| Milestone | `P#<slug>` | `MILESTONE#<key>` | — |
| Sprint | `P#<slug>` | `SPRINT#<key>` | — |
| Active-sprint guard | `P#<slug>` | `SPACTIVE` | — |
| Membership pointer | `P#<slug>` | `SPITEM#<sprint_key>#T#<task_pubid>` / `#E#<epic_pubid>` | — |
| Membership history | `P#<slug>` | `SPHIST#<T\|E>#<pubid>#<joined_at>#<uid>` | GSI1 `P#<slug>#SPHIST#<sprint_key>` |

Access patterns, all `Query` on one partition, none a `Scan`:

| Pattern | DynamoDB read | Postgres | Size bound |
|---|---|---|---|
| list sprints of a project | `begins_with SPRINT#`, sorted in app by `start_date` | `WHERE project_id` | ~1 KB each; hundreds per project; paginated with `Link`/`X-Has-More` anyway |
| list milestones | `begins_with MILESTONE#` | same | same |
| items in a sprint | `begins_with SPITEM#<S>#T#` (pointers), then `BatchGetItem` of the task items, 100 keys per call, ConsistentRead, list projection | `WHERE sprint_id` | paginated like the task list; rows use the `TaskListOut` projection (no notes/commits, ~2.9 KB) |
| sprint history of a task/epic | `begins_with SPHIST#T#<pubid>#` | index scan on `(entity_pubid, joined_at)` | tens of rows per entity |
| milestone progress | sprints of M (from the sprint list) → pointers → `BatchGetItem` with `ProjectionExpression status` | one `GROUP BY` join | response is counts only, < 2 KB |
| `?sprint=` on task list | pointers + BatchGet instead of the full `TASK#` read | `WHERE` | as task list |

Cost of progress on DynamoDB (H): a 2,000-task milestone is about 20 `BatchGetItem` calls, roughly 1,000 strongly
consistent read units at ~2.9 KB per item. At on-demand pricing that is a fraction of a cent per call. If the UI polls
it, compute progress client-side from the delta-synced task list instead (§9); performance-reviewer to measure.

The milestone→sprints step filters the project's sprint list in memory. That is bounded by the number of sprints in a
project, not by tasks.

### 4.6 Concurrency rules (the new guarantees, identical on both backends)

All of these are single guarded writes, never read-then-write:

| Guarantee | Postgres | DynamoDB |
|---|---|---|
| Sprint and milestone mutations honour `If-Match` (412) and bump `version` | `UPDATE ... WHERE version = :v` | `ConditionExpression version = :v` |
| At most one active iteration per project | partial unique index `sprints(project_id) WHERE state IN ('active','closing') AND kind='iteration'` | `Put SPACTIVE` with `attribute_not_exists(PK)` in the same transaction as the `planned→active` update; deleted in the `closing→closed` transaction |
| One backlog sprint per project | partial unique index `WHERE kind='backlog'` | the fixed SK `SPRINT#backlog` + `attribute_not_exists` |
| You can only join a sprint that is open (`planned`, `active` or backlog) | the assignment takes `SELECT ... FOR SHARE` on the sprint row; close/cancel take `FOR NO KEY UPDATE` (SPRINT-9) | `ConditionCheck` on the sprint item `#state IN (:planned, :active) OR kind = :backlog` inside the assignment's `TransactWriteItems` |
| A sprint targets an open milestone | `FOR SHARE` on the milestone row in the create/patch transaction | `ConditionCheck` on `MILESTONE#<key>` `#state = :open` |
| A task move bumps the task `version` (existing invariant) and respects the ownership guard (`lease_not_held`) | existing update path | existing update path |
| A task move writes task + pointer delete + pointer put + history row + change entry atomically | one transaction | one `TransactWriteItems`, at most 6 items with a status change |

Close sweeps (§5.3) bypass the ownership guard (the server, not a caller, is moving the task), but each move is
conditioned on `sprint_key = :closing_sprint`, so it never overwrites a concurrent PATCH, and it still bumps `version`,
so an agent holding a stale `If-Match` gets 412 and re-reads. claim-next is unaffected: it conditions on
owner/status, never on sprint.

## 5. API

All routes are under `/api/v1/projects/{slug}`. Keys are path parameters; both `key` and `public_id` resolve.

### 5.1 Milestones and sprints

| Route | Perm (H-S8 rec.) | Notes |
|---|---|---|
| `GET /milestones`, `GET /milestones/{key}` | read | ETag on item |
| `POST /milestones` | write | humans and agents (see H-S8) |
| `PATCH /milestones/{key}` | write | `If-Match`; `state: closed` allowed when no `active`/`planned` sprint targets it, else 409 `milestone_has_open_sprints` |
| `GET /milestones/{key}/progress` | read | §4.1 counts plus a `by_sprint` breakdown |
| `GET /sprints` | read | `?state=`, `?milestone=`; paginated |
| `POST /sprints` | write | humans AND agents (R5). `milestone` required unless `kind=backlog`; 409 on a duplicate key or a closed milestone |
| `GET /sprints/{key}`, `PATCH /sprints/{key}` | read / write | `If-Match`; `name, goal, start_date, end_date, milestone` (milestone change only while `planned`) |
| `POST /sprints/{key}/start` | write | `planned → active`; 409 `sprint_active_exists` naming the active sprint |
| `POST /sprints/{key}/close` | write | body `carry_over_to` (sprint key or `backlog`); §5.3 |
| `POST /sprints/{key}/cancel` | write | `planned → cancelled`; members move like a close |
| `GET /sprints/{key}/items` | read | `?kind=task\|epic`, `?status=`; paginated with `Link`/`X-Has-More`; list projection |
| `GET /sprints/{key}/progress` | read | the sprint's own counts AND its milestone's progress (R2: "show how far it is to completing the milestone") |
| `GET /sprints/{key}/history` | read | past members (left_at range); paginated |

All new routes stay off `CLIENT_ALLOWED_ENDPOINTS`, so a client token gets 404 by default (`__init__.py:386`). Client
visibility of milestone progress is open question Q2.

### 5.2 Assigning and moving

- **Task:** `sprint` on `POST /tasks` and `PATCH /tasks/{id}`. The value is a sprint key, `backlog`, or `null`
  (unassign). A move writes the history row for the sprint it leaves. `If-Match` is honoured as for every task PATCH.
  409 `sprint_not_open` when the target is closing, closed or cancelled; 404 for an unknown key.
- **Epic:** `sprints: [...]` on `POST /epics` only. After that, `POST /epics/{key}/sprints {"sprint": "S12"}` and
  `DELETE /epics/{key}/sprints/{sprint}`. Both are idempotent set operations (L1). `PATCH /epics/{key}` does NOT accept
  `sprints`, and returns 422 if it is sent, so nobody relies on a lost-update-prone array.
- **Reads:** `TaskOut`/`TaskListOut` gain `sprint` (key or null) and `sprint_entered_at`; `EpicOut` gains `sprints`
  (current keys, sorted). Additive fields, so existing clients are unaffected.
- **Filters:** `GET /tasks?sprint=<key>|backlog|none|active` (`none` = null sprint; `active` = the project's active
  iteration, or an empty page when there is none). `GET /epics?sprint=<key>`.
- **History:** `GET /tasks/{id}/sprint-history`, `GET /epics/{key}/sprint-history`.
- **Bulk:** not in v1. A planning session that moves 30 tasks makes 30 PATCHes; each is atomic. A bulk endpoint would
  have to split across `TransactWriteItems` (100-item cap, ~6 items per move) and so could not be all-or-nothing on
  DynamoDB anyway.

### 5.3 Close and carry-over

`POST /sprints/{key}/close {"carry_over_to": "<key>|backlog"}` with `If-Match`:
1. Guarded update `active → closing`, recording `carry_over_to`. From now on nothing can join the sprint (§4.6).
2. Sweep: for every task pointer of the sprint whose task is NOT terminal, move it to `carry_over_to`
   (`left_reason=carried_over`), one atomic move per task, conditioned on `sprint_key = :this`. Terminal tasks stay,
   so a done task's current sprint is "the sprint it was completed in". An epic gains membership of the target when at
   least one of its tasks was carried. Its membership of the closed sprint stays, as history of what it was in.
3. Guarded update `closing → closed`, set `closed_at`, release the active slot.

- **Default target (H-S10, rec.):** if `carry_over_to` is omitted, use the single `planned` sprint of the same
  milestone with the earliest `start_date` when exactly one exists. Otherwise 422 `carry_over_target_required`. Never
  guess between several.
- **Resumable on both backends:** a close that fails mid-sweep leaves the sprint `closing`. Re-sending the same close
  resumes the sweep. A different `carry_over_to` on a `closing` sprint is 409 `close_in_progress`. (As built in SPRINT-9, Postgres is
  chunked too, so `closing` is observable on both.) The observable contract is the same on both: a
  successful close returns `closed` with every open task moved, and a retried close is safe.
- **Response:** the closed sprint plus `{"carried": n, "stayed_done": n, "stayed_excluded": n}`.
- A task reopened after its sprint closed sits, open, in a closed sprint. Its next PATCH must move it (§7.3). The sprint
  view flags it.

### 5.4 Who can do what (H-S8)

Recommended: **sprints and milestones both need `write`**, which every writer, staff, manager and agent in
`spec-writers` already has. R5 says agents create sprints, and a sprint needs a milestone, so an agent that may not
create milestones could not plan a new iteration on its own. Changing the sprint **policy** (§7) needs project `admin`
or `manager`, like members and billing. The more restrictive option, milestones manager-only, is reasonable for a
studio where milestones are client commitments; it is the human's call.

Actors are always derived from the verified identity (`created_by_sub`, `actor_sub`), never from the body, matching the
lease `holder` rule.

### 5.5 claim-next (H-S9)

- New optional body field `sprint`: a sprint key or `active`. It is a filter, implemented exactly like `epic`
  (`FilterExpression` on `sprint_key` on the GSI1 status query / a `WHERE` clause), so the claim invariant is untouched.
- New project setting `claim_prefers_active_sprint` (default **false**, rec.). When true and the body has no `sprint`,
  the server first tries the active sprint, then falls back to the unfiltered claim. That is two GSI1 queries on a miss;
  performance-reviewer measures it. Default-off means the 782-task `agent-bus` claim path does not change until someone
  opts in.
- Backlog tasks stay claimable unless the caller filters them out. Making the backlog unclaimable would strand
  everything the backfill (§7.4) puts there.

## 6. Change feed, export/import, copy

- `ENTITY_TYPES` gains `sprint` and `milestone` (`changelog.py:29`). Task and epic snapshots carry `sprint`/`sprints`,
  so the UI delta cache updates without new plumbing. Feed consumers already ignore unknown types (`AGENTS_API.md:1125`).
- `export_doc`/`import_doc` (PORT-8) carry milestones, sprints and current assignments, on both backends. History is
  not exported, which matches the STATUSLOG precedent (`base.py`: intervals are "never exported, imported or copied").
  An import lands assignments to unknown sprints in `backlog` and reports a count.
- `scripts/copy_backend.py` copies milestones, sprints and assignments. Whether it copies history is a data-reviewer
  call; the recommendation is yes, because unlike status intervals nothing can rebuild it.
- A reconcile script for pointer/task drift after a partial DynamoDB import (L7).

## 7. The migration path (R4)

### 7.1 The advisory: body field (authoritative) plus a header (mirror)

On a successful `POST`/`PATCH` of a task or epic that ends up without a sprint while the project's policy is
`advisory`, the response is the normal 200/201 plus:

```json
"advisories": [
  {"code": "sprint_missing",
   "field": "sprint",
   "phase": "advisory",
   "enforce_after": "2027-01-15",
   "message": "This task has no sprint. Send \"sprint\": \"<key>\" or \"backlog\". This project will require it once its sprint policy is enforced."}
]
```

and a header `X-Spec-Advisory: sprint_missing` (a comma-separated list of codes).

Why this shape:
- **Body, because the agents' client drops headers** (L2). An agent reads `body.get("advisories", [])`.
- **The key is absent when there are no advisories,** and it appears only on write responses, never on `GET` or list
  rows. So existing response comparisons and the list-size budget are untouched. The ETag is computed from the version
  as today, so it is unaffected.
- **`code` is the stable contract;** `message` is prose and may change. Codes are documented in `AGENTS_API.md` next to
  the create-task recipe. `enforce_after` is informational only (§7.2) and may be null.
- **The header is for curl, logs and proxies.** It is not added to the CORS expose list, because the UI reads the body.
  That keeps the change out of `apigw.tf` (L4).
- **Not `Warning`** (obsoleted by RFC 9111) and **not `Deprecation`** (it means the resource itself is deprecated).
- **Each advisory also emits one INFO log line** `{"sprint_advisory": "sprint_missing", "entity": "task", "actor": ...}`.
  This is the readiness signal for switching to enforced (§7.4). The same `advisories` mechanism carries
  `reopen_without_flag` (L3).

### 7.2 Enforced

The same request returns **422** `{"code": "sprint_required", "status": "Unprocessable Entity", "field": "sprint",
"message": "..."}` and writes nothing. `code` is a string here, unlike marshmallow's integer 422 (`__init__.py:421`),
so agents branch on `code == "sprint_required"`. That is the same rule as for `lock_held`.

### 7.3 Scope: what is checked, and what is exempt (H-S7, rec.)

Checked:
- `POST /tasks` and `POST /epics`;
- `PATCH /tasks/{id}` and `PATCH /epics/{key}` when the entity, after the patch, is open and without a sprint. A task
  counts as open when it is non-terminal. An epic counts as open when it has at least one non-terminal task, or none
  at all. A task whose current sprint is closed also counts as "without a sprint" (the reopened-task case in §5.3).

Never checked (no advisory, no 422):
- the lifecycle endpoints: `claim-next`, `renew`, `release`, `complete`, `status`. Refusing to let an agent complete or
  release work because of planning metadata would strand leases; this is the line that keeps the concurrency
  invariants out of the policy;
- terminal tasks: history is history;
- imports, `copy_backend` and the SPEC.md import used by `scripts/dogfood.sh`. Open tasks with no sprint land in
  `backlog` automatically when the policy is not `off`, and the import response reports the count.

### 7.4 Switching phases (H-S6, rec.)

- A per-project field `sprint_policy` ∈ `off | advisory | enforced`, plus an optional informational `sprint_enforce_after`
  date. Set by `PATCH /projects/{slug}` with project `admin` or `manager`.
- The env var `SPRINT_POLICY_DEFAULT` (default `off`) applies to projects that have never set the field. Turning it to
  `advisory` once agents are updated covers every project at once. It never sets `enforced`.
- **No date-triggered flip.** Nothing runs on a schedule here, and a silent flip at midnight is the worst way for agents
  to learn.
- **Moving to `enforced` refuses with 409 `sprint_backfill_required`** (with `unscheduled_open_count`) while any open
  task or epic has no sprint. So there is no grandfathering to design: `POST /projects/{slug}/sprint-backfill` (admin or
  manager) moves every open unscheduled item into `backlog` (`left_reason`/source `backfill`). It is idempotent and
  time-budgeted (`has_more`), and it is re-sent until done. After it, every open item has a sprint, and a 422 can only
  happen to a request that actually omits or clears one.
- **Readiness:** flip a project to `enforced` once the `sprint_advisory` log count for it has been zero for an agreed
  window (recommend 7 days). A CloudWatch metric filter on that log line makes this a dashboard number (SPRINT-21).
- **Rollback** is setting the policy back. Nothing else changes.

### 7.5 What agents and scripts must change

- `.claude/agents/spec-keeper.md`, under its "Add discovered follow-up tasks" rule: set `sprint` (the active sprint's
  key, or `backlog`) on every task create; read `advisories`; on 422 `sprint_required` add the sprint and retry once.
  spec-keeper may create sprints and milestones, and closes sprints with an explicit `carry_over_to`.
- `CLAUDE.md` "Work in atomic increments" step 7 ("Add any discovered follow-up tasks"): the same one line.
- `.claude/agents/planner.md`: a plan names the target sprint for its tasks.
- `.claude/agents/backlog-triage.md`: pass `sprint: "active"` to claim-next when the project prefers it.
- `AGENTS_API.md`:
  - a "Sprints and milestones" section after "Create a task";
  - one line in "Create a task" on `sprint` and `advisories`;
  - `sprint` in the "Claim exactly one task" body;
  - `?sprint=` under "Filtering";
  - `sprint_required` and the other new codes beside the endpoints that emit them.
- `scripts/agent_token.py`: no change needed (body-authoritative). Optional: a tiny `advisories(body)` helper.
- `scripts/copy_backend.py`, `scripts/dogfood.sh`: see §6 and §7.3.

## 8. UI (tasks only; no pixels)

- Sprint and milestone fields on the task detail modal and the epic view: show them and change them (task `sprint`
  select; epic add/remove chips). Surface `advisories` inline and turn a 422 `sprint_required` into a field error.
- A sprint view: `/boards/:slug?sprint=<key>` reuses the BOARDUI status board filtered to one sprint, with a sprint
  picker, plus the sprint header (goal, dates, state) and Start/Close actions (Close asks for the carry-over target).
- A milestone progress view: milestones of a project with done/total, a per-sprint breakdown, and the due date.
- Planning: drag between the backlog and a planned sprint is a PATCH of `sprint`. Defer until the views above exist.
- The delta cache already carries task rows; client-side progress from it avoids polling the progress endpoint.

## 9. Telemetry and reports (H-S11)

- **BILLING-5 `group_by=sprint`, recommended YES, but as a follow-up**, and attributed by membership **at the time of
  the work** (join each time entry and status interval against the task's membership history), not by the current
  sprint. Otherwise a carry-over silently moves last sprint's hours into this one. That reads `SPHIST#` for the tasks in
  range, so it needs performance-reviewer sizing. `group_by=milestone` comes free from the sprint's milestone.
- **Agent telemetry (TELEM):** no contract change needed. Runs attribute to tasks, and sprint is derived from the task.
  Flag it to the telemetry agent as a derived dimension.

## 10. Data model summary (both backends)

| Entity | Postgres | DynamoDB |
|---|---|---|
| Milestone | `milestones` UNIQUE(project_id, key) | `P#<slug>` / `MILESTONE#<key>` |
| Sprint | `sprints` UNIQUE(project_id, key); partial uniques for active and backlog | `P#<slug>` / `SPRINT#<key>`; guard `SPACTIVE` |
| Task current sprint | `tasks.sprint_id`, `tasks.sprint_entered_at` | attrs on `TASK#` + pointer `SPITEM#<S>#T#<pubid>` |
| Epic current sprints | `epic_sprints` | attr set `sprint_keys` on `EPIC#` + pointer `SPITEM#<S>#E#<pubid>` |
| Membership history | `sprint_memberships` (append-only) | `SPHIST#...`; GSI1 `P#<slug>#SPHIST#<S>` |
| Project policy | `projects.sprint_policy`, `sprint_enforce_after`, `claim_prefers_active_sprint` | attrs on `META` |

Migration numbers are reserved by spec-keeper through `POST /reservations` (namespace `migration`) when each storage
task starts, never chosen by hand; the current head is `n9deletedtasks`. Every storage task lands on BOTH adapters with
parity tests on Postgres and DynamoDB Local. No Terraform change: no new GSI, and the header is deliberately not exposed.

## 11. Decisions the human must confirm (blocked tasks name these)

| # | Decision | Options | Recommendation |
|---|---|---|---|
| **H-S1** | What a milestone's progress counts | A) tasks in the sprints that target it; B) tasks of epics assigned to the milestone directly; C) both | **A** (one assignment surface; planned sprints carry future work). B later if progress reads too high early on |
| **H-S2** | Weighting | A) task count; B) a new optional `points` field; C) priority-weighted | **A** in v1 |
| **H-S3** | Cardinality | A) task in one sprint, epic in many; B) both in one; C) both in many | **A** |
| **H-S4** | Concurrent active sprints per project | A) one; B) many (team lanes) | **A** |
| **H-S5** | How "unscheduled" is said | A) a reserved per-project `backlog` sprint; B) an `unscheduled: true` flag; C) null is allowed forever | **A** |
| **H-S6** | How the phase is switched | A) per-project `sprint_policy`, manual flip, backfill required before `enforced`, env default for advisory; B) one global env; C) a date | **A** |
| **H-S7** | What is checked | A) create plus PATCH of open items, lifecycle endpoints and imports exempt; B) create only; C) every write | **A** |
| **H-S8** | Who creates milestones and sprints | A) both need `write` (agents included); B) sprints `write`, milestones manager/admin only | **A** (an agent can then plan a whole iteration, as R5 implies). B if milestones are client commitments |
| **H-S9** | claim-next and the active sprint | A) a `sprint` filter plus an opt-in project preference, default off; B) always prefer the active sprint; C) filter only | **A** |
| **H-S10** | Carry-over target when none is given | A) the single next planned sprint of the same milestone, else 422; B) always backlog; C) always required | **A** |
| **H-S11** | Sprint in billing reports | A) `group_by=sprint` attributed by membership at work time, later; B) by current sprint; C) not at all | **A** |

**Open questions (no default assumed):**
- **Q1:** sprint length conventions (fixed 2-week cadence, auto-create the next sprint on close)? Not needed for v1.
- **Q2:** should external clients see milestone progress in the portal? Default no; the new routes are off the client
  allow-list. If yes, it needs client scoping of the counts (a milestone can span clients' tasks) and a PORTAL task.

## 12. Risks, cost and rollback

- **Cost:** one pointer item and one history item per sprint move (not per status change); progress reads as in §4.5.
  No new GSI, no new table on DynamoDB, no new infra. Lambda package unchanged in kind. Expected spend change is
  negligible (H); aws-cost-optimizer can confirm after a month.
- **Response size:** every new list is paginated with the existing `Link`/`X-Has-More` contract. Progress responses are
  counts only. `TaskListOut` grows by two short fields (~60 bytes on ~2,863), which slightly lowers the ~2,100-task
  headroom noted in `CLAUDE.md` open item 6.
- **Risk: enforcement breaks an agent.** Mitigated by the advisory phase, the readiness metric, the backfill
  precondition and lifecycle exemptions. Rollback is one PATCH of the policy.
- **Risk: pointer drift on DynamoDB** (L6, L7) inflates or deflates progress. Mitigated by transactional writes on every
  online path and by the reconcile script for imports. The parity suite must include delete and import cases.
- **Risk: close sweep partially applied on DynamoDB.** The sprint stays `closing`; re-sending resumes it. reliability-
  reviewer must check the sweep under injected `TransactionCanceled`.
- **Rollback of the schema:** every column is additive and nullable; the migrations' downgrades drop the new tables.
  DynamoDB items are ignored by old code.
- **Deploy order:** storage, then endpoints, then the advisory with the policy still `off`, then the agent definitions,
  then flip `SPRINT_POLICY_DEFAULT=advisory`, then per-project `enforced`. The UI can ship any time after the endpoints.

## 13. Gates

Every task: spec-keeper → implementer → test-engineer → reviewer → security → documentation → integrator.
- Anything under `app/storage/**`, `app/models.py` or migrations adds **data-reviewer** and **reliability-reviewer**.
- UI tasks add **ui-reviewer**.
- The metric filter (SPRINT-21) goes through **aws-infra** and **deploy-coordinator**.
- The claim-next change adds **performance-reviewer** and **architecture-reviewer**.

## 14. Backlog (filed via spec-keeper; ids in the filing report and AGENT_LOG.md)

Epic **`SPRINT`**. Filing conventions are those of `BOARDS_DEEPDIVE.md` §14. Every dependency is also a `blocks`
relation.

| Key | Title | P | Depends on | Decisions | Lane |
|---|---|---|---|---|---|
| SPRINT-0 | Human decisions H-S1..H-S11 | P1 | — | all | decisions |
| SPRINT-1 | Generic `advisories` response field + `X-Spec-Advisory` header; carry `reopen_without_flag` through it | P2 | — | — | blueprint ★ |
| SPRINT-2 | Milestone entity, storage on both backends (model, migration, keys, dto, base, both adapters) | P2 | — | — | schema ★ |
| SPRINT-3 | Sprint entity + state machine + one-active and backlog guards, both backends | P2 | SPRINT-2 | H-S4, H-S5 | schema |
| SPRINT-4 | Milestone and sprint HTTP CRUD, start/cancel, `If-Match`, permissions | P2 | SPRINT-3 | H-S8 | blueprint |
| SPRINT-5 | Task sprint assignment: `sprint` field, pointer, append-only history, delete/import paths, both backends | P2 | SPRINT-3 | H-S3 | adapter |
| SPRINT-6 | Epic sprint membership set + history + add/remove endpoints, both backends | P2 | SPRINT-5 | H-S3 | adapter |
| SPRINT-7 | Sprint history reads: task, epic, sprint | P2 | SPRINT-6 | — | blueprint |
| SPRINT-8 | `?sprint=` filters and `GET /sprints/{key}/items` | P2 | SPRINT-5 | — | adapter |
| SPRINT-9 | Sprint close and carry-over (resumable) | P2 | SPRINT-6, SPRINT-4 | H-S10 | adapter |
| SPRINT-10 | Sprint and milestone progress endpoints | P2 | SPRINT-5, SPRINT-4 | H-S1, H-S2 | adapter |
| SPRINT-11 | claim-next `sprint` filter + `claim_prefers_active_sprint` | P3 | SPRINT-5 | H-S9 | adapter |
| SPRINT-12 | Project `sprint_policy` + advisory emission on task/epic create and PATCH | P2 | SPRINT-1, SPRINT-6 | H-S6, H-S7 | blueprint |
| SPRINT-13 | Sprint backfill endpoint + the enforced-switch precondition | P2 | SPRINT-12 | H-S6 | adapter |
| SPRINT-14 | Enforcement: 422 `sprint_required` | P2 | SPRINT-13 | H-S7 | blueprint |
| SPRINT-15 | Change feed, export/import, copy_backend and reconcile for sprints | P2 | SPRINT-6 | — | adapter |
| SPRINT-16 | Agent compliance: spec-keeper, planner, backlog-triage definitions, CLAUDE.md, AGENTS_API.md | P2 | SPRINT-12 | — | docs |
| SPRINT-17 | UI: sprint fields on task and epic, advisory and 422 surfacing | P2 | SPRINT-6, SPRINT-12 | — | UI |
| SPRINT-18 | UI: sprint board view with start/close | P3 | SPRINT-17, SPRINT-9 | — | UI |
| SPRINT-19 | UI: milestone progress view | P3 | SPRINT-10 | — | UI |
| SPRINT-20 | Reports `group_by=sprint` (and milestone) attributed by membership at work time | P3 | SPRINT-7 | H-S11 | adapter |
| SPRINT-21 | Readiness metric: CloudWatch metric filter on `sprint_advisory` logs | P3 | SPRINT-12 | — | infra |

★ = ready now. SPRINT-1 (blueprints, schemas, helpers) and SPRINT-2 (schema lane) touch disjoint files and can run in
parallel. Tasks in the same lane run in sequence.

```
★SPRINT-1 ───────────────────────────────┐
★SPRINT-2 → SPRINT-3[H4,H5] → SPRINT-4[H8] ┼→ SPRINT-9[H10] → SPRINT-18
                    └→ SPRINT-5[H3] → SPRINT-6 ┼→ SPRINT-7 → SPRINT-20[H11]
                          ├→ SPRINT-8          ├→ SPRINT-15
                          ├→ SPRINT-10[H1,H2] → SPRINT-19
                          ├→ SPRINT-11[H9]
                          └──────────── SPRINT-12[H6,H7] (+1,+6) → SPRINT-13 → SPRINT-14
                                              ├→ SPRINT-16, SPRINT-21
                                              └→ SPRINT-17 (+6) → SPRINT-18
```

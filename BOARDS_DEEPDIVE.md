# BOARDS_DEEPDIVE — Boards, client cascade, time tracking, billing reports (lookhere design)

Status: DESIGN ONLY, nothing implemented. Written 2026-11-15 by `deep-diver`, from `main@f437d54`.
Six read-only investigations ran in parallel:
- data-reviewer: client cascade
- reliability-reviewer: timers
- Explore: status history
- performance-reviewer: rates and reports
- architecture-reviewer: board and transitions
- security: roles and tenancy

I re-checked every P1 claim they made against the code myself before it went into this document. `file:line`
references are against `main@f437d54`. **(H)** marks a hypothesis that has not been verified in code or by measurement.

> **Before implementation starts, a human must confirm the decisions in §11.** Tasks that depend on those decisions
> are filed as `blocked`, with a `status_note` naming the decision. Tasks that need no decision are filed `todo` and
> tagged `ready`. The pre-existing bugs in §3 are the first tasks to fan out.

---

## 1. The request

The request, verbatim:

> a 'boards' section on the UI, that a human can interact with to manage a project and all the tasks under it,
> including time tracking, start/stop, moving tasks around the board (with the left-to-right movement through the
> statuses), auto-stop/start based on status, the tasks, epics and projects should all have a client on them that
> cascades downwards (project->epic->task) and is overridable on each level. Then make a new page which sums up time
> tracked by the time tracking, and by the time taken in each status, with adjustable rates for time and sums for
> the amount of money per client/project/epic/task.

Context added during the session:
- The work is for **lookhere design**, a design studio. It has four kinds of actor:
  - **staff/designers** work the board and their own timers;
  - **managers** handle projects, clients, rates, and all time and money;
  - **clients** are EXTERNAL, see only their own work, can comment and approve, and may see what they are billed;
  - **AI agents** claim and complete tasks through the existing API and send telemetry. A separate agent is building
    the telemetry, and §9 gives the requirements for it.

## 2. Current state (evidence)

| Area | What exists today | Evidence |
|---|---|---|
| Status machine | `todo, in_progress, blocked, deferred, done, superseded, cancelled`; `done/superseded/cancelled` are terminal; only `todo` can be claimed | `app/models.py:43-50,75,84` |
| PATCH task | Accepts any status and any owner. Does not set `completed_at`, close the lease or write an event | `app/blueprints/tasks.py:166-175`, `app/storage/postgres.py:665-686` |
| `POST /status` | Accepts any status, including terminal→open. On `done` it sets `completed_at` but leaves the owner/lease in place (the LOCK-10 gap) | `tasks.py:379-390`, `postgres.py:937-953`, `models.py:77-84` |
| `complete` | `commit_sha`/`test_summary`/`proof_cmd` are all optional. Guarded by owner. The only path that writes a `completed` event, clears the lease and runs Jira sync | `app/schemas.py:470-506`, `tasks.py:243-296` |
| `release` | No If-Match, no ownership guard | `tasks.py:299-306`, `postgres.py:829-843` |
| claim | Only `claim-next`; no "claim this specific task" | `tasks.py:129-156` |
| Task owner | An **unverified slug from the request body**, not a principal | `tasks.py:189-240`, `schemas.py:454-458` |
| If-Match | Optional. A missing header skips the check | `app/helpers.py:484-496` |
| Events | Hold no old/new status. Only `claimed`, `completed`, `note`, `reserved`, `relation_deleted`, `decision`, `chain_*`, `jira_sync_error` are written automatically | `models.py:585-610`, `app/services.py:47-55` |
| Change log | Append-only `seq` feed of entity snapshots: status yes, actor no. Never pruned. Exists only since 2026-07-24. No per-entity index | `models.py:613-641`, `app/storage/changelog.py:45-76`, `app/blueprints/log.py:125-157` |
| Timestamps | `created_at`, `updated_at`, `completed_at`, `lease_expires_at`; no `claimed_at`. Postgres keeps a `leases` history, DynamoDB keeps none | `models.py:249-261,458-481` |
| Chain runs | `ChainRun(started_by free-text, status, started_at, finished_at)` + `ChainStep(no timestamps)`. No tokens or cost | `models.py:674-719`, `app/blueprints/chains.py` |
| `kind=model` notes | A **convention inside free-text note bodies**, with no structure or schema. Note `author` comes from the body | `schemas.py:186-195` |
| AuthZ | Cognito groups → {read,write,admin} (`app/config.py:323-330`), then per-project membership (reader/writer/admin) when `PROJECT_ISOLATION_ENFORCED` (on in prod, `infra/terraform/lambda.tf:185`). **Global spec-admin bypasses membership** (`helpers.py:360-371,403`). A denied read returns the same 404 as a missing resource | `helpers.py:374-424` |
| Below-project scoping | None. Every read path is project-granular | §7.3 |
| Invites | email, TTL, approved. No role, project or client | `schemas.py:1190-1205`, `app/blueprints/admin.py:148-191` |
| UI | Read-only. Epic status board in `ui/src/pages/ProjectDetailPage.tsx` (~720-800), pure bucketing in `ui/src/lib/epicBoard.ts:78-127`, read-only `TaskDetailModal`. The API client has no task writes, and `request()` drops headers. CSP is `style-src 'self'` and a test forbids `style=`. No drag-and-drop library | `ui/index.html:22`, `TaskDetailModal.test.tsx:157`, `ui/package.json` |
| DynamoDB layout | Single table, `P#<slug>` partition, GSI1-7, on-demand billing. **The task list reads the whole `begins_with(SK,"TASK#")` range and filters to tasks afterwards**, so every child item under `TASK#` raises the cost of every list read | `app/storage/keys.py:25-31`, `app/storage/dynamo.py:758-761`, `infra/terraform/dynamodb.tf:39` |
| Lambda | 512 MB, arm64, 15 s timeout, HTTP API (buffered, 6 MB response cap) | `infra/terraform/lambda.tf:34-49,123`, `apigw.tf:112-115` |

**In flight; do not collide with it:**
- `agent/project-folders` has uncommitted work in `wt-project-folders`. It touches `app/models.py`, `app/schemas.py`,
  `app/storage/{base,dto,dynamo,keys,postgres}.py` and adds a migration.
- `ui/project-folders` touches `ui/src/api/client.ts`, `ui/src/api/types.ts` and `ui/src/pages/ProjectsPage.tsx`, and
  adds `ui/src/lib/projectFolders.ts`.

So every storage task below rebases onto `main` after project-folders merges. The board UI's write calls go in a new
module, `ui/src/api/tasksWrite.ts`, which leaves `client.ts` and `types.ts` untouched. Nothing here touches
`ProjectsPage.tsx`.

## 3. Latent landmines found along the way (pre-existing, fix FIRST, no human decision needed)

Each of these predates this feature. Board drags, timers and billing make each of them reachable or worse.

| ID | Finding | Evidence | Severity |
|---|---|---|---|
| L1 | **Postgres If-Match is read-then-write.** `_task` reads with no `FOR UPDATE`, `_check_version` compares in Python, then the ORM runs `task.version += 1`. Two concurrent PATCHes with the same `If-Match` both pass, and the second silently overwrites the first. DynamoDB uses a real conditional write (`dynamo.py:1027-1043`), so the backends behave differently. No test covers concurrent If-Match. | `postgres.py:289-322,680,835,947` | **P1** (confirmed by code reading; the race test is the proof to write) |
| L2 | **DynamoDB idempotency record is written outside the transaction.** claim-next commits, emits its event, and only then `_store_idem` does a separate `_put`. A Lambda timeout between the two means a retry claims a SECOND task. The same pattern is used in reserve and lock acquire. Postgres does this atomically (`postgres.py:722-725`). | `dynamo.py:1064-1069,1943,2113,2735` | **P1** |
| L3 | **DynamoDB project/epic PATCH loses updates.** It reads the item, then puts the whole item back with no condition, so concurrent PATCHes of different fields drop one of them. Postgres updates only the changed columns. A `client_id` field makes this worse. | `dynamo.py:403-409,556-568` | **P1** |
| L4 | **Supersede differs between backends.** DynamoDB clears the destination's owner/lease and bumps its version. Postgres only sets `status`/`superseded_by`, and its comment at `postgres.py:755-757` calls that "deliberate". | `dynamo.py:1505-1518` vs `postgres.py:1014-1016` | **P1** (CLAUDE.md treats parity divergences as P1) |
| L5 | `update_project` writes no change-log entry on either backend, and `ENTITY_TYPES` has no `project`. A project-level client change would be invisible to delta sync. | `postgres.py:379-386`, `dynamo.py:403-409`, `changelog.py:27` | P2 |
| L6 | The DynamoDB `claimed` event is written outside the claim transaction and has no `task_pubid`, so it cannot be filtered per task. Postgres links it. | `dynamo.py:1064` | P2 (folded into STATUSLOG-2) |
| L7 | `release` ignores If-Match, so a board drag-back can clobber a concurrent change. | `tasks.py:299-306`, `postgres.py:829-842`, `dynamo.py:1305-1316` | P2 |
| L8 | Note `author` and event `agent` are free text from the request body. They cannot serve as a client-comment identity or an audit actor. | `schemas.py:189,1031`, `postgres.py:986,1609` | P1 for the client portal |
| L9 | `import_doc` ignores `doc["project"]` on both backends, so project-level fields (including a future client) never round-trip. | `services.py:428+`, `dynamo.py:2956+` | P2 |

## 4. Status time (decision: a NEW transition log, written atomically)

**Finding:** today's records cannot reliably reconstruct status durations.
- **Events:** they carry no from/to status, and most transitions write no event at all: PATCH, release, `/status`,
  supersede and import (inventory in the Explore report, mirrored in the table below).
- **Change log:** diffing its snapshots gets part of the way, but it misses anything before 2026-07-24, import writes
  and supersede destinations. It also has no actor and no per-task index.

**Every path that changes status must write a transition** in the SAME Postgres transaction / `TransactWriteItems`:

| Path | Postgres | DynamoDB |
|---|---|---|
| create (with status) | `postgres.py:630-659` | `dynamo.py:833-877` |
| PATCH | `:665-686` | `:884-902` |
| `/status` | `:937-953` | `:1402-1417` |
| claim-next / reclaim | `services.py:245-311` | `dynamo.py:1046-1176` |
| complete | `postgres.py:728-827` | `dynamo.py:1178-1303` |
| release | `:829-842` | `:1305-1316` |
| supersede (destination) | `:998-1024` | `:1473-1526` |
| import_spec / import_doc | `services.py:314-425,428-577` | `dynamo.py:2751,2956` (batch_writer, **not transactional**; see the risk note) |
| delete | `:688` | `:904` (closes the open interval) |

Lease expiry has no reaper, and a reclaim keeps the status at `in_progress` (`services.py:265-268`), so no transition
is needed there.

**Record:** one **closed interval** per transition. When a task leaves status S, we write the interval for its time in
S. Fields:
- `task_pubid`, `epic_key` (as of the transition), `status`, `entered_at`, `left_at`, `to_status`;
- `actor_sub` (verified, or null), `actor_label`, `source` (`create|patch|set_status|claim|reclaim|complete|release|supersede|import|delete`);
- `task_version`.

The task also carries `status_entered_at`, which marks the open interval, and `status_seconds`, a small map of status to
cumulative seconds. Both are updated in the same write.

That gives:
- task detail and the all-time per-task breakdown with zero extra reads;
- date-range reports from a bounded range read.

**Keys:**
- **Postgres:** table `status_intervals(id, project_id FK CASCADE, task_public_id, task_id FK SET NULL, epic_id,
  status, entered_at, left_at timestamptz, to_status, actor_sub, actor_label, source, task_version)`, with indexes
  `(project_id, left_at)` and `(task_id, entered_at)`. Plus the columns `tasks.status_entered_at` and
  `tasks.status_seconds JSONB`.
- **DynamoDB:** `PK=P#<slug>, SK=STINT#<left_at>#<task_pubid>#<uid>`, deliberately **outside `TASK#`** (see the §2
  layout row). There is no TTL. A report query is `SK BETWEEN STINT#<from> AND STINT#<to + MAX_INTERVAL>`, clipped to
  the range afterwards. **As built in BILLING-4 (2026-11-20)** there is no `to + MAX_INTERVAL` bound (an interval has
  no maximum length): the read is `SK BETWEEN STINT#<from> AND` the end of the `STINT#` collection, `ConsistentRead`,
  with a `FilterExpression` on `entered_at < to` (`app/storage/report.py`). Open intervals come from the task items the report already reads. Per-task history uses GSI1
  with `GSI1PK=P#<slug>#STTASK#<pubid>`, sorted by `entered_at`. GSI1 projects ALL (`dynamodb.tf:131`), so this needs
  no new GSI, and the prefix cannot collide with the `#ST#` claim keys. data-reviewer must confirm that.

**Why intervals rather than raw transition events:**
- A report sums intervals directly. It never has to pair up events across the range boundary.
- One interval item per transition is a single extra item in transactions that today hold 2-4 items.

**Backfill (H13):** none in v1. A new lookhere deployment (H1) has no history to backfill. For existing projects, a
later optional job could rebuild **approximate** intervals from the change log, marked `source=backfill_approx`. It
could not recover blocked/deferred periods before 2026-07-24, repeated cycles, actors, or import changes.

## 5. Client cascade (decision: first-class Client entity; store overrides, compute effective)

**Client is an entity**, `clients(public_id, name, currency, portal_settings, archived_at)`, for three reasons:
- rates need a stable key;
- client users must be linked to it;
- free text breaks on renames and typos.

Projects use clients through an **attachment**, `project_clients(project_id, client_id)`.

`client_id` is nullable on project, epic and task. **Null means inherit.** The effective client is
`task.client_id ?? epic.client_id ?? project.client_id`. It is **computed on read, never stored**: denormalising it
would turn one project PATCH into N task rewrites, past the 100-item limit of `TransactWriteItems`.

**Cost of computing on read:**
- **Postgres:** the list path already loads the project and `joinedload(Task.epic)` (`postgres.py:571-600`), so this
  costs no extra query.
- **DynamoDB:** `_filtered_sorted_tasks` already reads the project item (`dynamo.py:739`). It needs one more
  `begins_with(EPIC#)` Query per request to build an `{epic_key: client_id}` map.

**Integrity:**
- **Postgres:** a composite FK `(project_id, client_id) → project_clients ON DELETE RESTRICT`, which rejects clients
  that are not attached.
- **DynamoDB:** the task/epic write adds a `ConditionCheck attribute_exists(P#<slug>/PCLIENT#<id>)` to its
  transaction.
- **Detach:** refused while anything still references the client. The DynamoDB version has a race, which
  reliability-reviewer must sign off on (H).
- **Deletion:** clients are archived, never hard-deleted.

**API:**
- `client_id` (writable) and `effective_client_id` (dump-only) on `Project/Epic/Task In|Patch|Out` and `TaskListOut`.
  That adds about 100 bytes per row; the 6 MB headroom drops from about 2,100 to about 2,030 rows (H, arithmetic).
- `GET /tasks?client=<id>` filters on the **effective** client, before pagination, on both backends:
  - Postgres uses a `COALESCE` over an outer join, so `X-Total-Count` stays consistent;
  - DynamoDB filters in memory with the epic map.
- Import and export carry `client_id` at all three levels.
- The unchanged-row checks (`services.py:580`, `dynamo.py:3096`) must compare it.
- Import only *references* attached clients. An unknown id goes to `failed[]` and never creates a client.
- `copy_backend` copies clients and attachments first.

**Change feed:** snapshots carry the **override only**. With the L5 fix, a project PATCH writes a `project` change, and
the UI computes the effective client from its own cache. Otherwise one project PATCH would make every cached task
snapshot stale.

**Existence oracle:** setting an unattached client returns 422 with an identical body whether or not the client exists.
Only managers/admins can list all clients; writers use `GET /projects/{slug}/clients`.

## 6. Roles, tenancy and client confinement (HUMAN DECISIONS H1-H3, H12)

### 6.1 Tenancy (H1): recommend a SEPARATE deployment of the same codebase
There is no org concept today, and a global `spec-admin` bypasses every membership check (`helpers.py:403`). If lookhere
ran as "more projects" on the AI-ops server, every AI-ops admin and admin agent could read client money.

**Recommendation:** run the same code in a second Terraform environment, with its own Cognito pool, DynamoDB table,
domain and budget. Blast radius is the smallest available, and no code needs to know about tenants. "Global" in this
document then means "within the lookhere deployment".

- **Alternative:** an org layer that scopes admin per org. Rejected for v1 because it touches every authz path.
- **Cost:** a second serverless stack. On-demand billing, near-zero at studio scale (H); aws-cost-optimizer should
  confirm.

### 6.2 Role model (H2): recommend a hybrid
- **Staff and managers** are humans in `spec-writers`, plus new per-project membership roles:
  - `staff` = read + write + own-time;
  - `manager` = staff + manage clients/epics + `billing`.
- **`billing` is a new permission.** Only `manager` and global admin have it, and it gates rates, money, and other
  people's time.
- **Clients:**
  - Clients belong to a new Cognito group, `spec-clients`, which applies a **fail-closed route allow-list**: every route
    not on the list returns 404, even if a membership is misconfigured.
  - `client_members(principal_sub → client_id)` links a client user to the Client entity.
  - Clients get NO project memberships. Their visibility comes from `project_clients`: a client user of X can see
    project P only if X is attached to P.
  - Within P they see only tasks whose **effective client = X**, and epics whose effective client = X. Their tasks
    under a non-X epic appear ungrouped.
  - A task overridden to client B inside A's project therefore disappears for A and appears for B.
- **Agents** are unchanged (`spec-writers` and memberships). They never get timers (§7) and are never shown to clients
  by identity (H8).
- **Rejected alternatives:**
  - (A) Cognito groups only: groups cannot express task-level overrides.
  - (B) memberships only: memberships cannot confine a user below the project level.

### 6.3 Read paths that must be client-scoped or denied
- **Scoped** by one storage-layer predicate inside each adapter's query, before pagination, never as a blueprint
  post-filter (a post-filter would leak through `X-Total-Count`/`X-Has-More`):
  - task list (incl. `?q=`), task detail, task notes, relations (the other end of each edge too), epics list/detail/notes;
  - new endpoints: the time, report and portal feed.
- **Denied with 404 for `spec-clients`:**
  - `/events`, `/notes` feed, `/changes`, `/changes/head`, `/projects/heads`, `/export`;
  - `/chain-runs`, `/decisions`, agents, reservations, counters, locks, jira-config.

  Clients get a dedicated, redacted portal feed instead.
- **Redaction:** an **allow-list** serializer, `ClientTaskOut`/`ClientEpicOut`. A deny-list fails open whenever someone
  adds a field. These fields are never shown to clients:
  - owner, lease, commits, `proof_cmd`, jira, internal notes;
  - per-person time, rates.
- **Notes** get `visibility` (`internal` default | `client`). Client-authored notes are always `client`, with the author
  taken from the token (L8).
- **Oracle test:** an out-of-scope id must return a response byte-identical to a random id's.

### 6.4 Onboarding
Reuse the invite-only passkey/OTP flow, `HUMANAUTH`:
- **Invites gain** `role` (`staff|manager|client`), `project_slugs` (capped) and `client_id`. These are applied at
  approval or at a PostConfirmation hook, keyed on `sub`. Agent enrollment already binds project + role
  (`app/blueprints/enroll.py:445-451`), so that is the pattern.
- **Managers** may invite only staff, plus clients for clients they manage.
- **PII:** fix the email-hash issues from `INVITES_EMAIL_PII_DEEPDIVE.md` (pepper the hash, drop `used_email_hash`)
  **before** external client contacts are invited.

### 6.5 Permission matrix (recommended)
| Action | staff | manager | client | agent |
|---|---|---|---|---|
| view board | member projects | managed projects | own effective-client tasks, redacted | member projects |
| move task | yes | yes | no | yes (API) |
| start/stop own timer | yes | yes | no | no |
| edit others' time | no | yes (audited) | no | no |
| view hours | own | all | own aggregates if enabled (H3) | no |
| view or edit rates | no | yes (audited) | no | no |
| view money | no | yes | own totals if enabled (H3) | no |
| comment | internal + client | internal + client | client-visible only | internal |
| approve | no | yes | own tasks (H11) | no |
| invite | no | staff + own clients | no | no |

### 6.6 Client view (H12)
Recommendation: the same SPA, with a separate `/portal` route tree and layout that call only portal endpoints. The bundle
is public anyway, and the server enforces everything. A separate bundle can come later if hiding the internal API map
matters.

## 7. Time tracking (HUMAN DECISIONS H9, H10)

### 7.1 Model
**Postgres:** `time_entries`:

| Column / constraint | Detail |
|---|---|
| `public_id` | |
| `project_id` | FK CASCADE |
| `task_id` | FK SET NULL |
| `task_public_id` | kept for reports |
| `principal_sub`, `principal_label` | |
| `started_at`, `ended_at` | `timestamptz`; `ended_at` is null while the timer runs |
| `source` | `manual\|auto\|edit\|cap` |
| `note` | |
| `version` | |
| `created_at`, `updated_at` | |
| CHECK | `ended_at >= started_at` |
| Indexes | `(task_id, started_at)`, `(project_id, task_public_id, started_at)`, `(principal_sub, started_at)`, `(project_id, started_at)` (as built in TIME-2) |
| `invoiced_at` | set = locked (Q2); only a finished entry; added in TIME-2 |

Use `timestamptz`, following `models.py:572-577`. Task columns are naive, a known wart (`postgres.py:917-924`).

**DynamoDB:**
- **Entry:** `PK=P#<slug>, SK=TE#<entry_id>`, outside `TASK#`, so neither the list-read cost nor
  `delete_task`'s sweep (`dynamo.py:931-969`) touches it. **As built in TIME-2** the SK is the immutable entry id,
  not `TE#<started_at>#<uid>`: `started_at` is editable, and an id lookup (stop, PATCH, DELETE) needs no index.
- **By date:** GSI4 with `GSI4PK=P#<slug>#FEED#TE` (its own feed partition), sorted by start time.
- **By user:** GSI2 with `GSI2PK=P#<slug>#TUSER#<sub>`.
- **By task:** GSI1 with `GSI1PK=P#<slug>#TTASK#<pubid>`.
- All three GSIs (GSI1, GSI2, GSI4) project ALL, so no infra change is needed.

### 7.2 At most one running timer (H9)
Recommendation: **one running timer per person across the whole deployment.** A designer cannot bill two tasks at once.

- **Postgres:** a partial unique index, `uq_one_running_timer(principal_sub) WHERE ended_at IS NULL`, the same pattern as
  `uq_one_active_lease` (`models.py:461-466`).
- **DynamoDB:**
  - **Sentinel:** `PK=PRINCIPAL#<sub>, SK=TIMER` in the existing per-principal partition (the one project folders
    use; TIME-2 chose it over a new `U#<sub>`), holding the entry id, slug, project `public_id` and task.
  - **Start transaction:** put the sentinel with `attribute_not_exists(PK)`, put the entry, update the per-task running
    index, and put the idempotency item.
  - **Per-task running index:** `P#<slug>/TRUN#<task_pubid>`, a map of principal to entry, plus a counter `rv` used as
    the condition. A status change uses it to find every running timer on a task inside one transaction.
  - `delete_project` and `delete_task` must also stop the running timers and delete their sentinels.
- **Rejected alternative:** per project. The partition fits more naturally, but it allows double-billing across
  projects.

**Starting when a timer is already running:**
- On the same task: 200 with the existing entry.
- On another task: 409 `timer_running`, with the running entry in the body.
- With `{"switch": true}`: atomically stop the old entry and start the new one. The stop is conditioned on the
  sentinel's `entry_id`, and the old entry's update on `attribute_not_exists(ended_at)`. Automatic starts always switch.

### 7.3 Idempotency and clock
- **Idempotency:** reuse `Idempotency-Key` (`app/idempotency.py`), with **the endpoint label scoped by principal**, as
  locks do (`app/storage/locks.py:81-96`). The idempotency item goes **inside** the transaction; do not repeat L2. Stop
  is naturally idempotent by entry id: a repeated stop returns the same 200 and can never stop the next timer.
- **Clock:** server time only (`utcnow`/`_now`). `ended_at = max(now, started_at)`. Manual edits reject `ended_at <
  started_at` and any future time beyond a small tolerance (422).
- **Forgotten timers:** `TIMER_MAX_HOURS` (default 12).
  - The next start closes a stale entry at `started_at + cap`, with `source=cap`.
  - Reports apply the same cap on read.
  - Add a `reap-timers` CLI command, modelled on `reap-locks` (`app/__init__.py:515-545`).
- **Identity:** `current_identity()` (`helpers.py:347-356`), keyed on `sub`. Fail closed with 401 when auth is on and no
  identity is present. A body-supplied principal is accepted only when auth is off.

### 7.4 Auto start/stop (H10): server-side, atomic with the status change
**This must be server-side.** A client-side approach is two writes, so a crash or retry between them leaves a timer
running on a Done task, or no timer at all. The timer items join the status transaction from §4:
- one interval item, plus
- the `TRUN` update, plus
- for each running timer on the task, a sentinel delete and an entry close (capped at about 10 runners per task),

for at most ~26 items, under the 100-item limit (H; the existing transactions hold 2-4 items).

Do **not** keep running timers on the task item itself: DynamoDB `update_task` puts the whole item from a fresh read
(`dynamo.py:897-901`), and a full-item put is exactly how such a map gets silently dropped.

**Default rules, configurable per project, a `timer_rules` setting on the project:**
- **Start:** a *verified human* principal moves a task into `in_progress`. That starts the mover's timer (switching).
- **Stop:** the task leaves `in_progress`, for any reason and by any actor (an agent `complete`, supersede, release,
  import, delete). Every running timer on it stops.
- Agents never start timers. Their `owner` is an unverified slug.
- **Open question:** how a principal is judged human. Recommendation: not in `spec-clients`, and not an enrolled agent
  user. That needs an explicit marker on agent users, for example a Cognito group `spec-agents` (H).

## 8. Rates, money and reports (HUMAN DECISIONS H3, H6, H7, H8)

### 8.1 Rates
`rates(public_id, scope_type client|project|epic|task, scope_id, rate_kind, amount_minor_per_hour BIGINT, currency
CHAR(3), effective_from timestamptz, created_by_sub, created_at)`. Rows are append-only: a change inserts a new row,
which keeps the history and makes the change auditable.
**As built in BILLING-2 (2026-11-20):** `scope_id` is the `public_id` of the client, project, epic or task. Each
row has exactly one audit entry (entity id = the rate's `public_id`, action `create`). Ties on `effective_from` go to
the newest `(created_at, public_id)`. The currency check is validation at write time only, so pricing re-checks it.
See `app/storage/rates.py`, the "rates (BILLING-2)" block in `app/storage/base.py`, and the DECISIONS.md entry of
2026-11-20.

- **`rate_kind`:**
  - `tracked`: human timers.
  - `status:<status>`: time-in-status billing. Default absent, which means 0, so nothing is billed by status unless a
    manager sets it.
  - `agent`: agent run time from telemetry; default absent.
- **Resolution:** the most specific scope wins (task → epic → project → client), using the newest `effective_from` ≤
  the time being priced.
  - Time entries are priced at their start time; the 12 h cap keeps this accurate.
  - Status intervals are split at rate boundaries. Rate changes are rare, so this costs O(intervals × changes).
- **Effective-dated, not retroactive:** a retroactive change would silently rewrite invoices already sent. Correcting a
  wrong past rate is an explicit back-dated row, which the audit log records.
- **Currency:** one currency per client, held on the Client. Rates must match their client's currency, otherwise 422.
  Amounts are never summed across currencies; totals are returned per currency.
- **Rounding:**
  - Exact sums: seconds × minor units / 3600, as `Decimal`/fraction.
  - Round half-even **once per output row**.
  - Grand totals come from the exact sum, not from adding up rounded rows; this is documented in the response.
  - Never floats.
- **Access:** reading and writing rates needs `billing` (manager or global admin). Every change writes an `audit_log` row
  (`actor_sub` from the token, before, after, timestamp) in the same transaction (§10); caller rules are in the `app/storage/base.py` "audit log (ACCESS-2)" contract block.

### 8.2 Reports
**Aggregation happens server-side.**
- Raw entries for a project of agent-bus size are about 1.2 MB and grow without bound (H, estimate). A per-task
  aggregate is about 160 KB, and a per-client/project/epic aggregate is under 10 KB.
- Client-side aggregation would mean many paged requests and rounding in browser JavaScript, which breaks the
  one-rounding-rule requirement.

**Parity:** the adapters return identical `(task, principal, kind/status, seconds)` tuples from bounded range reads:
- `TE#` and `STINT#` under `P#<slug>`, plus the task items for open intervals and effective clients;
- Postgres: `GROUP BY` queries, clipping with `LEAST`/`GREATEST`.

Rate resolution, money and rounding then run **once, in shared service code** (`app/services/billing.py` or similar),
so the backends cannot round differently.

**Cross-project reports:**
- the caller's projects come from GSI6 (membership) or, for managers, the project list;
- then two Queries per project, run through a small thread pool; **as built in BILLING-4 (2026-11-20)** a project's
  `report_tuples` makes more than two reads (epics, one GSI1 Query per task status, entries, intervals, plus a
  consistent re-read of missing tasks), see `app/storage/report.py`; one shared `report.Budget` bounds the whole
  request, and a boto3 resource must not be shared across the threads;
- **never a Scan.**

**Endpoint sketch:**

```
GET /api/v1/projects/{slug}/reports    and    GET /api/v1/reports   (cross-project)
  from, to          ISO dates, required, span ≤ 366 days
  group_by          client|project|epic|task|principal   (principal needs billing)
  include           tracked,status,agent
  format            json|csv
→ 200 {range, currency_totals:[{currency, amount_minor, seconds}],
       rows:[{group_key, label, tracked_seconds, status_seconds:{<s>:n},
              agent_seconds, amount_minor, currency}],
       rounding:"half_even_per_row", truncated:false}
  422 range too wide / > 10k rows / > 200k source items   (never a silently truncated CSV)
  404 for clients/out-of-scope (oracle-safe);  403 never leaks existence
```

**As built in BILLING-4 (2026-11-20):** the source-item bound is `report.MAX_SOURCE_ITEMS = 20_000`, not 200k (200k is
unreachable on the 512 MB Lambda, ~45 s of parse). It counts epics, tasks, entries and overlapping intervals, and
every report reads all of a project's tasks. The storage method raises `ReportTooLarge` (422, `code`
`report_too_large`) and never a partial list; the route must put `code` on the wire. Only `tracked` and `status` exist
as `include` kinds so far. See `app/storage/report.py`.

- **Who sees what:**
  - `billing` callers see everything.
  - Staff see only their own `tracked_seconds`, with no money (the `principal` filter is forced to themselves).
  - Clients use a portal variant: effective-client = theirs, aggregates only, money only if enabled (H3).
- **No streaming:** the HTTP API buffers responses, hence the row caps.
- **Raw entries:** `GET /time-entries` uses the existing `list_page_response` (`app/helpers.py:505-565`), so it gets
  `Link`/`X-Has-More`.
- **Measure after launch:**
  - report route `Duration` p95;
  - `ConsumedCapacity` with `ReturnConsumedCapacity=TOTAL`;
  - entry and interval counts per project at 90 days;
  - response bytes per `group_by`.

  Add a materialised summary only if p95 exceeds about 2 s.
- **Estimated cost:** about 150 RCU per 90-day project report, fractions of a cent (H). *(As built in BILLING-4
  (2026-11-20): not measured, and low. Every report reads all of the project's task items and a consistent range of
  intervals, so cost scales with task count and the 20k source-item bound, not only the date range.)*

## 9. Telemetry contract requirements (for the orchestrator to negotiate; NOT a contract)

**What exists today:**
- `ChainRun`/`ChainStep` (`models.py:674-719`, `app/blueprints/chains.py`):
  - one row per *mandated-chain execution* of a task;
  - `started_by` is free text;
  - steps carry no timestamps, tokens or cost.
- `kind=model` notes: free text inside note bodies, with an unverified author.

Neither can back billing.

**Recommendation:** telemetry should **extend, not overload** these.
- Add a new `agent_run` record that can optionally reference a `chain_run_id` and a `chain_step` name. A chain step can
  then show the real duration and cost of the agent run that performed it.
- Do not add counters to `ChainRun`. Its cardinality (one per chain execution) does not match telemetry's (one per agent
  session).

**The time model and reports NEED the following. These are the requirements to hand over:**

1. **Run identity.** A producer-generated `run_id` (UUID), globally unique. It is the natural idempotency key. Every
   post about a run upserts the same record.
2. **Task linkage.** The full task `public_id` (8-character prefixes do not resolve) and the project slug. A run with no
   task is allowed but is never billable. The **effective client is NEVER sent by telemetry**; the server derives it at
   report time from the task cascade, so a later client override re-attributes the run correctly.
3. **Agent identity.** Derived server-side from the verified token `sub`, never from a body field. The run record stores
   `agent_sub` plus a display label.
4. **Durations as SET, never ADD.** Each post carries cumulative totals for the run so far (`active_seconds`,
   `tokens_in`, `tokens_out`, `cost`), plus a monotonically increasing `seq`.
   - The server keeps the post with the highest `seq` (a conditional write on `seq < :new`), so retried or reordered
     posts can never double-count.
   - Delta or increment semantics are **not acceptable**.
5. **Time bounds.** `started_at`/`ended_at` are reported by the agent, so they are untrusted. The server clamps:
   - `ended_at ≤ receive time + small skew`;
   - `active_seconds ≤ ended_at − started_at`;
   - `active_seconds ≤ RUN_MAX_HOURS`.

   Billing uses `active_seconds` (time actually working), not wall-clock time.
6. **Final state.** A terminal post (`status=finished|failed|aborted`) freezes the run, and later posts return 409. Runs
   never finished are closed by a reaper after a TTL, with `source=reaped`.
7. **Model cost.** Send `model` (exact id) and token counts. The server prices them from an effective-dated price table
   (the same mechanism as rates). If the producer also sends `cost_minor` + `currency`, it is stored but does not
   drive billing unless the manager opts in (open question O-T3).
8. **Status transitions are NOT ingested from telemetry.** A status changes only through the task API (claim, complete,
   …), which writes the §4 interval atomically. Telemetry may *reference* a transition, but it is never a second source.
9. **Heartbeats are not stored per beat.** At most one write per run per minute (coalesced into
   `last_seen_at`/cumulative fields with an `UpdateItem`), or none at all; sending only start, periodic summary and end
   is preferred. The aim is about 3 writes per run, not 120.
10. **Auth.**
    - Writes require an agent principal, identified by an explicit marker (e.g. Cognito group `spec-agents`, H) plus
      project `write`.
    - Clients (`spec-clients`) and staff humans can never write telemetry.
    - Reads of run detail need project read for staff. Agent cost and tokens need `billing`. Clients never see run
      detail.
11. **Volume, cost and retention.**
    - The run summary is a billing record: no TTL, about 1 KB.
    - Any raw event stream the producer wants kept stays OUT of the reporting path. It gets a TTL of at most 90 days,
      and it must not live under `TASK#` (list-read cost, §2).
    - Reports read summaries only, so the 6 MB cap is never at risk.
    - DynamoDB write cost: about 3 writes per run (H), negligible.
12. **Batch limits.** If batching is offered: at most 25 runs per post (`BatchWrite`/transaction sizing), and a body
    well under 1 MB. Each run is idempotent independently, and the response reports per-run outcomes.

**Open questions for the negotiation:**
- O-T1: is `active_seconds` measurable by the producer, or only wall-clock time?
- O-T2: one run per task claim, or many sessions per claim?
- O-T3: which is authoritative for money, server-priced tokens or producer-reported cost?
- O-T4: does the producer need a read-back endpoint (its own runs) for reconciliation?
- O-T5: should runs link to `chain_run`/`chain_step` from day one?

**How agent work appears (H8, recommendation):**
- **Board:** an agent-owned task shows an "agent" chip with its lease. It is not shown on the client portal by identity.
- **Time:** agent time comes from telemetry runs, not from the lease lifecycle (owner is an unverified slug, a lease
  outlives work, and a reclaim restarts it) and not from timers.
- **Reports:**
  - a separate `agent_seconds` column and a separate `agent` rate kind, default 0, so it is reported but not billed;
  - model cost is reported internally, and passthrough is off by default.
  - Clients see one aggregated "Studio automation" line only if the manager enables it, and never the agent's
    identity, tokens or model.

## 10. Data model summary (both backends)

| Entity | Postgres | DynamoDB (`PK` / `SK` / GSI) |
|---|---|---|
| Client | `clients` | `CLIENT#<id>` / `META`; GSI5 `GSI5PK=CLIENTS` (no collision with `PROJECTS`, `keys.py:241`) |
| Project↔client | `project_clients` PK(project_id, client_id) | `P#<slug>` / `PCLIENT#<id>`, storing the project `public_id`; reverse GSI5 `GSI5PK=CLIENT#<id>#PROJECTS`, `GSI5SK=<slug>` (CLIENT-1) |
| Client user | `client_members(principal_sub UNIQUE, client_id)` | `CLIENT#<id>` / `CMEMBER#<sub>` + `PRINCIPAL#<sub>` / `CLIENTOF` (reverse lookup; use the existing per-principal partition, not a new `U#`) |
| client_id override | nullable columns on projects/epics/tasks + composite FK | attribute on META / `EPIC#` / `TASK#` items |
| Status interval | `status_intervals` | `P#<slug>` / `STINT#<left_at>#<task>#<uid>`; GSI1 `P#<slug>#STTASK#<task>` |
| Task status clock | `tasks.status_entered_at`, `tasks.status_seconds` | same attributes on the task item |
| Time entry | `time_entries` | `P#<slug>` / `TE#<entry_id>`; GSI2 `#TUSER#`, GSI1 `#TTASK#`, GSI4 `#FEED#TE` (TIME-2) |
| Running timer | partial unique index | `PRINCIPAL#<sub>` / `TIMER` + `P#<slug>` / `TRUN#<task>` (TIME-2) |
| Rate | `rates` (append-only) | `P#<slug>` / `RATE#<scope>#<scope_id>#<kind>#<effective_from>#<created_at>#<rate_id>` (as built in BILLING-2: the last two segments keep a same-instant correction from overwriting the row it corrects); client-scope rates under `CLIENT#<id>` / `RATE#…` |
| Audit | `audit_log` | `P#<slug>` / `AUDIT#<entity_type>#<entity_id>#<at>#<uid>` (or `CLIENT#<id>` for client-scope) (ACCESS-2: keyed by entity so an entity's history is one begins_with read) |
| Agent run (telemetry) | `agent_runs` | `P#<slug>` / `RUN#<started_at>#<run_id>` + idempotent upsert by run_id |
| Membership roles | extend the role enum: `staff`, `manager` | same attribute |
| Note visibility | `task_notes.visibility` | attribute on the note item |

**Migration numbers** are reserved through spec-keeper (`POST /reservations`, namespace `migration`) and are never
chosen by hand. Every storage task is implemented on BOTH adapters in the same task, with parity tests on Postgres and
DynamoDB Local.

**Deploy order:**
1. Backend first: the L1-L7 fixes, then the schema migrations, then the endpoints.
2. The UI, which treats unknown fields as optional.
3. The lookhere environment (H1), stood up by `aws-infra` and deployed by `deploy-coordinator`.

New attributes are additive and nullable, so old clients and agents are unaffected. The one breaking change to watch is
H4's reopen guard (§11).

## 11. Decisions the human must confirm (blocked tasks name these)

| # | Decision | Recommendation |
|---|---|---|
| **H1** | Tenancy | **Separate deployment** of the same code (own Cognito pool, table and domain). Not "more projects" on the AI-ops server, where a global spec-admin sees client money. |
| **H2** | Role model | **Hybrid:** membership roles `staff`/`manager`, a new `billing` permission, a `spec-clients` Cognito group with a fail-closed route allow-list, and `client_members` linking a client user to a Client entity. Client visibility comes from the effective client. |
| **H3** | What clients see of time and money | **Nothing by default.** A per-client manager toggle enables `hours` or `hours + amounts`, as aggregates per task/epic only. Clients never see rates, per-person time or agent detail. |
| **H4** | Dropping a card on Done | Call **`POST /complete`** with no commit fields (they are optional), so the event, lease clear, terminal guard and Jira sync all happen; the UI shows "Done by <user>". Never PATCH status from the board. **Reopening** a terminal task needs `reopen: true`, otherwise 409 `reopen_required`. This is a behaviour change for agents that reopen through `/status`. |
| **H5** | A human moving a task an agent holds a live lease on | Show a confirmation ("Held by X until T — take over?"), then `release` with If-Match, then move. Humans do not become `owner` in v1; `owner` stays an agent concept. A human "assignee" is open question Q1. |
| **H6** | Money rules | Integer minor units; one ISO currency per client; round half-even once per output row, with totals from exact sums; **effective-dated** rates, not retroactive; rates visible and editable by managers only, and audited. |
| **H7** | Rate cascade and kinds | client → project → epic → task, most specific wins. Kinds: `tracked`, `status:<s>` (off by default), `agent` (off by default). No per-person or per-role rates in v1. |
| **H8** | Agent work | Time comes from telemetry runs, not leases or timers. Report it in its own column with its own `agent` rate (default 0). Model-cost passthrough is off. Clients see only an optional "Studio automation" line, never the agent's identity. |
| **H9** | Running-timer scope | **One running timer per person across the deployment** (prevents double billing). The alternative is one per project. |
| **H10** | Auto start/stop | Server-side and atomic. Defaults, configurable per project: a human moving a task into In progress starts their timer (switching from any other); leaving In progress stops every timer on the task; agents never start timers; 12 h cap. |
| **H11** | Client approve and comment | v1 = client-visible notes plus an approve / request-changes action recorded as an event. **No new status.** A "Client review" column (a new status) is deferred, because it changes the status machine for agents as well. |
| **H12** | Client UI | The same SPA, with a separate `/portal` route tree and layout. |
| **H13** | Status-time backfill | None in v1. An approximate change-log backfill for old projects is optional and comes later. |

**Open questions (no default assumed):**
- **Q1:** do designers need "assigned to me" (a verified `assignee_sub` separate from the agent `owner`)? Likely yes for
  a studio. If so, it becomes its own CLIENT-adjacent task.
- **Q2:** should time entries lock once invoiced? Invoicing itself is out of scope here.
- **Q3:** board column order. Reusing the epic board's order (Todo → In progress → Blocked → Deferred → Done, with
  Closed behind a toggle) keeps the two boards consistent. Does the studio want Blocked and Deferred off the main
  flow?

## 12. UI sketch

- **Routes:**
  - `/boards`: the project picker (cards from `GET /projects`; it does not touch `ProjectsPage.tsx`).
  - `/boards/:slug`: the board for one project. URL params: `?epic=`, `?task=` (opens the reused `TaskDetailModal`),
    `?q=`, `?client=`.
  - `/reports`: date range, group-by, CSV download.
  - `/portal/...`: the client view (H12).
- **Nav:** a "Boards" entry in `ui/src/components/AppLayout.tsx`, plus "Reports" for `billing` callers.
- **Shared pieces:** extract `StatusBoard`/`StatusTaskCard` from `ProjectDetailPage.tsx` into
  `ui/src/components/StatusBoard.tsx` and reuse the pure bucketing in `epicBoard.ts`. The epic board stays where it is.
- **Moves:**
  - Native HTML5 drag-and-drop, styled with CSS classes. It needs no dependency and stays clean under CSP and the
    no-`style=` rule.
  - Every card also has a "Move to…" menu, which is the keyboard and touch path, since HTML5 DnD has no touch support.
  - The UI updates optimistically and rolls back on 412, 409 or 403. On 412 it reloads the card and says "Changed
    elsewhere — reloaded".
  - `If-Match: "v<version>"` comes from the body's `version`.
  - A pure planner, `ui/src/lib/boardMoves.ts`, maps (from, to, lease state) to the API call sequence, per §2 and H4/H5.
- **Gating:**
  - `isWriterUser` in `ui/src/auth/session.ts` is cosmetic only; the server enforces.
  - Readers see the board read-only, with no handles and a "Read-only" badge.
- **Timers:**
  - a start/stop button on each card and in the modal;
  - a global "running timer" pill in the layout (`GET /me/timer`);
  - "My time" lists own entries, with edit and delete.
- **Copy:** written for non-technical humans ("Move to Done" rather than "complete"). ui-reviewer owns it.

## 13. Risks, cost and rollback

- **Adapter monoliths:** almost every storage task edits `postgres.py` and/or `dynamo.py`, so storage work is mostly
  serial. The backlog makes the most of the parallel lanes (Postgres-only ∥ DynamoDB-only ∥ UI-pure ∥ blueprints/docs)
  and orders the rest with `blocks` relations.
- **project-folders** is in flight on the same storage files. Every storage task rebases after it merges.
- **Import is not transactional on DynamoDB** (batch_writer). An interval written alongside an import can be
  half-applied if the import fails partway. Write the import's intervals in the same batch, and document import as
  non-atomic, as it already is.
- **Transaction sizing:** the status transaction grows by `1 + 2·runners + 1` items. Cap runners per task at 10 and test
  the worst case.
- **H4's reopen guard** is the only breaking change to agents. Ship it with an `AGENTS_API.md` recipe change, and check
  whether spec-keeper's flow reopens tasks (grep its definition) before shipping.
- **Cost:** about one extra item write per status change, about 3 per timer start/stop, and about 3 per agent run. Report
  reads are bounded Queries. A second deployment (H1) adds a near-idle on-demand stack. All negligible at studio scale
  (H).
- **Rollback:** every schema change is additive and nullable, and new endpoints are new routes, so rolling back is
  redeploying the previous Lambda. Migrations need down-revisions. DynamoDB items left behind are ignored by old code
  (it filters by `type`). The L1-L4 fixes change behaviour only under races.

## 14. Backlog (filed via spec-keeper; keys and public_ids in AGENT_LOG.md)

**Epics:**
- `BOARDS-PRE` — latent fixes, no human decision
- `STATUSLOG` — no human decision
- `CLIENT` — no human decision
- `ACCESS` — roles, tenancy, onboarding
- `TIME`
- `BILLING`
- `BOARDUI`
- `PORTAL`
- `TELEM` — the telemetry seam, blocked on the contract

**Filing conventions.** `claim-next` ignores `blocks` relations; it only filters on status and lease. So:
- tasks that are ready right now are filed `todo`, tagged `ready`;
- tasks waiting only on other tasks are `blocked`, tagged `waits-dep`, and their `status_note` lists the blocking keys;
- tasks waiting on a human decision are `blocked`, tagged `needs-human-H<n>`.

Every task that needs no human decision is also tagged `no-human-decision`. Every dependency is also a `blocks`
relation.

**Dependency graph** (manifest refs; `A → B` means A blocks B; ★ = ready now).

Partition rule: tasks that write the same file run in sequence. There are four lanes:
- adapter lane: `postgres.py`/`dynamo.py`
- schema lane: `models.py`, migrations, `keys.py`, `dto.py`, `base.py`
- UI-pure lane
- decisions

```
Adapter lane   ★PRE-1 (pg only) ───────────┐
               ★PRE-2 (ddb only) → PRE-3 ──┴→ PRE-4 → PRE-5 → PRE-6 ─┐
Schema lane    ★SL-1 → CL-1                                          │
                 └──────────────┬─────────────────────────────────────┘
                                ▼
               SL-2 (SL-1 + PRE-6) ─→ SL-3 → SL-4 ─────────────┐
               CL-2 (CL-1 + SL-2) ─→ CL-3 (blueprint)            │
                                   ├→ CL-4 → CL-5 → CL-6          │
                                   │     ├→ CL-7 (scripts only)   │
                                   │     └→ CL-8 (UI) ←───────────┘ (+ PRE-5)
                                   └→ AC-1 (audit) → BL-1
UI-pure lane   ★BU-1  ★BU-2  ★BU-3            (disjoint new files)
Security       ★AC-2 (invite PII) → AC-7
Decisions      AC-0[H1,H2] → AC-3, AC-4, AC-8 ;  AC-4 + CL-5 → AC-5 → AC-6 → PT-1 ; AC-7 → AC-9
               TM-0[H9,H10] → TM-1 (+CL-1) → TM-2 (+PRE-2, SL-2) → TM-3 (+AC-3) → TM-4 ; TM-2 → TM-5
               TM-3 + BU-7 → TM-6 ;  SL-2 + TM-2 → BL-3
               BL-0[H3,H6,H7] → BL-1 → BL-2 (+AC-3) → BL-4 (+BL-3) → BL-5 (+BU-8) → BL-6
               BU-4[H4,H5] → BU-5 (+PRE-6) ; BU-4 + BU-1 → BU-6 ; BU-1,2,3,6 → BU-7 → BU-8 → BU-9 (+CL-5, AC-3)
               PT-0[H11,H12] → PT-1 → PT-3 → PT-4 ; PT-1 + BL-4 → PT-2
Telemetry      TL-0[contract] → TL-1 (+AC-3) → TL-2 ; TL-1 + BL-4 → BL-7
```

**First wave (fan out now, parallel-safe):**
- PRE-1, which touches only `postgres.py`;
- PRE-2, only `dynamo.py`;
- SL-1, schema files only, rebased after project-folders merges;
- BU-1, BU-2 and BU-3, each with disjoint UI files;
- AC-2, the invite PII fix.

**Second wave:**
- PRE-3, after PRE-2;
- CL-1, after SL-1.

Then the PRE chain to PRE-6 unlocks SL-2, which unlocks the CLIENT adapter work. SL-1 and CL-1 run in the schema lane
while the PRE chain runs.

Decisions are filed as their own `blocked` tasks: AC-0, TM-0, BL-0, BU-4, PT-0, plus TL-0 for the telemetry contract.
Once a human answers, spec-keeper completes the decision task and flips its dependants to `todo`.

**Filed task keys** (manifest ref → server key → full public_id; use full ids, since 8-char prefixes 404):

| ref | key | public_id | status at filing |
|---|---|---|---|
| PRE-1 | `BOARDS-PRE-1` | `96a535a3-a876-4bdc-9be1-b12b2c59c095` | todo |
| PRE-2 | `BOARDS-PRE-2` | `8799e02f-779b-442d-bbe4-66504e2f26dd` | todo |
| PRE-3 | `BOARDS-PRE-3` | `9f63515d-7192-45bc-bb4a-fe7266b5e461` | blocked |
| PRE-4 | `BOARDS-PRE-4` | `b0e6f921-c47f-4c8c-a5f7-a321f507502b` | blocked |
| PRE-5 | `BOARDS-PRE-5` | `b52ac76d-07ff-4ef5-9d25-1990c058f266` | blocked |
| PRE-6 | `BOARDS-PRE-6` | `c6216022-9ae9-43f2-a825-4392a1c1d028` | blocked |
| SL-1 | `STATUSLOG-1` | `9171ed05-aa6f-4294-884e-6d016f2c9151` | todo |
| SL-2 | `STATUSLOG-2` | `31546037-4d45-40bb-b1dc-c56e66ca10df` | blocked |
| SL-3 | `STATUSLOG-3` | `67e0b40d-2ccc-4b2b-ac6d-65476e5a623c` | blocked |
| SL-4 | `STATUSLOG-4` | `1adc53d9-e468-44df-95ac-396e35955777` | blocked |
| CL-1 | `CLIENT-1` | `95807377-26c8-490a-9cb4-9dcc93ab0acd` | blocked |
| CL-2 | `CLIENT-2` | `7f8f4db8-cb81-4559-aac8-2d871bb7ab98` | blocked |
| CL-3 | `CLIENT-3` | `4239bb3b-2d0c-4374-b137-d07216863077` | blocked |
| CL-4 | `CLIENT-4` | `8d6a8b35-dfc9-4e40-bbb2-7b9ba13d3d27` | blocked |
| CL-5 | `CLIENT-5` | `1ca77984-f548-461e-a872-ca4ef23c64f7` | blocked |
| CL-6 | `CLIENT-6` | `64bdbfc9-b094-4d26-b35a-fa20855df658` | blocked |
| CL-7 | `CLIENT-7` | `ee5956b9-d277-4080-a865-69f67cc2afaf` | blocked |
| CL-8 | `CLIENT-8` | `f699cc07-cbf5-405a-a2cf-4d4b2fd4fbb5` | blocked |
| AC-0 | `ACCESS-1` | `56f247f0-3407-411b-a951-1bf9d7ae751c` | blocked |
| AC-1 | `ACCESS-2` | `5bd891e2-b7c9-4839-99b3-604541c31059` | blocked |
| AC-2 | `ACCESS-3` | `a86e6ead-d756-4f06-b795-293d2dceb5c2` | todo |
| AC-3 | `ACCESS-4` | `7e6dad84-697c-497b-b76f-21a62503f3de` | blocked |
| AC-4 | `ACCESS-5` | `486d0dc1-afc0-4557-942f-21dd2cc3f6bb` | blocked |
| AC-5 | `ACCESS-6` | `0e1dd850-f6d0-4b9c-aadf-65181ef85b9f` | blocked |
| AC-6 | `ACCESS-7` | `79d91fd4-f6b6-4c63-a64c-e698784f8a6a` | blocked |
| AC-7 | `ACCESS-8` | `bc87961f-85ff-4e30-b5cd-9cbe5d667b48` | blocked |
| AC-8 | `ACCESS-9` | `1d43b930-7732-4e05-8449-162aa8ded1b7` | blocked |
| AC-9 | `ACCESS-10` | `04dafe32-8b32-4ab7-9b2f-e2044c24cb30` | blocked |
| TM-0 | `TIME-1` | `8112e6b2-b54e-4f55-9317-becd7a7f4646` | blocked |
| TM-1 | `TIME-2` | `8100583e-bff9-45e2-bc74-2d0ca9474cde` | blocked |
| TM-2 | `TIME-3` | `9e38084a-7b83-436b-8e12-18981076296e` | blocked |
| TM-3 | `TIME-4` | `32c5b0fb-cfcb-4fd6-a990-45bf08875255` | blocked |
| TM-4 | `TIME-5` | `b7ab11a7-1a29-48b5-a098-38e4da028a5d` | blocked |
| TM-5 | `TIME-6` | `8914f198-9b8b-48fe-90d1-16495bdd4cf0` | blocked |
| TM-6 | `TIME-7` | `e9ee7948-6c10-4169-bf03-6e883ade7404` | blocked |
| BL-0 | `BILLING-1` | `47213090-c0a3-47b9-a11c-d89689260c5e` | blocked |
| BL-1 | `BILLING-2` | `17cad3b9-fb94-40c0-9bac-8e307222272d` | blocked |
| BL-2 | `BILLING-3` | `448906d0-3c27-46db-bc2f-c49fc43d51a2` | blocked |
| BL-3 | `BILLING-4` | `60e5d3e7-30f2-439b-8d4c-5be8696f7735` | blocked |
| BL-4 | `BILLING-5` | `01cc80db-531e-4674-99c5-d713ffb3ef45` | blocked |
| BL-5 | `BILLING-6` | `f4b2a957-03a1-400e-bf24-d343fc51809e` | blocked |
| BL-6 | `BILLING-7` | `1760a780-230b-4236-be0f-075bd6ce7f44` | blocked |
| BL-7 | `BILLING-8` | `54b30535-3ac7-4392-acc5-6efc478675b9` | blocked |
| BU-1 | `BOARDUI-1` | `81ee1c4f-8330-459b-a156-8647d139d0da` | todo |
| BU-2 | `BOARDUI-2` | `90732966-5e05-466d-9056-8da5966b24ff` | todo |
| BU-3 | `BOARDUI-3` | `8c009890-32b3-4bee-8c51-b8e1cccdf47b` | todo |
| BU-4 | `BOARDUI-4` | `ee4cdbf7-3b96-4e49-9c40-b151c1fbe1bb` | blocked |
| BU-5 | `BOARDUI-5` | `d6611a1b-9315-4a41-8834-ca814ed2795b` | blocked |
| BU-6 | `BOARDUI-6` | `27e6aa7c-b108-42eb-bf46-3974858c60b5` | blocked |
| BU-7 | `BOARDUI-7` | `d5821fdd-71aa-46a6-8983-7af61d360eca` | blocked |
| BU-8 | `BOARDUI-8` | `ce3da687-7bef-45b9-926c-8a57a800ec4d` | blocked |
| BU-9 | `BOARDUI-9` | `c3e06650-1f04-4ebc-9013-6dcf8972fb6d` | blocked |
| PT-0 | `PORTAL-1` | `b8314715-3db5-49b9-8315-fa9f9448ef72` | blocked |
| PT-1 | `PORTAL-2` | `068ce08e-79e4-479c-9c81-deec8cd26763` | blocked |
| PT-2 | `PORTAL-3` | `c63761a0-deb1-4d9c-9b44-bd4a9fb95881` | blocked |
| PT-3 | `PORTAL-4` | `b457415a-2c6f-40eb-ab61-262862264bfa` | blocked |
| PT-4 | `PORTAL-5` | `b7dd07f1-879e-4e27-a42a-5908329f5359` | blocked |
| TL-0 | `TELEM-1` | `b8024dfd-ad51-4a60-b027-89292399f4e1` | blocked |
| TL-1 | `TELEM-2` | `98603ad7-ea73-4340-a357-e26f5b39bb06` | blocked |
| TL-2 | `TELEM-3` | `22b3d6ce-45a8-43d3-9b7d-79c56208d559` | blocked |
| TRACK | `BOARDUI-10` | `a09c8f81-0272-48e6-aeb9-4275fa50a5d9` | in_progress |

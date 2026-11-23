# copy_backend.py — Postgres ⇄ DynamoDB backlog copy/sync (SLS-10)

A one-off operator tool to move a project's backlog between the two Spec Server
storage backends so a repo can flip `STORAGE_BACKEND` without losing data. It is
**not** part of the app runtime.

## How it works

It instantiates **both** backends behind the same `app.storage.StorageBackend`
interface and copies entities through the neutral DTOs (`app/storage/dto.py`) —
so reading the backlog needs zero knowledge of either physical schema. Two things
the neutral interface can't express use a small backend-specific path:

- **Numbered resources** — counters are *set* to the source's high-water value
  (never lowered) so the destination's next `reserve_number` continues
  monotonically; reservation audit rows are inserted with their original values.
- **Relations & chain-runs** — enumerated per-backend (there is no
  `list_relations` / `list_chain_runs`), then written back through the neutral
  API (`add_relation` / `create_chain_run` + `upsert_chain_step`).

## Usage

```
python scripts/copy_backend.py --source {postgres|dynamodb} \
                               --dest   {postgres|dynamodb} \
                               (--project <slug> | --all) [--dry-run] [-v] \
                               [--id-map PATH [--id-map-overwrite]]
```

`--dry-run` reads the source only and prints per-entity counts of what *would*
be copied — it never touches the destination.

`--id-map PATH` (7fda45b6) writes a JSON map from source to destination ids. The
copy keeps audit history exactly as recorded, so audit snapshots still name the
source's ids, and this map is how you look them up. Its shape:

```json
{"format": "spec-server.copy-backend.id-map/1", "source": "postgres", "dest": "dynamodb",
 "complete": true, "incomplete_projects": [],
 "projects": {"<src id>": "<dest id>"}, "epics": {...}, "tasks": {...}, "rates": {...}}
```

- **Values.** A non-null value is the id of that entity's counterpart on the
  destination. It is there even when the entity is reported `failed` (an override
  that differs, a rate whose scope is dead), because that is the row a snapshot
  id translates to. `null` means it has no counterpart on the destination.
- **Keys.** Every source project, epic, task and rate the run read is a key. A task
  deleted mid-run is a key with `null`.
- **Rates** keep their `public_id`, so a rate maps to itself.
- **`complete`** is `true` only on the final write of a run that exits 0. The file
  is rewritten after each project and on the way out of an interrupted run (an
  error or Ctrl-C), both times with `complete: false`. So a run that dies still
  leaves what landed, including the ids of keyless tasks, which cannot be found
  again by key.
- **`incomplete_projects`** lists the source ids of projects whose copy aborted.
  Their epics, tasks and rates are filled in best-effort from the source. In such a
  project `null` means "not known to have landed": an entity an earlier run
  copied can be `null` there, so re-run to resolve it. After Ctrl-C, or when the
  fill itself fails (a warning says so), an id can be absent. An aborted `--all`
  client pass leaves `complete: false` too.
- **A failed lookup never aborts a copy.** If the map's own destination lookup fails
  (a throttle, say), that value is `null`, the `id_map` row of the report counts a
  failure, and the run exits 1.
- A keyless task is created again by a re-run, so each run's map names that run's
  copy. That is why an existing file at PATH is refused (exit 2) unless you pass
  `--id-map-overwrite`.
- **Ids only.** Every key and value is checked to be a canonical UUID before
  writing, so no amount, currency, name or title can reach the file. It is written
  atomically (temp file, fsync, rename) with mode `0600`.
- The path is checked before the copy starts, with a real temp-file probe of its
  directory. It is refused (exit 2) if it is a directory, its directory is missing
  or not writable, or with `--dry-run`, which creates no destination ids. A final
  write that fails makes the run exit 1 and leaves any earlier file untouched. The
  error names the path, the exception type and the errno name only.

### Examples

Postgres → DynamoDB (preview, then real), one project:

```bash
export SRC_DATABASE_URL=postgresql+psycopg://spec:spec@localhost:5432/specserver
export DEST_DYNAMODB_TABLE=spec-server
export DEST_DYNAMODB_ENDPOINT_URL=http://localhost:8000     # DynamoDB Local
export AWS_ACCESS_KEY_ID=local AWS_SECRET_ACCESS_KEY=local AWS_REGION=us-east-1
python scripts/copy_backend.py --source postgres --dest dynamodb --project spec-server --dry-run
python scripts/copy_backend.py --source postgres --dest dynamodb --project spec-server
```

DynamoDB → Postgres, all projects:

```bash
export SRC_DYNAMODB_TABLE=spec-server SRC_DYNAMODB_ENDPOINT_URL=http://localhost:8000
export DEST_DATABASE_URL=postgresql+psycopg://spec:spec@localhost:5432/specserver
python scripts/copy_backend.py --source dynamodb --dest postgres --all
```

## Environment

| Variable | Side | Notes |
|---|---|---|
| `SRC_DATABASE_URL` / `DEST_DATABASE_URL` | postgres | SQLAlchemy URL |
| `SRC_DYNAMODB_TABLE` / `DEST_DYNAMODB_TABLE` | dynamodb | default `spec-server` |
| `SRC_DYNAMODB_ENDPOINT_URL` / `DEST_DYNAMODB_ENDPOINT_URL` | dynamodb | set for DynamoDB Local; unset for real AWS |
| `SRC_AWS_REGION` / `DEST_AWS_REGION` | dynamodb | default `AWS_REGION` / `us-east-1` |
| `AWS_ACCESS_KEY_ID` / `AWS_SECRET_ACCESS_KEY` / `AWS_PROFILE` | dynamodb | ambient boto3 chain, shared by both dynamo sides |

## Guarantees & limits

- **Idempotent / re-runnable**: keyed entities (projects, epics, tasks, agents,
  reservations by value, commits by sha, counters by value) are skipped or
  max-merged if already present — never duplicated. Nothing is ever DELETEd from
  either side.
- **Not re-run safe** (no natural key → appended again on a second run):
  epic/task notes, events, decisions, and tasks that have no human key. Run once,
  or run into a fresh destination — including a re-run you launch because a prior
  run exited 1 (see below).
- **Sprints (SPRINT-15)**: milestones, sprints in their state, the project's
  `claim_prefers_active_sprint` / `sprint_policy` / `sprint_enforce_after`, and
  every keyed task's and epic's current sprint are copied (`project_settings`,
  `milestones`, `sprints`, `sprint_assignments` rows), through the destination's
  own JSON import, so its rules apply: an existing milestone or sprint is left as
  it is, an active sprint needs the destination's active slot free, and with a
  policy other than `off` an open task without a sprint lands in `backlog`. A
  keyless task's sprint cannot be matched (counted `failed`). Sprint membership
  **history** is not copied. Into a **DynamoDB** destination, run
  `scripts/reconcile_sprint_pointers.py --project <slug>` (dry run, then
  `--apply`) afterwards: it repairs a task or epic whose `SPITEM#` pointer is
  missing or stale, which would otherwise drop it out of `?sprint=`, progress and
  the sprint close sweep. Exit `0` = clean. The epic markers behind the sprint
  advisory need no reconcile after a copy into a NEW project: it is created
  fresh and flagged ready, and both imports write each task's marker with it.
  Into a project that already existed and is not flagged ready, run
  `scripts/reconcile_epic_markers.py --project <slug>` (dry run, then `--apply`).
- **Not perfectly preserved** (regenerated/dropped by the destination):
  `public_id` (new UUID), `version` (reset to 1), all timestamps (copy-time),
  `owner` / `lease_expires_at` (dropped — run against a quiesced source), internal
  DB integer ids, and the reservation→task linkage.
- **At most one side may be postgres** — the Postgres adapter uses one global
  Flask-SQLAlchemy session per process. A postgres→postgres copy is refused; use
  `pg_dump` / `pg_restore` for that.
- **Exit status, not the printed report, is the success/failure contract**: exit
  `0` means every project copied with no per-item failures — it does **not** mean
  everything copied, because the `skipped` column also counts keyless-task
  commits/notes/relations/chain_runs, which this tool cannot copy, will not copy
  on a re-run, and which are **not** in the exit sum. Exit `1` means
  something did not copy — either a per-item write failure (the `failed` column)
  or a whole project that aborted part-way (a DynamoDB throttle, a dropped
  Postgres connection, ...), leaving that project's destination **incomplete**.
  An aborted project is called out by an `aborted projects: 1 (demo) (copy
  abandoned part-way — destination is INCOMPLETE)` line, which names the slugs
  **on the line itself** (first 10, then `… and N more`) — deliberately not only
  in the warnings, which truncate at 50 and so can lose the abort entirely. The
  entities it never reached are simply absent from the table (not shown as zero
  rows) — so a caller that reads only the printed table, not the exit code, can
  mistake an incomplete destination for a clean small run. Under `--dry-run` the
  same abort exits `1` and says the *preview* is incomplete (the `would` counts
  under-report); nothing is written either way. One consequence worth knowing if
  you wrap this script: `--project <slug-not-on-the-source>` is an abort, so it
  now exits `1` with an empty table — it exited `0` before.

See the module docstring in `copy_backend.py` for the full preservation table.

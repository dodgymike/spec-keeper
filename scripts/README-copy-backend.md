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
                               (--project <slug> | --all) [--dry-run] [-v]
```

`--dry-run` reads the source only and prints per-entity counts of what *would*
be copied — it never touches the destination.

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
  the sprint close sweep. Exit `0` = clean.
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

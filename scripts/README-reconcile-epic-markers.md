# Epic marker reconcile runbook (a0611675, 0c2f2109)

`scripts/reconcile_epic_markers.py` backfills and repairs the DynamoDB epic task markers, and marks
each clean project as ready. DynamoDB only: Postgres answers the same question from an indexed
EXISTS pair, so it has nothing to reconcile.

## Why
The sprint policy asks "does this epic still have open work?" (`StorageBackend.epic_open_state`).
On DynamoDB the answer now comes from marker items in the project partition,
`EPTASK#<epic hash>#<o|c>#<task pubid>` (`o` = the task is open, `c` = terminal; the epic segment is
the SHA-256 hex of the epic key, so a key of any length fits), one per task that has an epic. The read
is one strongly consistent `Limit 1` query, whatever the project's size.
Every online task write (create, PATCH, `/status`, release, complete, supersede, delete, both
imports) moves its marker in the same transaction. The task item records the marker it owns in
`eptask_sk`.

Tasks written before this change have no marker. So the adapter trusts the markers only on a project
whose `META` item carries `eptask_ready`. A project created by the new code gets the flag at create.
Every older project has none until this script has run on it.

## What happens before it is run
Answers stay correct. A project without the flag is read the old way (a strongly consistent read of
the project's task subtree), now capped at 2 pages or 1 second. A small project finishes inside the
cap. A large one does not: the read raises `EpicStateUnknown` (a `BackendUnavailable`, so a retry-safe
503 to a strict caller). The sprint advisory then emits NO `sprint_missing` advisory for that epic
write and logs a WARNING, `sprint policy check skipped (epic open state unknown)`. The write itself
still returns 200/201. Nothing is wrong with the request.

## When to run
1. **Once, after the deploy that ships the markers**, and only once every Lambda instance runs the new
   code (wait at least the 15 s Lambda timeout after the update). An old instance can write a task
   without moving its marker, and the project would then be marked ready with a marker missing.
2. **After any rollback of the Lambda past this change, once the roll-forward is live.** The old code
   keeps no markers, but the `eptask_ready` flag stays set, so every ready project (including every
   project created since the deploy) trusts markers that drifted while the old code ran. The script
   re-checks ready projects too and repairs them. Do this before relying on the sprint policy again.
3. **Before a bulk re-import into a project that is not ready yet.** Until then every imported update
   of a legacy task with an epic is written as a transaction that also puts its marker, which costs
   about three times the writes of a plain update and can push a large import past the Lambda timeout.
4. **After any out-of-band write to a partition** (a hand repair, a partial restore, a script that
   writes items directly).
5. **Not needed after `scripts/copy_backend.py` into a new DynamoDB project.** The copy creates the
   project fresh through `create_project`, which sets `eptask_ready`, and both imports
   (`_import_join_new` for new tasks, the existing-task path for the rest) write each task's marker
   with it. A copy into a project that already existed keeps that project's flag; if it was not ready,
   it is answered the slow way until you run the script.

## What it finds and how each is repaired
It reads each project partition (`--project` is one strong `Query` on `P#<slug>`; the default is
every project, one strong `Scan` held in memory, so prefer `--project` on a large table) and
classifies whole items. The read pauses 0.2 s between pages so it does not crowd live traffic:

- **`unowned`**: a task whose `eptask_sk` is not the marker its epic and status need. Absent on every
  pre-change task; wrong after an old-code write. Repair: one transaction that sets (or removes, if
  the task has no epic) `eptask_sk`, puts the needed marker, and deletes the marker it named. No
  version bump and no change entry: the marker is an index, not part of the task.
- **`missing`**: a task names the right marker and that marker does not exist. Repair: put it.
- **`stale`**: a marker that no task names or needs (its task is gone, or names another marker).
  Repair: delete it, on a check that its task is still absent or names another marker. A marker with
  no `task_pubid` cannot be traced to a task: it is reported and left alone (`skipped_unattributed`),
  and its project is not marked ready. Inspect it by hand.

Each repair is conditioned on what the script read, and also checks the project's `META`: the same
project incarnation, with no project delete under way. A write that landed after the read makes the
repair fail closed (`skipped_changed`) instead of overwriting; re-run to pick it up.

After an `--apply` in which a project needed nothing, or every repair of it landed, the script sets
`eptask_ready` on its `META`, conditioned on the project incarnation it read. From then on the adapter
reads markers only. A project with any skipped repair is NOT marked; re-run.

## Modes and flags
- **Dry run is the default.** It only reads and prints the counts per shape, found and (on apply)
  repaired.
- **`--apply`** writes the repairs and marks clean projects ready.
- **`--project <slug>`** limits the run to one project (exit 2 if it does not exist).
- **`--max-writes N`** (default 5000) is a fuse: if the repairs exceed `N` the run exits 2 before the
  first write.
- **`--max-tx-per-s R`** (default 10) paces `--apply`: at most `R` repair transactions a second on the
  live partition (`0` = unpaced). A 1,500-task backfill takes about 2.5 minutes at the default.

## Safety
- **PITR is a precondition for `--apply`**: the script refuses (exit 2) unless point-in-time recovery
  is `ENABLED`, and also when it cannot ask. It is skipped only for a local DynamoDB endpoint.
- **A non-local `DYNAMODB_ENDPOINT_URL` is refused** (exit 2), so a leftover value cannot point
  `--apply` at production with the PITR check off.
- The summary line leads with `scanned=`; a run that scanned nothing exits 2, never "clean".
- Idempotent: a second `--apply` repairs nothing.

Config: `DYNAMODB_TABLE` (default `spec-server`), `AWS_REGION` (`eu-west-1` for prod),
`DYNAMODB_ENDPOINT_URL` (DynamoDB Local only). No credentials live in the script; boto3 resolves them.

## Exit codes

| Code | Meaning | Wrote anything? |
|------|---------|-----------------|
| `0`  | Dry run: nothing to repair and every project is marked ready. `--apply`: everything repaired and every project marked ready. | only on `--apply` |
| `1`  | Dry run found something to do, or `--apply` skipped a repair or left a project unmarked (re-run it). | on `--apply`, partly |
| `2`  | Refused, nothing written: unknown `--project`, PITR not verified, non-local endpoint, `--max-writes` exceeded, or nothing scanned. | no |
| `3`  | `--apply` failed part-way (only the error code is printed). Some repairs may have landed; re-run it. | possibly, partly |

## Procedure
Dry run first, read `scanned=` and the counts, then apply:
```
# one project first
DYNAMODB_TABLE=<table> AWS_REGION=eu-west-1 python scripts/reconcile_epic_markers.py --project <slug>
DYNAMODB_TABLE=<table> AWS_REGION=eu-west-1 python scripts/reconcile_epic_markers.py --project <slug> --apply

# then every project
DYNAMODB_TABLE=<table> AWS_REGION=eu-west-1 python scripts/reconcile_epic_markers.py
DYNAMODB_TABLE=<table> AWS_REGION=eu-west-1 python scripts/reconcile_epic_markers.py --apply
```
Re-run the dry run until it exits 0. That means nothing is left to repair and every project is marked
ready.

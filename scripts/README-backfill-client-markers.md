# Client marker backfill runbook (PORTAL-2)

`scripts/backfill_client_markers.py` sets the `client_changed_at` marker on every
project, epic and task that does not have one, on either storage backend.

## Background and the decision it implements
Migration q16 added a nullable `client_changed_at` marker to `projects`, `epics`
and `tasks` (DynamoDB: an attribute on the project `META`, `EPIC#` and `TASK#`
items). A client sees a task's status history and notes only from the moment the
task became theirs, and a task whose marker is unknown (NULL / absent) fails
closed: the client sees none. Rows that existed before q16 are all in that state.

**Human decision (2026-11-21): for data that already exists, the hand-over time is
the backfill time.** Clients see history and notes from the backfill onward. The
script takes ONE timestamp at the start of the run (UTC clock of the machine running
it) and uses it for every row.

## Modes
- **Default** — every project, epic and task WITHOUT a marker gets the run
  timestamp. The write is conditional, so a marker set concurrently by the live
  server is never overwritten (Postgres `WHERE client_changed_at IS NULL`;
  DynamoDB `attribute_exists(PK) AND attribute_not_exists(client_changed_at)`, a
  ConditionalCheckFailed counts as already-stamped). Idempotent: a second run
  changes nothing.
- **`--all`** — the roll-forward re-stamp after a rollback (see the q16/r17
  migration docstrings): EVERY marker is raised to the run timestamp, but never
  moved backwards (`IS NULL OR < ts`; DynamoDB `attribute_not_exists(m) OR m < :ts`
  on the stored ISO-8601 UTC string, which sorts lexically). This only hides MORE
  history. Do not use it outside a roll-forward.
- **Dry run is the default.** Without `--apply` it only reads and prints the
  per-project, per-level (projects / epics / tasks) counts that WOULD change.
  `--apply` writes and prints the counts actually changed.
- `--project <slug>` limits the run to one project (exit 2 if it does not exist).

Task `version` is not bumped (a marker is not a task edit), so no If-Match holder gets a
spurious 412.

## Config (same knobs as the app)
- `STORAGE_BACKEND` — `postgres` (default) or `dynamodb`.
- Postgres: `DATABASE_URL` (never printed). All SQL is parameterized.
- DynamoDB: `DYNAMODB_TABLE` (default `spec-server`), `AWS_REGION` (default
  `us-east-1`; `eu-west-1` for prod), `DYNAMODB_ENDPOINT_URL` (optional, DynamoDB
  Local). Projects are listed from GSI5 and each project partition is read with
  bounded `Query`s; there is no table Scan.

Exit codes: `0` done, `1` a write failed, `2` bad config or unknown `--project`.
Unlike the other backfill scripts, this one has no endpoint refusal; it does not
need one, but double-check `DYNAMODB_TABLE` / `DATABASE_URL` before `--apply`.

## When to run
1. **Once**, after the PORTAL-2 deploy is fully live (every Lambda / container on the
   new code, so no old writer can create new unmarked rows) and **before onboarding
   any client**.
2. **With `--all` on every roll-forward after a rollback** to an image older than q16
   (that image does not move markers when clients/epics/tasks change). Run it only
   once the new image is serving and at least the Lambda timeout has passed since
   the swap, so no old-image request is still in flight.

The run time is taken from the clock of the machine running the script. Run it
from an NTP-synced host: a clock behind the server's would stamp a hand-over time
earlier than the real one and show clients a little history from before it.

## Procedure
Dry run first, eyeball the counts, then apply:
```
# Postgres
STORAGE_BACKEND=postgres DATABASE_URL=<dsn> python scripts/backfill_client_markers.py
STORAGE_BACKEND=postgres DATABASE_URL=<dsn> python scripts/backfill_client_markers.py --apply

# DynamoDB (prod)
STORAGE_BACKEND=dynamodb DYNAMODB_TABLE=<table> AWS_REGION=eu-west-1 \
  python scripts/backfill_client_markers.py
STORAGE_BACKEND=dynamodb DYNAMODB_TABLE=<table> AWS_REGION=eu-west-1 \
  python scripts/backfill_client_markers.py --apply

# one project, after a rollback
python scripts/backfill_client_markers.py --all --project my-project --apply
```
A second `--apply` (default mode) must report all zeros.

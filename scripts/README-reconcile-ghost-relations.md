# Ghost-relation reconciliation runbook

`scripts/reconcile_ghost_relations.py` cleans up ghost relation data that the now-fixed
`DynamoBackend.delete_task` bug (fixed in commits `855962c`/`2b025ff`) already wrote into
production DynamoDB before the fix landed.

It is a **one-shot historical backfill**, deliberately NOT standing infrastructure: no Lambda,
no EventBridge rule, no schedule. Run it (dry-run, then `--apply`) until it reports clean, then
retire it. The bug it cleans up after is fixed and cannot recur.

## Background

Read this before believing a `found=` count, because the obvious mental model is wrong.

The pre-fix `delete_task` **did** sweep its own children — verified against
`git show 855962c^:app/storage/dynamo.py`, which queries `begins_with(K.task_prefix(pubid))` and
batch-deletes every hit, exactly as today's code does. So the systematic damage it left behind is
**not** a pile of orphans under the deleted task. It is the counterpart items filed under the
**surviving neighbour**, which a sweep of the deleted task's own key space can never reach.

That is why this script exists, and why a reconciler that only walks prefixes would find almost
nothing and still report success. Three independent shapes:

1. **Orphaned child items** (`shape 1`) — a `task_note`/`commit`/`relation`/`relation_in` item
   filed under `TASK#<pubid>#...` whose base item `TASK#<pubid>` is gone. Findable by a prefix
   walk in principle, but the script instead derives *every* candidate owner pubid from the SK
   (`candidate_owner_pubids`), because `K.task_prefix()` has no trailing delimiter and
   `public_id` is unvalidated on the JSON import path (`app/schemas.py:952`), so a pubid can
   itself contain `#`. An item is treated as orphaned only if **none** of its candidate owners is
   live; if **any** candidate resolves to a live task the item is left completely alone.

   **This shape is a residual artefact, not the systematic pre-fix damage.** The child sweep runs
   as a Query *after* the base-delete transaction, best-effort; the fix added `ConsistentRead=True`
   to it precisely because a child that committed before the Query but had not yet propagated
   would be missed and orphaned. So shape-1 orphans come from replication lag, a crash between the
   transaction and the sweep, or imported data. **Expect a small non-zero `orphan_found` on an
   otherwise-healthy table** — that is a signal about lag/crash windows, not evidence that this
   script or `delete_task` is broken.

2. **A dangling relation edge under a LIVE base** (`shape 2`) — e.g. `TASK#N#REL#<kind>#<deleted>`
   or `TASK#N#RELIN#<kind>#<deleted>`, where `N` still exists but the pubid the edge points at
   does not. **This is the shape the old bug actually created**, and it is **invisible to any
   prefix walk**: the prefix it lives under (`TASK#N#`) is perfectly healthy. Detected from the
   relation item's own `dst` attribute (`type=relation`) or `src` attribute (`type=relation_in`) —
   written verbatim by `add_relation`, so unambiguous — never by re-parsing the SK. An item
   already classified as shape 1 is never also counted as shape 2.

3. **A stranded `superseded_by` scalar on a live task item** (`shape 3`) — not a child item at
   all, so invisible to both a prefix walk *and* a relation-item pass. The fix removes only the
   `superseded_by` attribute; **`status` is left exactly as it is** (stays `superseded`), matching
   Postgres's `ondelete="SET NULL"` (`app/models.py:254-256`) per `DECISIONS.md` →
   REL-MIRROR-DELETE. Reverting status would create a DynamoDB-only divergence while fixing one,
   and would silently resurrect work someone deliberately superseded. **Settled; do not revisit.**

Only a full scan classifying every item against a live-task index catches shapes 2 and 3.

## Safety properties

- **Dry-run is the default** and is **read-only**. `--apply` is required to write anything.
- **A denominator is always reported.** Every summary line leads with `scanned=` and
  `live_tasks=`, so a run that found nothing *because it scanned nothing* cannot be mistaken for a
  clean bill of health. This is enforced, not merely conventional: `scanned == 0` exits **2** with
  `FATAL: scan returned 0 items -- the scope is wrong; this is NOT a clean result`, and a typo'd
  `--project` is rejected up front (exit **2**) by a consistent read of the project's `META` item.
- **PITR is a hard precondition for `--apply`.** The script calls
  `describe_continuous_backups` and **refuses to run** (exit 2) unless
  `PointInTimeRecoveryStatus == "ENABLED"` — *including* when it cannot ask at all (any exception is
  a refusal, never a pass). The check is skipped **only** when `DYNAMODB_ENDPOINT_URL` resolves to a
  *local* host (`localhost`, `127.0.0.1`, `::1`, `dynamodb-local`, `*.localhost`), which is DynamoDB
  Local and has no PITR. Setting that variable to anything else — `https://dynamodb.eu-west-1.amazonaws.com`
  is a perfectly valid boto3 endpoint pointing at **production** — is itself a **refusal**, so a
  leftover shell or `.env` value cannot silently disable the interlock. PITR is enabled in Terraform
  (`infra/terraform/dynamodb.tf:206-208`), backed by `deletion_protection_enabled` and a
  `prevent_destroy` lifecycle rule (`dynamodb.tf:221`, `:226`).
- **`--max-deletes N` blast-radius fuse (default 500).** In `--apply`, if **actionable** findings
  (orphan + dangling + stranded, minus any with no `created_at` to CAS against) exceed `N`, the run
  aborts with exit **2** **before the first write**. It is a **fuse, not a truncation**: it never processes the first `N` findings and
  silently drops the rest — either every finding gets acted on, or none do. A table with far more
  damage than you expected stops the run instead of half-cleaning it.
- **Pre-write re-verification.** Immediately before every delete or clear, a direct
  `get_item(..., ConsistentRead=True)` re-checks that the base item believed absent is *still*
  absent — the initial Scan snapshot is never trusted to still be true at write time. If it now
  exists, the candidate is skipped and tallied under `skipped_base_present`.
- **The delete itself is a compare-and-swap, and that is what makes it atomic.** The re-read above
  only rules out the *base* item reappearing; it says nothing about the child item itself being
  rewritten in the window between re-read and delete. So each shape-1/shape-2 delete carries
  `ConditionExpression="created_at = :seen"` against the value captured at classification time, and
  each shape-3 clear carries `ConditionExpression="#sb = :by"`. Anything that overwrites the item
  in that window makes the write **fail closed** (tallied `skipped_changed_since_scan`, or a
  logged no-op for shape 3) rather than destroy data written after the scan.
- **Never deletes what it cannot prove is garbage.** Everything unclassifiable is left alone AND
  tallied, so `found=0` always means "nothing found", never "nothing this script knows how to look
  at":
  - `unparsed_children` — a child SK with no recognisable owner segment.
  - `unknown_task_children` — a child SK whose `type` is missing or unrecognised.
  - `unclassified_relations` — a `relation`/`relation_in` under a live base with no `dst`/`src` to
    resolve (`app/storage/dynamo.py:915-919` defends against exactly this row shape).
  - `malformed_base` — an item present at `TASK#<pubid>` that does not carry `type=task`.
  - `skipped_no_cas_anchor` — a finding with no `created_at`, so it can never be CAS-deleted.
- **Liveness is PRESENCE, not shape.** A base item is live if *an item exists* at `TASK#<pubid>` —
  the check deliberately does **not** require `type=task` or a `public_id` attribute. This is the
  pre-write guard, so it must fail *safe*, not *strict*: a base present but malformed (hand repair,
  a partially-applied migration, an out-of-band restore) would otherwise read as **dead**, and every
  note, commit and relation of a genuinely live task — plus the counterpart edges filed under its
  healthy neighbours — would be deleted. That is the **only** failure mode of this script that is
  not a subset of the pre-existing damage and cannot be undone by re-running, so it is guarded
  explicitly and pinned by
  `test_malformed_but_present_base_is_live_and_its_children_survive`.
- **Idempotent.** A second `--apply` after a clean first run finds and does nothing (all three
  `found` counts 0). Proven by `test_second_apply_is_idempotent`.
- **Crash-safe.** A killed `--apply` is safe to re-run: every intermediate state it can leave is a
  strict subset of the pre-existing damage, so the rescan-and-reclassify cycle converges. A write
  phase that dies partway prints `ABORTED AFTER PARTIAL WORK:` with the partial summary to stderr
  and exits **3** — its own code, distinct from exit 1, so partial work is never confused
  with "dry-run found something". It never looks silently successful.
- **`--journal PATH`** (in `--apply` only) appends the **full scanned item** for every finding as
  one JSON object per line, flushed **before** the delete/clear it precedes — so a crash mid-apply
  still leaves a recoverable record of exactly what was about to be removed. Strongly recommended
  for any production run. The file is created `0600` with `O_NOFOLLOW` (it contains note bodies,
  titles and commit shas in cleartext — treat it as backlog data at rest, and delete it once the
  follow-up dry-run is clean). An unwritable path is a **refusal before any write** (exit 2), never
  a mid-run surprise. See "Replaying the journal" below — the naive replay is destructive.
- **`--project <slug>`** scopes to one project's partition as a blast-radius control. Since `PK`
  *is* the partition key this becomes a `Query` on `PK` (RCU proportional to that project, far less
  contention with the live API), not a filtered full-table `Scan`. The key binds via
  `boto3.dynamodb.conditions.Key` into `ExpressionAttributeValues` — never string-formatted into an
  expression, the DynamoDB analogue of parameterised SQL. Every `ConditionExpression` in the script
  is a static string literal with its values bound the same way.

  **`--project` is a blast-radius control, not a memory control.** Change-log items (`CHANGE#…`,
  one per mutation, each carrying a full task snapshot) live under the *same* `P#<slug>` partition,
  are unbounded and un-TTL'd, and are pure ballast for this script. Scoping to a busy project still
  loads that project's entire change history. See "Operational limits" below.

### Two things a clean run does NOT mean

- **Dry-run `found` counts are pre-verification UPPER BOUNDS.** The consistent re-read and CAS that
  can downgrade a finding to `skipped_base_present`/`skipped_changed_since_scan` only run under
  `--apply`. A dry-run count can legitimately exceed what the following `--apply` acts on.
- **A clean run is not "the table is reconciled".** It means no relation-shaped ghosts *of these
  three kinds* remain, and specifically none this script can **safely act on** — findings with no
  `created_at` are reported under `skipped_no_cas_anchor` and excluded from the exit status, because
  counting them as outstanding would make the run-until-clean loop below spin forever. Handle those
  by hand.

  Two known parity gaps are cleaned by neither this script nor the `delete_task` fix:
  - `chain_run`/`chain_step` items are filed at `SK=CRUN#…`, entirely outside any `TASK#` prefix.
    Postgres cascades them (`app/models.py:290-293`, `:686-688`); DynamoDB does not, so
    `GET /projects/{slug}/chain-runs` can list runs whose `task` pubid no longer exists.
  - `EVT#` items retain `task_pubid` forever, where Postgres's `Event.task_id` is
    `ondelete="SET NULL"` (`app/models.py:598-610`) and returns `task_pubid: null`.

  (`DEC#`/`RES#` items retain a task pointer too, but their DTOs do not expose it, so those are
  latent rather than observable.) Both observable gaps belong in `delete_task`, not here.

- **"Clean" has a shelf life.** `add_relation` still commits its `TransactWriteItems` with no
  existence condition on both endpoints (`app/storage/dynamo.py:1420`; the race is described in
  the comment at `:868-880`), so an `add_relation`
  racing a `delete_task` can manufacture a fresh ghost pair *after* your clean run. Prefer a window
  with no deletes in flight, and do not retire this script until that follow-up lands.

## Config (env, same knobs as the app storage layer)

- `DYNAMODB_TABLE` — the single table (default `spec-server`; **never** hardcode the prod name).
- `AWS_REGION` — default `us-east-1`; prod is `eu-west-1`. The script prints a warning if the
  region is anything other than `eu-west-1` and no local endpoint is set.
- `DYNAMODB_ENDPOINT_URL` — optional; point at DynamoDB Local for testing. Setting it to a **local**
  host (`localhost`, `127.0.0.1`, `::1`, `dynamodb-local`, `*.localhost`) skips the PITR
  precondition, since DynamoDB Local has none. Setting it to **anything else** is a **refusal**
  (exit 2) — an AWS endpoint URL is a valid value that would otherwise point `--apply` at
  production with the recovery-net check silently disabled.

No credentials live in the script; boto3 resolves them from the environment/role via its normal
credential chain.

## Exit codes

| Code | Meaning | Wrote anything? |
|------|---------|-----------------|
| `0`  | Dry-run found nothing actionable, or `--apply` completed. | only on `--apply` |
| `1`  | Dry-run found something actionable; or `--apply` acted on **nothing** while findings exist (every candidate refused by the pre-write re-read/CAS — re-running will not help). | no |
| `2`  | **Refused to run**: unknown `--project`, PITR not verified `ENABLED`, `DYNAMODB_ENDPOINT_URL` set to a non-local endpoint, `--journal` unwritable, `--max-deletes` exceeded, or `scanned == 0`. | **no — nothing was written** |
| `3`  | `--apply` **aborted mid-write** (`ReconcileAborted`). The partial summary and the cause are on stderr. | **yes, partially** |

Exit `2` and exit `3` are deliberately different codes: `2` means nothing happened, `3` means some
writes landed. Sharing one code sent operators hunting for partial work that never existed.

## Recommended prod procedure

1. Confirm PITR is `ENABLED` on the target table (the script also refuses `--apply` on its own
   otherwise — see Safety properties above; the check is skipped only against DynamoDB Local).
2. Dry-run **scoped to the project** (`--project <slug>`) and read the denominator (`scanned=`,
   `live_tasks=`) before trusting the `found=` counts.
3. Re-run with `--apply --journal <path> 2>&1 | tee <logfile>`.
4. Re-run the dry-run until it exits `0`.
5. Retire the script — it is a one-shot backfill, not standing infrastructure.

## Procedure

1. **Preview** (safe, writes nothing, the default):
   ```
   DYNAMODB_TABLE=<prod-table> AWS_REGION=eu-west-1 \
     python scripts/reconcile_ghost_relations.py --project spec-server
   ```
   Read the summary line's denominator (`scanned=`, `live_tasks=`) first, then the three `found=`
   counts, then `skipped_*`/`unparsed_children`/`unknown_task_children`.

2. **Apply**, capturing both the console log and the item journal:
   ```
   DYNAMODB_TABLE=<prod-table> AWS_REGION=eu-west-1 \
     python scripts/reconcile_ghost_relations.py --project spec-server --apply \
       --journal ~/ghost-reconcile-$(date +%s).jsonl \
     2>&1 | tee ~/ghost-reconcile-$(date +%s).log
   ```
   The script refuses if PITR is not `ENABLED`, or if findings exceed `--max-deletes` (500).

3. **Re-run the dry-run** to confirm it exits 0. Scripted:

   ```
   until python scripts/reconcile_ghost_relations.py --project spec-server; do
     python scripts/reconcile_ghost_relations.py --project spec-server --apply || break
   done
   ```

   The `|| break` matters: `until` only branches on the dry-run, so without it an `--apply` failing
   repeatedly (expired credentials, an IAM change) spins forever issuing whole-table scans.

4. Once that holds across every project of interest, this script has done its job and is a
   candidate for **retirement** — it is a one-shot backfill, not a scheduled job.

5. **Before running `scripts/backfill_relation_mirrors.py --apply`, run this script to clean
   first.** That backfill only checks "does a forward relation exist", never "is the task it
   belongs to still alive", so against unreconciled data it **recreates** `RELIN` mirrors under
   deleted tasks — an amplifier of this exact bug, not a fix for it. See
   `scripts/README-backfill-relation-mirrors.md` → "Safety properties".

## Sample output

A genuine run against a seeded table carrying all three shapes plus a healthy neighbour pair
(DynamoDB Local; short task pubids for legibility). Copied verbatim from the run, not hand-edited:

```
== Ghost relation reconciliation [DRY-RUN] project=demo ==  table=ghostdoc-8145ef46 region=eu-west-1 endpoint=http://127.0.0.1:8007
  would-delete orphan commit TASK#z1#COMMIT#deadbeef01 (in P#demo) owner-candidates=['z1']
  would-delete orphan task_note TASK#z1#NOTE#2026-01-01T00:00:00.000Z#u1 (in P#demo) owner-candidates=['z1']
  would-delete dangling relation TASK#n1#REL#blocks#z2 (in P#demo) -> missing task z2
  would-delete dangling relation_in TASK#n2#RELIN#blocks#z3 (in P#demo) -> missing task z3
  would-delete dangling relation_in TASK#old1#RELIN#supersedes#new1 (in P#demo) -> missing task new1
  would-clear stranded superseded_by on task TASK#old1 (in P#demo) -> missing task new1

DRY-RUN: scanned=13 live_tasks=5 | orphan_children: found=2 would-delete=2 | dangling_relations: found=3 would-delete=3 | stranded_superseded_by: found=1 would-clear=1 | skipped_base_present=0 | skipped_changed_since_scan=0 | skipped_no_cas_anchor=0 | unparsed_children=0 | unknown_task_children=0 | unclassified_relations=0 | malformed_base=0
DRY-RUN: nothing written. Re-run with --apply to delete the 2 orphan child item(s), delete the 3 dangling relation edge(s), and clear the 1 stranded superseded_by pointer(s) reported above.
```

`--apply` then reports `deleted=`/`cleared=` in place of `would-delete=`/`would-clear=`, and the
following dry-run reports the clean state:

```
DRY-RUN: scanned=8 live_tasks=5 | orphan_children: found=0 would-delete=0 | dangling_relations: found=0 would-delete=0 | stranded_superseded_by: found=0 would-clear=0 | skipped_base_present=0 | skipped_changed_since_scan=0 | skipped_no_cas_anchor=0 | unparsed_children=0 | unknown_task_children=0 | unclassified_relations=0 | malformed_base=0
CLEAN: nothing actionable -- no ghosts of any of the three shapes remain that this script can safely act on.
```

Note the denominator moves (`scanned=13` → `8`): five items really were removed. `live_tasks` is
unchanged at 5, which is the assurance that nothing live was touched.

## Replaying the journal

The journal is a **record**, not a restore script, and the obvious replay is destructive. Two traps:

- Lines are written **before** each write, so a line exists even for findings whose CAS then failed
  and which were never removed. A blind replay **re-creates ghosts**.
- Shape-3 lines are the **entire task item**. A `put_item` replay of one rolls the task back to its
  pre-run `version` and clobbers every concurrent update since.

So, if you must restore:

- **Child items** (`type` in `task_note`/`commit`/`relation`/`relation_in`) — restore with a
  conditional put: `put_item(Item=line, ConditionExpression="attribute_not_exists(SK)")`.
- **Shape-3 lines** (`type == "task"`) — restore *only* the one attribute:
  `update_item(UpdateExpression="SET #sb = :by", ConditionExpression="attribute_not_exists(#sb)")`.
  **Never** `put_item` the whole task.

Delete the journal once the follow-up dry-run is clean; it holds backlog content in cleartext.

## Operational limits

- **Memory.** The script materialises every in-scope item before classifying — the partition-closure
  invariant (below) forbids the obvious streaming fix. Change-log items dominate (~3.8 KB resident
  each, one per mutation, unbounded and un-TTL'd) and are pure ballast here. Budget roughly
  0.4 GB per 100k items. Use `--project` for any production run.
- **Partition closure.** Classification is sound only because the scanned set is CLOSED under
  partition: for every child it sees, the base item that would prove it live is in the set too.
  Never add a `FilterExpression` **or a `ProjectionExpression`** narrower than a whole partition —
  dropping `type` stops anything classifying, dropping `public_id` un-indexes any task whose pubid
  contains a marker segment, dropping `dst`/`src` blinds shape 2, and dropping `created_at`
  disables every CAS. Any of those turns live tasks' children into false-positive orphans.
- **Cost/throttling.** The table is `PAY_PER_REQUEST` (`infra/terraform/dynamodb.tf:39`), so there
  is no provisioned ceiling to exhaust, and botocore retries DynamoDB up to 10 times with
  exponential backoff. A single-threaded scan will not approach the per-partition ceiling.

## Tests

`tests/test_reconcile_ghost_relations.py` seeds each shape by reproducing the pre-fix damage
directly — raw `table.delete_item` calls on exactly the items the OLD buggy `delete_task` would
have removed, never via the fixed client, which now leaves no ghosts. The DynamoDB-facing tests
self-skip on Postgres; the pure-logic tests run everywhere. Coverage:

- dry-run reports all three shapes and writes nothing;
- `--apply` removes exactly the seeded ghosts, and a healthy neighbour pair survives
  **byte-identical**;
- a second `--apply` is a no-op (idempotency), and a re-run after an *aborted* apply converges;
- the scan denominator matches a raw independent scan of the table;
- shape 2 is proven **unfindable by a prefix walk** under the dead task;
- **a base item present but missing `type`/`public_id` is treated as LIVE** — its children, and a
  healthy neighbour's edges pointing at it, all survive;
- a child whose base exists is never touched; unparsed, unknown-type, ref-less relation and
  malformed-base items are each tallied and never deleted;
- the CAS guards fail closed: base recreated between classify and write, `created_at` changed since
  scan, and `superseded_by` re-pointed to a different live task (which is also *tallied*);
- a finding with no `created_at` is reported under `skipped_no_cas_anchor` and excluded from the
  exit status, so the run-until-clean loop terminates;
- the shape-3 clear bumps **no** `version` and writes **no** `CHANGE#` item (Postgres parity pin);
- `--max-deletes` aborts before any write; `--project` scoping leaves other projects alone;
- `--journal` records the full pre-image before removal, appends across runs, is created `0600`,
  is never written in dry-run, and an unwritable path is a refusal (exit 2) with nothing written;
- `check_pitr_or_refuse` passes on `ENABLED`, refuses on `DISABLED`, on a malformed response, on
  any API error, and **refuses when `DYNAMODB_ENDPOINT_URL` points at a non-local host** — skipping
  only for genuinely local endpoints;
- a write phase that dies partway reports the partial summary **and the cause**, and exits 3;
- `main()` exit codes 0/1/2/3 across clean, findings-present, each refusal, and partial failure.

Two cross-backend tests cover Postgres, where this damage cannot arise:

- `test_delete_via_fixed_api_leaves_no_dangling_relation_or_superseded_by` (both backends) asserts
  no relation row has a missing endpoint, no note/commit outlives its task, and `superseded_by` is
  nulled while `status` stays `superseded`. **Mechanism, stated accurately:** on Postgres this is
  SQLAlchemy's `cascade="all, delete-orphan"` (`app/models.py:273-293`, no `passive_deletes`), which
  loads the children and DELETEs them — so the DDL `ondelete="CASCADE"` never fires on that path.
  The one referential action genuinely exercised is `SET NULL` on `superseded_by_task_id`, which has
  no mapped relationship.
- `test_postgres_ddl_referential_actions` therefore pins the DDL itself via
  `information_schema.referential_constraints`, because the behavioural test above would still pass
  if every `ondelete=` clause were dropped. Those constraints are the structural backstop for
  anything writing to the database *without* the ORM — which is exactly the situation this
  reconciler exists to clean up after.

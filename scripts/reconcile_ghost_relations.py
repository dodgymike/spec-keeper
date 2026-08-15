#!/usr/bin/env python3
"""One-shot cleanup of ghost relation data left by the (now-fixed) ``delete_task``
bug (fixed in commits ``855962c``/``2b025ff``).

Why
---
Verified against ``git show 855962c^:app/storage/dynamo.py``: the pre-fix
``delete_task`` DID sweep its own children -- it deleted every item under
``begins_with(K.task_prefix(pubid))`` in a batch, same as today. The systematic
damage it left behind is **shape 2**: the counterpart edge filed under the
SURVIVING NEIGHBOUR task (``TASK#<neighbour>#REL(IN)#<kind>#<deleted>``), which
a prefix sweep of the deleted task's own key space can never reach -- plus
**shape 3**, the stale ``superseded_by`` scalar left on that neighbour's own
base item. The fixed code (``app/storage/dynamo.py:851`` ``delete_task`` and
``:942`` ``_clear_stranded_superseded_by``) now cleans up both of those at
delete time, but nothing retroactively cleaned up the shape-2/shape-3 damage
the buggy version already wrote into production DynamoDB before the fix
landed. That backfill is what this script does, and ONLY that -- it does not
change any runtime behaviour.

**Shape 1 is a residual artefact, not the systematic pre-fix damage.** The
pre-fix (and current) sweep of a task's own children runs, as a Query,
best-effort AFTER the base-delete transaction, and WITHOUT ``ConsistentRead``
-- the fix added ``ConsistentRead=True`` to that sweep precisely because "a
child that committed BEFORE this Query but had not yet propagated would
otherwise be missed and orphaned". So shape-1 orphans arise from replication
lag, a crash between the base-delete transaction and the sweep, or imported
data -- not from a sweep that never ran. An operator should expect a small
non-zero ``orphan_found`` on an otherwise-healthy table; that is a signal
about lag/crash windows, not evidence this script (or ``delete_task``) is
broken.

What it does
------------
A single paginated ``Scan`` (``LastEvaluatedKey`` followed to completion, so
nothing is missed) builds an in-memory index of live task pubids per partition
(``PK``, i.e. per project -- two projects can hold different tasks, so the
index is deliberately keyed by ``PK``), then classifies every scanned item
against that index into three independent ghost shapes:

* **Shape 1 -- orphaned child items.** A ``note``/``commit``/``relation``/
  ``relation_in`` item filed under ``TASK#<pubid>#...`` whose BASE item
  ``TASK#<pubid>`` no longer exists. Findable by a prefix walk in principle,
  but ``K.task_prefix()`` has no trailing delimiter and ``public_id`` is
  unvalidated on the JSON import path (``app/schemas.py`` ~952), so a pubid can
  itself contain ``#``. This script therefore derives the owning pubid by
  splitting the item's SK on ``#`` and considering EVERY position where a
  child-marker segment (``NOTE``, ``COMMIT``, ``REL``, ``RELIN``) appears --
  each position yields a candidate owner pubid. An item is orphaned only if
  NONE of its candidate owners has a live base item; if ANY candidate resolves
  to a live task, the item is left completely alone.

* **Shape 2 -- a relation item under a LIVE base whose COUNTERPART task is
  gone.** e.g. ``TASK#N#REL#<kind>#<deleted>`` or
  ``TASK#N#RELIN#<kind>#<deleted>`` where ``N`` still exists but the pubid the
  edge points at does not. Invisible to any prefix walk, because the prefix it
  lives under (``TASK#N#``) is perfectly healthy -- this is the shape the old
  buggy ``delete_task`` actually created (it left the counterpart edge under
  the surviving neighbour task untouched). Detected directly from the
  relation's own ``dst``/``src`` attribute (``dst`` for ``type=relation``,
  ``src`` for ``type=relation_in``) rather than by re-parsing the SK, since
  those attributes are written verbatim and are unambiguous. An item already
  classified as shape 1 (its own base is also gone) is never also counted as
  shape 2.

* **Shape 3 -- a stranded ``superseded_by``.** A scalar attribute on a LIVE
  ``type=task`` item pointing at a pubid that no longer has a base item. Not a
  child item at all, so it is invisible to both a prefix walk and a
  relation-item pass. Fix = REMOVE the ``superseded_by`` attribute ONLY --
  ``status`` is left EXACTLY as it is. This mirrors the settled decision in
  ``DECISIONS.md`` (REL-MIRROR-DELETE): Postgres's ``ondelete=SET NULL``
  (``app/models.py:254-256``) only nulls the pointer and never touches status,
  so changing status here would create a DynamoDB-only divergence while fixing
  one, and would silently resurrect work someone deliberately superseded. Do
  NOT revisit this. The clear uses the SAME conditional semantics as
  ``_clear_stranded_superseded_by``: ``UpdateExpression="REMOVE #sb"`` with
  ``ConditionExpression="#sb = :by"`` so a task re-superseded by someone else
  in the meantime is left alone (a failed condition is a no-op, not an error).
  No version bump, no change-log entry -- ``superseded_by`` is not part of
  ``TaskDTO``, so Postgres's ``SET NULL`` likewise bumps no version.

Safety
------
Immediately before every delete (and every stranded-pointer clear), this
script re-verifies with a direct ``get_item(..., ConsistentRead=True)`` that
the base item it believes is absent is STILL absent, removing staleness from
the original Scan snapshot and closing the "a relation was added after the
scan ran" race. If the base item now exists, the candidate item is skipped and
tallied under ``skipped_base_present`` rather than deleted. That re-read alone
does NOT make the delete atomic: what actually makes each shape-1/shape-2
delete atomic with respect to the very item being deleted is that the delete
is a compare-and-swap on that item's own ``created_at`` (``ConditionExpression
= "created_at = :seen"``, the value captured at classification time, in the
SAME in-memory record the re-read just confirmed) -- so anything that
overwrites the item in the window between the re-read and the delete causes
the delete to fail closed (tallied under ``skipped_changed_since_scan``, never
silently applied to the new version) rather than destroy data written after
the scan. Shape 3's clear was already a CAS the same way, on
``superseded_by``. What remains unguarded: a task recreated at a recycled
``public_id`` via the unvalidated import path (``app/schemas.py`` ~952) between
the scan and the write is indistinguishable from the original ghost and would
still be misclassified -- there is no version/uniqueness guard against pubid
reuse.

Liveness is PRESENCE, not shape
-------------------------------
A base item counts as LIVE if an item merely EXISTS at ``TASK#<pubid>`` --
``_task_is_live`` deliberately does NOT require ``type == "task"`` or a
``public_id`` attribute, and ``live_task_index`` indexes the UNION of the
SK-derived pubid and the ``public_id`` attribute of ``type=task`` items (the
latter catches a pubid that itself contains a marker segment, which the SK
parse cannot represent). This is the pre-write guard,
so it must fail SAFE rather than strict: a base item that is present but
malformed (hand repair via ``put_item``, a partially-applied migration, an
out-of-band restore) would otherwise read as DEAD, and every note, commit and
relation belonging to a genuinely LIVE task -- plus the counterpart edges filed
under its healthy NEIGHBOURS -- would be deleted, silently, counted as success,
and not undoable by re-running. That is the only damage this script can do that
is not a subset of the pre-existing damage, so it is guarded explicitly and
malformed bases are tallied (``malformed_base``) rather than acted on.

Modes
-----
* ``--dry-run`` (**DEFAULT**) -- read-only. Scans, classifies, and reports what
  WOULD be deleted/cleared. Writes NOTHING.
* ``--apply`` -- performs the deletes/clears described above. Idempotent: a
  second ``--apply`` run after a clean run finds and does nothing (re-running
  after a successful run should report all three shapes as ``found=0``).

Exit codes
----------
``0`` nothing actionable / apply completed · ``1`` dry-run found something
actionable, OR ``--apply`` acted on nothing while findings exist · ``2``
REFUSED, nothing written (unknown ``--project``, PITR not
verified, a non-local ``DYNAMODB_ENDPOINT_URL``, an unwritable ``--journal``,
``--max-deletes`` exceeded, or ``scanned == 0``) · ``3`` ``--apply`` aborted
MID-WRITE, so some writes landed. ``2`` and ``3`` are distinct on purpose: one
means nothing happened, the other means partial work exists.

Config (read from the environment, exactly like the app's storage layer --
never hardcode the prod table):
* ``DYNAMODB_TABLE``        (default ``spec-server``) -- the single table.
* ``AWS_REGION``           (default ``us-east-1``).
* ``DYNAMODB_ENDPOINT_URL`` (optional) -- point at DynamoDB Local for testing.
No credentials live in this script; boto3 resolves them from the environment/
role via its normal credential chain.

``--project <slug>`` optionally scopes the read to one project's partition
(``P#<slug>``) as a blast-radius control; the default is every project. Since
``PK`` IS the partition key, a scoped run is a ``Query`` on ``PK`` (RCU
proportional to that one project, not the whole table, and less contention
with the live API) rather than a full-table ``Scan``; see
``scan_all_items()`` for the partition-closure invariant this relies on. The
key is bound via ``boto3.dynamodb.conditions.Key`` (never string-formatted
into the expression).

This is a ONE-SHOT historical backfill, not standing infrastructure: it is
meant to be run (dry-run first, then ``--apply``) until it reports a clean
summary (all three ``found`` counts are 0), and then retired -- no Lambda, no
scheduled job, no EventBridge rule. Do NOT run
``scripts/backfill_relation_mirrors.py`` against pre-fix data: it RECREATES
RELIN mirrors under deleted tasks (it only checks "does a forward relation
exist", not "is its task still alive"), so on stale data it is an amplifier of
this exact bug, not a fix for it.

A "clean" run means this script found no more RELATION-SHAPED ghosts of the
three kinds above that it can SAFELY act on -- it is NOT a claim that the table
is fully reconciled in general. Findings with no ``created_at`` have no CAS
anchor, can never be deleted safely by any run, and are reported under
``skipped_no_cas_anchor`` and excluded from the exit status (counting them as
outstanding would make the documented run-until-clean loop spin forever).

Two known parity gaps are cleaned by neither this script nor the ``delete_task``
fix, both belonging in ``delete_task`` rather than here:
* ``chain_run``/``chain_step`` items are filed at ``SK=CRUN#...``, entirely
  outside any ``TASK#`` prefix. Postgres cascades them (app/models.py:290-293,
  :686-688); DynamoDB does not.
* ``EVT#`` items retain ``task_pubid`` forever, where Postgres's
  ``Event.task_id`` is ``ondelete="SET NULL"`` (app/models.py:598-610).
(``DEC#``/``RES#`` retain a task pointer too, but their DTOs do not expose it.)

Finally, "clean" has a shelf life: ``add_relation`` still commits without an
existence condition on both endpoints (app/storage/dynamo.py:1420
``add_relation``; the problem is described in the comment at :868-880), so a
concurrent add/delete race can manufacture a fresh ghost pair after this run
finishes. Do not retire this script until that follow-up lands.

Crash safety: a killed ``--apply`` run is SAFE to re-run. Every intermediate
state it can leave behind is a strict SUBSET of the pre-existing damage (a
delete/clear either already applied cleanly, in which case a rescan no longer
finds it, or it didn't run yet, in which case a rescan finds it again) -- the
rescan-and-reclassify cycle converges, it never diverges or compounds.

Dry-run ``found`` counts are PRE-VERIFICATION UPPER BOUNDS, not guarantees:
the consistent ``get_item(ConsistentRead=True)`` re-read that can downgrade a
finding to ``skipped_base_present``/``skipped_changed_since_scan`` only runs
under ``--apply``, so a dry-run count can be higher than what an immediately
following ``--apply`` actually acts on.

For any production ``--apply``, capture the run:
``... --apply 2>&1 | tee ~/ghost-reconcile-$(date +%s).log``.
"""
from __future__ import annotations

import argparse
import json
import os
import pathlib
import sys

from urllib.parse import urlparse

import boto3
from boto3.dynamodb.conditions import Key
from botocore.exceptions import ClientError

# Import the runtime key encoders so every key format used here is
# byte-identical to what the storage layer writes/reads -- never re-implement
# a key format string.
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
from app.storage import keys as K  # noqa: E402

# Item types that are "children" filed under a TASK#<pubid>#... prefix
# (app/storage/dynamo.py: create_task/_build_note_item/append_task_commit/
# add_relation). ``type=task`` itself is the BASE item, never a child.
TASK_CHILD_TYPES = frozenset({"task_note", "commit", "relation", "relation_in"})

# SK segments that mark the start of a child's suffix (keys.py: task_note_sk,
# commit_sk, relation_sk, relation_in_sk). Every position in a child SK where
# one of these appears as its own '#'-delimited segment yields a CANDIDATE
# owner pubid -- see the module docstring, Shape 1.
CHILD_MARKERS = frozenset({"NOTE", "COMMIT", "REL", "RELIN"})

# Hosts that are unambiguously a LOCAL DynamoDB (DynamoDB Local / a compose
# service). Used ONLY to decide whether the PITR precondition may be skipped --
# see is_local_endpoint().
LOCAL_ENDPOINT_HOSTS = frozenset({
    "localhost", "127.0.0.1", "::1", "0.0.0.0",
    "dynamodb-local", "dynamo-local", "ddb-local",
})


# --------------------------------------------------------------------------- #
# Pure logic (unit-testable; no I/O)
# --------------------------------------------------------------------------- #
def candidate_owner_pubids(sk: str) -> list[str]:
    """Every candidate owning-task pubid for a child SK, per the module
    docstring's Shape-1 parsing rule.

    A normal SK like ``TASK#<pubid>#REL#<kind>#<dst>`` has exactly one marker
    segment (``REL``) and yields one candidate. Because ``public_id`` is
    unvalidated on the JSON import path and could itself contain ``#``, this
    walks EVERY '#'-delimited segment and treats each occurrence of a
    child-marker segment as a possible split point, returning one candidate
    owner per occurrence. Callers must treat the child as orphaned only if
    NONE of the returned candidates is live -- if ANY is live, leave the item
    alone."""
    if not sk.startswith("TASK#"):
        return []
    segments = sk.split("#")  # segments[0] == "TASK"
    candidates = []
    for i, seg in enumerate(segments):
        if i == 0:
            continue
        if seg in CHILD_MARKERS:
            owner = "#".join(segments[1:i])
            if owner:
                candidates.append(owner)
    return candidates


def base_pubid_from_sk(sk: str) -> str | None:
    """The pubid of a BASE task item (``TASK#<pubid>`` with no child suffix),
    or ``None`` if this SK is not a base item.

    Used so liveness is decided by the item's PRESENCE at its base key rather
    than by its attributes -- see :func:`live_task_index`.

    BEST-EFFORT BY DESIGN: a pubid that itself CONTAINS a marker segment
    (``a#REL#b``, or literally ``NOTE``) is not recognised here and so is not
    indexed as live. That errs toward classifying its children as findings --
    but every such case is rescued by the consistent ``get_item`` re-read
    before any write (``_task_is_live`` / ``_any_candidate_live``), which
    resolves the full pubid directly and tallies the item under
    ``skipped_base_present`` instead of deleting it. The in-memory index is a
    filter; the pre-write re-read is the authority."""
    if not sk.startswith("TASK#"):
        return None
    pubid = sk[len("TASK#"):]
    if not pubid:
        return None
    # A base SK has no child-marker segment; anything with one is a child.
    if any(seg in CHILD_MARKERS for seg in pubid.split("#")):
        return None
    return pubid


def live_task_index(items) -> dict[str, set[str]]:
    """Build the live-task index: set of live pubids, PER PARTITION (``PK``).

    Deliberately keyed by ``PK`` (not global) since two different projects can
    hold tasks with coincidentally-equal-looking data but are always disjoint
    partitions -- a pubid is only ever "live" within its own project's
    partition.

    LIVENESS IS PRESENCE, NOT SHAPE. A base item is indexed if an item exists
    at ``TASK#<pubid>``, regardless of whether it carries ``type=task`` or a
    ``public_id`` attribute. Requiring those attributes would make a base item
    that is present but malformed -- hand-repaired via ``put_item``, restored
    out of band, or written by a partially-applied migration -- read as DEAD,
    and then EVERY note, commit and relation belonging to that live task, plus
    the counterpart edges filed under its healthy neighbours, would be deleted
    as orphans. That is the one failure mode of this script that is NOT a
    subset of the pre-existing damage and cannot be undone by re-running.
    Malformed bases are tallied (``malformed_base``) and reported instead.

    Indexed as the UNION of two derivations, so neither blind spot bites:
    * the SK-derived base pubid -- catches a base present but MALFORMED
      (missing ``type``/``public_id``), which is the R1 case above;
    * the ``public_id`` attribute of a ``type=task`` item -- catches a base
      whose pubid itself CONTAINS a marker segment (``a#REL#b``, or literally
      ``NOTE``), which ``base_pubid_from_sk`` cannot recognise from the SK
      alone. Reachable in practice: ``public_id`` is unvalidated on the import
      path (``app/specmd.py`` validate_doc_task) and written verbatim into the
      SK (``app/storage/dynamo.py`` import). Without this branch such a live
      task is absent from the index, so its children classify as findings that
      the pre-write re-read then always refuses -- no data loss, but the
      documented run-until-clean loop never converges (dry-run exits 1 forever
      while ``--apply`` exits 0 having done nothing).
    The union is strictly additive: more pubids live => strictly fewer
    findings => strictly fewer deletes. It cannot reopen R1."""
    idx: dict[str, set[str]] = {}
    for it in items:
        pubid = base_pubid_from_sk(it.get("SK", ""))
        if pubid is not None:
            idx.setdefault(it["PK"], set()).add(pubid)
        # Deliberately NOT an ``elif``. For a well-formed item both derivations
        # agree and this add is redundant -- but an item whose SK and
        # ``public_id`` DISAGREE (``TASK#x`` carrying ``public_id: "y"``) is
        # precisely the malformed data this script gets pointed at, and there
        # BOTH pubids must count as live. Indexing more can only reduce deletes.
        if it.get("type") == "task" and it.get("public_id"):
            idx.setdefault(it["PK"], set()).add(it["public_id"])
    return idx


class Summary:
    """Running tallies for the reconciliation run. Always includes the scan
    denominator (``scanned``/``live_tasks``) alongside every found/acted count
    so a run that scanned nothing can never look like a clean bill of health
    on its own -- ``main()`` enforces that explicitly: an empty/typo'd
    ``--project`` (``scanned == 0``) and a dry-run with any nonzero ``found``
    count both exit non-zero rather than reporting success.

    ``orphan_actionable``/``dangling_actionable``/``stranded_actionable`` are
    named for what they measure in BOTH modes: in dry-run they count findings
    that passed the (best-effort, pre-verification) dry-run classification,
    and in ``--apply`` they count findings actually deleted/cleared after the
    consistent re-read and CAS. They are intentionally not named
    ``*_deleted``/``*_cleared`` -- that would misdescribe what they count in
    dry-run, where nothing is written. ``as_line``'s rendered text is
    unchanged (``found=``/``deleted=``/``would-delete=``/etc)."""

    __slots__ = ("scanned", "live_tasks",
                 "orphan_found", "orphan_actionable",
                 "dangling_found", "dangling_actionable",
                 "stranded_found", "stranded_actionable",
                 "skipped_base_present", "skipped_changed_since_scan",
                 "skipped_no_cas_anchor",
                 "unparsed_children", "unknown_task_children",
                 "unclassified_relations", "malformed_base")

    def __init__(self) -> None:
        self.scanned = 0
        self.live_tasks = 0
        self.orphan_found = 0
        self.orphan_actionable = 0
        self.dangling_found = 0
        self.dangling_actionable = 0
        self.stranded_found = 0
        self.stranded_actionable = 0
        self.skipped_base_present = 0
        self.skipped_changed_since_scan = 0
        # An item with no ``created_at`` has no CAS anchor, so its delete can
        # never be made safe and is skipped PERMANENTLY -- distinct from
        # "changed since scan", which is a transient race. Conflating the two
        # told the operator to retry something that can never succeed.
        self.skipped_no_cas_anchor = 0
        self.unparsed_children = 0
        self.unknown_task_children = 0
        # A relation/relation_in item under a LIVE base with no dst/src
        # attribute to resolve: not provably a ghost, not provably healthy.
        # Tallied so ``found=0`` never silently means "nothing I can look at".
        self.unclassified_relations = 0
        # A base item present at TASK#<pubid> but not carrying type="task".
        # Counts as LIVE (presence is proof of life) and is reported, never
        # used as licence to delete its children.
        self.malformed_base = 0

    def as_line(self, applied: bool) -> str:
        orphan_verb = "deleted" if applied else "would-delete"
        dangling_verb = "deleted" if applied else "would-delete"
        stranded_verb = "cleared" if applied else "would-clear"
        return (
            f"scanned={self.scanned} live_tasks={self.live_tasks} | "
            f"orphan_children: found={self.orphan_found} {orphan_verb}={self.orphan_actionable} | "
            f"dangling_relations: found={self.dangling_found} {dangling_verb}={self.dangling_actionable} | "
            f"stranded_superseded_by: found={self.stranded_found} {stranded_verb}={self.stranded_actionable} | "
            f"skipped_base_present={self.skipped_base_present} | "
            f"skipped_changed_since_scan={self.skipped_changed_since_scan} | "
            f"skipped_no_cas_anchor={self.skipped_no_cas_anchor} | "
            f"unparsed_children={self.unparsed_children} | "
            f"unknown_task_children={self.unknown_task_children} | "
            f"unclassified_relations={self.unclassified_relations} | "
            f"malformed_base={self.malformed_base}"
        )

    @property
    def actionable_remaining(self) -> int:
        """Findings a future ``--apply`` could still act on.

        EXCLUDES ``skipped_no_cas_anchor``: an item with no ``created_at`` has
        no CAS anchor, so no run can ever delete it safely and counting it as
        outstanding makes the documented ``until ... --dry-run; do ... --apply;
        done`` loop spin forever, re-scanning the whole table each time. Those
        are surfaced under their own tally for manual handling instead."""
        return (self.orphan_found + self.dangling_found + self.stranded_found
                - self.skipped_no_cas_anchor)


# --------------------------------------------------------------------------- #
# Live I/O (DynamoDB)
# --------------------------------------------------------------------------- #
def make_table(table_name=None, region=None, endpoint_url=None):
    """Build the boto3 Table handle from args/env (same knobs as the app)."""
    table_name = table_name or os.environ.get("DYNAMODB_TABLE", "spec-server")
    # Honour AWS_DEFAULT_REGION / the profile region before falling back: passing
    # region_name explicitly OVERRIDES both, so defaulting straight to us-east-1
    # would silently retarget an operator who set only AWS_DEFAULT_REGION.
    region = (region or os.environ.get("AWS_REGION")
              or os.environ.get("AWS_DEFAULT_REGION") or "us-east-1")
    endpoint_url = endpoint_url or os.environ.get("DYNAMODB_ENDPOINT_URL")
    kwargs = {"region_name": region}
    if endpoint_url:
        kwargs["endpoint_url"] = endpoint_url
    resource = boto3.resource("dynamodb", **kwargs)
    return resource.Table(table_name)


def is_local_endpoint(endpoint_url: str | None) -> bool:
    """True only for an endpoint that is unambiguously a LOCAL DynamoDB.

    ``DYNAMODB_ENDPOINT_URL`` merely being SET is not evidence of a test
    environment: ``https://dynamodb.eu-west-1.amazonaws.com`` is a perfectly
    valid boto3 endpoint pointing straight at PRODUCTION. Since that variable
    gates the PITR precondition below, treating "set" as "local" would let a
    leftover shell/``.env`` value silently disable the only interlock standing
    between ``--apply`` and irreversible production deletes. So match the HOST
    explicitly and treat anything else as remote."""
    if not endpoint_url:
        return False
    try:
        host = (urlparse(endpoint_url).hostname or "").lower()
    except ValueError:
        # urlparse RAISES on a malformed bracketed host ("http://[::1]./").
        # Uncaught, that escapes main() as a traceback and exits 1 -- which the
        # runbook's exit table reads as "dry-run found something". Treat an
        # unparseable endpoint as NOT local, i.e. as a refusal.
        return False
    return host in LOCAL_ENDPOINT_HOSTS or host.endswith(".localhost")


def check_pitr_or_refuse(table) -> str | None:
    """Precondition for a prod ``--apply``: PointInTimeRecovery must be
    ``ENABLED`` on the table, since the CAS deletes/clears below are
    otherwise irreversible. Returns ``None`` when it is safe to proceed
    (including when ``DYNAMODB_ENDPOINT_URL`` points at DynamoDB *Local*, where
    there is no PITR to check and this is skipped so the tests still run), or
    a human-readable refusal reason string otherwise -- callers must treat
    any non-``None`` return (including a failure to even ask) as a refusal,
    never as a pass."""
    endpoint = os.environ.get("DYNAMODB_ENDPOINT_URL")
    if endpoint:
        if is_local_endpoint(endpoint):
            return None
        # Set, but NOT local: a custom/remote endpoint that may well be
        # production. Refuse rather than skip the recovery-net check.
        return (f"DYNAMODB_ENDPOINT_URL={endpoint!r} is not a local endpoint, "
                "so the PointInTimeRecovery precondition cannot be skipped")
    try:
        resp = table.meta.client.describe_continuous_backups(TableName=table.name)
    except Exception as exc:  # noqa: BLE001
        # Deliberately broad. The contract above is that a failure to even ASK
        # is a refusal; catching only ClientError lets NoCredentialsError /
        # EndpointConnectionError / ParamValidationError escape as a traceback
        # -- still fail-closed, but by accident rather than by design, and with
        # no readable reason for the operator.
        return f"could not verify PointInTimeRecovery status: {exc}"
    cbd = resp.get("ContinuousBackupsDescription", {})
    pitr = cbd.get("PointInTimeRecoveryDescription", {})
    status = pitr.get("PointInTimeRecoveryStatus")
    if status != "ENABLED":
        return f"PointInTimeRecovery is {status!r} (need 'ENABLED') on table {table.name!r}"
    print(f"PointInTimeRecovery: ENABLED on {table.name!r} "
         f"(earliest_restorable={pitr.get('EarliestRestorableDateTime')} "
         f"latest_restorable={pitr.get('LatestRestorableDateTime')})")
    return None


def project_exists(table, project: str) -> bool:
    """Direct, consistent check that a project partition actually exists,
    via its ``META`` item -- used by ``main()`` to reject a typo'd
    ``--project`` before running (Blocker 1: an empty scope must never look
    like a clean bill of health)."""
    resp = table.get_item(Key={"PK": K.pk(project), "SK": K.project_sk()},
                          ConsistentRead=True)
    return "Item" in resp


def scan_all_items(table, project: str | None = None):
    """Yield every item in scope via ONE paginated read, following
    ``LastEvaluatedKey``/pagination to completion so nothing is missed.

    PARTITION-CLOSURE INVARIANT: classification below is only sound because
    the yielded item set is CLOSED under partition -- for every child/edge it
    sees, the base ``type=task`` item that would prove it live is ALSO in the
    set (whole partitions are included or excluded, never split). Any future
    filter NARROWER than a whole partition (e.g. filtering by ``type`` to cut
    memory) would drop base items out of ``live_task_index`` while their
    children stayed in, and turn every surviving live task's children into
    false-positive orphans -- that is one line away from mass data loss, so
    don't add one.

    ``--project`` is a blast-radius control. When given, it scopes to exactly
    one partition -- since ``PK`` IS the partition key, this is a ``Query`` on
    ``PK`` (RCU proportional to that one project, not the whole table, and far
    less contention with the live API) rather than a full-table ``Scan`` with
    a filter. The unscoped (default, every-project) case has no partition to
    query against, so it stays a full ``Scan``. Either way the key is bound
    via ``boto3.dynamodb.conditions.Key`` into ``ExpressionAttributeValues``
    -- never string-formatted into the expression, the DynamoDB analogue of
    parameterised SQL.

    NOR A ``ProjectionExpression``. The warning above is usually read as being
    about row filters, but a projection breaks classification just as badly and
    more quietly: drop ``type`` and nothing classifies, drop ``dst``/``src``
    and shape 2 goes blind, drop ``public_id`` and a marker-bearing pubid stops
    being indexed as live, drop ``created_at`` and EVERY delete loses its CAS
    anchor. Retain whole items."""
    if project:
        kwargs = {"KeyConditionExpression": Key("PK").eq(K.pk(project))}
        while True:
            resp = table.query(**kwargs)
            for item in resp.get("Items", []):
                yield item
            last = resp.get("LastEvaluatedKey")
            if not last:
                return
            kwargs["ExclusiveStartKey"] = last
    else:
        kwargs = {}
        while True:
            resp = table.scan(**kwargs)
            for item in resp.get("Items", []):
                yield item
            last = resp.get("LastEvaluatedKey")
            if not last:
                return
            kwargs["ExclusiveStartKey"] = last


def _task_is_live(table, pk: str, pubid: str) -> bool:
    """Consistent, direct check that a task base item exists RIGHT NOW --
    never trusts the Scan snapshot. Used both to classify (candidates) and,
    critically, to re-verify immediately before every delete/clear.

    PRESENCE IS PROOF OF LIFE: deliberately does NOT require ``type == "task"``.
    This is the pre-write guard, so it must fail SAFE (keep the data) rather
    than fail strict (delete it). A base item present but missing/altered
    ``type`` is exactly the kind of table an operator reaches for this script
    over, and treating it as dead would delete that live task's entire child
    collection. See :func:`live_task_index` for the full reasoning."""
    resp = table.get_item(Key={"PK": pk, "SK": K.task_sk(pubid)},
                          ConsistentRead=True)
    return bool(resp.get("Item"))


def _any_candidate_live(table, pk: str, candidates: list[str]) -> bool:
    return any(_task_is_live(table, pk, c) for c in candidates)


def _clear_stranded_superseded_by(table, pk: str, task_sk: str,
                                  expected_by: str) -> bool:
    """REMOVE a stranded ``superseded_by`` pointer, using the SAME conditional
    semantics as ``DynamoBackend._clear_stranded_superseded_by``
    (app/storage/dynamo.py:942): conditional on the pointer still naming the
    expected (now-deleted) pubid, so a task re-superseded by someone else in
    the meantime is left alone. Returns False (no-op, not an error) on a
    failed condition. Deliberately touches ONLY ``superseded_by`` -- ``status``
    stays exactly as it is; see the module docstring, Shape 3."""
    try:
        table.update_item(
            Key={"PK": pk, "SK": task_sk},
            UpdateExpression="REMOVE #sb",
            ConditionExpression="#sb = :by",
            ExpressionAttributeNames={"#sb": "superseded_by"},
            ExpressionAttributeValues={":by": expected_by},
        )
        return True
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
            return False
        raise


def _delete_child_if_unchanged(table, pk: str, sk: str, created_at) -> bool:
    """Delete a shape-1/shape-2 child item (``task_note``/``commit``/
    ``relation``/``relation_in``) via a true compare-and-swap on its OWN
    ``created_at`` -- the value captured in memory at classification time,
    from the exact item the consistent re-read just confirmed still looks
    orphaned/dangling. This is what actually makes the delete atomic with
    respect to the item being deleted: the earlier ``_task_is_live`` re-read
    only rules out the base item reappearing, it says nothing about this
    child item itself being overwritten (or a same-key item rewritten) in the
    window between the re-read and this call. Returns False (no-op, not an
    error) on a failed condition -- callers must tally that as
    ``skipped_changed_since_scan`` and leave the item alone, never widen the
    delete to compensate."""
    try:
        table.delete_item(
            Key={"PK": pk, "SK": sk},
            ConditionExpression="created_at = :seen",
            ExpressionAttributeValues={":seen": created_at},
        )
        return True
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
            return False
        raise


def _journal_finding(journal_fh, item: dict) -> None:
    """Append the FULL scanned item (already in memory -- no extra read) as
    one JSON object per line, BEFORE the delete/clear it precedes, so a crash
    mid-apply leaves a recoverable record of exactly what this run was about
    to do. ``default=str`` serialises the ``Decimal``/datetime values boto3's
    resource API hands back. No-op when no ``--journal`` path was given."""
    if journal_fh is None:
        return
    journal_fh.write(json.dumps(item, default=str) + "\n")
    journal_fh.flush()


class MaxDeletesExceeded(RuntimeError):
    """Raised by the ``--max-deletes`` fuse: total actionable findings would
    exceed the configured cap. Carries the partial :class:`Summary` (writes
    have NOT started yet -- this always fires before the first one)."""

    def __init__(self, summary: "Summary", limit: int) -> None:
        self.summary = summary
        self.limit = limit
        super().__init__(f"total findings exceed --max-deletes {limit}")


class JournalUnavailable(RuntimeError):
    """Raised when ``--journal`` cannot be opened. Distinct from
    :class:`ReconcileAborted` because NOTHING has been written yet -- this
    always fires before the first delete, so the operator must not be sent
    looking for partial work."""

    def __init__(self, summary: "Summary", path: str) -> None:
        self.summary = summary
        self.path = path
        super().__init__(f"cannot open journal {path!r}")


class ReconcileAborted(RuntimeError):
    """Raised when the write phase dies partway through ``--apply``. Carries
    the partial :class:`Summary` so the caller can still report exactly what
    happened rather than let the run look silently successful or silently
    vanish."""

    def __init__(self, summary: "Summary") -> None:
        self.summary = summary
        super().__init__("aborted after partial work")


def reconcile(table, *, apply: bool, project: str | None = None,
             log=print, journal_path: str | None = None,
             max_deletes: int = 500) -> Summary:
    """Scan once, classify into the three ghost shapes, then (in ``--apply``)
    fix each -- re-verifying with a consistent read immediately before every
    write, and CAS-ing the write itself against the item's own ``created_at``
    (shape 1/2) or ``superseded_by`` (shape 3) so it fails closed rather than
    destroy anything written after the scan. Returns a :class:`Summary`. In
    dry-run mode nothing is written and ``journal_path``/``max_deletes`` are
    ignored (there is nothing to journal or fuse against).

    NOTE FOR ANY OTHER CALLER: the PITR precondition and the
    ``DYNAMODB_ENDPOINT_URL`` locality check live in :func:`main`, NOT here.
    Calling ``reconcile(table, apply=True)`` directly therefore DELETES with no
    recovery-net check. Any new entry point must call
    :func:`check_pitr_or_refuse` first and treat any non-``None`` return as a
    refusal."""
    summary = Summary()

    # Dedup by (PK, SK): a Scan/Query can, in rare cases (page boundary +
    # concurrent write), surface the same key twice across pages.
    # Classification must only ever see each item once.
    items_by_key: dict[tuple, dict] = {}
    for item in scan_all_items(table, project=project):
        items_by_key[(item["PK"], item["SK"])] = item
    items = list(items_by_key.values())
    summary.scanned = len(items)

    live_index = live_task_index(items)
    summary.live_tasks = sum(len(v) for v in live_index.values())

    orphan_findings = []
    dangling_findings = []
    stranded_findings = []

    for it in items:
        pk = it["PK"]
        sk = it["SK"]
        itype = it.get("type")
        live_here = live_index.get(pk, set())

        if itype in TASK_CHILD_TYPES:
            candidates = candidate_owner_pubids(sk)
            if not candidates:
                # No recognisable owner segment at all -- we cannot PROVE this
                # is orphaned (see module docstring, Safety). Never delete
                # what we cannot parse; just tally and move on.
                summary.unparsed_children += 1
                log(f"  skip {itype} {sk} (in {pk}) -- SK has no recognisable "
                    "owner, cannot prove orphaned, leaving alone")
                continue
            if not any(c in live_here for c in candidates):
                # Shape 1: no candidate owner is live -> orphaned child.
                # Carry the item itself (for --journal) and its own
                # created_at (for the delete CAS below) -- both already in
                # memory, no extra read.
                orphan_findings.append({"pk": pk, "sk": sk, "type": itype,
                                        "candidates": candidates,
                                        "created_at": it.get("created_at"),
                                        "item": it})
                continue  # classified as shape 1; never also count as shape 2
            if itype in ("relation", "relation_in"):
                ref = it.get("dst") if itype == "relation" else it.get("src")
                if not ref:
                    # A relation item under a LIVE base carrying no dst/src to
                    # resolve. app/storage/dynamo.py:915-919 defends against
                    # exactly this row shape, so it is not hypothetical. We can
                    # neither prove it dangling nor prove it healthy -- leave it
                    # completely alone, but TALLY it, so `found=0` can never
                    # quietly mean "nothing this script knows how to look at".
                    summary.unclassified_relations += 1
                    log(f"  skip {itype} {sk} (in {pk}) -- no dst/src attribute "
                        "to resolve, cannot classify, leaving alone")
                elif ref not in live_here:
                    # Shape 2: own base is live, but the pubid this edge
                    # points at is gone.
                    dangling_findings.append({"pk": pk, "sk": sk,
                                              "type": itype, "ref": ref,
                                              "created_at": it.get("created_at"),
                                              "item": it})
            continue

        if itype == "task":
            sb = it.get("superseded_by")
            if sb and sb not in live_here:
                # Shape 3: a live task's superseded_by names a gone pubid.
                stranded_findings.append({"pk": pk, "task_sk": sk,
                                          "ref": sb, "item": it})
            continue

        if base_pubid_from_sk(sk) is not None:
            # A BASE item (TASK#<pubid>, no child suffix) that is present but
            # does not carry type="task". It still counts as LIVE for liveness
            # purposes (live_task_index indexed it by presence, so its children
            # are safe) -- but we cannot read its superseded_by with
            # confidence, so it is reported rather than classified.
            summary.malformed_base += 1
            log(f"  note: base item {sk} (in {pk}) has type={itype!r}, not "
                "'task' -- treated as LIVE (presence is proof of life); its "
                "children are left alone and it is not scanned for shape 3")
            continue

        if sk.startswith("TASK#"):
            # A TASK#-prefixed item whose type is missing or not one of the
            # recognised child types and not "task" either -- cannot be
            # classified into any of the three shapes, so it must never be
            # silently invisible to the summary (see the module docstring,
            # Blocker 1 -- found=0 must mean "nothing found", never "nothing
            # this script knows how to look at").
            summary.unknown_task_children += 1
            log(f"  note: unrecognised TASK#-prefixed item type={itype!r} "
                f"{sk} (in {pk}) -- not classified into any known shape")

    summary.orphan_found = len(orphan_findings)
    summary.dangling_found = len(dangling_findings)
    summary.stranded_found = len(stranded_findings)

    if not apply:
        # --- Dry-run: report only, write nothing. ``found`` counts here are
        # pre-verification UPPER BOUNDS -- see the module docstring. ------- #
        for f in orphan_findings:
            # INVARIANT: every entry here has >=1 candidate -- the
            # classification loop above `continue`s empty-candidate items
            # before they can ever reach orphan_findings.
            if f["created_at"] is None:
                # Apply the SAME no-CAS-anchor test the write phase applies, so
                # the dry-run does not promise an --apply that can never happen
                # (and so the documented run-until-clean loop terminates).
                summary.skipped_no_cas_anchor += 1
                log(f"  unactionable orphan {f['type']} {f['sk']} (in {f['pk']}) "
                    "-- no created_at, cannot CAS-delete, needs manual review")
                continue
            summary.orphan_actionable += 1
            log(f"  would-delete orphan {f['type']} {f['sk']} (in {f['pk']}) "
                f"owner-candidates={f['candidates']}")
        for f in dangling_findings:
            if f["created_at"] is None:
                summary.skipped_no_cas_anchor += 1
                log(f"  unactionable dangling {f['type']} {f['sk']} (in {f['pk']}) "
                    "-- no created_at, cannot CAS-delete, needs manual review")
                continue
            summary.dangling_actionable += 1
            log(f"  would-delete dangling {f['type']} {f['sk']} (in {f['pk']}) "
                f"-> missing task {f['ref']}")
        for f in stranded_findings:
            summary.stranded_actionable += 1
            log(f"  would-clear stranded superseded_by on task {f['task_sk']} "
                f"(in {f['pk']}) -> missing task {f['ref']}")
        return summary

    # --- --apply from here on: the --max-deletes fuse runs BEFORE the first
    # write, and the --journal file (if any) is opened for the whole write
    # phase, which is wrapped so an abort mid-way is reported, never silently
    # swallowed. -------------------------------------------------------- #
    # Open the journal FIRST, before the fuse and before any write: an
    # unwritable path must fail as its own refusal, not as a bare OSError that
    # escapes main() and surfaces as exit 1 -- which the runbook defines as
    # "aborted mid-write", sending the operator hunting for partial work that
    # never happened. Mode 0600 + O_NOFOLLOW: the journal holds FULL item
    # pre-images (note bodies, titles, commit shas), so it must not be
    # world-readable nor follow a planted symlink.
    journal_fh = None
    if journal_path:
        try:
            fd = os.open(journal_path,
                         os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW,
                         0o600)
            journal_fh = os.fdopen(fd, "a")
        except OSError as exc:
            print(f"FATAL: cannot open --journal {journal_path!r}: {exc} -- "
                  "refusing to start; NO items were written.", file=sys.stderr)
            raise JournalUnavailable(summary, journal_path) from exc

    # Fuse against what could ACTUALLY be written. Anchorless findings (no
    # created_at, so no CAS anchor) are never deleted, and counting them would
    # trip the fuse over writes that will never happen. Computed from the
    # findings directly, NOT from summary.skipped_no_cas_anchor -- in --apply
    # that counter is not populated until the write loop below, i.e. after
    # this fuse.
    _anchorless = sum(1 for f in orphan_findings + dangling_findings
                      if f["created_at"] is None)
    total_findings = (summary.orphan_found + summary.dangling_found
                      + summary.stranded_found - _anchorless)
    if total_findings > max_deletes:
        if journal_fh is not None:
            journal_fh.close()
        print(f"FATAL: actionable findings ({total_findings} = "
              f"orphan={summary.orphan_found} + dangling={summary.dangling_found} "
              f"+ stranded={summary.stranded_found} - anchorless={_anchorless}) "
              f"exceed --max-deletes "
              f"{max_deletes} -- aborting before any write. Review the "
              "dry-run output; re-run with a higher --max-deletes only once "
              "you have, or narrow --project.", file=sys.stderr)
        raise MaxDeletesExceeded(summary, max_deletes)

    try:
        try:
            # --- Shape 1: delete orphaned children ------------------------ #
            for f in orphan_findings:
                # INVARIANT: every entry here has >=1 candidate -- the
                # classification loop above `continue`s empty-candidate items
                # before they can ever reach orphan_findings, so a guard here
                # would read as live but could never fire. Do not re-add one.
                if _any_candidate_live(table, f["pk"], f["candidates"]):
                    summary.skipped_base_present += 1
                    log(f"  skip orphan {f['type']} {f['sk']} (in {f['pk']}) "
                        "-- an owner-candidate base now exists, leaving alone")
                    continue
                created_at = f["created_at"]
                if created_at is None:
                    # PERMANENTLY unactionable, not a transient race: with no
                    # created_at there is no CAS anchor, so no future run can
                    # ever delete this either. Tallied separately from
                    # skipped_changed_since_scan so the operator is not told to
                    # retry something that can never succeed.
                    summary.skipped_no_cas_anchor += 1
                    log(f"  skip orphan {f['type']} {f['sk']} (in {f['pk']}) "
                        "-- no created_at captured at scan time, cannot CAS "
                        "the delete, leaving alone (needs manual review)")
                    continue
                log(f"  deleting orphan {f['type']} {f['sk']} (in {f['pk']})")
                _journal_finding(journal_fh, f["item"])
                if _delete_child_if_unchanged(table, f["pk"], f["sk"], created_at):
                    summary.orphan_actionable += 1
                    log(f"  deleted orphan {f['type']} {f['sk']} (in {f['pk']})")
                else:
                    summary.skipped_changed_since_scan += 1
                    log(f"  skip orphan {f['type']} {f['sk']} (in {f['pk']}) "
                        "-- item changed since scan (created_at mismatch), "
                        "leaving alone")

            # --- Shape 2: delete dangling relation edges ------------------- #
            for f in dangling_findings:
                if _task_is_live(table, f["pk"], f["ref"]):
                    summary.skipped_base_present += 1
                    log(f"  skip dangling {f['type']} {f['sk']} (in {f['pk']}) "
                        f"-- referenced task {f['ref']} now exists, leaving alone")
                    continue
                created_at = f["created_at"]
                if created_at is None:
                    # See the orphan branch above: permanently unactionable.
                    summary.skipped_no_cas_anchor += 1
                    log(f"  skip dangling {f['type']} {f['sk']} (in {f['pk']}) "
                        "-- no created_at captured at scan time, cannot CAS "
                        "the delete, leaving alone (needs manual review)")
                    continue
                log(f"  deleting dangling {f['type']} {f['sk']} (in {f['pk']}) "
                    f"-> missing task {f['ref']}")
                _journal_finding(journal_fh, f["item"])
                if _delete_child_if_unchanged(table, f["pk"], f["sk"], created_at):
                    summary.dangling_actionable += 1
                    log(f"  deleted dangling {f['type']} {f['sk']} (in {f['pk']})")
                else:
                    summary.skipped_changed_since_scan += 1
                    log(f"  skip dangling {f['type']} {f['sk']} (in {f['pk']}) "
                        "-- item changed since scan (created_at mismatch), "
                        "leaving alone")

            # --- Shape 3: clear stranded superseded_by --------------------- #
            for f in stranded_findings:
                if _task_is_live(table, f["pk"], f["ref"]):
                    summary.skipped_base_present += 1
                    log(f"  skip stranded superseded_by on task {f['task_sk']} "
                        f"(in {f['pk']}) -- referenced task {f['ref']} now "
                        "exists, leaving alone")
                    continue
                log(f"  clearing stranded superseded_by on task {f['task_sk']} "
                    f"(in {f['pk']}) -> missing task {f['ref']}")
                _journal_finding(journal_fh, f["item"])
                if _clear_stranded_superseded_by(table, f["pk"], f["task_sk"], f["ref"]):
                    summary.stranded_actionable += 1
                    log(f"  cleared stranded superseded_by on task {f['task_sk']} "
                        f"(in {f['pk']})")
                else:
                    # Tally it: shapes 1 and 2 both count their CAS failures,
                    # and without this a summary reading "found=3 cleared=1"
                    # with every skipped_* at zero has an unexplained gap --
                    # in a script whose whole thesis is that the summary line
                    # is trustworthy.
                    summary.skipped_changed_since_scan += 1
                    log(f"  no-op stranded superseded_by on task {f['task_sk']} "
                        f"(in {f['pk']}) -- pointer changed since scan, "
                        "leaving alone")
        except Exception as exc:
            # Print the CAUSE, not just the tally: an operator whose --apply
            # dies on AccessDenied or throughput otherwise sees only counters
            # and has to guess why the run stopped.
            print(f"ABORTED AFTER PARTIAL WORK: {summary.as_line(applied=True)}",
                 file=sys.stderr)
            print(f"ABORTED BECAUSE: {exc!r}", file=sys.stderr)
            raise ReconcileAborted(summary) from exc
    finally:
        if journal_fh is not None:
            journal_fh.close()

    return summary


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def _parse_args(argv) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description="Clean up ghost relation data left by the pre-fix "
                    "delete_task bug (one-shot, re-runnable).",
    )
    p.add_argument("--dry-run", action="store_true",
                   help="Preview only (DEFAULT when --apply is absent); writes nothing.")
    p.add_argument("--apply", action="store_true",
                   help="Actually delete orphans/dangling edges and clear stranded pointers.")
    p.add_argument("--project", default=None,
                   help="Limit to one project slug (filters by PK). Default: every project.")
    p.add_argument("--journal", default=None, metavar="PATH",
                   help="In --apply, append the FULL scanned item for every "
                        "finding as one JSON line to PATH, immediately BEFORE "
                        "its delete/clear (default=str for Decimal/datetime). "
                        "Optional; ignored in dry-run (nothing is written).")
    p.add_argument("--max-deletes", type=int, default=500, metavar="N",
                   help="Blast-radius fuse: in --apply, abort with exit 2 "
                        "BEFORE any write if ACTIONABLE findings "
                        "(orphan+dangling+stranded, minus those with no "
                        "created_at to CAS against) exceed N. Default: 500.")
    return p.parse_args(argv)


def main(argv=None) -> int:
    args = _parse_args(sys.argv[1:] if argv is None else argv)
    apply = args.apply and not args.dry_run
    mode = "APPLY" if apply else "DRY-RUN"
    try:
        table = make_table()
    except ValueError as exc:
        # boto3 raises on a malformed endpoint (e.g. "http://[::1]./" ->
        # "Invalid IPv6 URL") BEFORE is_local_endpoint is ever consulted.
        # Uncaught, that escapes as a traceback and exits 1 -- which the exit
        # table reads as "dry-run found something". Refuse cleanly instead.
        print(f"FATAL: unusable endpoint/table configuration: {exc}",
              file=sys.stderr)
        return 2
    # Report the region actually in effect (make_table's resolution order),
    # not a second, differently-defaulted guess at it.
    region = table.meta.client.meta.region_name
    # Read the endpoint off the CLIENT, not the env var: modern botocore also
    # honours AWS_ENDPOINT_URL[_DYNAMODB], so an env-only banner can claim the
    # AWS default endpoint while boto3 talks to something else entirely.
    endpoint_env = table.meta.client.meta.endpoint_url
    endpoint = endpoint_env or "(AWS default endpoint)"
    scope = f"project={args.project}" if args.project else "project=ALL"
    print(f"== Ghost relation reconciliation [{mode}] {scope} ==  "
          f"table={table.name} region={region} endpoint={endpoint}")
    if region != "eu-west-1" and not is_local_endpoint(endpoint_env):
        print(f"NOTE: region={region!r} -- prod is 'eu-west-1'; double-check "
              "this is the region you intend to mutate.")

    if args.project and not project_exists(table, args.project):
        print(f"FATAL: no project '{args.project}' in table {table.name}",
             file=sys.stderr)
        return 2

    if apply:
        refusal = check_pitr_or_refuse(table)
        if refusal:
            print(f"FATAL: refusing --apply -- {refusal}", file=sys.stderr)
            return 2

    try:
        summary = reconcile(table, apply=apply, project=args.project,
                            journal_path=args.journal,
                            max_deletes=args.max_deletes)
    except MaxDeletesExceeded:
        return 2
    except JournalUnavailable:
        # Nothing was written -- a refusal, like the other preconditions.
        return 2
    except ReconcileAborted:
        # Its OWN code, distinct from "dry-run found something". Sharing exit 1
        # meant an --apply dying repeatedly inside the documented
        # `until ... --dry-run; do ... --apply; done` loop was invisible.
        return 3

    print(f"\n{mode}: {summary.as_line(applied=apply)}")

    if summary.scanned == 0:
        print("FATAL: scan returned 0 items -- the scope is wrong; this is "
              "NOT a clean result", file=sys.stderr)
        return 2

    if summary.skipped_no_cas_anchor:
        print(f"NOTE: {summary.skipped_no_cas_anchor} finding(s) have no "
              "created_at and so can never be CAS-deleted by this script. "
              "They are EXCLUDED from the exit status (otherwise a run-until-"
              "clean loop could never terminate) and need manual review -- "
              "journal them and delete by key by hand, or leave them.",
              file=sys.stderr)

    if not apply:
        remaining = summary.actionable_remaining
        if remaining == 0:
            # Say "clean" rather than offering to delete zero things: the
            # "re-run with --apply to delete the 0 ..." phrasing invites an
            # operator to run --apply on a table that needs nothing, and reads
            # as though work is outstanding when none is. The denominator on
            # the summary line above is what makes this claim trustworthy.
            print("CLEAN: nothing actionable -- no ghosts of any of the three "
                  "shapes remain that this script can safely act on.")
        else:
            print("DRY-RUN: nothing written. Re-run with --apply to delete the "
                  f"{summary.orphan_found} orphan child item(s), delete the "
                  f"{summary.dangling_found} dangling relation edge(s), and clear "
                  f"the {summary.stranded_found} stranded superseded_by pointer(s) "
                  "reported above.")
        # Scriptable "run until clean": any remaining finding is non-zero, so
        # a dry-run loop (`until script --dry-run; do script --apply; done`)
        # can rely on the exit code alone.
        return 1 if remaining > 0 else 0

    # --apply that achieved NOTHING while findings exist. This is the general
    # backstop against a classify/verify divergence: classification says N
    # findings, every pre-write re-read then refuses them, and the run reports
    # success -- so the documented `until --dry-run; do --apply || break; done`
    # loop spins forever issuing whole-table Scans. Any such divergence, named
    # or not yet discovered, now breaks the loop instead of hiding in it.
    # Anchorless findings are excluded here too, matching actionable_remaining
    # and the documented contract: they were never candidates for a write, so
    # not acting on them is correct rather than a divergence. (Unlike at the
    # fuse, this counter IS populated by now.)
    total_found = (summary.orphan_found + summary.dangling_found
                   + summary.stranded_found - summary.skipped_no_cas_anchor)
    total_acted = (summary.orphan_actionable + summary.dangling_actionable
                   + summary.stranded_actionable)
    if total_found > 0 and total_acted == 0:
        print(f"FATAL: --apply acted on NOTHING despite {total_found} actionable "
              "finding(s) -- every candidate was refused by the pre-write "
              "re-read or CAS. Re-running will not help; investigate first.",
              file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

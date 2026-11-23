#!/usr/bin/env python3
"""Backfill and repair the DynamoDB epic task markers (a0611675).

Why
---
On DynamoDB, "does epic E have open work" (the sprint policy's epic check,
``StorageBackend.epic_open_state``) is answered from base-table marker items,
``EPTASK#<epic>#<o|c>#<task_pubid>`` (``app/storage/epic_markers.py``): two
strongly consistent ``Limit 1`` queries instead of a read of the project's
whole task subtree. Every online task write moves its marker in the same
transaction, and the task item records the marker it owns (``eptask_sk``).

Tasks written BEFORE that change have no marker, so the adapter trusts the
markers only on a project whose META carries ``eptask_ready``. A project
created by the new code gets it at create. Every OLDER project falls back to
the capped subtree read (0c2f2109) until this script has backfilled it. Run it
once after the deploy that ships the markers (every Lambda instance must be
running the new code, or an old instance can write a task without moving its
marker), and again after any out-of-band write to a partition (a hand repair,
a partial restore). Postgres has nothing to reconcile: it answers from an
indexed EXISTS pair.

What it does
------------
For each project partition (``--project`` = one strong ``Query`` on
``P#<slug>``; default every project, one strong ``Scan``), with WHOLE items:

* ``unowned`` -- a ``type=task`` item whose ``eptask_sk`` is not the marker its
  epic and status need (absent on every legacy task; wrong after an old-code
  write). Fix: ONE transaction [Update the task: SET (or REMOVE, no epic)
  ``eptask_sk``, conditioned on the ``version``, ``status``, ``epic_key`` and
  ``eptask_sk`` it was read with; Put the needed marker; Delete the marker it
  named]. No version bump, no change entry: the marker is an index, not part
  of the task, and ``eptask_sk`` is pinned by every full-item task Put, so an
  online write from an older read cancels and re-reads instead of undoing it.
* ``missing`` -- a task that names the right marker, which does not exist.
  Fix: [ConditionCheck: the task still names it; Put the marker].
* ``stale`` -- a marker item no task names or needs (its task is gone, or
  names another marker) and no ``unowned`` fix deletes. Fix: [ConditionCheck:
  the task is absent or names another marker; Delete the marker]. A marker
  without a ``task_pubid`` is reported and left alone.

Every repair also carries a ConditionCheck on META: the project incarnation it
was read from, with no project delete under way. ``--apply`` is paced
(``--max-tx-per-s``, default 10) and the read pauses between pages, so a
backfill does not throttle live traffic on the project's partition.

Each repair is conditioned on what was read, so a write that landed after the
read makes it fail closed (``skipped_changed``), never overwrite. After an
``--apply`` in which a project needed nothing, or every repair of it landed,
its META gets ``eptask_ready`` (conditioned on the project incarnation read):
from then on the adapter reads markers only. A project with any skipped repair
is NOT marked; re-run.

Exit codes
----------
``0`` clean (dry run: nothing to repair and every project marked ready), or
``--apply`` repaired everything and every project is ready · ``1`` a dry run
found something to do, or an ``--apply`` skipped a repair or left a project
unmarked (re-run it) ·
``2`` REFUSED, nothing written (unknown ``--project``, PITR not verified, a
non-local ``DYNAMODB_ENDPOINT_URL``, ``--max-writes`` exceeded, nothing scanned)
· ``3`` ``--apply`` failed part-way (some repairs may have landed; re-run it).

Config: ``DYNAMODB_TABLE`` (default ``spec-server``), ``AWS_REGION``,
``DYNAMODB_ENDPOINT_URL`` (DynamoDB Local), exactly as the app.
"""
from __future__ import annotations

import argparse
import pathlib
import sys
import time
from dataclasses import dataclass, field

from boto3.dynamodb.conditions import Key
from botocore.exceptions import ClientError

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
import reconcile_ghost_relations as G  # noqa: E402  (shared table/PITR/endpoint checks)
from app.storage import epic_markers as EM  # noqa: E402
from app.storage import keys as K  # noqa: E402

SHAPES = ("unowned", "missing", "stale")


@dataclass
class Finding:
    shape: str
    pk: str
    pubid: str
    task: dict | None = None      # the task item as read (unowned/missing)
    marker_sk: str | None = None  # the marker to Put (unowned/missing) or Delete (stale)
    old_sk: str | None = None     # unowned: the marker the task named, to Delete


@dataclass
class Summary:
    scanned: int = 0
    projects: int = 0
    found: dict = field(default_factory=lambda: {s: 0 for s in SHAPES})
    repaired: dict = field(default_factory=lambda: {s: 0 for s in SHAPES})
    skipped_changed: int = 0
    skipped_unattributed: int = 0
    ready_before: int = 0
    marked_ready: int = 0

    @property
    def total_found(self) -> int:
        return sum(self.found.values())

    @property
    def total_repaired(self) -> int:
        return sum(self.repaired.values())

    def as_line(self) -> str:
        parts = [f"{s}={self.found[s]}/{self.repaired[s]}" for s in SHAPES]
        return (f"scanned={self.scanned} projects={self.projects} (found/repaired) "
                + " ".join(parts) + f" skipped_changed={self.skipped_changed} "
                f"skipped_unattributed={self.skipped_unattributed} "
                f"ready_before={self.ready_before} marked_ready={self.marked_ready}")


# --------------------------------------------------------------------------- #
# Pure classification (no I/O)
# --------------------------------------------------------------------------- #
def classify(items: list) -> list:
    """Findings for ONE partition's whole items."""
    meta = next((i for i in items if i.get("SK") == K.project_sk()), None)
    if meta is None:
        return []
    pk = meta["PK"]
    tasks = [i for i in items if i.get("type") == "task" and i.get("public_id")]
    markers = {i["SK"]: i for i in items
               if i.get("type") == EM.TYPE and str(i.get("SK", "")).startswith(
                   K.epic_task_family())}
    named = {t.get(EM.ATTR) for t in tasks if t.get(EM.ATTR)}
    # A marker some task NEEDS is never stale: the task's own repair puts it
    # (data-reviewer/reviewer P3: no double finding, one clean pass).
    wanted = {w for w in (EM.expected_sk(t) for t in tasks) if w}
    out, deleted = [], set()
    for t in tasks:
        want = EM.expected_sk(t)
        have = t.get(EM.ATTR) or None
        if have != want:
            # The Update is conditioned on ``eptask_sk = have``, so deleting
            # ``have`` is right even when it was not in this snapshot (P3).
            out.append(Finding("unowned", pk, t["public_id"], task=t, marker_sk=want,
                               old_sk=have))
            if have:
                deleted.add(have)
        elif want is not None and want not in markers:
            out.append(Finding("missing", pk, t["public_id"], task=t, marker_sk=want))
    for sk in sorted(set(markers) - named - deleted - wanted):
        # The marker's own ``task_pubid``, never a split of the key: a legacy
        # pubid may hold ``#``. A marker without one is reported, never
        # deleted (security P3-3): its task cannot be identified.
        out.append(Finding("stale", pk, markers[sk].get("task_pubid"), marker_sk=sk))
    return out


# --------------------------------------------------------------------------- #
# Writes (each ONE transaction conditioned on what was read)
# --------------------------------------------------------------------------- #
def _eq_or_absent(alias: str, value, vname: str, values: dict) -> str:
    """The attribute as read: a value pins equality; None pins "absent or
    NULL", the adapter's ``_pin_terms`` form (an import may store NULL)."""
    if value is None:
        values[":nulltype"] = "NULL"
        return f"(attribute_not_exists({alias}) OR attribute_type({alias}, :nulltype))"
    values[vname] = value
    return f"{alias} = {vname}"


def _incarnation_check(f: Finding, pid: str, table_name: str) -> dict:
    """Reliability P3: every repair also checks the project incarnation it was
    read from, and that no project delete is under way, so a repair landing
    after a delete's last read cannot strand an item under the slug."""
    return {"ConditionCheck": {
        "TableName": table_name, "Key": {"PK": f.pk, "SK": K.project_sk()},
        "ConditionExpression": "#pid = :pid AND attribute_not_exists(#dg)",
        "ExpressionAttributeNames": {"#pid": "public_id", "#dg": "deleting"},
        "ExpressionAttributeValues": {":pid": pid}}}


def actions_for(f: Finding, table_name: str, stale_task_sk: str | None = None) -> list:
    if f.shape == "unowned":
        t = f.task
        names = {"#v": "version", "#st": "status", "#e": "epic_key", "#a": EM.ATTR}
        values: dict = {}
        cond = " AND ".join([
            "attribute_exists(PK)",
            _eq_or_absent("#v", t.get("version"), ":v", values),
            _eq_or_absent("#st", t.get("status"), ":st", values),
            _eq_or_absent("#e", t.get("epic_key"), ":e", values),
            _eq_or_absent("#a", t.get(EM.ATTR), ":a", values),
        ])
        if f.marker_sk is not None:
            upd = "SET #a = :m"
            values[":m"] = f.marker_sk
        else:
            upd = "REMOVE #a"
        update = {"Update": {"TableName": table_name,
                             "Key": {"PK": f.pk, "SK": t["SK"]},
                             "UpdateExpression": upd, "ConditionExpression": cond,
                             "ExpressionAttributeNames": names}}
        if values:
            update["Update"]["ExpressionAttributeValues"] = values
        acts = [update]
        if f.marker_sk is not None:
            acts.append({"Put": {"TableName": table_name,
                                 "Item": EM.marker_item(f.pk, f.marker_sk, t)}})
        if f.old_sk and f.old_sk != f.marker_sk:   # unconditional: a no-op if absent
            acts.append({"Delete": {"TableName": table_name,
                                    "Key": {"PK": f.pk, "SK": f.old_sk}}})
        return acts
    if f.shape == "missing":
        return [
            {"ConditionCheck": {"TableName": table_name,
                                "Key": {"PK": f.pk, "SK": f.task["SK"]},
                                "ConditionExpression": "#a = :m",
                                "ExpressionAttributeNames": {"#a": EM.ATTR},
                                "ExpressionAttributeValues": {":m": f.marker_sk}}},
            {"Put": {"TableName": table_name,
                     "Item": EM.marker_item(f.pk, f.marker_sk, f.task)}},
        ]
    # stale: no task names it, at commit time. The pubid is the key's last
    # segment; a task that is not there passes ``attribute_not_exists``.
    return [
        {"ConditionCheck": {"TableName": table_name,
                            "Key": {"PK": f.pk, "SK": stale_task_sk or K.task_sk(f.pubid)},
                            "ConditionExpression": ("attribute_not_exists(PK) OR "
                                                    "attribute_not_exists(#a) OR #a <> :m"),
                            "ExpressionAttributeNames": {"#a": EM.ATTR},
                            "ExpressionAttributeValues": {":m": f.marker_sk}}},
        {"Delete": {"TableName": table_name, "Key": {"PK": f.pk, "SK": f.marker_sk}}},
    ]


class Aborted(RuntimeError):
    pass


#: Pause between read pages (performance P2-3): a strong 1 MB page is ~256 RCU,
#: so this keeps a backfill read under ~1,300 RCU/s on the live partition.
PAGE_PAUSE_S = 0.2


def _read_all(table, **kwargs):
    op = table.query if "KeyConditionExpression" in kwargs else table.scan
    while True:
        resp = op(ConsistentRead=True, **kwargs)
        yield from resp.get("Items", [])
        last = resp.get("LastEvaluatedKey")
        if not last:
            return
        kwargs["ExclusiveStartKey"] = last
        time.sleep(PAGE_PAUSE_S)


def _partitions(table, project):
    """Yield ``(pk, items)`` per project partition: whole items, strongly
    consistent, never a projection or a filter narrower than a partition."""
    if project:
        yield K.pk(project), list(_read_all(
            table, KeyConditionExpression=Key("PK").eq(K.pk(project))))
        return
    parts: dict = {}
    for it in _read_all(table):
        if str(it.get("PK", "")).startswith("P#"):
            parts.setdefault(it["PK"], []).append(it)
    yield from parts.items()


def _mark_ready(table, pk: str, pid: str) -> bool:
    try:
        table.update_item(Key={"PK": pk, "SK": K.project_sk()},
                          UpdateExpression="SET #r = :one",
                          ConditionExpression="#pid = :pid",
                          ExpressionAttributeNames={"#r": EM.READY_ATTR,
                                                    "#pid": "public_id"},
                          ExpressionAttributeValues={":one": 1, ":pid": pid})
        return True
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
            return False   # the project was deleted and re-created meanwhile
        raise


def reconcile(table, *, apply: bool, project: str | None = None,
              max_writes: int = 5000, max_tx_per_s: float = 10.0) -> Summary:
    summary = Summary()
    plans = []
    for pk, items in _partitions(table, project):
        summary.scanned += len(items)
        meta = next((i for i in items if i.get("SK") == K.project_sk()), None)
        if meta is None:
            continue
        summary.projects += 1
        ready = bool(meta.get(EM.READY_ATTR))
        summary.ready_before += int(ready)
        findings = classify(items)
        task_sks = {i["public_id"]: i["SK"] for i in items
                    if i.get("type") == "task" and i.get("public_id")}
        for f in findings:
            summary.found[f.shape] += 1
            print(f"  [{f.shape}] {pk} task={f.pubid} marker={f.marker_sk}")
        print(f"  {pk}: tasks={len(task_sks)} findings={len(findings)} "
              f"ready={'yes' if ready else 'no'}")
        plans.append((pk, meta.get("public_id"), ready, findings, task_sks))
    if not apply:
        return summary
    if summary.total_found > max_writes:
        print(f"FATAL: {summary.total_found} repairs exceed --max-writes {max_writes}; "
              "nothing written", file=sys.stderr)
        raise SystemExit(2)
    client = table.meta.client
    gap = 1.0 / max_tx_per_s if max_tx_per_s and max_tx_per_s > 0 else 0.0
    for pk, pid, ready, findings, task_sks in plans:
        clean = True
        for f in findings:
            if f.shape == "stale" and not f.pubid:
                summary.skipped_unattributed += 1
                clean = False
                print(f"  [stale] {pk} marker={f.marker_sk} names no task: left alone")
                continue
            if gap:
                time.sleep(gap)   # performance P2-3: pace writes on the live partition
            try:
                client.transact_write_items(TransactItems=[
                    *actions_for(f, table.name, task_sks.get(f.pubid)),
                    _incarnation_check(f, pid, table.name)])
                summary.repaired[f.shape] += 1
            except ClientError as exc:
                code = exc.response.get("Error", {}).get("Code", "")
                if code in ("TransactionCanceledException",
                            "ConditionalCheckFailedException"):
                    reasons = [r.get("Code") for r in
                               exc.response.get("CancellationReasons") or []]
                    if ("ConditionalCheckFailed" in reasons or "TransactionConflict"
                            in reasons or not reasons):
                        summary.skipped_changed += 1
                        clean = False
                        continue
                # The code only (security P3-2: an AccessDenied message carries
                # the caller's ARN, i.e. the account id).
                print(f"FATAL: repair failed ({code}) at {f.pk} {f.shape} "
                      f"task={f.pubid}", file=sys.stderr)
                print(summary.as_line())
                raise Aborted(code) from exc
        if clean and not ready and _mark_ready(table, pk, pid):
            summary.marked_ready += 1
    return summary


def _parse_args(argv) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Backfill/repair DynamoDB epic task markers.")
    p.add_argument("--dry-run", action="store_true",
                   help="Preview only (DEFAULT when --apply is absent); writes nothing.")
    p.add_argument("--apply", action="store_true",
                   help="Write the repairs and mark clean projects ready.")
    p.add_argument("--project", default=None, help="One project slug (default: every project).")
    p.add_argument("--max-writes", type=int, default=5000, metavar="N",
                   help="Refuse --apply (exit 2, nothing written) above N repairs.")
    p.add_argument("--max-tx-per-s", type=float, default=10.0, metavar="R",
                   help="Pace --apply to at most R repair transactions a second "
                        "(0 = unpaced).")
    return p.parse_args(argv)


def main(argv=None) -> int:
    args = _parse_args(sys.argv[1:] if argv is None else argv)
    apply = args.apply and not args.dry_run
    try:
        table = G.make_table()
    except ValueError as exc:
        print(f"FATAL: unusable endpoint/table configuration: {exc}", file=sys.stderr)
        return 2
    endpoint = table.meta.client.meta.endpoint_url
    print(f"== Epic marker reconcile [{'APPLY' if apply else 'DRY-RUN'}] "
          f"project={args.project or 'ALL'} table={table.name} endpoint={endpoint}")
    if args.project and not G.project_exists(table, args.project):
        print(f"FATAL: no project '{args.project}' in table {table.name}", file=sys.stderr)
        return 2
    if apply:
        refusal = G.check_pitr_or_refuse(table)
        if refusal:
            print(f"FATAL: refusing --apply -- {refusal}", file=sys.stderr)
            return 2
    try:
        summary = reconcile(table, apply=apply, project=args.project,
                            max_writes=args.max_writes, max_tx_per_s=args.max_tx_per_s)
    except SystemExit as exc:
        return int(exc.code)
    except Aborted:
        return 3
    print(summary.as_line())
    if summary.scanned == 0:
        print("FATAL: nothing scanned -- the scope is wrong; this is NOT clean",
              file=sys.stderr)
        return 2
    if not apply:
        return 1 if (summary.total_found or summary.ready_before < summary.projects) else 0
    if summary.skipped_changed or summary.skipped_unattributed:
        print(f"NOTE: {summary.skipped_changed} repair(s) lost their condition (the item "
              f"changed after the read) and {summary.skipped_unattributed} marker(s) name "
              "no task; those projects are NOT marked ready. Re-run (and inspect any "
              "unattributed marker by hand).", file=sys.stderr)
        return 1
    if summary.ready_before + summary.marked_ready < summary.projects:
        print("NOTE: a project could not be marked ready (re-created during the run); "
              "re-run.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

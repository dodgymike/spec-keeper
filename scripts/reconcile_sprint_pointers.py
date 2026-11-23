#!/usr/bin/env python3
"""Repair sprint-membership POINTER drift on DynamoDB (SPRINT-15, L7).

Why
---
On DynamoDB a task's or epic's current sprint is stored twice: on the entity
(``sprint_key`` on ``TASK#<pubid>``; the ``sprint_keys`` set on ``EPIC#<key>``)
and as a ``SPITEM#<sprint>#<T|E>#<pubid>`` pointer item that the sprint's reads
use (``?sprint=`` filter, ``GET /sprints/{key}/items``, progress, and the
SPRINT-9 close sweep). Every online path writes both in ONE transaction, and
the SPRINT-15 import keeps a new task and its pointer in one chunk, so they
cannot drift there. They CAN drift after an out-of-band write: a
non-transactional batch import, a hand repair, a restore of part of a
partition. Drift is silent:

* **missing pointer** (the entity names sprint S, no pointer) -- the task drops
  out of the ``?sprint=S`` filter and progress, and the close sweep never sees
  it, so closing S leaves an open task in a closed sprint;
* **stale pointer** (a pointer whose task or epic is gone, or names another
  sprint) -- readers already skip it (and log ``pointer_drift``), but it costs
  a read on every sprint read.

Postgres has nothing to reconcile: the membership IS ``tasks.sprint_id`` /
``epic_sprints``, so there is no second copy to drift. This script is
DynamoDB-only, like ``reconcile_ghost_relations.py``, and follows its
conventions (dry-run default, PITR precondition, blast-radius fuse, exit codes).

Run it after ``scripts/copy_backend.py`` into a DynamoDB destination and after
any out-of-band write to a project's partition.

What it does
------------
For each project partition (``--project`` = one ``Query`` on ``P#<slug>``;
default every project, one ``Scan``), with WHOLE items, it classifies:

* ``missing_task`` -- a ``type=task`` item with ``sprint_key`` S and no
  ``SPITEM#S#T#<pubid>``. Fix: ONE transaction [ConditionCheck: the task still
  names S with the same ``sprint_entered_at``; Put the pointer
  (``attribute_not_exists``), ``joined_at`` = the task's ``sprint_entered_at``].
* ``stale_task`` -- a task pointer whose task is absent or names another
  sprint. Fix: [ConditionCheck: the task is still absent or still not in S;
  Delete the pointer, conditioned on the ``joined_at`` it was read with].
* ``missing_epic`` / ``stale_epic`` -- the same for epics (``sprint_keys``;
  a missing pointer gets the epic's ``created_at`` as ``joined_at``, the
  fallback the readers already use).
* ``unknown_sprint`` -- a task or epic naming a sprint with no ``SPRINT#``
  item of this project: REPORTED ONLY, never changed (moving the task is a
  decision, not a repair). A POINTER is judged only against its entity (stale
  or fine), whatever its sprint.

Only items of the live project incarnation are considered (``project_public_id``
equal to ``META.public_id`` for pointers); others are reported as
``skipped_foreign``. Each repair is conditioned on what was read, so a write
that landed after the read makes it fail closed (``skipped_changed``), never
overwrite. Nothing bumps a task version or writes a change entry: the pointer
is an index, not part of the task.

Exit codes
----------
``0`` clean, or ``--apply`` repaired everything it found · ``1`` a dry run found
something to repair, or an ``--apply`` skipped any repair (its item changed
after the read: re-run the dry run) ·
``2`` REFUSED, nothing written (unknown ``--project``, PITR not verified, a
non-local ``DYNAMODB_ENDPOINT_URL``, ``--max-writes`` exceeded, nothing scanned)
· ``3`` ``--apply`` failed part-way (some repairs landed; re-run it).

Config: ``DYNAMODB_TABLE`` (default ``spec-server``), ``AWS_REGION``,
``DYNAMODB_ENDPOINT_URL`` (DynamoDB Local), exactly as the app.
"""
from __future__ import annotations

import argparse
import pathlib
import sys
from dataclasses import dataclass, field

from botocore.exceptions import ClientError

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
import reconcile_ghost_relations as G  # noqa: E402  (shared table/PITR/endpoint checks)
from app.storage import keys as K  # noqa: E402
from app.storage.status_clock import is_trackable  # noqa: E402

SHAPES = ("missing_task", "stale_task", "missing_epic", "stale_epic")


@dataclass
class Finding:
    shape: str
    pk: str
    sprint: str
    pubid: str
    entity_sk: str | None      # TASK#/EPIC# SK, or None when the entity is absent
    pointer_joined_at: str | None = None
    entity_marker: str | None = None   # the CONDITION value: sprint_entered_at (task,
                                       # may be absent) / created_at (epic)
    joined_fallback: str | None = None  # joined_at when the marker is absent


@dataclass
class Summary:
    scanned: int = 0
    projects: int = 0
    found: dict = field(default_factory=lambda: {s: 0 for s in SHAPES})
    repaired: dict = field(default_factory=lambda: {s: 0 for s in SHAPES})
    unknown_sprint: int = 0
    skipped_foreign: int = 0
    skipped_changed: int = 0

    @property
    def total_found(self) -> int:
        return sum(self.found.values())

    @property
    def total_repaired(self) -> int:
        return sum(self.repaired.values())

    def as_line(self) -> str:
        parts = [f"{s}={self.found[s]}/{self.repaired[s]}" for s in SHAPES]
        return (f"scanned={self.scanned} projects={self.projects} (found/repaired) "
                + " ".join(parts) + f" unknown_sprint={self.unknown_sprint} "
                f"skipped_foreign={self.skipped_foreign} "
                f"skipped_changed={self.skipped_changed}")


# --------------------------------------------------------------------------- #
# Pure classification (no I/O)
# --------------------------------------------------------------------------- #
def classify(items: list) -> tuple[list, dict]:
    """Findings for ONE partition's whole items. Returns ``(findings, notes)``
    with ``notes`` = ``{"unknown_sprint": n, "skipped_foreign": n}``."""
    meta = next((i for i in items if i.get("SK") == K.project_sk()), None)
    notes = {"unknown_sprint": 0, "skipped_foreign": 0}
    if meta is None:
        return [], notes
    pid = meta.get("public_id")
    pk = meta["PK"]
    sprints = {i.get("key") for i in items
               if i.get("type") == "sprint" and i.get("project_public_id") == pid}
    tasks = {i["public_id"]: i for i in items
             if i.get("type") == "task" and is_trackable(i.get("public_id"))}
    epics = {i["public_id"]: i for i in items
             if i.get("type") == "epic" and is_trackable(i.get("public_id"))}
    pointers = {}
    for i in items:
        if i.get("type") != "sprint_item":
            continue
        if i.get("project_public_id") != pid:
            notes["skipped_foreign"] += 1
            continue
        pointers[(i.get("sprint_key"), i.get("entity_type"), i.get("entity_pubid"))] = i
    out = []
    for pub, t in tasks.items():
        s = t.get("sprint_key")
        if not s:
            continue
        if s not in sprints:
            notes["unknown_sprint"] += 1
            continue
        if (s, "task", pub) not in pointers:
            out.append(Finding("missing_task", pk, s, pub, t["SK"],
                               entity_marker=t.get("sprint_entered_at"),
                               joined_fallback=t.get("created_at")))
    for pub, e in epics.items():
        for s in sorted(e.get("sprint_keys") or ()):
            if s not in sprints:
                notes["unknown_sprint"] += 1
                continue
            if (s, "epic", pub) not in pointers:
                out.append(Finding("missing_epic", pk, s, pub, e["SK"],
                                   entity_marker=e.get("created_at")))
    for (s, et, pub), p in pointers.items():
        if et == "task":
            t = tasks.get(pub)
            if t is None or t.get("sprint_key") != s:
                out.append(Finding("stale_task", pk, s, pub,
                                   t["SK"] if t is not None else None,
                                   pointer_joined_at=p.get("joined_at")))
        elif et == "epic":
            e = epics.get(pub)
            if e is None or s not in (e.get("sprint_keys") or ()):
                out.append(Finding("stale_epic", pk, s, pub,
                                   e["SK"] if e is not None else None,
                                   pointer_joined_at=p.get("joined_at")))
    return out, notes


# --------------------------------------------------------------------------- #
# Writes (each ONE transaction conditioned on what was read)
# --------------------------------------------------------------------------- #
# Native values: the Table's ``meta.client`` (a resource client) serialises
# them itself, as for every other call this script makes.
def _key(pk: str, sk: str) -> dict:
    return {"PK": pk, "SK": sk}


def _vals(d: dict) -> dict:
    return dict(d)


def _code(f: Finding) -> str:
    return "T" if f.shape.endswith("_task") else "E"


def actions_for(f: Finding, pid: str, table_name: str) -> list:
    psk = f"SPITEM#{f.sprint}#{_code(f)}#{f.pubid}"
    if f.shape == "missing_task":
        cond = "#sk = :s AND " + ("#se = :se" if f.entity_marker is not None
                                  else "attribute_not_exists(#se)")
        vals = {":s": f.sprint,
                **({":se": f.entity_marker} if f.entity_marker is not None else {})}
        check = {"ConditionCheck": {
            "TableName": table_name, "Key": _key(f.pk, f.entity_sk),
            "ConditionExpression": cond,
            "ExpressionAttributeNames": {"#sk": "sprint_key", "#se": "sprint_entered_at"},
            "ExpressionAttributeValues": _vals(vals)}}
    elif f.shape == "missing_epic":
        check = {"ConditionCheck": {
            "TableName": table_name, "Key": _key(f.pk, f.entity_sk),
            "ConditionExpression": "contains(#sp, :s) AND #pub = :pub",
            "ExpressionAttributeNames": {"#sp": "sprint_keys", "#pub": "public_id"},
            "ExpressionAttributeValues": _vals({":s": f.sprint, ":pub": f.pubid})}}
    elif f.shape == "stale_task":
        check = {"ConditionCheck": {
            "TableName": table_name, "Key": _key(f.pk, K.task_sk(f.pubid)),
            "ConditionExpression": ("attribute_not_exists(PK) OR "
                                    "attribute_not_exists(#sk) OR #sk <> :s"),
            "ExpressionAttributeNames": {"#sk": "sprint_key"},
            "ExpressionAttributeValues": _vals({":s": f.sprint})}}
    else:  # stale_epic
        check = None if f.entity_sk is None else {"ConditionCheck": {
            "TableName": table_name, "Key": _key(f.pk, f.entity_sk),
            "ConditionExpression": ("attribute_not_exists(PK) OR #pub <> :pub OR "
                                    "NOT contains(#sp, :s)"),
            "ExpressionAttributeNames": {"#sp": "sprint_keys", "#pub": "public_id"},
            "ExpressionAttributeValues": _vals({":s": f.sprint, ":pub": f.pubid})}}
    if f.shape.startswith("missing"):
        pointer = {"PK": f.pk, "SK": psk, "type": "sprint_item",
                   "project_public_id": pid, "sprint_key": f.sprint,
                   "entity_type": "task" if _code(f) == "T" else "epic",
                   "entity_pubid": f.pubid,
                   "joined_at": _joined(f.entity_marker or f.joined_fallback)}
        write = {"Put": {"TableName": table_name, "Item": _vals(pointer),
                         "ConditionExpression": "attribute_not_exists(PK)"}}
    else:
        if f.pointer_joined_at is None:
            cond, vals = "attribute_exists(PK) AND attribute_not_exists(#j)", {}
        else:
            cond, vals = "attribute_exists(PK) AND #j = :j", {":j": f.pointer_joined_at}
        write = {"Delete": {"TableName": table_name, "Key": _key(f.pk, psk),
                            "ConditionExpression": cond,
                            "ExpressionAttributeNames": {"#j": "joined_at"},
                            **({"ExpressionAttributeValues": _vals(vals)} if vals else {})}}
    return [a for a in (check, write) if a is not None]


def _joined(marker) -> str:
    """A pointer's ``joined_at`` in ``keys.interval_ts`` form, from the
    entity's ISO timestamp (the readers' fallback when it is unparsable)."""
    from datetime import datetime, timezone
    try:
        dt = datetime.fromisoformat(str(marker))
    except (TypeError, ValueError):
        dt = datetime.now(timezone.utc)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return K.interval_ts(dt)


class Aborted(RuntimeError):
    pass


def _partitions(table, project):
    """Yield ``(pk, items)`` per project partition (whole items, never a
    projection or filter narrower than a partition)."""
    if project:
        yield K.pk(project), list(G.scan_all_items(table, project))
        return
    parts: dict = {}
    for it in G.scan_all_items(table, None):
        if str(it.get("PK", "")).startswith("P#"):
            parts.setdefault(it["PK"], []).append(it)
    yield from parts.items()


def reconcile(table, *, apply: bool, project: str | None = None,
              max_writes: int = 500) -> Summary:
    summary = Summary()
    plans = []
    for pk, items in _partitions(table, project):
        summary.scanned += len(items)
        meta = next((i for i in items if i.get("SK") == K.project_sk()), None)
        if meta is None:
            continue
        summary.projects += 1
        findings, notes = classify(items)
        summary.unknown_sprint += notes["unknown_sprint"]
        summary.skipped_foreign += notes["skipped_foreign"]
        for f in findings:
            summary.found[f.shape] += 1
            print(f"  [{f.shape}] {pk} sprint={f.sprint} entity={f.pubid}")
        plans.append((meta.get("public_id"), findings))
    if not apply:
        return summary
    if summary.total_found > max_writes:
        print(f"FATAL: {summary.total_found} repairs exceed --max-writes {max_writes}; "
              "nothing written", file=sys.stderr)
        raise SystemExit(2)
    client = table.meta.client
    for pid, findings in plans:
        for f in findings:
            try:
                client.transact_write_items(TransactItems=actions_for(f, pid, table.name))
                summary.repaired[f.shape] += 1
            except ClientError as exc:
                code = exc.response.get("Error", {}).get("Code", "")
                if code in ("TransactionCanceledException",
                            "ConditionalCheckFailedException"):
                    reasons = [r.get("Code") for r in
                               exc.response.get("CancellationReasons") or []]
                    if "ConditionalCheckFailed" in reasons or not reasons:
                        summary.skipped_changed += 1
                        continue
                print(f"FATAL: repair failed ({code}: "
                      f"{exc.response.get('Error', {}).get('Message', '')[:200]}) at "
                      f"{f.pk} {f.shape} sprint={f.sprint} entity={f.pubid}", file=sys.stderr)
                print(summary.as_line())
                raise Aborted(code) from exc
    return summary


def _parse_args(argv) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Repair DynamoDB sprint pointer drift.")
    p.add_argument("--dry-run", action="store_true",
                   help="Preview only (DEFAULT when --apply is absent); writes nothing.")
    p.add_argument("--apply", action="store_true", help="Write the repairs.")
    p.add_argument("--project", default=None, help="One project slug (default: every project).")
    p.add_argument("--max-writes", type=int, default=500, metavar="N",
                   help="Refuse --apply (exit 2, nothing written) above N repairs.")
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
    print(f"== Sprint pointer reconcile [{'APPLY' if apply else 'DRY-RUN'}] "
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
                            max_writes=args.max_writes)
    except SystemExit as exc:
        return int(exc.code)
    except Aborted:
        return 3
    print(summary.as_line())
    if summary.scanned == 0:
        print("FATAL: nothing scanned -- the scope is wrong; this is NOT clean",
              file=sys.stderr)
        return 2
    if summary.unknown_sprint:
        print(f"NOTE: {summary.unknown_sprint} membership(s) name a sprint this project "
              "does not have; reported only (move them by PATCH).", file=sys.stderr)
    if not apply:
        return 1 if summary.total_found else 0
    if summary.skipped_changed:
        print(f"NOTE: {summary.skipped_changed} repair(s) lost their condition (the item "
              "changed after the read); re-run the dry run.", file=sys.stderr)
    if summary.total_found and summary.total_repaired == 0:
        print("FATAL: --apply repaired NOTHING despite findings (every repair lost its "
              "condition); investigate before re-running.", file=sys.stderr)
        return 1
    # data-reviewer F2: 0 means everything found was repaired.
    return 1 if summary.skipped_changed else 0


if __name__ == "__main__":
    raise SystemExit(main())

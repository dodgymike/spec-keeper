#!/usr/bin/env python3
"""Idempotent, dry-run-first backfill of the ``client_changed_at`` markers (PORTAL-2).

Why
---
Migration q16 introduced a nullable ``client_changed_at`` marker on every project,
epic and task (DynamoDB: an attribute on the project META / ``EPIC#`` / ``TASK#``
item). Rows written before it have no marker = "unknown", and a client-scoped read
of such a task FAILS CLOSED: the client sees no status history and no notes. Human
decision (2026-11-21): for data that already exists, the hand-over time is the
backfill time; clients see history and notes from the backfill onward.

What it does
------------
One timestamp ``T`` is taken ONCE at the start of the run (UTC clock of the machine
running the script). Then, per project (``--project`` limits it):

* default: every project, epic and task WITHOUT a marker gets ``T``. The write is
  conditional, so a marker the live server sets concurrently is never overwritten
  (Postgres ``WHERE client_changed_at IS NULL``; DynamoDB ``attribute_exists(PK)
  AND attribute_not_exists(client_changed_at)``, ConditionalCheckFailed = already
  stamped). A second run changes nothing.
* ``--all``: the roll-forward re-stamp after a rollback (see the q16/r17 migration
  docstrings): EVERY marker is raised to ``T``, but never moved BACKWARDS
  (``IS NULL OR < T`` / ``attribute_not_exists(m) OR m < :T``). The stored DynamoDB
  format is ``datetime.isoformat()`` of a UTC-aware value, which sorts lexically,
  so the condition compares strings in the stored format.

DRY RUN unless ``--apply``: reads and prints, per project, the counts per level
that WOULD change; writes nothing. ``--apply`` prints the counts actually changed.
Task versions are NOT bumped (a marker is not a task edit: no spurious 412s).

Config (same knobs as the app)
------------------------------
* ``STORAGE_BACKEND`` = ``postgres`` (default) | ``dynamodb``.
* Postgres: ``DATABASE_URL`` (never printed).
* DynamoDB: ``DYNAMODB_TABLE`` (default ``spec-server``), ``AWS_REGION`` (default
  ``us-east-1``), ``DYNAMODB_ENDPOINT_URL`` (optional). Projects are listed from
  GSI5 and each partition is read with bounded ``Query``s; there is NO table Scan.
  (The sibling ``backfill_relation_mirrors.py`` does Scan; this one does not.)

Exit codes: 0 done (or dry run complete); 1 a write failed; 2 bad config/usage
(unknown backend, unknown ``--project``). Never run ``--all`` outside a roll-forward:
it hides MORE history. See ``scripts/README-backfill-client-markers.md``.
"""
from __future__ import annotations

import argparse
import os
import pathlib
import sys
from datetime import datetime, timezone

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
from app.storage import clients as CL  # noqa: E402
from app.storage import keys as K  # noqa: E402

LEVELS = ("projects", "epics", "tasks")
_PG_TABLES = {"projects": "projects", "epics": "epics", "tasks": "tasks"}  # fixed names only


class ConfigError(Exception):
    """Bad configuration or usage (exit 2). The message never carries a secret."""


def new_run_ts() -> datetime:
    """The ONE run timestamp (server-style UTC clock)."""
    return datetime.now(timezone.utc)


def _needs(marker_dt, run_ts: datetime, restamp_all: bool) -> bool:
    if marker_dt is None:
        return True
    return restamp_all and marker_dt < run_ts


# --------------------------------------------------------------------------- #
# Postgres
# --------------------------------------------------------------------------- #
class PostgresStore:
    def __init__(self, engine):
        self.engine = engine

    def projects(self, only):
        import sqlalchemy as sa
        sql = "SELECT id, slug FROM projects"
        params = {}
        if only:
            sql += " WHERE slug = :slug"
            params["slug"] = only
        with self.engine.connect() as c:
            return [(r.id, r.slug) for r in c.execute(sa.text(sql + " ORDER BY slug"), params)]

    @staticmethod
    def _where(level, restamp_all):
        key = "id" if level == "projects" else "project_id"
        cond = "client_changed_at IS NULL"
        if restamp_all:
            cond += " OR client_changed_at < :ts"
        return f"{key} = :pid AND ({cond})"

    def count(self, pid, level, ts, restamp_all) -> int:
        import sqlalchemy as sa
        sql = (f"SELECT count(*) FROM {_PG_TABLES[level]} "
               f"WHERE {self._where(level, restamp_all)}")
        params = {"pid": pid, **({"ts": ts} if restamp_all else {})}
        with self.engine.connect() as c:
            return int(c.execute(sa.text(sql), params).scalar_one())

    def stamp(self, pid, level, ts, restamp_all) -> int:
        import sqlalchemy as sa
        sql = (f"UPDATE {_PG_TABLES[level]} SET client_changed_at = :ts "
               f"WHERE {self._where(level, restamp_all)}")
        with self.engine.begin() as c:
            return int(c.execute(sa.text(sql), {"pid": pid, "ts": ts}).rowcount)


# --------------------------------------------------------------------------- #
# DynamoDB
# --------------------------------------------------------------------------- #
class DynamoStore:
    def __init__(self, table):
        self.table = table

    def _query(self, **kw):
        while True:
            resp = self.table.query(**kw)
            yield from resp.get("Items", [])
            last = resp.get("LastEvaluatedKey")
            if not last:
                return
            kw["ExclusiveStartKey"] = last

    def projects(self, only):
        from boto3.dynamodb.conditions import Key
        if only:
            it = self.table.get_item(Key={"PK": K.pk(only), "SK": K.project_sk()}).get("Item")
            return [(only, only)] if it and it.get("type") == "project" else []
        rows = list(self._query(IndexName=K.GSI5,
                                KeyConditionExpression=Key("GSI5PK").eq(K.gsi5_pk())))
        return sorted((r["slug"], r["slug"]) for r in rows)

    def candidates(self, slug, level, ts, restamp_all):
        """Yield the (SK, stored marker) of every item at ``level`` that needs a stamp."""
        from boto3.dynamodb.conditions import Attr, Key
        if level == "projects":
            items = [self.table.get_item(Key={"PK": K.pk(slug), "SK": K.project_sk()},
                                         ConsistentRead=True).get("Item")]
        else:
            prefix, typ = ("EPIC#", "epic") if level == "epics" else ("TASK#", "task")
            items = self._query(
                KeyConditionExpression=Key("PK").eq(K.pk(slug)) & Key("SK").begins_with(prefix),
                FilterExpression=Attr("type").eq(typ),
                ProjectionExpression="PK, SK, #t, #m",
                ExpressionAttributeNames={"#t": "type", "#m": CL.CHANGED_ATTR},
                ConsistentRead=True)
        for it in items:
            if not it:
                continue
            raw = it.get(CL.CHANGED_ATTR)
            mark = None
            if raw:
                try:
                    mark = datetime.fromisoformat(str(raw))
                    if mark.tzinfo is None:
                        mark = mark.replace(tzinfo=timezone.utc)
                except ValueError:
                    mark = None  # unreadable = unknown, same as the reader's view
            if _needs(mark, ts, restamp_all):
                yield it["SK"]

    def count(self, slug, level, ts, restamp_all) -> int:
        return sum(1 for _ in self.candidates(slug, level, ts, restamp_all))

    def stamp(self, slug, level, ts, restamp_all) -> int:
        from botocore.exceptions import ClientError
        iso = ts.isoformat()
        cond = "attribute_exists(PK) AND (attribute_not_exists(#m)"
        cond += " OR #m < :ts)" if restamp_all else ")"
        changed = 0
        for sk in list(self.candidates(slug, level, ts, restamp_all)):
            try:
                self.table.update_item(
                    Key={"PK": K.pk(slug), "SK": sk},
                    UpdateExpression="SET #m = :ts",
                    ConditionExpression=cond,
                    ExpressionAttributeNames={"#m": CL.CHANGED_ATTR},
                    ExpressionAttributeValues={":ts": iso})
                changed += 1
            except ClientError as exc:
                if exc.response.get("Error", {}).get("Code") != "ConditionalCheckFailedException":
                    raise
        return changed


# --------------------------------------------------------------------------- #
# Driver
# --------------------------------------------------------------------------- #
def backfill(store, *, apply: bool, restamp_all: bool = False, only: str | None = None,
             run_ts: datetime | None = None, log=print) -> dict:
    """Run the backfill; returns ``{slug: {level: n}}`` (n = would-change, or changed
    under ``apply``). ``run_ts`` is the ONE timestamp for the whole run."""
    ts = (run_ts or new_run_ts()).astimezone(timezone.utc)  # DynamoDB compares strings
    projects = store.projects(only)
    if only and not projects:
        raise ConfigError(f"project {only!r} not found")
    out: dict = {}
    for ref, slug in projects:
        out[slug] = {}
        for level in LEVELS:
            fn = store.stamp if apply else store.count
            out[slug][level] = fn(ref, level, ts, restamp_all)
        log(f"  {slug}: " + "  ".join(f"{lv}={out[slug][lv]}" for lv in LEVELS))
    return out


def make_store():
    backend = os.environ.get("STORAGE_BACKEND", "postgres")
    if backend == "postgres":
        import sqlalchemy as sa
        url = os.environ.get("DATABASE_URL")
        if not url:
            raise ConfigError("DATABASE_URL is not set")
        engine = sa.create_engine(url, pool_pre_ping=True,
                                  connect_args={"options": "-c TimeZone=UTC"})
        return PostgresStore(engine), "postgres"
    if backend == "dynamodb":
        import boto3
        kw = {"region_name": os.environ.get("AWS_REGION", "us-east-1")}
        if os.environ.get("DYNAMODB_ENDPOINT_URL"):
            kw["endpoint_url"] = os.environ["DYNAMODB_ENDPOINT_URL"]
        name = os.environ.get("DYNAMODB_TABLE", "spec-server")
        return DynamoStore(boto3.resource("dynamodb", **kw).Table(name)), f"dynamodb table={name}"
    raise ConfigError(f"unknown STORAGE_BACKEND {backend!r}")


def _parse_args(argv):
    p = argparse.ArgumentParser(
        description="Backfill client_changed_at markers (PORTAL-2). Dry run unless --apply.")
    p.add_argument("--apply", action="store_true", help="Write. Without it: dry run.")
    p.add_argument("--all", dest="restamp_all", action="store_true",
                   help="Roll-forward re-stamp: raise EVERY marker to the run time "
                        "(never backwards).")
    p.add_argument("--project", metavar="SLUG", default=None,
                   help="Limit to one project slug.")
    return p.parse_args(argv)


def main(argv=None) -> int:
    args = _parse_args(sys.argv[1:] if argv is None else argv)
    mode = "APPLY" if args.apply else "DRY-RUN"
    try:
        store, desc = make_store()
        ts = new_run_ts()
        print(f"== client marker backfill [{mode}{' --all' if args.restamp_all else ''}] ==  "
              f"backend={desc}  run_ts={ts.isoformat()}")
        res = backfill(store, apply=args.apply, restamp_all=args.restamp_all,
                       only=args.project, run_ts=ts)
    except ConfigError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    except Exception as exc:  # noqa: BLE001 - generic: never surface a DSN/credential
        print(f"ERROR: backfill failed ({type(exc).__name__}).", file=sys.stderr)
        return 1
    tot = {lv: sum(r[lv] for r in res.values()) for lv in LEVELS}
    verb = "changed" if args.apply else "would-change"
    print(f"\n{mode}: projects={len(res)}  " + "  ".join(f"{lv} {verb}={tot[lv]}" for lv in LEVELS))
    if not args.apply:
        print("DRY-RUN: nothing written. Re-run with --apply to write.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

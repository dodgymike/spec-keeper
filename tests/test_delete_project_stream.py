"""DynamoDB delete_project reads the partition page by page and logs each
call (b55d1498).

Before, every sweep read the whole partition before deleting anything, so a
large enough partition could use up the Lambda timeout in the read alone and
the DELETE could never finish; and boto3's batch_writer re-sent throttled
deletes with no backoff and no deadline. Now each delete group is read one page
at a time and every page is deleted before the next is read, throttled deletes
are re-sent with backoff within the time budget, and every call writes one log
line saying how far it got and how it stopped.

Postgres deletes in one transaction and is unaffected; these tests are
DynamoDB-only, except the pure rank-prefix check. DynamoDB Local never throttles,
so throttling is injected.
"""
from __future__ import annotations

import json
import logging

import pytest

from app.storage import keys as K

SLUG = "demo"
PROJ = f"/api/v1/projects/{SLUG}"
N_TASKS = 24


def _seed(client):
    assert client.post("/api/v1/projects",
                       json={"slug": SLUG, "name": "Old"}).status_code == 201
    for i in range(N_TASKS):
        assert client.post(f"{PROJ}/tasks", json={"title": f"t{i}"}).status_code == 201


def _log_lines(caplog) -> list:
    out = []
    for r in caplog.records:
        try:
            body = json.loads(r.getMessage())
        except ValueError:
            continue
        if isinstance(body, dict) and "delete_project_event" in body:
            out.append((r.levelno, body))
    return out


def _children(app) -> int:
    from boto3.dynamodb.conditions import Key
    resp = app.storage.table.query(KeyConditionExpression=Key("PK").eq(K.pk(SLUG)),
                                   ConsistentRead=True)
    return sum(1 for it in resp["Items"] if it["SK"] != K.project_sk())


def _dyn_only(app):
    if app._backend != "dynamodb":
        pytest.skip("DynamoDB-only: Postgres deletes a project in one transaction.")


def test_rank_prefixes_match_the_rank_function():
    """The prefixes each group is read by are exactly the keys that rank."""
    from app.storage.dynamo import (_DELETE_RANKS, _delete_project_rank,
                                    _delete_rank_prefixes)
    assert sorted(_DELETE_RANKS) == list(_DELETE_RANKS)
    for rank in _DELETE_RANKS:
        if rank == 1:
            continue
        for prefix in _delete_rank_prefixes(rank):
            assert _delete_project_rank(prefix + "x") == rank, prefix
    assert _delete_project_rank(K.task_sk("x")) == 1


def test_dynamo_delete_reads_one_page_before_deleting_it(app, client, monkeypatch):
    """No read returns more than a page, and the first delete comes after at
    most one page of the bulk, not after reading the whole partition."""
    _dyn_only(app)
    import app.storage.dynamo as dyn
    _seed(client)
    total = _children(app)
    monkeypatch.setattr(dyn, "_DELETE_PROJECT_CHUNK", 5)
    dclient = app.storage.table.meta.client
    events = []
    orig_query, orig_batch = dclient.query, dclient.batch_write_item

    def query(**kw):
        out = orig_query(**kw)
        events.append(("Q", len(out.get("Items", [])), kw.get("Limit")))
        return out

    def batch(**kw):
        events.append(("B", sum(len(v) for v in kw["RequestItems"].values()), None))
        return orig_batch(**kw)

    monkeypatch.setattr(dclient, "query", query)
    monkeypatch.setattr(dclient, "batch_write_item", batch)
    with app.app_context():
        app.storage.delete_project(SLUG)
    monkeypatch.undo()
    assert _children(app) == 0
    reads = [e for e in events if e[0] == "Q"]
    assert all(limit is not None and n <= limit for _, n, limit in reads), reads
    first_delete = next(i for i, e in enumerate(events) if e[0] == "B")
    read_before = sum(n for kind, n, _ in events[:first_delete] if kind == "Q")
    assert read_before < total, (read_before, total, events[:first_delete])
    assert read_before <= 5 + 2 + 1, events[:first_delete]  # one page + checks
    assert sum(n for kind, n, _ in events if kind == "B") >= total


def test_dynamo_throttled_deletes_are_resent_with_backoff(app, client, monkeypatch, caplog):
    """UnprocessedItems are re-sent until processed; the delete still finishes
    in one call and the log counts every key once."""
    _dyn_only(app)
    import app.storage.dynamo as dyn
    _seed(client)
    total = _children(app)
    monkeypatch.setattr(dyn.random, "uniform", lambda a, b: 0.0)
    dclient = app.storage.table.meta.client
    orig = dclient.batch_write_item
    state = {"throttled": 0}

    def batch(**kw):
        (table, reqs), = kw["RequestItems"].items()
        if state["throttled"] < 3 and len(reqs) > 1:
            state["throttled"] += 1
            keep, left = reqs[:1], reqs[1:]
            orig(RequestItems={table: keep})
            return {"UnprocessedItems": {table: left}}
        return orig(**kw)

    monkeypatch.setattr(dclient, "batch_write_item", batch)
    caplog.set_level(logging.INFO, logger="app.storage.dynamo")
    with app.app_context():
        app.storage.delete_project(SLUG)
    monkeypatch.undo()
    assert state["throttled"] == 3
    assert _children(app) == 0
    lines = _log_lines(caplog)
    assert len(lines) == 1, lines
    level, body = lines[0]
    assert body["delete_project_event"] == "done" and body["deleted"] == total, body
    assert level == logging.INFO


def test_dynamo_throttling_that_never_clears_is_a_bounded_503(app, client, monkeypatch,
                                                              caplog):
    """A chunk that stays throttled is re-sent at most
    ``_DELETE_UNPROCESSED_ATTEMPTS`` times, then the delete stops with the
    retry-safe 503 and logs why; the project is still there to finish."""
    _dyn_only(app)
    import app.storage.dynamo as dyn
    _seed(client)
    monkeypatch.setattr(dyn.random, "uniform", lambda a, b: 0.0)
    dclient = app.storage.table.meta.client
    calls = {"n": 0}

    def batch(**kw):
        calls["n"] += 1
        return {"UnprocessedItems": kw["RequestItems"]}

    monkeypatch.setattr(dclient, "batch_write_item", batch)
    caplog.set_level(logging.INFO, logger="app.storage.dynamo")
    r = client.delete(PROJ)
    monkeypatch.undo()
    assert r.status_code == 503, r.get_json()
    assert calls["n"] == dyn._DELETE_UNPROCESSED_ATTEMPTS
    lines = _log_lines(caplog)
    assert len(lines) == 1, lines
    assert lines[0][1]["delete_project_event"] == "throttled"
    assert lines[0][0] == logging.WARNING
    assert client.get(PROJ).status_code == 200
    assert client.delete(PROJ).status_code == 204


def test_dynamo_throttling_stops_at_the_time_budget(app, client, monkeypatch):
    """Throttled re-sends never run past the time budget."""
    _dyn_only(app)
    import app.storage.dynamo as dyn
    _seed(client)
    monkeypatch.setattr(dyn.random, "uniform", lambda a, b: 0.0)
    monkeypatch.setattr(dyn, "_DELETE_PROJECT_BUDGET_S", -1.0)
    dclient = app.storage.table.meta.client
    calls = {"n": 0}

    def batch(**kw):
        calls["n"] += 1
        return {"UnprocessedItems": kw["RequestItems"]}

    monkeypatch.setattr(dclient, "batch_write_item", batch)
    assert client.delete(PROJ).status_code == 503
    monkeypatch.undo()
    assert calls["n"] == 1


def test_dynamo_each_call_logs_one_line(app, client, monkeypatch, caplog):
    """Every DELETE call logs exactly one line: a part-way stop at WARNING with
    its reason, the finishing call at INFO, a repeat after that as not_found."""
    _dyn_only(app)
    import app.storage.dynamo as dyn
    _seed(client)
    monkeypatch.setattr(dyn, "_DELETE_PROJECT_CHUNK", 10)
    monkeypatch.setattr(dyn, "_DELETE_PROJECT_BUDGET_S", -1.0)
    caplog.set_level(logging.INFO, logger="app.storage.dynamo")
    codes = []
    for _ in range(50):
        codes.append(client.delete(PROJ).status_code)
        if codes[-1] == 204:
            break
    codes.append(client.delete(PROJ).status_code)
    lines = _log_lines(caplog)
    assert len(lines) == len(codes), (lines, codes)
    assert codes[-2:] == [204, 404] and set(codes[:-2]) == {503}, codes
    for (level, body), code in zip(lines, codes):
        want = {503: "budget", 204: "done", 404: "not_found"}[code]
        assert body["delete_project_event"] == want, body
        assert level == (logging.WARNING if code == 503 else logging.INFO)
        assert body["project"] == SLUG
        assert set(body) == {"delete_project_event", "project", "sweeps", "deleted",
                             "chunks", "pages_read", "elapsed_ms"}, body


def test_rank1_ranges_cover_exactly_the_rank1_keys():
    """security P1: the bulk group's ranges hold every rank-1 key and no key of
    another group (checked against the rank function on sample keys)."""
    from app.storage.dynamo import _delete_project_rank, _rank1_ranges
    samples = [K.task_sk("x"), K.epic_sk("E"), "AGENT#a", "COUNTER#changelog",
               "CHANGE#0001", "EVT#t#u", "DEC#t#u", "LOCK#r", "RES#m#0001", "IDEM#e#k",
               "CRUN#r", "STINT#x", "RATE#project#x#y#t", "JIRACFG", "META#x", "Z",
               "AUDIT#x", "MEMBER#s", "PCLIENT#c", "TE#e", "TGONE#t", "TRUN#t"]

    def in_ranges(sk):
        out = False
        for cond in _rank1_ranges():
            op, (_, *vals) = cond.expression_operator, cond.get_expression()["values"]
            if op == "<":
                out |= sk < vals[0]
            elif op == "BETWEEN":
                out |= vals[0] <= sk <= vals[1]
            elif op == ">=":
                out |= sk >= vals[0]
        return out

    for sk in samples:
        assert in_ranges(sk) == (_delete_project_rank(sk) == 1), sk
    # ``between`` is inclusive, so a gap's upper bound itself is read: that is
    # only ever META (filtered out by _rank_pages) or a bare prefix no real key
    # has. Every real key of another group lies strictly inside its prefix.
    assert in_ranges(K.project_sk())


def test_dynamo_bulk_group_never_reads_other_groups_keys(app, client, monkeypatch):
    """security P1: with many keys of other groups (time entries here), each
    call deletes a page of the bulk after reading at most about one page, not
    after paging through every time entry."""
    _dyn_only(app)
    import app.storage.dynamo as dyn
    _seed(client)
    with app.app_context():
        with app.storage.table.batch_writer() as bw:
            for i in range(120):
                bw.put_item(Item={"PK": K.pk(SLUG), "SK": f"TE#{i:036d}",
                                  "type": "time_entry_stub"})
    monkeypatch.setattr(dyn, "_DELETE_PROJECT_CHUNK", 5)
    dclient = app.storage.table.meta.client
    events = []
    orig_query, orig_batch = dclient.query, dclient.batch_write_item

    def query(**kw):
        out = orig_query(**kw)
        events.append(("Q", [it["SK"] for it in out.get("Items", [])]))
        return out

    def batch(**kw):
        events.append(("B", None))
        return orig_batch(**kw)
    monkeypatch.setattr(dclient, "query", query)
    monkeypatch.setattr(dclient, "batch_write_item", batch)
    with app.app_context():
        app.storage.delete_project(SLUG)
    monkeypatch.undo()
    assert _children(app) == 0
    first = next(i for i, e in enumerate(events) if e[0] == "B")
    te_read_before = sum(1 for kind, sks in events[:first] if kind == "Q"
                         for sk in sks if sk.startswith("TE#"))
    assert te_read_before == 0, events[:first]


def test_rank1_gaps_are_ordered_and_disjoint():
    """data-reviewer: a future prefix that is a prefix of another (or sorts
    inside another's span) would make a ``between`` invalid; pin the spans."""
    from app.storage.dynamo import (_DELETE_RANKS, _after_prefix,
                                    _delete_rank_prefixes)
    spans = sorted([(p, _after_prefix(p)) for r in _DELETE_RANKS if r != 1
                    for p in _delete_rank_prefixes(r)]
                   + [(K.project_sk(), K.project_sk() + "\x00")])
    for (s1, e1), (s2, _e2) in zip(spans, spans[1:]):
        assert s1 < e1 <= s2, (s1, e1, s2)


def test_dynamo_delete_keeps_all_five_groups_in_order(app, client, monkeypatch):
    """data-reviewer P2: attachments, then the bulk, then time entries with
    their TRUN#/TGONE#, then audit entries, then memberships; META last."""
    _dyn_only(app)
    import uuid as _u

    import app.storage.dynamo as dyn
    _seed(client)
    raw = []
    for prefix in (K.project_client_prefix(), K.time_entry_prefix(),
                   K.task_running_prefix(), K.task_gone_prefix(), K.audit_prefix(),
                   K.member_prefix()):
        raw += [prefix + str(_u.uuid4()) for _ in range(3)]
    with app.storage.table.batch_writer() as bw:
        for sk in raw:
            bw.put_item(Item={"PK": K.pk(SLUG), "SK": sk, "type": "stub"})
    monkeypatch.setattr(dyn, "_DELETE_PROJECT_CHUNK", 4)
    dclient = app.storage.table.meta.client
    order = []
    orig_batch, orig_delete = dclient.batch_write_item, dclient.delete_item

    def batch(**kw):
        order.extend(r["DeleteRequest"]["Key"]["SK"]
                     for reqs in kw["RequestItems"].values() for r in reqs)
        return orig_batch(**kw)

    def delete(**kw):
        if kw["Key"]["PK"] == K.pk(SLUG):
            order.append(kw["Key"]["SK"])
        return orig_delete(**kw)
    monkeypatch.setattr(dclient, "batch_write_item", batch)
    monkeypatch.setattr(dclient, "delete_item", delete)
    with app.app_context():
        app.storage.delete_project(SLUG, allow_audit_erasure=True)
    monkeypatch.undo()
    assert order[-1] == K.project_sk()
    ranks = [dyn._delete_project_rank(sk) for sk in order[:-1]]
    assert ranks == sorted(ranks), list(zip(ranks, order))
    assert set(ranks) == set(dyn._DELETE_RANKS)
    assert _children(app) == 0


def test_dynamo_throttled_stop_strands_no_sentinel(app, client, monkeypatch):
    """reliability re-verify: a running entry deleted by an early batch of a
    page keeps no sentinel when a later batch of the same page is throttled
    into a 503: sentinels go per batch, for the keys that batch deleted."""
    _dyn_only(app)
    import uuid as _u

    import app.storage.dynamo as dyn
    _seed(client)
    task = client.get(f"{PROJ}/tasks").get_json()[0]["public_id"]
    sub = str(_u.uuid4())
    with app.app_context():
        e = app.storage.start_timer(SLUG, task, principal_sub=sub,
                                    actor_kind="human").result
    # Filler entries that sort after the running one, so it is in batch 1.
    with app.storage.table.batch_writer() as bw:
        for i in range(30):
            bw.put_item(Item={"PK": K.pk(SLUG), "SK": "TE#" + "f" * 8 + f"{i:028d}",
                              "type": "time_entry_stub"})
    monkeypatch.setattr(dyn.random, "uniform", lambda a, b: 0.0)
    dclient = app.storage.table.meta.client
    orig = dclient.batch_write_item

    def throttle_later_te_batches(**kw):
        (table, reqs), = kw["RequestItems"].items()
        sks = [r["DeleteRequest"]["Key"]["SK"] for r in reqs]
        if sks[0].startswith("TE#") and K.time_entry_sk(e.public_id) not in sks:
            return {"UnprocessedItems": kw["RequestItems"]}
        return orig(**kw)
    monkeypatch.setattr(dclient, "batch_write_item", throttle_later_te_batches)
    assert client.delete(PROJ).status_code == 503
    monkeypatch.undo()
    resp = app.storage.table.get_item(Key={"PK": K.timer_pk(sub), "SK": K.timer_sk()},
                                      ConsistentRead=True)
    assert "Item" not in resp, resp.get("Item")
    assert client.delete(PROJ).status_code == 204

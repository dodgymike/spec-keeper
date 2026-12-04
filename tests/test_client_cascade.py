"""CLIENT-4: client override writes and the computed ``effective_client_id``.

``client_id`` is writable on a project (PATCH), an epic and a task (create +
PATCH); ``effective_client_id = task ?? epic ?? project`` is computed on read on
every task/epic response, list and detail, on BOTH backends. Also pins the
da0b7c48 obligations this task owns: the identical 422 for unknown/unattached/
malformed ids, a task's client change bumps ``version`` under If-Match, change
snapshots carry the override only, the DynamoDB attachment ConditionCheck closes
the detach race (and Postgres's FK does), and an import never writes back a stale
epic override. Runs on every backend in ``TEST_BACKENDS``.
"""
from __future__ import annotations

import uuid

import pytest
import sqlalchemy as sa

from app.storage import clients as CL
from app.storage import keys as K
from app.storage.errors import Conflict

P = "/api/v1/projects/demo"
JOIN_TIMEOUT = 20
REJECTED = {"code": 422, "status": "Unprocessable Entity", "message": CL.CLIENT_NOT_FOUND}


def _dyn(app):
    return app._backend == "dynamodb"


def _new_client(c, name):
    r = c.post("/api/v1/clients", json={"name": name, "currency": "GBP"})
    assert r.status_code == 201, r.get_json()
    return r.get_json()["public_id"]


def _attach(c, slug, cid):
    r = c.put(f"/api/v1/projects/{slug}/clients/{cid}")
    assert r.status_code == 204, r.get_json()


def _ok(r, code=200):
    assert r.status_code == code, (r.status_code, r.get_json())
    return r.get_json()


@pytest.fixture
def w(client, project):
    """Project ``demo``: epic E, task T1 under E, task T2 with no epic, clients A
    and B attached, client C attached to ANOTHER project only."""
    a, b, other = _new_client(client, "A"), _new_client(client, "B"), _new_client(client, "C")
    _attach(client, project, a)
    _attach(client, project, b)
    _ok(client.post("/api/v1/projects", json={"slug": "other", "name": "O"}), 201)
    _attach(client, "other", other)
    _ok(client.post(f"{P}/epics", json={"key": "E", "title": "Epic"}), 201)
    t1 = _ok(client.post(f"{P}/tasks", json={"title": "T1", "key": "T-1", "epic_key": "E"}), 201)
    t2 = _ok(client.post(f"{P}/tasks", json={"title": "T2", "key": "T-2"}), 201)
    return type("W", (), {"a": a, "b": b, "other": other, "t1": t1, "t2": t2})


def _eff(c):
    """{key: (client_id, effective_client_id)} from the LIST and from each DETAIL;
    asserts the two agree."""
    rows = _ok(c.get(f"{P}/tasks"))
    out = {}
    for r in rows:
        d = _ok(c.get(f"{P}/tasks/{r['public_id']}"))
        assert (d["client_id"], d["effective_client_id"]) == \
            (r["client_id"], r["effective_client_id"]), r["key"]
        out[r["key"]] = (r["client_id"], r["effective_client_id"])
    return out


# --------------------------------------------------------------------------- #
# The cascade
# --------------------------------------------------------------------------- #
def test_cascade_task_epic_project_on_list_and_detail(client, w):
    assert _eff(client) == {"T-1": (None, None), "T-2": (None, None)}
    epic = _ok(client.get(f"{P}/epics/E"))
    assert epic["client_id"] is None and epic["effective_client_id"] is None
    assert _ok(client.get(P))["client_id"] is None

    proj = _ok(client.patch(P, json={"client_id": w.a}))
    assert proj["client_id"] == w.a
    assert _eff(client) == {"T-1": (None, w.a), "T-2": (None, w.a)}
    epics = _ok(client.get(f"{P}/epics"))
    assert [(e["client_id"], e["effective_client_id"]) for e in epics] == [(None, w.a)]

    ep = _ok(client.patch(f"{P}/epics/E", json={"client_id": w.b}))
    assert (ep["client_id"], ep["effective_client_id"]) == (w.b, w.b)
    assert _eff(client) == {"T-1": (None, w.b), "T-2": (None, w.a)}

    # An override to a DIFFERENT client than the project's.
    t2 = _ok(client.patch(f"{P}/tasks/T-2", json={"client_id": w.b}))
    assert (t2["client_id"], t2["effective_client_id"]) == (w.b, w.b)
    t1 = _ok(client.patch(f"{P}/tasks/T-1", json={"client_id": w.a}))
    assert (t1["client_id"], t1["effective_client_id"]) == (w.a, w.a)
    assert _eff(client) == {"T-1": (w.a, w.a), "T-2": (w.b, w.b)}

    # Clearing falls back down the chain.
    _ok(client.patch(f"{P}/tasks/T-1", json={"client_id": None}))
    assert _eff(client)["T-1"] == (None, w.b)
    _ok(client.patch(f"{P}/epics/E", json={"client_id": None}))
    assert _eff(client)["T-1"] == (None, w.a)
    # Moving a task out of its epic re-inherits.
    _ok(client.patch(f"{P}/epics/E", json={"client_id": w.b}))
    moved = _ok(client.patch(f"{P}/tasks/T-1", json={"epic_key": None}))
    assert moved["effective_client_id"] == w.a
    _ok(client.patch(P, json={"client_id": None}))
    assert _eff(client) == {"T-1": (None, None), "T-2": (w.b, w.b)}


def test_filtered_list_paths_compute_effective(client, w):
    """The DynamoDB list has three read paths (base, GSI1 status, GSI2 owner)."""
    _ok(client.patch(P, json={"client_id": w.a}))
    _ok(client.patch(f"{P}/epics/E", json={"client_id": w.b}))
    _ok(client.patch(f"{P}/tasks/T-2", json={"owner": "bot"}))
    by_status = _ok(client.get(f"{P}/tasks?status=todo&epic=E"))
    assert [(r["key"], r["effective_client_id"]) for r in by_status] == [("T-1", w.b)]
    by_owner = _ok(client.get(f"{P}/tasks?owner=bot"))
    assert [(r["key"], r["effective_client_id"]) for r in by_owner] == [("T-2", w.a)]
    page = _ok(client.get(f"{P}/tasks?limit=1&offset=1"))
    assert len(page) == 1 and page[0]["effective_client_id"] in (w.a, w.b)


def test_every_task_mutation_response_carries_effective(client, w):
    _ok(client.patch(P, json={"client_id": w.a}))
    _ok(client.patch(f"{P}/epics/E", json={"client_id": w.b}))
    claimed = _ok(client.post(f"{P}/tasks/claim-next", json={"agent": "bot"}))
    exp = w.b if claimed["key"] == "T-1" else w.a
    assert claimed["effective_client_id"] == exp
    key = claimed["key"]
    assert _ok(client.post(f"{P}/tasks/{key}/renew",
                           json={"agent": "bot"}))["effective_client_id"] == exp
    assert _ok(client.post(f"{P}/tasks/{key}/commits",
                           json={"sha": "abc1234"}), 201)["effective_client_id"] == exp
    assert _ok(client.post(f"{P}/tasks/{key}/status",
                           json={"status": "blocked", "agent": "bot"}))["effective_client_id"] == exp
    assert _ok(client.post(f"{P}/tasks/{key}/release",
                           json={"agent": "bot"}))["effective_client_id"] == exp
    again = _ok(client.post(f"{P}/tasks/claim-next", json={"agent": "bot2"}))
    exp2 = w.b if again["key"] == "T-1" else w.a
    done = _ok(client.post(f"{P}/tasks/{again['key']}/complete",
                           json={"agent": "bot2", "commit_sha": "def5678"}))
    assert done["effective_client_id"] == exp2
    # Idempotent claim (DynamoDB builds this DTO separately for the record).
    _ok(client.post(f"{P}/tasks", json={"title": "T3", "key": "T-3"}), 201)
    keyed = client.post(f"{P}/tasks/claim-next", json={"agent": "bot3"},
                        headers={"Idempotency-Key": "k-1"})
    if keyed.status_code == 200:
        assert keyed.get_json()["effective_client_id"] in (w.a, w.b)


def test_create_epic_and_task_with_override(client, w):
    ep = _ok(client.post(f"{P}/epics", json={"key": "F", "title": "F", "client_id": w.b}), 201)
    assert (ep["client_id"], ep["effective_client_id"]) == (w.b, w.b)
    t = _ok(client.post(f"{P}/tasks", json={"title": "x", "epic_key": "F", "client_id": w.a}), 201)
    assert (t["client_id"], t["effective_client_id"]) == (w.a, w.a)
    t = _ok(client.post(f"{P}/tasks", json={"title": "y", "epic_key": "F"}), 201)
    assert (t["client_id"], t["effective_client_id"]) == (None, w.b)
    t = _ok(client.post(f"{P}/tasks", json={"title": "z", "client_id": None}), 201)
    assert (t["client_id"], t["effective_client_id"]) == (None, None)


def test_project_create_does_not_take_client_id(client, w):
    r = client.post("/api/v1/projects", json={"slug": "p2", "name": "P2", "client_id": w.a})
    assert r.status_code == 422


# --------------------------------------------------------------------------- #
# Optimistic locking
# --------------------------------------------------------------------------- #
def test_task_client_change_bumps_version_and_honours_if_match(client, w):
    v = w.t1["version"]
    r = client.patch(f"{P}/tasks/T-1", json={"client_id": w.a},
                     headers={"If-Match": f'"v{v}"'})
    assert _ok(r)["version"] == v + 1 and r.headers["ETag"] == f'"v{v + 1}"'
    stale = client.patch(f"{P}/tasks/T-1", json={"client_id": w.b},
                         headers={"If-Match": f'"v{v}"'})
    assert stale.status_code == 412
    cur = _ok(client.get(f"{P}/tasks/T-1"))
    assert cur["client_id"] == w.a and cur["version"] == v + 1
    cleared = _ok(client.patch(f"{P}/tasks/T-1", json={"client_id": None},
                               headers={"If-Match": f'"v{v + 1}"'}))
    assert cleared["client_id"] is None and cleared["version"] == v + 2


# --------------------------------------------------------------------------- #
# Existence oracle: one 422 body for every bad id, nothing written
# --------------------------------------------------------------------------- #
def _bad_ids(w):
    return {
        "unknown": str(uuid.uuid4()),
        "attached_elsewhere": w.other,
        "malformed": "not-a-uuid",
        "upper_case": w.a.upper(),
        "empty": "",
    }


@pytest.mark.parametrize("kind", ["unknown", "attached_elsewhere", "malformed",
                                  "upper_case", "empty"])
def test_bad_client_id_is_one_identical_422_and_writes_nothing(app, client, w, kind):
    bad = _bad_ids(w)[kind]
    with app.app_context():
        head = app.storage.changes_head("demo")
    attempts = [
        client.patch(P, json={"client_id": bad}),
        client.patch(f"{P}/epics/E", json={"client_id": bad}),
        client.post(f"{P}/epics", json={"key": "G", "title": "G", "client_id": bad}),
        client.patch(f"{P}/tasks/T-1", json={"client_id": bad}),
        client.post(f"{P}/tasks", json={"title": "n", "client_id": bad}),
    ]
    for r in attempts:
        assert r.status_code == 422 and r.get_json() == REJECTED, r.get_json()
        assert bad not in r.get_data(as_text=True) or bad == ""
    with app.app_context():
        assert app.storage.changes_head("demo") == head
    assert _ok(client.get(f"{P}/tasks/T-1"))["version"] == w.t1["version"]
    assert client.get(f"{P}/epics/G").status_code == 404
    assert len(_ok(client.get(f"{P}/tasks"))) == 2


def test_entity_404_wins_over_a_bad_client_id(client, w):
    r = client.patch(f"{P}/tasks/NOPE-1", json={"client_id": "junk"})
    assert r.status_code == 404 and "Client" not in r.get_json()["message"]
    r = client.patch(f"{P}/epics/NOPE", json={"client_id": "junk"})
    assert r.status_code == 404 and "Client" not in r.get_json()["message"]
    r = client.patch("/api/v1/projects/nope", json={"client_id": "junk"})
    assert r.status_code == 404
    r = client.post(f"{P}/tasks", json={"title": "x", "epic_key": "NOPE", "client_id": "junk"})
    assert r.status_code == 404


@pytest.mark.parametrize("kind", ["malformed", "unknown", "attached_elsewhere"])
def test_duplicate_epic_409_wins_over_a_bad_client_id(client, w, kind):
    bad = _bad_ids(w)[kind]
    r = client.post(f"{P}/epics", json={"key": "E", "title": "dup", "client_id": bad})
    assert r.status_code == 409, r.get_json()
    r = client.post(f"{P}/tasks", json={"title": "dup", "key": "T-1", "client_id": bad})
    assert r.status_code == 409, r.get_json()


def test_stale_if_match_412_wins_over_a_bad_client_id(client, w):
    r = client.patch(f"{P}/tasks/T-1", json={"client_id": "junk"},
                     headers={"If-Match": '"v999"'})
    assert r.status_code == 412


def test_archived_attached_client_can_still_be_named(client, w):
    _ok(client.post(f"/api/v1/clients/{w.a}/archive"))
    assert _ok(client.patch(f"{P}/tasks/T-1", json={"client_id": w.a}))["client_id"] == w.a


# --------------------------------------------------------------------------- #
# Change feed: the override only
# --------------------------------------------------------------------------- #
def test_change_snapshots_carry_the_override_only(app, client, w):
    with app.app_context():
        head = app.storage.changes_head("demo")
    proj = _ok(client.patch(P, json={"client_id": w.a}))
    _ok(client.patch(f"{P}/epics/E", json={"client_id": w.b}))
    _ok(client.patch(f"{P}/tasks/T-2", json={"title": "T2 renamed"}))
    _ok(client.patch(f"{P}/tasks/T-1", json={"client_id": w.a}))
    with app.app_context():
        ch = app.storage.list_changes("demo", head, 100)
    assert [(c.entity_type, c.snapshot.get("client_id")) for c in ch] == [
        ("project", w.a), ("epic", w.b), ("task", None), ("task", w.a)]
    assert ch[0].snapshot == proj                 # BOARDS-PRE-5: = ProjectOut
    for c in ch:
        assert "effective_client_id" not in c.snapshot


# --------------------------------------------------------------------------- #
# Detach vs override (CLIENT-2 protocol, now through the real writes)
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("level", ["project", "epic", "task"])
def test_detach_refused_while_an_override_names_it(app, client, w, level):
    url = {"project": P, "epic": f"{P}/epics/E", "task": f"{P}/tasks/T-1"}[level]
    _ok(client.patch(url, json={"client_id": w.a}))
    with app.app_context(), pytest.raises(Conflict) as exc:
        app.storage.detach_client("demo", w.a)
    assert str(exc.value) == CL.CLIENT_REFERENCED
    _ok(client.patch(url, json={"client_id": None}))
    with app.app_context():
        app.storage.detach_client("demo", w.a)
    r = client.patch(url, json={"client_id": w.a})
    assert r.status_code == 422 and r.get_json() == REJECTED


@pytest.mark.parametrize("level", ["project", "epic", "task", "new_task", "new_epic"])
def test_dynamo_override_inside_the_detach_window_is_rejected(app, client, w, level, monkeypatch):
    """The mark is set, the reference check has not finished: the override's
    attachment ConditionCheck fails, the write is the 422, and detach completes."""
    if not _dyn(app):
        pytest.skip("DynamoDB detach protocol")
    store = app.storage
    real = store._client_referenced
    seen = {}

    def during(slug, cid, deadline=None):
        call = {
            "project": lambda: client.patch(P, json={"client_id": cid}),
            "epic": lambda: client.patch(f"{P}/epics/E", json={"client_id": cid}),
            "task": lambda: client.patch(f"{P}/tasks/T-1", json={"client_id": cid}),
            "new_task": lambda: client.post(f"{P}/tasks", json={"title": "n", "client_id": cid}),
            "new_epic": lambda: client.post(f"{P}/epics",
                                            json={"key": "N", "title": "N", "client_id": cid}),
        }[level]
        r = call()
        seen["r"] = (r.status_code, r.get_json())
        return real(slug, cid, deadline)

    monkeypatch.setattr(store, "_client_referenced", during)
    with app.app_context():
        store.detach_client("demo", w.a)
    assert seen["r"] == (422, REJECTED)
    monkeypatch.setattr(store, "_client_referenced", real)
    raw = app._dynamo_table
    for sk in (K.project_sk(), K.epic_sk("E"), K.task_sk(w.t1["public_id"])):
        assert CL.CLIENT_ATTR not in raw.get_item(Key={"PK": K.pk("demo"), "SK": sk},
                                                  ConsistentRead=True)["Item"]
    assert len(_ok(client.get(f"{P}/tasks"))) == 2
    assert client.get(f"{P}/epics/N").status_code == 404


def test_dynamo_transaction_conflict_on_the_check_is_retried(app, client, w, monkeypatch):
    """A TransactionConflict on the attachment (concurrent bulk reassignment) is
    transient: the write retries and succeeds rather than 422/409/503."""
    if not _dyn(app):
        pytest.skip("DynamoDB transactions")
    store = app.storage
    real = store._transact_raw
    calls = {"n": 0}

    def flaky(actions, **kw):  # kw: client_request_token (26b8439e)
        if any("ConditionCheck" in a for a in actions) and calls["n"] < 2:
            calls["n"] += 1
            exc = Conflict("transaction condition failed")
            exc.cancellation_reasons = [{"Code": "None"}] * (len(actions) - 1) + [
                {"Code": "TransactionConflict"}]
            raise exc
        return real(actions, **kw)

    monkeypatch.setattr(store, "_transact_raw", flaky)
    assert _ok(client.patch(f"{P}/tasks/T-1", json={"client_id": w.a}))["client_id"] == w.a
    calls["n"] = 0
    assert _ok(client.patch(f"{P}/epics/E", json={"client_id": w.a}))["client_id"] == w.a
    calls["n"] = 0
    assert _ok(client.patch(P, json={"client_id": w.a}))["client_id"] == w.a
    calls["n"] = 0
    assert _ok(client.post(f"{P}/tasks", json={"title": "n", "client_id": w.b}),
               201)["client_id"] == w.b
    calls["n"] = 0
    assert _ok(client.post(f"{P}/epics", json={"key": "N", "title": "N", "client_id": w.b}),
               201)["client_id"] == w.b


@pytest.mark.parametrize("url", ["project", "epic", "task"])
def test_dynamo_lost_entity_guard_wins_over_a_failed_client_check(app, client, w, url,
                                                                monkeypatch):
    """When the entity write's own condition (index 0: version / updated_at pin)
    AND the client check both fail, the lost guard wins: the write re-reads and
    retries (and would 412 on a stale If-Match), as on Postgres, never the 422."""
    if not _dyn(app):
        pytest.skip("DynamoDB cancellation reasons")
    store = app.storage
    real = store._transact_raw
    calls = {"n": 0}

    def both_fail_once(actions, **kw):  # kw: client_request_token (26b8439e)
        if any("ConditionCheck" in a for a in actions) and calls["n"] == 0:
            calls["n"] += 1
            exc = Conflict("transaction condition failed")
            exc.cancellation_reasons = [{"Code": "ConditionalCheckFailed"}] + [
                {"Code": "ConditionalCheckFailed"}] * (len(actions) - 1)
            raise exc
        return real(actions, **kw)

    monkeypatch.setattr(store, "_transact_raw", both_fail_once)
    target = {"project": P, "epic": f"{P}/epics/E", "task": f"{P}/tasks/T-1"}[url]
    r = client.patch(target, json={"client_id": w.a})
    assert r.status_code == 200 and r.get_json()["client_id"] == w.a, r.get_json()
    assert calls["n"] == 1


@pytest.mark.postgres_only
@pytest.mark.parametrize("level", ["project", "epic", "task", "new_task"])
def test_postgres_detach_committed_after_resolution_is_the_same_422(app, client, w, level,
                                                                    monkeypatch):
    """The attachment resolves, then a detach commits before the override's
    UPDATE: the composite FK rejects it, mapped to the SAME 422, nothing written."""
    from app.storage.postgres import PostgresBackend
    real = PostgresBackend._attached_client_pk
    eng = sa.create_engine(app.config["SQLALCHEMY_DATABASE_URI"])

    def resolve_then_detach(project_id, cid):
        pk = real(project_id, cid)
        with eng.begin() as conn:
            conn.execute(sa.text("DELETE FROM project_clients WHERE project_id = :p "
                                 "AND client_id = :c"), {"p": project_id, "c": pk})
        return pk

    monkeypatch.setattr(PostgresBackend, "_attached_client_pk",
                        staticmethod(resolve_then_detach))
    try:
        r = {"project": lambda: client.patch(P, json={"client_id": w.a}),
             "epic": lambda: client.patch(f"{P}/epics/E", json={"client_id": w.a}),
             "task": lambda: client.patch(f"{P}/tasks/T-1", json={"client_id": w.a}),
             "new_task": lambda: client.post(f"{P}/tasks", json={"title": "n",
                                                                  "client_id": w.a})}[level]()
    finally:
        eng.dispose()
    assert (r.status_code, r.get_json()) == (422, REJECTED)
    monkeypatch.setattr(PostgresBackend, "_attached_client_pk", staticmethod(real))
    assert _ok(client.get(f"{P}/tasks/T-1"))["version"] == w.t1["version"]
    assert len(_ok(client.get(f"{P}/tasks"))) == 2


@pytest.mark.postgres_only
def test_postgres_epic_hop_ignores_an_epic_of_another_project(app, client, w):
    """``tasks.epic_id`` is a plain FK: a task pointing at another project's epic
    must not inherit that epic's client (security P2 on CLIENT-1)."""
    from app.extensions import db
    _ok(client.post("/api/v1/projects/other/epics", json={"key": "X", "title": "X",
                                                           "client_id": w.other}), 201)
    with app.app_context():
        db.session.execute(sa.text(
            "UPDATE tasks SET epic_id = (SELECT e.id FROM epics e JOIN projects p "
            "ON p.id = e.project_id WHERE p.slug = 'other' AND e.key = 'X') "
            "WHERE key = 'T-2'"))
        db.session.commit()
    _ok(client.patch(P, json={"client_id": w.a}))
    row = next(r for r in _ok(client.get(f"{P}/tasks")) if r["key"] == "T-2")
    assert row["effective_client_id"] == w.a
    assert _ok(client.get(f"{P}/tasks/T-2"))["effective_client_id"] == w.a
    # CLIENT-5: the SQL filter takes the same hop (never the foreign epic's client).
    assert "T-2" in _keys(client, f"client={w.a}")
    assert _keys(client, f"client={w.other}") == []


# --------------------------------------------------------------------------- #
# Import never writes back a stale epic override
# --------------------------------------------------------------------------- #
def test_import_keeps_an_epic_override(app, client, w):
    _ok(client.patch(f"{P}/epics/E", json={"client_id": w.b}))
    doc = _ok(client.get(f"{P}/export?format=json"))
    doc["epics"][0]["title"] = "Epic renamed"
    r = client.post(f"{P}/import", json=doc)
    assert r.status_code in (200, 201), r.get_json()
    ep = _ok(client.get(f"{P}/epics/E"))
    assert (ep["title"], ep["client_id"]) == ("Epic renamed", w.b)


def test_dynamo_import_never_resurrects_a_cleared_epic_override(app, client, w):
    """The import's epic read is eventually consistent: a stale read still naming
    X, written back after X was cleared and detached, would leave an override
    naming a detached client with no attachment check. It is written as a SET of
    the import's fields only."""
    if not _dyn(app):
        pytest.skip("DynamoDB import write path")
    _ok(client.patch(f"{P}/epics/E", json={"client_id": w.a}))
    raw = app._dynamo_table
    stale = raw.get_item(Key={"PK": K.pk("demo"), "SK": K.epic_sk("E")},
                         ConsistentRead=True)["Item"]
    _ok(client.patch(f"{P}/epics/E", json={"client_id": None}))
    with app.app_context():
        app.storage.detach_client("demo", w.a)
        stale = dict(stale, title="Imported", updated_at="2030-01-01T00:00:00+00:00")
        rest = app.storage._import_epic_updates(
            "demo", [stale], {"E"}, ("title", "description", "section", "position"))
    assert rest == []
    item = raw.get_item(Key={"PK": K.pk("demo"), "SK": K.epic_sk("E")},
                        ConsistentRead=True)["Item"]
    assert item["title"] == "Imported" and CL.CLIENT_ATTR not in item


def test_dynamo_import_keeps_an_override_set_after_its_read(app, client, w):
    """The reverse race: the import read E with NO override, a PATCH then set one;
    the import's write must not drop it (Postgres's column-level import keeps it)."""
    if not _dyn(app):
        pytest.skip("DynamoDB import write path")
    raw = app._dynamo_table
    stale = raw.get_item(Key={"PK": K.pk("demo"), "SK": K.epic_sk("E")},
                         ConsistentRead=True)["Item"]
    _ok(client.patch(f"{P}/epics/E", json={"client_id": w.b, "description": "kept"}))
    with app.app_context():
        stale = dict(stale, title="Imported", updated_at="2030-01-01T00:00:00+00:00")
        assert app.storage._import_epic_updates(
            "demo", [stale], {"E"}, ("title", "section", "position")) == []
    item = raw.get_item(Key={"PK": K.pk("demo"), "SK": K.epic_sk("E")},
                        ConsistentRead=True)["Item"]
    assert (item["title"], item[CL.CLIENT_ATTR], item["description"]) == \
        ("Imported", w.b, "kept")



# --------------------------------------------------------------------------- #
# cb325a28 (human decision 2026-11-20): billing gates the EFFECT. A write that
# would change a task's effective client needs billing on the project; a write
# that leaves it unchanged needs only write.
# --------------------------------------------------------------------------- #
from tests import test_clients_api as CA  # noqa: E402
from tests.test_clients_api import _patch_jwks, backend, capp, h, rsa_key  # noqa: E402,F401

DENIED = {"code": 403, "status": "Forbidden", "message": CL.CLIENT_CHANGE_NEEDS_BILLING}
NO_BILLING = ("staff", "writer", "boss_agent", "admin")


def _gated_world(c, h):
    """Project with clients A, B attached (A on the project), epics EA (inherits
    A) and EB (override B), task T in EA. Returns a namespace."""
    slug = CA._proj(c, h)
    a, b = CA._client(c, h, name="A"), CA._client(c, h, name="B")
    CA._attach(c, h, slug, a)
    CA._attach(c, h, slug, b)
    base = f"/api/v1/projects/{slug}"
    boss = h["boss"]
    assert c.patch(base, json={"client_id": a}, headers=boss).status_code == 200
    for key, cid in (("EA", None), ("EB", b)):
        r = c.post(f"{base}/epics", json={"key": key, "title": key, "client_id": cid},
                   headers=boss)
        assert r.status_code == 201, r.get_json()
    r = c.post(f"{base}/tasks", json={"title": "T", "epic_key": "EA"}, headers=h["staff"])
    assert r.status_code == 201, r.get_json()
    return type("G", (), {"slug": slug, "a": a, "b": b, "base": base,
                          "tid": r.get_json()["public_id"]})


def test_effect_changing_writes_need_billing(capp, h):
    c = capp.test_client()
    g = _gated_world(c, h)
    t = f"{g.base}/tasks/{g.tid}"
    changing = [
        ("patch", t, {"client_id": g.b}),                 # override to another client
        ("patch", t, {"epic_key": "EB"}),                 # move into an epic of B
        ("patch", f"{g.base}/epics/EA", {"client_id": g.b}),
        ("patch", f"{g.base}/epics/EB", {"client_id": None}),   # EB falls back to A
        ("patch", g.base, {"client_id": g.b}),
        ("patch", g.base, {"client_id": None}),
        ("post", f"{g.base}/epics", {"key": "EC", "title": "C", "client_id": g.b}),
        ("post", f"{g.base}/tasks", {"title": "n", "epic_key": "EA", "client_id": g.b}),
        ("post", f"{g.base}/tasks", {"title": "n", "epic_key": "EB", "client_id": g.a}),
        # 6f8752fc (human decision 2026-11-20): ANY explicit override needs
        # billing, even one that changes nothing today (it pins the level so a
        # later project/epic change no longer reaches it) ...
        ("patch", t, {"client_id": g.a}),                 # explicit = inherited A
        ("patch", f"{g.base}/epics/EA", {"client_id": g.a}),   # epic = project's
        ("patch", f"{g.base}/epics/EB", {"client_id": g.b}),   # echo of the stored one
        ("post", f"{g.base}/epics", {"key": "ED", "title": "D", "client_id": g.a}),
        ("post", f"{g.base}/tasks", {"title": "n", "client_id": g.a}),
        ("post", f"{g.base}/tasks", {"title": "n", "epic_key": "EB", "client_id": g.b}),
        # ... and so does creating a task whose effective client is not the
        # project's (placement under an epic of another client).
        ("post", f"{g.base}/tasks", {"title": "n", "epic_key": "EB"}),
    ]
    for who in NO_BILLING:
        for method, url, body in changing:
            if url == g.base and who in ("staff", "writer"):
                continue  # a project PATCH needs project admin first
            r = getattr(c, method)(url, json=body, headers=h[who])
            assert (r.status_code, r.get_json()) == (403, DENIED), (who, url, body)
    task = c.get(t, headers=h["staff"]).get_json()
    assert (task["version"], task["epic_key"], task["effective_client_id"]) == (1, "EA", g.a)
    assert c.get(f"{g.base}/epics/EC", headers=h["staff"]).status_code == 404
    assert c.get(f"{g.base}/epics/ED", headers=h["staff"]).status_code == 404
    # The refused creates wrote nothing: only T exists.
    assert [x["public_id"] for x in c.get(f"{g.base}/tasks",
                                         headers=h["staff"]).get_json()] == [g.tid]
    # A billing holder may make every one of them.
    for method, url, body in changing[:3]:
        r = getattr(c, method)(url, json=body, headers=h["staff_billing"])
        assert r.status_code == 200, (url, r.get_json())
    for body in ({"title": "n", "epic_key": "EB"}, {"title": "n", "client_id": g.a}):
        r = c.post(f"{g.base}/tasks", json=body, headers=h["staff_billing"])
        assert r.status_code == 201, (body, r.get_json())


def test_effect_preserving_writes_need_only_write(capp, h):
    c = capp.test_client()
    g = _gated_world(c, h)
    t = f"{g.base}/tasks/{g.tid}"
    staff = h["staff"]
    # An epic whose own override EQUALS the project's client: a task placed
    # under it is still for the project's client (6f8752fc).
    assert c.post(f"{g.base}/epics", json={"key": "EQ", "title": "Q", "client_id": g.a},
                  headers=h["boss"]).status_code == 201
    same = [
        ("patch", t, {"client_id": None}),                # no override to clear
        ("patch", t, {"epic_key": None}),                 # out of EA: still A
        ("patch", t, {"epic_key": "EA"}),                 # back into EA: still A
        ("patch", t, {"epic_key": "EQ"}),                 # EQ is A as well
        ("patch", f"{g.base}/epics/EA", {"client_id": None}),  # no override: no-op
        ("patch", g.base, {"client_id": g.a}),
        # 6f8752fc: a create that only inherits the project's client.
        ("post", f"{g.base}/tasks", {"title": "n"}),
        ("post", f"{g.base}/tasks", {"title": "n", "client_id": None}),
        ("post", f"{g.base}/tasks", {"title": "n", "epic_key": "EA"}),
        ("post", f"{g.base}/epics", {"key": "ED", "title": "D"}),
        ("post", f"{g.base}/epics", {"key": "EE", "title": "E", "client_id": None}),
    ]
    for method, url, body in same:
        # A project PATCH needs project admin: a global admin WITHOUT billing.
        r = getattr(c, method)(url, json=body, headers=h["admin"] if url == g.base else staff)
        assert r.status_code in (200, 201), (url, body, r.get_json())
    # A task with its own override can move between epics freely.
    assert c.patch(t, json={"client_id": g.b}, headers=h["staff_billing"]).status_code == 200
    r = c.patch(t, json={"epic_key": "EB"}, headers=staff)
    assert r.status_code == 200 and r.get_json()["effective_client_id"] == g.b
    # Other fields never need billing.
    assert c.patch(t, json={"title": "x"}, headers=staff).status_code == 200


def test_clearing_an_explicit_override_needs_billing(capp, h):
    """90788b5e (human decision 2026-11-21, overrules 6f8752fc's (c)): without
    billing, ``client_id: null`` over an EXISTING task or epic override is the
    403 even when clearing it leaves the effective client as it was (a writer
    must not remove a billing holder's deliberate pin). ``null`` where there is
    no override is a no-op and needs only write. Nothing is written on a 403."""
    c = capp.test_client()
    g = _gated_world(c, h)
    t = f"{g.base}/tasks/{g.tid}"
    bill = h["staff_billing"]
    # Pins equal to what each level would inherit: clearing changes no
    # effective client, which (c) used to let through.
    assert c.patch(t, json={"client_id": g.a}, headers=bill).status_code == 200
    assert c.post(f"{g.base}/epics", json={"key": "EQ", "title": "Q", "client_id": g.a},
                  headers=h["boss"]).status_code == 201
    v = c.get(t, headers=h["staff"]).get_json()["version"]
    clears = [
        (t, {"client_id": None}),
        (t, {"client_id": None, "epic_key": "EA"}),     # same epic, still a clear
        (t, {"client_id": None, "title": "x"}),         # nothing else lands either
        (f"{g.base}/epics/EQ", {"client_id": None}),    # epic pin equal to project's
        (f"{g.base}/epics/EB", {"client_id": None}),    # and one that differs
    ]
    for who in NO_BILLING:
        for url, body in clears:
            r = c.patch(url, json=body, headers=h[who])
            assert (r.status_code, r.get_json()) == (403, DENIED), (who, url, body)
    task = c.get(t, headers=h["staff"]).get_json()
    assert (task["version"], task["client_id"], task["title"]) == (v, g.a, "T")
    for key, cid in (("EQ", g.a), ("EB", g.b)):
        assert c.get(f"{g.base}/epics/{key}",
                     headers=h["staff"]).get_json()["client_id"] == cid
    # Order: the 412 still comes first.
    r = c.patch(t, json={"client_id": None}, headers={**h["staff"], "If-Match": '"v0"'})
    assert r.status_code == 412, r.get_json()
    # A billing holder clears both.
    for url in (t, f"{g.base}/epics/EQ"):
        r = c.patch(url, json={"client_id": None}, headers=bill)
        assert (r.status_code, r.get_json()["client_id"]) == (200, None), url
    # With no override left, null is a no-op that needs only write, on both
    # levels (the task's version still bumps, as any PATCH does).
    r = c.patch(t, json={"client_id": None}, headers=h["staff"])
    assert (r.status_code, r.get_json()["version"]) == (200, v + 2), r.get_json()
    r = c.patch(f"{g.base}/epics/EQ", json={"client_id": None}, headers=h["staff"])
    assert r.status_code == 200, r.get_json()
    assert r.get_json()["effective_client_id"] == g.a


def test_delete_and_recreate_under_another_clients_epic_needs_billing(capp, h):
    """6f8752fc: the loophole the decision closes. A caller refused a move of T
    from A to B cannot delete T and re-create it under B's epic, nor create it
    in a project with no client of its own under an epic that names one."""
    c = capp.test_client()
    g = _gated_world(c, h)
    t = f"{g.base}/tasks/{g.tid}"
    staff = h["staff"]
    r = c.patch(t, json={"epic_key": "EB"}, headers=staff)
    assert (r.status_code, r.get_json()) == (403, DENIED)
    assert c.delete(t, headers=staff).status_code == 204   # DELETE stays write
    r = c.post(f"{g.base}/tasks", json={"title": "T", "epic_key": "EB"}, headers=staff)
    assert (r.status_code, r.get_json()) == (403, DENIED)
    # Project with NO client, epic naming B: the task's client would be B, not
    # the project's (none), so the create needs billing.
    r = c.patch(g.base, json={"client_id": None}, headers=h["boss"])
    assert r.status_code == 200
    r = c.post(f"{g.base}/tasks", json={"title": "T", "epic_key": "EB"}, headers=staff)
    assert (r.status_code, r.get_json()) == (403, DENIED)
    r = c.post(f"{g.base}/tasks", json={"title": "T", "epic_key": "EA"}, headers=staff)
    assert r.status_code == 201 and r.get_json()["effective_client_id"] is None
    # Order: a missing epic is still the 404, a malformed client the 422.
    r = c.post(f"{g.base}/tasks", json={"title": "T", "epic_key": "NOPE"}, headers=staff)
    assert r.status_code == 404
    r = c.post(f"{g.base}/tasks", json={"title": "T", "client_id": "junk"}, headers=staff)
    assert (r.status_code, r.get_json()["message"]) == (422, CL.CLIENT_NOT_FOUND)


def test_gated_create_and_epic_order_and_no_oracle(capp, h):
    """6f8752fc parity (data-reviewer P2-1, security P2-3): for a caller without
    billing, entity 404 and duplicate 409 come first, a malformed id is the 422,
    and ANY well-formed id (unknown, or a client attached elsewhere) is the same
    403 on task create (with and without an epic), epic create and epic PATCH:
    decided before the attachment, so it says nothing about other clients."""
    c = capp.test_client()
    g = _gated_world(c, h)
    staff = h["staff"]
    assert c.post(f"{g.base}/tasks", json={"title": "k", "key": "K1"},
                  headers=staff).status_code == 201
    junk = "junk"
    first = [
        ("post", f"{g.base}/epics", {"key": "EX", "title": "x", "client_id": junk}, 422),
        ("patch", f"{g.base}/epics/EA", {"client_id": junk}, 422),
        ("post", f"{g.base}/tasks", {"title": "n", "epic_key": "EB", "client_id": junk}, 422),
        ("post", f"{g.base}/tasks", {"title": "n", "epic_key": "NOPE", "client_id": g.a}, 404),
        ("patch", f"{g.base}/epics/NOPE", {"client_id": g.a}, 404),
        ("post", f"{g.base}/epics", {"key": "EA", "title": "x", "client_id": g.a}, 409),
        ("post", f"{g.base}/tasks", {"title": "n", "key": "K1", "client_id": g.a}, 409),
    ]
    for method, url, body, code in first:
        r = getattr(c, method)(url, json=body, headers=staff)
        assert r.status_code == code, (url, body, r.get_json())
        if code == 422:
            assert r.get_json()["message"] == CL.CLIENT_NOT_FOUND
    other = CA._proj(c, h)
    elsewhere = CA._client(c, h, name="Z")
    CA._attach(c, h, other, elsewhere)
    for cid in (str(uuid.uuid4()), elsewhere):
        for method, url, body in (
                ("post", f"{g.base}/tasks", {"title": "n", "client_id": cid}),
                ("post", f"{g.base}/tasks", {"title": "n", "epic_key": "EA", "client_id": cid}),
                ("post", f"{g.base}/epics", {"key": "EZ", "title": "z", "client_id": cid}),
                ("patch", f"{g.base}/epics/EA", {"client_id": cid})):
            r = getattr(c, method)(url, json=body, headers=staff)
            assert (r.status_code, r.get_json()) == (403, DENIED), (url, body)


def test_gated_create_epic_vanished_before_snapshot_is_404(capp, h, monkeypatch):
    """reliability P3-1: an epic deleted between the existence check and the
    client snapshot is the epic 404 on both backends, never a 500 (Postgres FK)
    or a task with a dangling epic_key (DynamoDB)."""
    c = capp.test_client()
    g = _gated_world(c, h)
    store = type(capp.storage)
    if hasattr(store, "_client_snapshot"):  # Postgres
        real = store._client_snapshot
        monkeypatch.setattr(store, "_client_snapshot", staticmethod(
            lambda pid, eids: (real(pid, eids)[0], {})))
    else:  # DynamoDB
        real = store._snapshot
        monkeypatch.setattr(store, "_snapshot",
                            lambda self, keys: [real(self, keys)[0], None])
    r = c.post(f"{g.base}/tasks", json={"title": "n", "epic_key": "EB"}, headers=h["staff"])
    assert r.status_code == 404 and r.get_json()["message"] == "Epic 'EB' not found."
    assert [x["public_id"] for x in c.get(f"{g.base}/tasks",
                                         headers=h["staff"]).get_json()] == [g.tid]


def test_explicit_override_gate_comes_after_if_match_and_owner(capp, h):
    """6f8752fc: the presence gate keeps the cb325a28 order (412, 409 first)."""
    c = capp.test_client()
    g = _gated_world(c, h)
    t = f"{g.base}/tasks/{g.tid}"
    r = c.patch(t, json={"client_id": g.a}, headers={**h["staff"], "If-Match": '"v0"'})
    assert r.status_code == 412, r.get_json()
    assert c.patch(t, json={"owner": "bot"}, headers=h["staff_billing"]).status_code == 200
    r = c.patch(t, json={"client_id": g.a, "agent": "someone-else"}, headers=h["staff"])
    assert r.status_code == 409 and r.get_json()["code"] == "lease_not_held", r.get_json()
    r = c.patch(t, json={"client_id": g.a, "agent": "bot"}, headers=h["staff"])
    assert (r.status_code, r.get_json()) == (403, DENIED)


def test_effect_gate_ordering_and_no_oracle(capp, h):
    """Malformed -> 422 first; a well-formed id that would change the client is
    the 403 whether or not it is attached anywhere (decided before the
    attachment is resolved), so the 403 says nothing about other clients."""
    c = capp.test_client()
    g = _gated_world(c, h)
    t = f"{g.base}/tasks/{g.tid}"
    r = c.patch(t, json={"client_id": "junk"}, headers=h["staff"])
    assert (r.status_code, r.get_json()["message"]) == (422, CL.CLIENT_NOT_FOUND)
    for cid in (str(uuid.uuid4()), CA._client(c, h, name="Z")):
        r = c.patch(t, json={"client_id": cid}, headers=h["staff"])
        assert (r.status_code, r.get_json()) == (403, DENIED)
    assert c.patch(f"{g.base}/tasks/NOPE", json={"client_id": g.b},
                   headers=h["staff"]).status_code == 404


def test_import_into_a_client_project_needs_billing(capp, h):
    c = capp.test_client()
    g = _gated_world(c, h)
    doc = c.get(f"{g.base}/export?format=json", headers=h["staff"]).get_json()
    r = c.post(f"{g.base}/import", json=doc, headers=h["staff"])
    assert (r.status_code, r.get_json()) == (403, DENIED)
    assert c.post(f"{g.base}/import", json=doc,
                  headers=h["staff_billing"]).status_code == 200
    # A project where no level names a client imports with write only.
    other = CA._proj(c, h)
    d2 = c.get(f"/api/v1/projects/{other}/export?format=json", headers=h["staff"]).get_json()
    assert c.post(f"/api/v1/projects/{other}/import", json=d2,
                  headers=h["staff"]).status_code == 200


def test_effect_gate_comes_after_if_match_and_owner(capp, h):
    c = capp.test_client()
    g = _gated_world(c, h)
    t = f"{g.base}/tasks/{g.tid}"
    r = c.patch(t, json={"client_id": g.b}, headers={**h["staff"], "If-Match": '"v0"'})
    assert r.status_code == 412, r.get_json()
    assert c.patch(t, json={"owner": "bot"}, headers=h["staff_billing"]).status_code == 200
    r = c.patch(t, json={"client_id": g.b, "agent": "someone-else"}, headers=h["staff"])
    assert r.status_code == 409 and r.get_json()["code"] == "lease_not_held", r.get_json()


@pytest.mark.postgres_only
@pytest.mark.parametrize("level", ["project", "epic"])
def test_postgres_gated_row_lock_does_not_block_fk_inserts(app, client, w, level, monkeypatch):
    """The non-billing same-value PATCH locks the written row FOR NO KEY UPDATE.
    While it holds that lock, a concurrent write that inserts rows referencing
    the project / epic (a task create under the epic: tasks, changes, events)
    must not wait on it; a FOR UPDATE here deadlocked with the change-seq
    counter (data-reviewer / reliability-reviewer P1)."""
    import threading

    from app.storage.postgres import PostgresBackend
    _ok(client.patch(P, json={"client_id": w.a}))
    locked, release = threading.Event(), threading.Event()
    out = {}

    def _pause():
        locked.set()
        release.wait(JOIN_TIMEOUT)

    if level == "project":
        real = PostgresBackend._client_snapshot

        def paused(project_id, epic_ids):
            _pause()
            return real(project_id, epic_ids)

        monkeypatch.setattr(PostgresBackend, "_client_snapshot", staticmethod(paused))
    else:
        # 90788b5e: the epic null-clear gate reads only the locked row (no
        # snapshot), so pause on the next step taken while the lock is held:
        # in the gated thread only (the writer's create_task calls it too).
        real_pk = PostgresBackend._override_pk

        def paused_pk(self, project_id, value):
            if threading.current_thread().name == "gated":
                _pause()
            return real_pk(self, project_id, value)

        monkeypatch.setattr(PostgresBackend, "_override_pk", paused_pk)

    def gated():
        with app.app_context():
            try:
                if level == "project":
                    app.storage.update_project("demo", {"client_id": w.a},
                                               client_change_allowed=False)
                else:
                    app.storage.update_epic("demo", "E", {"client_id": None},
                                            client_change_allowed=False)
                out["gated"] = "ok"
            except Exception as exc:  # noqa: BLE001
                out["gated"] = exc

    def writer():
        with app.app_context():
            try:
                app.storage.create_task("demo", {"title": "concurrent", "epic_key": "E"})
                out["writer"] = "ok"
            except Exception as exc:  # noqa: BLE001
                out["writer"] = exc

    t1 = threading.Thread(target=gated, daemon=True, name="gated")
    t1.start()
    try:
        assert locked.wait(JOIN_TIMEOUT)
        t2 = threading.Thread(target=writer, daemon=True)
        t2.start()
        t2.join(10)
        assert not t2.is_alive(), "an FK insert waited on the gated PATCH's row lock"
        assert out["writer"] == "ok", out
    finally:
        release.set()
        t1.join(JOIN_TIMEOUT)
    assert out["gated"] == "ok", out


# --------------------------------------------------------------------------- #
# CLIENT-5: GET .../tasks?client=<public_id> filters on the EFFECTIVE client,
# before pagination, on both backends.
# --------------------------------------------------------------------------- #
def _keys(c, qs):
    r = c.get(f"{P}/tasks?{qs}")
    assert r.status_code == 200, r.get_json()
    return sorted(x["key"] for x in r.get_json())


def _client_world(c, w):
    """Project A; epic E overrides B. T-1 under E (B), T-2 inherits A, T-3 own
    override B, T-4 under E with own override A, T-5 owned by bot (inherits A)."""
    _ok(c.patch(P, json={"client_id": w.a}))
    _ok(c.patch(f"{P}/epics/E", json={"client_id": w.b}))
    _ok(c.post(f"{P}/tasks", json={"title": "T3", "key": "T-3", "client_id": w.b}), 201)
    _ok(c.post(f"{P}/tasks", json={"title": "T4", "key": "T-4", "epic_key": "E",
                                   "client_id": w.a}), 201)
    _ok(c.post(f"{P}/tasks", json={"title": "T5", "key": "T-5"}), 201)
    _ok(c.patch(f"{P}/tasks/T-5", json={"owner": "bot"}))


def test_client_filter_matches_effective_client(client, w):
    _client_world(client, w)
    assert _keys(client, f"client={w.a}") == ["T-2", "T-4", "T-5"]
    assert _keys(client, f"client={w.b}") == ["T-1", "T-3"]
    # Every row the filter returns resolves to that client, and the rest do not.
    rows = _ok(client.get(f"{P}/tasks"))
    for cid in (w.a, w.b):
        assert sorted(r["key"] for r in rows if r["effective_client_id"] == cid) == \
            _keys(client, f"client={cid}")
    # Every returned row DISPLAYS the client it was selected for.
    for cid in (w.a, w.b):
        assert {r["effective_client_id"]
                for r in _ok(client.get(f"{P}/tasks?client={cid}"))} == {cid}
    # A client attached elsewhere, or no client at all: an empty list, not an error.
    # (The list is project-scoped anyway; the cross-project epic hop is proven by
    # test_postgres_epic_hop_ignores_an_epic_of_another_project.)
    assert _keys(client, f"client={w.other}") == []
    assert _keys(client, f"client={uuid.uuid4()}") == []
    # Combined with the other filters, on every DynamoDB read path (base, GSI1, GSI2).
    assert _keys(client, f"client={w.b}&epic=E") == ["T-1"]
    assert _keys(client, f"client={w.a}&epic=E") == ["T-4"]
    assert _keys(client, f"client={w.a}&status=todo") == ["T-2", "T-4", "T-5"]
    assert _keys(client, f"client={w.a}&owner=bot") == ["T-5"]
    assert _keys(client, f"client={w.b}&owner=bot") == []
    assert _keys(client, f"client={w.b}&q=T3") == ["T-3"]
    _ok(client.patch(f"{P}/tasks/T-3", json={"priority": "P1"}))
    _ok(client.post(f"{P}/tasks", json={"title": "T6", "key": "T-6", "tags": ["x"]}), 201)
    assert _keys(client, f"client={w.b}&priority=P1") == ["T-3"]
    assert _keys(client, f"client={w.a}&priority=P1") == []
    assert _keys(client, f"client={w.a}&tag=x") == ["T-6"]
    assert _keys(client, f"client={w.b}&tag=x") == []
    # The filter follows a re-target: clearing the epic override moves T-1 to A.
    _ok(client.patch(f"{P}/epics/E", json={"client_id": None}))
    assert _keys(client, f"client={w.b}") == ["T-3"]
    assert _keys(client, f"client={w.a}") == ["T-1", "T-2", "T-4", "T-5", "T-6"]
    # No project client: only explicit levels match.
    _ok(client.patch(P, json={"client_id": None}))
    assert _keys(client, f"client={w.a}") == ["T-4"]


def test_client_filter_archived_and_detached_clients(client, w):
    """An archived client still set as an override matches as usual; a client
    detached (allowed only once nothing names it) matches nothing."""
    _client_world(client, w)
    _ok(client.post(f"/api/v1/clients/{w.b}/archive"))
    assert _keys(client, f"client={w.b}") == ["T-1", "T-3"]
    _ok(client.patch(f"{P}/tasks/T-3", json={"client_id": None}))
    _ok(client.patch(f"{P}/epics/E", json={"client_id": None}))
    r = client.delete(f"{P}/clients/{w.b}")
    assert r.status_code == 204, r.get_json()
    assert _keys(client, f"client={w.b}") == []
    assert _keys(client, f"client={w.a}") == ["T-1", "T-2", "T-3", "T-4", "T-5"]


def test_client_filter_is_applied_before_pagination(client, w):
    _client_world(client, w)
    r = client.get(f"{P}/tasks?client={w.b}&limit=1")
    assert r.status_code == 200
    first = r.get_json()
    assert len(first) == 1
    assert r.headers["X-Total-Count"] == "2"
    assert r.headers["X-Has-More"] == "true"
    link = r.headers["Link"]
    assert f"client={w.b}" in link and "offset=1" in link, link
    nxt = link[link.index("<") + 1:link.index(">")]
    r2 = client.get(nxt)
    assert r2.status_code == 200
    second = r2.get_json()
    assert r2.headers["X-Has-More"] == "false" and "Link" not in r2.headers
    assert r2.headers["X-Total-Count"] == "2"
    assert sorted(x["key"] for x in first + second) == ["T-1", "T-3"]
    # An offset past the filtered set is empty with the filtered total.
    r3 = client.get(f"{P}/tasks?client={w.b}&offset=5")
    assert (r3.get_json(), r3.headers["X-Total-Count"]) == ([], "2")


@pytest.mark.parametrize("bad", ["junk", "", "A" * 36,
                                 "6F8752FC-67E9-4745-8988-894944E6BBF6",
                                 "6f8752fc67e947458988894944e6bbf6",
                                 "6f8752fc-67e9-4745-8988-894944e6bbf6\n",
                                 " 6f8752fc-67e9-4745-8988-894944e6bbf6",
                                 "{6f8752fc-67e9-4745-8988-894944e6bbf6}"])
def test_client_filter_rejects_a_malformed_id(client, w, bad):
    r = client.get(f"{P}/tasks", query_string={"client": bad})
    assert r.status_code == 422, r.get_json()
    assert "client" in r.get_json()["errors"]["query"]


def test_client_filter_on_a_missing_project_is_404(client, w):
    assert client.get(f"/api/v1/projects/nope/tasks?client={w.a}").status_code == 404

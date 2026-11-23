"""CLIENT-6: the JSON export/import round-trips client overrides at all three
levels (project, epic, task) and the project header (L9), on BOTH backends.

Pins: export carries the OVERRIDE only (never the effective client) plus the
attached clients; import references only attached clients (unknown, unattached
or malformed -> ``failed``, never a new client); an absent ``client_id`` leaves
the stored override alone; the unchanged-row checks compare it; the billing
gate (6f8752fc, 90788b5e) and the admin gate on the project header; the 8f18886d
currency fence still holds after an import; a detach racing the import.
"""
from __future__ import annotations

import copy
import uuid

import pytest

from app.storage import clients as CL
from app.storage import keys as K

P = "/api/v1/projects/demo"


def _ok(r, code=200):
    assert r.status_code == code, (r.status_code, r.get_json())
    return r.get_json()


def _new_client(c, name):
    return _ok(c.post("/api/v1/clients", json={"name": name, "currency": "GBP"}), 201)[
        "public_id"]


def _attach(c, slug, cid):
    assert c.put(f"/api/v1/projects/{slug}/clients/{cid}").status_code == 204


@pytest.fixture
def w(client, project):
    """``demo``: clients A, B attached (A on the project), C attached elsewhere;
    epic E (override B), epic F (inherits); T-1 under E (override A), T-2 under F
    (no override), T-3 keyless (override B)."""
    a, b, other = _new_client(client, "A"), _new_client(client, "B"), _new_client(client, "C")
    _attach(client, project, a)
    _attach(client, project, b)
    _ok(client.post("/api/v1/projects", json={"slug": "elsewhere", "name": "X"}), 201)
    _attach(client, "elsewhere", other)
    _ok(client.patch(P, json={"client_id": a, "description": "src"}))
    _ok(client.post(f"{P}/epics", json={"key": "E", "title": "E", "client_id": b}), 201)
    _ok(client.post(f"{P}/epics", json={"key": "F", "title": "F"}), 201)
    _ok(client.post(f"{P}/tasks", json={"title": "T1", "key": "T-1", "epic_key": "E",
                                        "client_id": a}), 201)
    _ok(client.post(f"{P}/tasks", json={"title": "T2", "key": "T-2", "epic_key": "F"}), 201)
    t3 = _ok(client.post(f"{P}/tasks", json={"title": "T3", "client_id": b}), 201)
    return type("W", (), {"a": a, "b": b, "other": other, "t3": t3["public_id"]})


def _export(c, slug="demo"):
    return _ok(c.get(f"/api/v1/projects/{slug}/export?format=json"))


def _by_title(doc):
    return {t["title"]: t for t in doc["tasks"]}


def _state(c, slug="demo"):
    base = f"/api/v1/projects/{slug}"
    proj = _ok(c.get(base))
    epics = {e["key"]: e["client_id"] for e in _ok(c.get(f"{base}/epics"))}
    tasks = {t["title"]: (t["client_id"], t["effective_client_id"], t["version"])
             for t in _ok(c.get(f"{base}/tasks"))}
    return proj["client_id"], epics, tasks


def test_export_carries_overrides_only_and_attached_clients(client, w):
    doc = _export(client)
    assert doc["project"]["client_id"] == w.a
    assert {e["key"]: e["client_id"] for e in doc["epics"]} == {"E": w.b, "F": None}
    tasks = _by_title(doc)
    assert {k: v["client_id"] for k, v in tasks.items()} == \
        {"T1": w.a, "T2": None, "T3": w.b}
    # The override only: T-2 inherits A through the project but exports null.
    assert all("effective_client_id" not in t for t in doc["tasks"])
    assert sorted((c["public_id"], c["name"], c["currency"]) for c in doc["clients"]) == \
        sorted([(w.a, "A", "GBP"), (w.b, "B", "GBP")])
    assert all(set(c) == {"public_id", "name", "currency"} for c in doc["clients"])


def test_round_trip_into_a_fresh_project_and_reimport_is_a_no_op(client, w):
    doc = _export(client)
    assert client.delete(P).status_code in (200, 204)
    _ok(client.post("/api/v1/projects", json={"slug": "dest", "name": "Dest"}), 201)
    for cid in (w.a, w.b):
        _attach(client, "dest", cid)
    body = _ok(client.post("/api/v1/projects/dest/import", json=doc))
    assert (body["created"], body["failed"]) == (3, [])
    proj = _ok(client.get("/api/v1/projects/dest"))
    # L9: the header applies (the slug never changes).
    assert (proj["slug"], proj["name"], proj["description"], proj["client_id"]) == \
        ("dest", "Demo", "src", w.a)
    pc, epics, tasks = _state(client, "dest")
    assert epics == {"E": w.b, "F": None}
    assert {k: v[:2] for k, v in tasks.items()} == {
        "T1": (w.a, w.a), "T2": (None, w.a), "T3": (w.b, w.b)}
    again = _ok(client.post("/api/v1/projects/dest/import", json=doc))
    assert (again["created"], again["updated"], again["unchanged"], again["failed"]) == \
        (0, 0, 3, [])
    assert _state(client, "dest")[2] == tasks  # no version bump
    assert _export(client, "dest")["project"] == {**doc["project"], "slug": "dest"}


def test_a_client_only_change_is_one_update_with_a_version_bump(client, w):
    doc = _export(client)
    before = _state(client)[2]
    _by_title(doc)["T2"]["client_id"] = w.b
    body = _ok(client.post(f"{P}/import", json=doc))
    assert (body["updated"], body["unchanged"], body["failed"]) == (1, 2, [])
    after = _state(client)[2]
    assert after["T2"] == (w.b, w.b, before["T2"][2] + 1)
    # null clears; the task inherits from its epic chain again.
    _by_title(doc)["T1"]["client_id"] = None
    _by_title(doc)["T2"]["client_id"] = None
    next(e for e in doc["epics"] if e["key"] == "E")["client_id"] = None
    doc["project"]["client_id"] = None
    body = _ok(client.post(f"{P}/import", json=doc))
    assert body["failed"] == []
    pc, epics, tasks = _state(client)
    assert pc is None and epics["E"] is None
    assert tasks["T1"][:2] == (None, None) and tasks["T3"][:2] == (w.b, w.b)


def test_an_absent_client_id_leaves_the_stored_override_alone(client, w):
    """A document from before CLIENT-6 carries no client_id key at all."""
    doc = _export(client)
    for row in [doc["project"], *doc["epics"], *doc["tasks"]]:
        row.pop("client_id")
    for t in doc["tasks"]:
        t["title"] += " v2"
    body = _ok(client.post(f"{P}/import", json=doc))
    assert (body["updated"], body["failed"]) == (3, [])
    pc, epics, tasks = _state(client)
    assert pc == w.a and epics == {"E": w.b, "F": None}
    assert {k: v[0] for k, v in tasks.items()} == {"T1 v2": w.a, "T2 v2": None, "T3 v2": w.b}


@pytest.mark.parametrize("bad", ["unknown", "unattached", "malformed"])
def test_unattached_unknown_or_malformed_goes_to_failed(client, w, bad):
    cid = {"unknown": str(uuid.uuid4()), "unattached": w.other, "malformed": "junk"}[bad]
    n_clients = len(_ok(client.get("/api/v1/clients")))
    doc = _export(client)
    before = _state(client)
    _by_title(doc)["T2"].update(client_id=cid, title="T2 renamed")
    epic_e = next(e for e in doc["epics"] if e["key"] == "E")
    epic_e.update(client_id=cid, title="E renamed")
    doc["project"].update(client_id=cid, description="new desc")
    new = {"public_id": str(uuid.uuid4()), "title": "T4", "client_id": cid}
    doc["tasks"].append(new)
    r = client.post(f"{P}/import", json=doc)
    assert r.status_code == 207, r.get_json()
    body = r.get_json()
    msg = CL.CLIENT_NOT_FOUND
    assert sorted((f["task_key_or_line"], f["error"]) for f in body["failed"]) == sorted([
        ("project", msg), ("epic E", msg), ("T-2", msg), ("T4", msg)])
    # The tasks are skipped; the epic and the project header apply the rest.
    pc, epics, tasks = _state(client)
    assert (pc, epics) == before[:2]
    assert tasks == before[2]
    assert _ok(client.get(f"{P}/epics/E"))["title"] == "E renamed"
    assert _ok(client.get(P))["description"] == "new desc"
    # Import never creates a client, and the 422 body never names the id.
    assert len(_ok(client.get("/api/v1/clients"))) == n_clients
    assert cid not in r.get_data(as_text=True)


def test_import_then_fenced_currency_patch(client, w):
    """8f18886d obligation: import writes no PCLIENT# item, so the attach_seq
    fence is untouched and a currency PATCH still succeeds after an import that
    set an override, on both backends."""
    doc = _export(client)
    _by_title(doc)["T2"]["client_id"] = w.b
    _ok(client.post(f"{P}/import", json=doc))
    r = client.patch(f"/api/v1/clients/{w.b}", json={"currency": "EUR"})
    assert (r.status_code, r.get_json()["currency"]) == (200, "EUR")
    assert _ok(client.get(f"{P}/tasks/T-2"))["client_id"] == w.b


def test_dynamo_import_loses_a_detach_race_per_row(app, client, w):
    """The attachment ConditionCheck rides every task/epic write that names a
    new client: with the attachment marked ``detaching`` (CLIENT-2 protocol,
    step a) those rows go to ``failed`` and nothing names the client."""
    if app._backend != "dynamodb":
        pytest.skip("DynamoDB detach mark")
    doc = _export(client)
    _by_title(doc)["T2"]["client_id"] = w.b
    next(e for e in doc["epics"] if e["key"] == "F")["client_id"] = w.b
    doc["tasks"].append({"public_id": str(uuid.uuid4()), "title": "T4", "client_id": w.b})
    raw = app._dynamo_table
    raw.update_item(Key={"PK": K.pk("demo"), "SK": K.project_client_sk(w.b)},
                    UpdateExpression="SET detaching = :t",
                    ExpressionAttributeValues={":t": "tok"})
    with app.app_context():
        # The pre-check reads the attachment as attached (detaching still
        # counts); the transaction's check is what refuses.
        assert app.storage.client_attached("demo", w.b)
    r = client.post(f"{P}/import", json=doc)
    assert r.status_code == 207, r.get_json()
    assert sorted(f["task_key_or_line"] for f in r.get_json()["failed"]) == \
        ["T-2", "T4", "epic F"]
    _, epics, tasks = _state(client)
    assert epics["F"] is None and tasks["T2"][0] is None and "T4" not in tasks


def test_dynamo_create_naming_a_client_never_clobbers_a_concurrent_create(
        app, client, w, monkeypatch):
    """reliability-reviewer P2 on f53d951: a task created (and claimed) between
    the import's bulk read and its client-naming create must not be overwritten
    (owner wiped, version reset); the import updates it, version-pinned."""
    if app._backend != "dynamodb":
        pytest.skip("DynamoDB create path")
    pubid = str(uuid.uuid4())
    doc = _export(client)
    doc["tasks"].append({"public_id": pubid, "title": "N", "client_id": w.b})
    storage = app.storage
    real = type(storage)._import_task_txn
    raced = []

    def racing(slug, item, cond, pid, **kw):
        if item["public_id"] == pubid and not raced:
            raced.append(1)
            # Another writer's item at the same key: created, then claimed.
            storage._put({
                **item,
                "title": "N (racer)", "owner": "agent-x", "version": 3,
                "status": "in_progress", CL.CLIENT_ATTR: w.b})
        return real(storage, slug, item, cond, pid, **kw)

    monkeypatch.setitem(vars(storage), "_import_task_txn", racing)
    body = _ok(client.post(f"{P}/import", json=doc))
    assert raced and body["failed"] == []
    assert (body["created"], body["updated"]) == (0, 1)
    got = _ok(client.get(f"{P}/tasks/{pubid}"))
    # The racer's claim survives; the doc's fields land as one version bump.
    assert (got["owner"], got["version"], got["title"], got["client_id"]) == \
        ("agent-x", 4, "N", w.b)


def test_a_repeated_epic_key_takes_the_last_rows_override(client, w):
    """Rebased onto f59957e9's ``created_here`` dedup: an epic key listed twice
    is ONE epic whose override is the last row's, on both backends (Postgres
    writes its in-memory epic twice). Holds for a new key and an existing one."""
    doc = _export(client)
    doc["epics"] += [
        {"key": "N", "title": "n1", "client_id": w.a},
        {"key": "N", "title": "n2", "client_id": w.b},
        {"key": "F", "title": "F", "client_id": w.a},
        {"key": "F", "title": "F", "client_id": w.b},
    ]
    body = _ok(client.post(f"{P}/import", json=doc))
    assert body["failed"] == [], body
    _, epics, _ = _state(client)
    assert (epics["N"], epics["F"]) == (w.b, w.b), epics
    got = {e["key"]: e["title"] for e in _ok(client.get(f"{P}/epics"))}
    assert got["N"] == "n2", got


def test_dynamo_client_gated_import_writes_carry_the_meta_guard(app, client, w):
    """Ported onto f59957e9: an import's client-naming task create and epic
    override write are transactions that carry the META guard, so on a project
    marked ``deleting`` each is the project's 404 and writes nothing. (No
    monkeypatching: the marker is set on the raw table, as a delete sets it.)"""
    if app._backend != "dynamodb":
        pytest.skip("DynamoDB META guard")
    from app.storage.errors import NotFound

    raw = app._dynamo_table
    pid = _ok(client.get(P))["public_id"]
    pubid = str(uuid.uuid4())
    raw.update_item(Key={"PK": K.pk("demo"), "SK": K.project_sk()},
                    UpdateExpression="SET deleting = :t",
                    ExpressionAttributeValues={":t": "tok"})
    try:
        with app.app_context():
            st = app.storage
            item = {"PK": K.pk("demo"), "SK": K.task_sk(pubid), "type": "task",
                    "project_slug": "demo", "public_id": pubid, "title": "late",
                    "status": "todo", "version": 1, CL.CLIENT_ATTR: w.a}
            with pytest.raises(NotFound):
                st._import_task_txn("demo", item, ("attribute_not_exists(PK)", {}, {}),
                                    pid, create=True)
            with pytest.raises(NotFound):
                st._import_epic_client("demo", "F", w.a, pid)
            assert raw.get_item(Key={"PK": K.pk("demo"), "SK": K.task_sk(pubid)},
                                ConsistentRead=True).get("Item") is None
            epic = raw.get_item(Key={"PK": K.pk("demo"), "SK": K.epic_sk("F")},
                                ConsistentRead=True)["Item"]
            assert CL.CLIENT_ATTR not in epic or epic[CL.CLIENT_ATTR] is None
        doc = _export(client)
        doc["tasks"].append({"public_id": pubid, "title": "late", "client_id": w.a})
        assert client.post(f"{P}/import", json=doc).status_code == 404
        assert raw.get_item(Key={"PK": K.pk("demo"), "SK": K.task_sk(pubid)},
                            ConsistentRead=True).get("Item") is None
    finally:
        raw.update_item(Key={"PK": K.pk("demo"), "SK": K.project_sk()},
                        UpdateExpression="REMOVE deleting")


@pytest.mark.postgres_only
def test_postgres_import_reruns_once_after_a_detach_trips_the_fk(app, client, w, monkeypatch):
    """A detach committed after the import resolved a client trips the composite
    FK and rolls the import back; one re-run resolves afresh. A second trip is
    the override 422 (retryable), never a partial import."""
    from app.storage.postgres import _ImportFkTrip
    storage = app.storage
    real = type(storage)._import_doc_once
    calls = []

    def flaky(**kw):
        calls.append(1)
        if len(calls) <= trips:
            raise _ImportFkTrip()
        return real(storage, *kw.pop("_a"), **kw)

    def wrapper(slug, doc, **kw):
        return flaky(_a=(slug, doc), **kw)

    monkeypatch.setitem(vars(storage), "_import_doc_once", wrapper)
    doc = _export(client)
    _by_title(doc)["T2"]["title"] = "T2 retried"
    trips = 1
    body = _ok(client.post(f"{P}/import", json=doc))
    assert (len(calls), body["updated"]) == (2, 1)
    calls.clear()
    trips = 2
    r = client.post(f"{P}/import", json=doc)
    assert (r.status_code, r.get_json()["message"]) == (422, CL.CLIENT_NOT_FOUND)
    assert len(calls) == 2


@pytest.mark.postgres_only
@pytest.mark.parametrize("header_change", [True, False])
def test_postgres_header_import_does_not_deadlock_a_task_writer(app, client, w, monkeypatch,
                                                                header_change):
    """reliability-reviewer / data-reviewer P1 on f53d951: the header's project
    change (the change-seq counter) must be taken AFTER the task locks, the
    order every task writer uses. Interleaving forced: a task PATCH holds T-2
    and is about to record its change when the import starts locking tasks."""
    import threading

    import app.services as S
    import app.storage.postgres as PGM

    doc = _export(client)
    _by_title(doc)["T2"]["title"] = "T2 by import"
    if header_change:
        doc["project"]["name"] = "Renamed by import"
    patch_at_rc, import_at_lock = threading.Event(), threading.Event()
    real_rc, real_lock = PGM.record_change, S._lock_changed

    def rc(*a, **kw):
        if threading.current_thread().name == "patch":
            patch_at_rc.set()
            import_at_lock.wait(10)
        return real_rc(*a, **kw)

    def lock(*a, **kw):
        if threading.current_thread().name == "import":
            import_at_lock.set()
        return real_lock(*a, **kw)

    monkeypatch.setattr(PGM, "record_change", rc)
    monkeypatch.setattr(S, "_lock_changed", lock)
    out = {}

    def run_patch():
        r = app.test_client().patch(f"{P}/tasks/T-2", json={"title": "T2 by patch"})
        out["patch"] = r.status_code

    def run_import():
        patch_at_rc.wait(10)
        r = app.test_client().post(f"{P}/import", json=doc)
        out["import"] = r.status_code

    threads = [threading.Thread(target=run_patch, name="patch"),
               threading.Thread(target=run_import, name="import")]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
    assert out == {"patch": 200, "import": 200}, out
    if header_change:
        assert _ok(client.get(P))["name"] == "Renamed by import"


# --------------------------------------------------------------------------- #
# Gates: billing for any client change (6f8752fc, 90788b5e), admin for the header
# --------------------------------------------------------------------------- #
from tests import test_clients_api as CA  # noqa: E402
from tests.test_clients_api import _patch_jwks, backend, capp, h, rsa_key  # noqa: E402,F401

DENIED = {"code": 403, "status": "Forbidden", "message": CL.CLIENT_CHANGE_NEEDS_BILLING}


def _plain_world(c, h):
    """No client on the project or any epic; task T carries an override (B),
    task U none. Under the coarse pre-check a writer may import here."""
    slug = CA._proj(c, h)
    b = CA._client(c, h, name="B")
    CA._attach(c, h, slug, b)
    base = f"/api/v1/projects/{slug}"
    t = _ok(c.post(f"{base}/tasks", json={"title": "T", "client_id": b},
                   headers=h["boss"]), 201)
    _ok(c.post(f"{base}/tasks", json={"title": "U"}, headers=h["staff"]), 201)
    return type("G", (), {"slug": slug, "b": b, "base": base, "tid": t["public_id"]})


def test_a_document_naming_a_client_needs_billing(capp, h):
    c = capp.test_client()
    g = _plain_world(c, h)
    doc = _ok(c.get(f"{g.base}/export?format=json", headers=h["staff"]))
    before = _ok(c.get(f"{g.base}/tasks", headers=h["staff"]))
    for who in ("staff", "writer", "boss_agent"):
        r = c.post(f"{g.base}/import", json=doc, headers=h[who])
        assert (r.status_code, r.get_json()) == (403, DENIED), who
    assert _ok(c.get(f"{g.base}/tasks", headers=h["staff"])) == before
    assert _ok(c.post(f"{g.base}/import", json=doc,
                      headers=h["staff_billing"]))["unchanged"] == 2


def test_clearing_an_override_without_billing_is_a_failed_row(capp, h):
    c = capp.test_client()
    g = _plain_world(c, h)
    doc = _ok(c.get(f"{g.base}/export?format=json", headers=h["staff"]))
    for t in doc["tasks"]:
        t["client_id"] = None
        t["title"] += "!"
    r = c.post(f"{g.base}/import", json=doc, headers=h["staff"])
    assert r.status_code == 207, r.get_json()
    assert r.get_json()["failed"] == [
        {"task_key_or_line": "T!", "error": CL.CLIENT_CHANGE_NEEDS_BILLING}]
    assert r.get_json()["updated"] == 1  # U: null over no override is a no-op
    got = _ok(c.get(f"{g.base}/tasks/{g.tid}", headers=h["staff"]))
    assert (got["title"], got["client_id"]) == ("T", g.b)
    # With billing the same document clears it.
    body = _ok(c.post(f"{g.base}/import", json=doc, headers=h["staff_billing"]))
    assert body["failed"] == []
    assert _ok(c.get(f"{g.base}/tasks/{g.tid}", headers=h["staff"]))["client_id"] is None


def test_the_project_header_needs_admin(capp, h):
    c = capp.test_client()
    g = _plain_world(c, h)
    doc = _ok(c.get(f"{g.base}/export?format=json", headers=h["staff"]))
    head = copy.deepcopy(doc)
    head["project"].update(name="Renamed", default_branch="trunk")
    for who in ("staff", "staff_billing"):
        r = c.post(f"{g.base}/import", json=head, headers=h[who])
        if who == "staff":
            assert (r.status_code, r.get_json()) == (403, DENIED)  # T names B
            continue
        assert r.status_code == 207, r.get_json()
        assert r.get_json()["failed"] == [
            {"task_key_or_line": "project", "error": CL.PROJECT_FIELDS_NEED_ADMIN}]
    proj = _ok(c.get(g.base, headers=h["staff"]))
    assert (proj["name"], proj["default_branch"]) == ("P", "main")
    # Global admin + billing member (boss): applied, and the client too.
    head["project"]["client_id"] = g.b
    body = _ok(c.post(f"{g.base}/import", json=head, headers=h["boss"]))
    assert body["failed"] == []
    proj = _ok(c.get(g.base, headers=h["staff"]))
    assert (proj["name"], proj["default_branch"], proj["client_id"]) == \
        ("Renamed", "trunk", g.b)
    # Billing without admin, changing ONLY the header's client: a project row.
    only_client = copy.deepcopy(doc)
    for t in only_client["tasks"]:
        t.pop("client_id")
    only_client["project"]["client_id"] = None
    r = c.post(f"{g.base}/import", json=only_client, headers=h["staff_billing"])
    assert r.status_code == 207, r.get_json()
    assert r.get_json()["failed"] == [
        {"task_key_or_line": "project", "error": CL.PROJECT_FIELDS_NEED_ADMIN}]
    assert r.get_json()["total"] == 2  # tasks only, not the project row
    assert _ok(c.get(g.base, headers=h["staff"]))["client_id"] == g.b
    # A bare global admin (admin agent) has admin but no billing: the header's
    # fields apply only when the client is unchanged.
    head["project"].update(name="Again", client_id=None)
    r = c.post(f"{g.base}/import", json=head, headers=h["boss_agent"])
    assert (r.status_code, r.get_json()) == (403, DENIED)

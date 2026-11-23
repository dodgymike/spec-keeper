"""PORTAL-3: the client portal billing summary and the H3 opt-in setter, on
every backend in ``TEST_BACKENDS``.

* by default a client sees ``hours_enabled: false`` and nothing else, the same
  body on every project whatever time exists (no oracle);
* the opt-in (``PUT /projects/{slug}/clients/{id}/portal-settings``) needs
  billing on the project (and on every project the client is on), is audited,
  and is refused byte-identically to everyone else;
* hours, then hours and amounts, per task and per epic, for the client's own
  effective-client work only, closed tracked time only; never rates or
  per-person time; every total is the sum of its rounded rows;
* ``from_you`` on client notes (46be3e06).
"""
from __future__ import annotations

import uuid
from datetime import timedelta
from fractions import Fraction

import pytest

from app import billing as B, helpers
from app.storage.dto import ClientDTO, ReportTupleDTO
from tests.test_reports_api import (  # noqa: F401  (fixtures)
    DAY0, G_HUMAN, MANAGER, STAFF, STAFF2, _client, _entry, _patch_jwks, _project, _pub,
    _rate_on, _st, _task, _tok, at, c, h, rapp, rsa_key,
)

G_CLIENT = helpers.CLIENT_GROUP
P = "/api/v1/portal/projects"
QS = {"from": str(DAY0.date()), "to": str((DAY0 + timedelta(days=20)).date())}


def _client_user(rapp, cid, rsa_key):
    sub = str(uuid.uuid4())
    _st(rapp, "add_client_member", cid, sub)
    return sub, _tok(rsa_key, sub, [G_CLIENT, G_HUMAN])


def _opt_in(c, h, slug, cid, hours=True, amounts=False, who="manager"):
    return c.put(f"/api/v1/projects/{slug}/clients/{cid}/portal-settings",
                 json={"show_hours": hours, "show_amounts": amounts}, headers=h[who])


def _backdate_hand_over(rapp, slug, when):
    """The tests book time 40 days back, so the tasks must have been the
    client's since before that: move every hand-over marker in the project to
    ``when`` (a test-only write; the live code never moves one backwards)."""
    import sqlalchemy as sa
    from boto3.dynamodb.conditions import Key
    from app.extensions import db
    from app.storage import keys as K
    with rapp.app_context():
        if rapp._backend == "postgres":
            with db.engine.begin() as conn:
                pid = conn.execute(sa.text("SELECT id FROM projects WHERE slug = :s"),
                                   {"s": slug}).scalar_one()
                conn.execute(sa.text("UPDATE projects SET client_changed_at = :t WHERE id = :p"),
                             {"t": when, "p": pid})
                for table in ("epics", "tasks"):
                    conn.execute(sa.text(f"UPDATE {table} SET client_changed_at = :t "
                                         "WHERE project_id = :p"), {"t": when, "p": pid})
            return
        table = rapp.storage.table
        items = table.query(KeyConditionExpression=Key("PK").eq(K.pk(slug)),
                            ConsistentRead=True)["Items"]
        for it in items:
            if it.get("type") in ("project", "epic", "task"):
                table.update_item(Key={"PK": it["PK"], "SK": it["SK"]},
                                  UpdateExpression="SET client_changed_at = :t",
                                  ExpressionAttributeValues={":t": when.isoformat()})


def _world(rapp, c, h, rsa_key):
    """Project with clients A (the project's) and B. A: tasks a1 (epic E) and a2;
    B: task b1. Entries by two people; one RUNNING timer on a1."""
    slug = _project(c, h)
    a = _client(rapp, slug, name="Acme", project=True)
    b = _client(rapp, slug, name="Bolt")
    assert c.post(f"/api/v1/projects/{slug}/epics", json={"key": "E", "title": "Epic E"},
                  headers=h["manager"]).status_code == 201
    a1 = _task(c, h, slug, title="alpha", epic_key="E")
    a2 = _task(c, h, slug, title="beta")
    b1 = _task(c, h, slug, title="bolt work", client_id=b)
    _backdate_hand_over(rapp, slug, DAY0 - timedelta(days=1))
    _entry(rapp, slug, a1, STAFF, at(1, 9), 60)
    _entry(rapp, slug, a1, STAFF2, at(1, 11), 30)
    _entry(rapp, slug, a2, STAFF, at(2, 9), 20)
    _entry(rapp, slug, b1, STAFF, at(3, 9), 45)
    sub, tok = _client_user(rapp, a, rsa_key)
    return slug, a, b, {"a1": a1, "a2": a2, "b1": b1}, tok


DISABLED = {"hours_enabled": False, "amounts_enabled": False, "currency": None,
            "currency_exponent": None, "totals": None, "epics": [], "tasks": []}


def test_not_shared_by_default_and_identical_everywhere(rapp, c, h, rsa_key):
    slug, a, _b, _ids, tok = _world(rapp, c, h, rsa_key)
    r = c.get(f"{P}/{slug}/billing", query_string=QS, headers=tok)
    assert r.status_code == 200, r.get_json()
    body = r.get_json()
    assert {k: v for k, v in body.items() if k not in ("from", "to")} == DISABLED
    # A second attached project with no time at all answers byte-identically.
    other = _project(c, h)
    _st(rapp, "attach_client", other, a)
    r2 = c.get(f"{P}/{other}/billing", query_string=QS, headers=tok)
    assert r2.status_code == 200 and r2.get_data() == r.get_data()


def test_the_opt_in_needs_billing_and_is_audited(rapp, c, h, rsa_key):
    slug, a, _b, _ids, tok = _world(rapp, c, h, rsa_key)
    ghost = f"gh-{uuid.uuid4().hex[:8]}"
    want = c.put(f"/api/v1/projects/{ghost}/clients/{a}/portal-settings",
                 json={"show_hours": True}, headers=h["human_admin"])
    assert want.status_code == 404
    for who in ("human_admin", "agent", "staff", "outsider", "manager_agent"):
        r = _opt_in(c, h, slug, a, who=who)
        assert r.status_code == 404, (who, r.status_code)
        assert r.get_data(as_text=True).replace(slug, "S") == \
            want.get_data(as_text=True).replace(ghost, "S"), who
    assert c.put(f"/api/v1/projects/{slug}/clients/{a}/portal-settings",
                 json={"show_hours": True}, headers=tok).status_code == 404  # a client
    assert _opt_in(c, h, slug, a, hours=False, amounts=True).status_code == 422
    r = _opt_in(c, h, slug, a, hours=True)
    assert r.status_code == 200, r.get_json()
    assert r.get_json()["portal_settings"] == {"show_hours": True, "show_amounts": False}
    assert _opt_in(c, h, slug, a, hours=True).status_code == 200  # same value: no-op
    audit = _st(rapp, "list_audit_entries", project=slug, entity_type="client", entity_id=a)
    assert len(audit) == 1
    assert audit[0].action == "update" and audit[0].actor_sub == MANAGER
    assert audit[0].before == {"show_hours": False, "show_amounts": False}
    assert audit[0].after == {"show_hours": True, "show_amounts": False}


def test_billing_on_this_project_suffices_and_is_per_project(rapp, c, h, rsa_key):
    """Task 18b3aaaf: the opt-in is per (client, project) pair. A manager with
    billing only on `slug` opts the client in there although the client is also
    on a project where the manager holds nothing; it does not show on `other`;
    and on `other` the same caller still gets the missing-project 404."""
    slug, a, _b, _ids, tok = _world(rapp, c, h, rsa_key)
    other = _project(c, h, members=())  # the manager holds nothing there
    _st(rapp, "attach_client", other, a)
    assert _opt_in(c, h, slug, a).status_code == 200
    assert _opt_in(c, h, other, a).status_code == 404  # no billing HERE
    ghost = f"gh-{uuid.uuid4().hex[:8]}"
    want = c.put(f"/api/v1/projects/{ghost}/clients/{a}/portal-settings",
                 json={"show_hours": True}, headers=h["manager"])
    got = _opt_in(c, h, other, a)
    assert got.get_data(as_text=True).replace(other, "S") == \
        want.get_data(as_text=True).replace(ghost, "S")
    on = c.get(f"{P}/{slug}/billing", query_string=QS, headers=tok).get_json()
    off = c.get(f"{P}/{other}/billing", query_string=QS, headers=tok).get_json()
    assert on["hours_enabled"] is True
    assert {k: v for k, v in off.items() if k not in ("from", "to")} == DISABLED
    # Settings live on the attachment: list_project_clients and the pair read.
    assert _st(rapp, "client_portal_settings", slug, a) == {
        "show_hours": True, "show_amounts": False}
    assert _st(rapp, "client_portal_settings", other, a) is None
    assert _st(rapp, "list_project_clients", other)[0].portal_settings is None
    by = {x.public_id: x.portal_settings for x in _st(rapp, "list_project_clients", slug)}
    assert by[a] == {"show_hours": True, "show_amounts": False} and by[_b] is None
    # The audit entry is on the project written, none on the other.
    assert len(_st(rapp, "list_audit_entries", project=slug,
                   entity_type="client", entity_id=a)) == 1
    assert _st(rapp, "list_audit_entries", project=other,
               entity_type="client", entity_id=a) == []


def test_a_newly_attached_project_starts_hidden_in_the_portal(rapp, c, h, rsa_key):
    slug, a, _b, _ids, tok = _world(rapp, c, h, rsa_key)
    assert _opt_in(c, h, slug, a, hours=True, amounts=True).status_code == 200
    other = _project(c, h)
    _st(rapp, "attach_client", other, a)
    off = c.get(f"{P}/{other}/billing", query_string=QS, headers=tok).get_json()
    assert {k: v for k, v in off.items() if k not in ("from", "to")} == DISABLED
    assert c.get(f"{P}/{slug}/billing", query_string=QS,
                 headers=tok).get_json()["amounts_enabled"] is True


def test_hours_then_amounts_for_the_clients_own_work(rapp, c, h, rsa_key):
    slug, a, _b, ids, tok = _world(rapp, c, h, rsa_key)
    _rate_on(rapp, slug, "project", _pub(rapp, slug), 6000)  # 60.00 EUR / h
    # A running timer on a1 is never shown.
    _st(rapp, "start_timer", slug, ids["a1"], principal_sub=STAFF2, actor_kind="human")
    assert _opt_in(c, h, slug, a, hours=True).status_code == 200
    body = c.get(f"{P}/{slug}/billing", query_string=QS, headers=tok).get_json()
    assert body["hours_enabled"] is True and body["amounts_enabled"] is False
    assert body["currency"] is None and body["totals"]["amount_minor"] is None
    rows = {t["title"]: t for t in body["tasks"]}
    assert set(rows) == {"alpha", "beta"}  # never B's task
    assert rows["alpha"]["hours"] == 1.5 and rows["beta"]["hours"] == 0.33
    assert rows["alpha"]["public_id"] == ids["a1"] and rows["alpha"]["epic_key"] == "E"
    assert body["totals"]["hours"] == 1.83
    assert [(e["epic_key"], e["title"], e["hours"]) for e in body["epics"]] == [
        ("E", "Epic E", 1.5), (None, None, 0.33)]
    text = str(body)
    for leak in (STAFF, STAFF2, "6000", "rate"):
        assert leak not in text
    assert _opt_in(c, h, slug, a, hours=True, amounts=True).status_code == 200
    body = c.get(f"{P}/{slug}/billing", query_string=QS, headers=tok).get_json()
    assert body["amounts_enabled"] is True and body["currency"] == "EUR"
    assert body["currency_exponent"] == 2
    rows = {t["title"]: t for t in body["tasks"]}
    assert rows["alpha"]["amount_minor"] == 9000 and rows["beta"]["amount_minor"] == 2000
    assert body["totals"] == {"hours": 1.83, "hours_hundredths": 183, "amount_minor": 11000,
                              "fully_priced": True}
    assert sum(e["amount_minor"] for e in body["epics"]) == 11000


def test_hand_over_clips_the_summary(rapp, c, h, rsa_key):
    """B's task handed to A shows A only time booked after the hand-over."""
    slug, a, _b, ids, tok = _world(rapp, c, h, rsa_key)
    assert _opt_in(c, h, slug, a, hours=True).status_code == 200
    t = _st(rapp, "get_task", slug, ids["b1"])
    _st(rapp, "update_task", slug, ids["b1"], {"client_id": a}, str(t.version))
    body = c.get(f"{P}/{slug}/billing", query_string=QS, headers=tok).get_json()
    assert "bolt work" not in {t["title"] for t in body["tasks"]}


def test_range_validation(rapp, c, h, rsa_key):
    slug, a, _b, _ids, tok = _world(rapp, c, h, rsa_key)
    bad = ({"from": "2026-01-10", "to": "2026-01-01"},
           {"from": "2024-01-01", "to": "2026-01-01"}, {"from": "nope"},
           # security P2 / reliability F1: never a 500 at the date edges
           {"to": "9999-12-31"}, {"to": "0001-01-01"},
           {"from": "9999-12-31", "to": "9999-12-31"},
           # architecture P1-1: the 366-day bound applies after the defaults
           {"from": "2015-01-01"}, {"from": "2999-12-01"})
    for opted_in in (False, True):
        for qs in bad:
            r = c.get(f"{P}/{slug}/billing", query_string=qs, headers=tok)
            assert r.status_code == 422, (opted_in, qs, r.status_code)
        _opt_in(c, h, slug, a)
    r = c.get(f"{P}/{slug}/billing", headers=tok)
    assert r.status_code == 200 and r.headers["Cache-Control"] == "private, no-store"
    got = r.get_json()
    from datetime import date
    assert (date.fromisoformat(got["to"]) - date.fromisoformat(got["from"])).days == 89


def test_from_you_marks_only_the_callers_own_portal_comments(rapp, c, h, rsa_key):
    slug, a, _b, ids, tok = _world(rapp, c, h, rsa_key)
    _sub2, tok2 = _client_user(rapp, a, rsa_key)
    assert c.post(f"{P}/{slug}/tasks/{ids['a2']}/comments", json={"body": "mine"},
                  headers=tok).status_code == 201
    assert c.post(f"{P}/{slug}/tasks/{ids['a2']}/comments", json={"body": "colleague"},
                  headers=tok2).status_code == 201
    _st(rapp, "append_task_note", slug, ids["a2"],
        {"body": "studio", "author": "x", "visibility": "client"})
    notes = {n["body"]: n["from_you"]
             for n in c.get(f"{P}/{slug}/tasks/{ids['a2']}", headers=tok).get_json()["notes"]}
    assert notes == {"mine": True, "colleague": False, "studio": False}


# --------------------------------------------------------------------------- #
# pure: the client-view rounding rule
# --------------------------------------------------------------------------- #
def _t(pubid, seconds, start):
    return ReportTupleDTO(project="p", kind="tracked", task_pubid=pubid, epic_key=None,
                          principal_sub="x", status=None, start=start,
                          end=start + timedelta(seconds=seconds), seconds=seconds,
                          open=False, task_exists=True, task_client_id="c",
                          epic_client_id=None, project_client_id=None)


def test_totals_are_the_sum_of_the_rounded_rows():
    """Three tasks of 20 minutes at 1.00/h: each row 0.33 h and 33 minor units
    (exact 33.33); the total is the row sum 0.99 h / 99, not the exact 1.00 / 100
    a staff report would print."""
    from app.storage.dto import RateDTO
    cl = ClientDTO(public_id="c", name="C", currency="EUR", archived_at=None,
                   created_at=DAY0, updated_at=DAY0, portal_settings=None)
    rate = RateDTO(public_id=str(uuid.uuid4()), scope_type="client", scope_id="c",
                   rate_kind="tracked", amount_minor_per_hour=100, currency="EUR",
                   effective_from=DAY0 - timedelta(days=1), created_by_sub="m",
                   created_at=DAY0)
    tuples = [_t(f"t{i}", 1200, DAY0 + timedelta(hours=i)) for i in range(3)]
    body = B.client_summary(slug="p", project_public_id="pp", client=cl, tuples=tuples,
                            tasks={f"t{i}": (f"T{i}", None) for i in range(3)}, epics={},
                            rates=[rate], show_amounts=True)
    assert [t["hours"] for t in body["tasks"]] == [0.33, 0.33, 0.33]
    assert [t["amount_minor"] for t in body["tasks"]] == [33, 33, 33]
    assert body["totals"] == {"hours": 0.99, "hours_hundredths": 99, "amount_minor": 99,
                              "fully_priced": True}
    assert body["epics"] == [{"epic_key": None, "title": None, "hours": 0.99,
                              "hours_hundredths": 99,
                              "amount_minor": 99, "fully_priced": True}]
    # A task with no usable rate (another currency) is flagged, not silently 0.
    odd = ClientDTO(public_id="c", name="C", currency="GBP", archived_at=None,
                    created_at=DAY0, updated_at=DAY0, portal_settings=None)
    body = B.client_summary(slug="p", project_public_id="pp", client=odd, tuples=tuples[:1],
                            tasks={"t0": ("T0", None)}, epics={}, rates=[rate],
                            show_amounts=True)
    assert body["tasks"][0]["amount_minor"] == 0 and body["tasks"][0]["fully_priced"] is False
    assert body["totals"]["fully_priced"] is False
    hours_only = B.client_summary(slug="p", project_public_id="pp", client=cl, tuples=tuples,
                                  tasks={f"t{i}": (f"T{i}", None) for i in range(3)}, epics={},
                                  rates=[rate], show_amounts=False)
    assert hours_only["totals"] == {"hours": 0.99, "hours_hundredths": 99, "amount_minor": None,
                                        "fully_priced": None}
    assert B.round_half_even(Fraction(3 * 1200 * 100, 3600)) == 100  # the staff total


def _int_not_bool(x):
    return type(x) is int


def test_hours_hundredths_pure_exact_integers_no_float_drift():
    """f85121a6: three 0.33 h tasks -> 33 each, total/epic 99 (integer sum)."""
    cl = ClientDTO(public_id="c", name="C", currency="EUR", archived_at=None,
                   created_at=DAY0, updated_at=DAY0, portal_settings=None)
    tuples = [_t(f"t{i}", 1200, DAY0 + timedelta(hours=i)) for i in range(3)]
    tuples.append(_t("t3", 5400, DAY0 + timedelta(hours=9)))  # 1.50 h
    body = B.client_summary(slug="p", project_public_id="pp", client=cl, tuples=tuples,
                            tasks={f"t{i}": (f"T{i}", None) for i in range(4)}, epics={},
                            rates=[], show_amounts=False)
    rows = body["tasks"]
    assert sorted(t["hours_hundredths"] for t in rows) == [33, 33, 33, 150]
    for r in rows + body["epics"] + [body["totals"]]:
        assert _int_not_bool(r["hours_hundredths"])
        assert r["hours_hundredths"] == round(r["hours"] * 100)
        assert r["hours"] == r["hours_hundredths"] / 100
    assert body["totals"]["hours_hundredths"] == sum(t["hours_hundredths"] for t in rows) == 249
    assert sum(e["hours_hundredths"] for e in body["epics"]) == 249


def test_hours_hundredths_over_http_and_disabled_and_openapi(rapp, c, h, rsa_key):
    slug, a, _b, ids, tok = _world(rapp, c, h, rsa_key)
    dis = c.get(f"{P}/{slug}/billing", query_string=QS, headers=tok).get_json()
    assert dis["totals"] is None and dis["tasks"] == [] and dis["epics"] == []
    assert "hours_hundredths" not in str(dis)
    assert _opt_in(c, h, slug, a, hours=True).status_code == 200
    body = c.get(f"{P}/{slug}/billing", query_string=QS, headers=tok).get_json()
    rows = {t["title"]: t for t in body["tasks"]}
    assert rows["alpha"]["hours_hundredths"] == 150 and rows["beta"]["hours_hundredths"] == 33
    for r in body["tasks"] + body["epics"] + [body["totals"]]:
        assert _int_not_bool(r["hours_hundredths"])
        assert r["hours_hundredths"] == round(r["hours"] * 100)
    assert body["totals"]["hours_hundredths"] == sum(t["hours_hundredths"] for t in body["tasks"])
    assert sum(e["hours_hundredths"] for e in body["epics"]) == body["totals"]["hours_hundredths"]
    schemas_ = c.get("/openapi.json").get_json()["components"]["schemas"]
    for name in ("PortalBillingTotals", "PortalBillingEpic", "PortalBillingTask"):
        got = [k for k in schemas_ if k.startswith(name)]
        assert got, name
        assert schemas_[got[0]]["properties"]["hours_hundredths"]["type"] == "integer"


@pytest.mark.parametrize("code,exp", [("EUR", 2), ("GBP", 2), ("JPY", 0), ("KWD", 3)])
def test_currency_exponents(code, exp):
    assert B.currency_exponent(code) == exp


def test_the_summary_is_throttled_but_the_disabled_answer_is_not(rapp, c, h, rsa_key,
                                                               monkeypatch):
    """Reliability/reviewer: the opted-in read takes the report budget (429
    with Retry-After); the not-shared answer never does (no read behind it)."""
    from app import api_ratelimit
    slug, a, _b, _ids, tok = _world(rapp, c, h, rsa_key)
    real = api_ratelimit.check_rate_limit

    def only_reports(cfg, sub, *a_, **k):  # the API-wide limiter stays real
        return (True, 7) if k.get("key_prefix") == "report#" else real(cfg, sub, *a_, **k)
    monkeypatch.setattr(api_ratelimit, "check_rate_limit", only_reports)
    assert c.get(f"{P}/{slug}/billing", headers=tok).status_code == 200  # not shared
    assert _opt_in(c, h, slug, a).status_code == 200
    r = c.get(f"{P}/{slug}/billing", headers=tok)
    assert r.status_code == 429 and r.headers["Retry-After"] == "7"

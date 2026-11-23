"""STATUSLOG-3 / STATUSLOG-9: the status-history read API and the task's clock
fields, on both backends (``TEST_BACKENDS``).

* ``GET /projects/{slug}/tasks/{ident}/status-history`` lists a task's CLOSED
  intervals oldest first, paged with ``X-Has-More`` / ``Link`` /
  ``X-Total-Count``, optionally filtered to those overlapping ``[start, end]``
  (aware times, ``end >= start``, at most 366 days apart).
* No existence oracle: a deleted task (whose intervals survive) answers exactly
  like a task that never existed, and a non-member gets the missing-project 404.
* Client-role callers (a token carrying ``helpers.CLIENT_GROUP``) are confined
  off this route (ACCESS-5); where a route is allow-listed for them they never
  receive ``actor_sub`` or ``actor_label``; every other reader does.
* ``TaskOut`` / ``TaskListOut`` carry ``status_entered_at`` (only while the clock
  times the CURRENT status) and ``status_seconds`` (closed whole seconds), the
  same on every response that returns a task.
"""
from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from urllib.parse import quote

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa

from app import helpers
from tests.test_membership_roles import G_ADMIN, G_READ, G_WRITE, GRANTOR, KID, _BACKENDS, _build, _tok
from tests.test_status_intervals import SLUG, BASE, _mk, _set_clock, _status

G_HUMAN = "spec-humans"


def _hist(client, ident, *, headers=None, **params):
    q = "&".join(f"{k}={quote(str(v))}" for k, v in params.items())
    return client.get(f"{BASE}/{ident}/status-history" + (f"?{q}" if q else ""),
                      headers=headers or {})


def _dt(v):
    return datetime.fromisoformat(v)


def _cycle(client, key, statuses):
    for st in statuses:
        r = _status(client, key, st)
        assert r.status_code == 200, r.get_json()
    return r.get_json()


# --------------------------------------------------------------------------- #
# open (local) mode, both backends: shape, order, paging, filter, clock fields
# --------------------------------------------------------------------------- #
def test_history_lists_closed_intervals_oldest_first(client, project):
    t = _mk(client, "H-1")
    _cycle(client, "H-1", ["blocked", "todo", "in_progress"])
    r = _hist(client, "H-1")
    assert r.status_code == 200, r.get_json()
    rows = r.get_json()
    assert [(x["status"], x["to_status"]) for x in rows] == [
        ("todo", "blocked"), ("blocked", "todo"), ("todo", "in_progress")]
    assert [x["task_version"] for x in rows] == [t["version"], t["version"] + 1,
                                                 t["version"] + 2]
    for a, b in zip(rows, rows[1:]):
        assert a["left_at"] == b["entered_at"]          # contiguous, one clock
    for x in rows:
        assert x["task_id"] == t["public_id"] and x["source"] == "set_status"
        assert _dt(x["left_at"]) >= _dt(x["entered_at"])
        assert _dt(x["entered_at"]).utcoffset() == timedelta(0)
        # Open mode: no verified token, so no actor_sub; the keys are present.
        assert "actor_sub" in x and x["actor_sub"] is None and "actor_label" in x
    assert set(rows[0]) == {"task_id", "epic_key", "status", "entered_at", "left_at",
                            "to_status", "source", "task_version", "actor_sub",
                            "actor_label"}
    # By public id: the same history.
    assert _hist(client, t["public_id"]).get_json() == rows
    assert r.headers["X-Has-More"] == "false" and r.headers["X-Total-Count"] == "3"
    assert "Link" not in r.headers


def test_a_task_with_no_transition_has_empty_history(client, project):
    _mk(client, "H-0")
    r = _hist(client, "H-0")
    assert r.status_code == 200 and r.get_json() == []
    assert r.headers["X-Has-More"] == "false"


def test_claim_label_is_the_asserted_agent_with_no_verified_sub(client, project):
    _mk(client, "H-C")
    r = client.post(f"{BASE}/claim-next", json={"agent": "alice"})
    assert r.status_code == 200
    (iv,) = _hist(client, "H-C").get_json()
    assert iv["source"] == "claim" and iv["actor_label"] == "alice"
    assert iv["actor_sub"] is None


def test_paging_follows_link_until_has_more_is_false(client, project):
    _mk(client, "H-P")
    _cycle(client, "H-P", ["blocked", "todo", "blocked", "todo", "deferred"])
    full = _hist(client, "H-P").get_json()
    assert len(full) == 5
    r = _hist(client, "H-P", limit=2)
    got = list(r.get_json())
    assert r.headers["X-Has-More"] == "true" and r.headers["X-Total-Count"] == "5"
    while r.headers["X-Has-More"] == "true":
        link = r.headers["Link"]
        assert link.endswith('; rel="next"') and "limit=2" in link
        r = client.get(link[1:link.index(">")])
        assert r.status_code == 200
        got += r.get_json()
    assert got == full
    assert "Link" not in r.headers


def test_range_filter_returns_overlapping_intervals_and_link_keeps_it(client, project):
    _mk(client, "H-R")
    _cycle(client, "H-R", ["blocked", "todo", "deferred"])
    full = _hist(client, "H-R").get_json()
    mid = _dt(full[1]["entered_at"])
    # Overlap rule: left_at >= start AND entered_at <= end, unclipped.
    later = _hist(client, "H-R", start=mid.isoformat()).get_json()
    assert later == [x for x in full if _dt(x["left_at"]) >= mid]
    earlier = _hist(client, "H-R", end=mid.isoformat()).get_json()
    assert earlier == [x for x in full if _dt(x["entered_at"]) <= mid]
    future = datetime.now(timezone.utc) + timedelta(days=1)
    assert _hist(client, "H-R", start=future.isoformat()).get_json() == []
    win = dict(start=(mid - timedelta(days=1)).isoformat(),
               end=(mid + timedelta(days=1)).isoformat())
    filtered = _hist(client, "H-R", **win).get_json()
    # A window that cuts history: start just after the first interval closed.
    cut = dict(start=(_dt(full[0]["left_at"]) + timedelta(microseconds=1)).isoformat(),
               end=win["end"])
    cut_full = _hist(client, "H-R", **cut).get_json()
    assert cut_full == full[1:]
    r = _hist(client, "H-R", limit=1, **cut)
    got = list(r.get_json())
    while r.headers["X-Has-More"] == "true":
        link = r.headers["Link"]
        assert "start=" in link and "end=" in link     # the filter survives paging
        r = client.get(link[1:link.index(">")])
        assert r.status_code == 200, r.get_json()
        got += r.get_json()
    assert got == cut_full and filtered == full


@pytest.mark.parametrize("params", [
    {"start": "2026-01-01T00:00:00"},                                # no zone
    {"end": "2026-01-01T00:00:00"},
    {"start": "2026-02-01T00:00:00+00:00", "end": "2026-01-01T00:00:00+00:00"},
    {"start": "2025-01-01T00:00:00+00:00", "end": "2026-01-03T00:00:00+00:00"},
    {"limit": 0}, {"limit": 1001}, {"offset": -1},
])
def test_bad_query_is_422(client, project, params):
    _mk(client, "H-V")
    assert _hist(client, "H-V", **params).status_code == 422


def test_span_of_exactly_366_days_is_allowed(client, project):
    _mk(client, "H-S")
    assert _hist(client, "H-S", start="2025-01-01T00:00:00+00:00",
                 end="2026-01-02T00:00:00+00:00").status_code == 200


def test_deleted_task_answers_like_a_task_that_never_existed(app, client, project):
    t = _mk(client, "H-D")
    _cycle(client, "H-D", ["blocked"])
    pubid = t["public_id"]
    assert client.delete(f"{BASE}/{pubid}").status_code == 204
    with app.app_context():                          # the history DID survive
        assert len(app.storage.list_task_status_intervals(SLUG, pubid)) == 2
    gone = _hist(client, pubid)
    ghost_id = str(uuid.uuid4())
    ghost = _hist(client, ghost_id)
    assert gone.status_code == ghost.status_code == 404
    assert gone.get_data(as_text=True).replace(pubid, "X") == \
        ghost.get_data(as_text=True).replace(ghost_id, "X")
    # And by key, after the key is reused: only the NEW task's history.
    t2 = _mk(client, "H-D")
    _cycle(client, "H-D", ["deferred"])
    rows = _hist(client, "H-D").get_json()
    assert [x["task_id"] for x in rows] == [t2["public_id"]]


def test_missing_project_is_404(client, project):
    r = client.get(f"/api/v1/projects/no-such-{uuid.uuid4().hex[:6]}/tasks/X/status-history")
    assert r.status_code == 404


def test_task_responses_carry_the_clock(client, project):
    before = datetime.now(timezone.utc) - timedelta(seconds=5)
    t = _mk(client, "H-K")
    assert t["status_seconds"] == {}
    assert before <= _dt(t["status_entered_at"]) <= datetime.now(timezone.utc)
    after = _cycle(client, "H-K", ["blocked", "todo"])
    rows = _hist(client, "H-K").get_json()
    # The status change's own response, the detail and the list row agree.
    detail = client.get(f"{BASE}/H-K").get_json()
    (row,) = [x for x in client.get(BASE).get_json() if x["key"] == "H-K"]
    for body in (after, detail, row):
        assert body["status_entered_at"] == rows[-1]["left_at"]
        want = {}
        for x in rows:   # floored per interval, then summed
            secs = int((_dt(x["left_at"]) - _dt(x["entered_at"])).total_seconds())
            want[x["status"]] = want.get(x["status"], 0) + secs
        assert body["status_seconds"] == want


def test_every_status_changing_response_carries_the_new_clock(client, project):
    """claim-next, PATCH, release and complete build their response DTO each
    their own way on DynamoDB; each must show the clock it just wrote."""
    _mk(client, "H-W")
    claimed = client.post(f"{BASE}/claim-next", json={"agent": "a1"}).get_json()
    rows = _hist(client, "H-W").get_json()
    assert claimed["status"] == "in_progress"
    assert claimed["status_entered_at"] == rows[-1]["left_at"]
    rel = client.post(f"{BASE}/H-W/release", json={"agent": "a1"})
    assert rel.status_code == 200, rel.get_json()
    rows = _hist(client, "H-W").get_json()
    assert rel.get_json()["status"] == "todo"
    assert rel.get_json()["status_entered_at"] == rows[-1]["left_at"]
    p = client.patch(f"{BASE}/H-W", json={"status": "blocked"}).get_json()
    rows = _hist(client, "H-W").get_json()
    assert p["status_entered_at"] == rows[-1]["left_at"]
    assert set(p["status_seconds"]) == {"todo", "in_progress"}
    done = client.post(f"{BASE}/H-W/complete", json={"agent": "a1"})
    assert done.status_code == 200, done.get_json()
    rows = _hist(client, "H-W").get_json()
    assert done.get_json()["status_entered_at"] == rows[-1]["left_at"]
    assert rows[-1]["source"] == "complete"


def test_a_clock_not_timing_the_current_status_reads_null(app, client, project):
    t = _mk(client, "H-M")
    _cycle(client, "H-M", ["blocked"])
    secs = client.get(f"{BASE}/H-M").get_json()["status_seconds"]
    _set_clock(app, t["public_id"], entered_at=datetime.now(timezone.utc),
               entered_status="deferred")
    body = client.get(f"{BASE}/H-M").get_json()
    assert body["status"] == "blocked"
    assert body["status_entered_at"] is None
    assert body["status_seconds"] == secs            # closed history still true


def test_a_task_with_no_clock_reads_null(app, client, project):
    t = _mk(client, "H-N")
    _set_clock(app, t["public_id"], entered_at=None, entered_status=None, seconds=None)
    body = client.get(f"{BASE}/H-N").get_json()
    assert body["status_entered_at"] is None and body["status_seconds"] is None
    (row,) = [x for x in client.get(BASE).get_json() if x["key"] == "H-N"]
    assert row["status_entered_at"] is None and row["status_seconds"] is None


def test_openapi_documents_the_route_and_fields(client):
    spec = client.get("/openapi.json").get_json()
    path = spec["paths"]["/api/v1/projects/{slug}/tasks/{ident}/status-history"]["get"]
    names = {p["name"] for p in path["parameters"]}
    assert {"start", "end", "limit", "offset"} <= names
    assert {"X-Has-More", "Link", "X-Total-Count"} <= set(path["responses"]["200"]["headers"])
    comps = spec["components"]["schemas"]
    for name in ("TaskOut", "TaskListOut"):
        assert {"status_entered_at", "status_seconds"} <= set(comps[name]["properties"])
    assert {"actor_sub", "actor_label"} <= set(comps["StatusIntervalOut"]["properties"])
    assert "actor_sub" in path["description"]        # the client redaction is documented


# --------------------------------------------------------------------------- #
# Cognito JWT mode, both backends: who sees what
# --------------------------------------------------------------------------- #
WRITER, READER, CLIENTISH, OUTSIDER, MANAGER, STAFF = (str(uuid.uuid4()) for _ in range(6))


@pytest.fixture(scope="module")
def rsa_key():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


@pytest.fixture
def _patch_jwks(monkeypatch, rsa_key):
    algo = jwt.algorithms.RSAAlgorithm(jwt.algorithms.RSAAlgorithm.SHA256)
    k = algo.to_jwk(rsa_key.public_key(), as_dict=True)
    k.update({"kid": KID, "use": "sig", "alg": "RS256"})
    monkeypatch.setattr(helpers, "_http_get_json", lambda uri: {"keys": [k]})
    helpers._reset_jwks_cache()
    yield
    helpers._reset_jwks_cache()


@pytest.fixture(params=_BACKENDS)
def japp(request, _patch_jwks):
    # Not named ``app``: conftest's autouse cleaner would take it for the session app.
    a = _build(request.param, enforced=True)
    yield a
    a._teardown()


@pytest.fixture
def jh(rsa_key):
    return {
        "grantor": _tok(rsa_key, GRANTOR, [G_ADMIN, G_HUMAN]),
        "writer": _tok(rsa_key, WRITER, [G_WRITE, G_HUMAN]),
        # A billing holder: human, manager membership (granted by the grantor).
        "manager": _tok(rsa_key, MANAGER, [G_WRITE, G_HUMAN]),
        # A human staff member WITHOUT billing.
        "staff": _tok(rsa_key, STAFF, [G_WRITE, G_HUMAN]),
        # A human global admin with no membership (reads via the admin bypass).
        "human_admin": _tok(rsa_key, str(uuid.uuid4()), [G_ADMIN, G_HUMAN]),
        "reader": _tok(rsa_key, READER, [G_READ]),
        # The client stand-in: a reader membership whose token ALSO carries the
        # client group (a misconfigured or future client principal).
        "client": _tok(rsa_key, CLIENTISH, [G_READ, helpers.CLIENT_GROUP]),
        "outsider": _tok(rsa_key, OUTSIDER, [G_READ]),
        "admin_agent": _tok(rsa_key, str(uuid.uuid4()), [G_ADMIN]),
    }


def _jproject(c, jh):
    slug = f"hist-{uuid.uuid4().hex[:8]}"
    assert c.post("/api/v1/projects", json={"slug": slug, "name": "H"},
                  headers=jh["grantor"]).status_code == 201
    for sub, role in ((WRITER, "writer"), (READER, "reader"), (CLIENTISH, "reader"),
                      (MANAGER, "manager"), (STAFF, "staff")):
        r = c.post(f"/api/v1/projects/{slug}/members",
                   json={"principal_sub": sub, "role": role}, headers=jh["grantor"])
        assert r.status_code == 201, r.get_json()
    t = c.post(f"/api/v1/projects/{slug}/tasks", json={"title": "x", "key": "J-1"},
               headers=jh["writer"])
    assert t.status_code == 201, t.get_json()
    r = c.post(f"/api/v1/projects/{slug}/tasks/J-1/status", json={"status": "blocked"},
               headers=jh["writer"])
    assert r.status_code == 200, r.get_json()
    return slug, t.get_json()["public_id"]


def _jhist(c, slug, ident, headers):
    return c.get(f"/api/v1/projects/{slug}/tasks/{ident}/status-history", headers=headers)


def _actors(r):
    assert r.status_code == 200, r.get_json()
    return [(x["actor_sub"], x["actor_label"]) for x in r.get_json()]


def test_actor_is_shown_to_billing_holders_and_to_the_actor_only(japp, jh):
    """Security gate P1: actor + interval bounds is per-person time (TIME-5
    starts/stops the MOVER's timer on these transitions), so the actor is
    shown only with billing on the project, or on the caller's own rows."""
    c = japp.test_client()
    slug, _ = _jproject(c, jh)
    (mgr,) = _actors(_jhist(c, slug, "J-1", jh["manager"]))
    assert mgr[0] == WRITER        # verified sub (test tokens carry no username)
    assert _actors(_jhist(c, slug, "J-1", jh["writer"])) == [mgr]     # own move
    for who in ("reader", "staff", "admin_agent", "human_admin"):
        r = _jhist(c, slug, "J-1", jh[who])
        assert _actors(r) == [(None, None)], who
        assert WRITER not in r.get_data(as_text=True), who
    # The rows are otherwise identical for every reader.
    strip = lambda r: [{k: v for k, v in x.items() if not k.startswith("actor_")}
                       for x in r.get_json()]
    assert strip(_jhist(c, slug, "J-1", jh["staff"])) == \
        strip(_jhist(c, slug, "J-1", jh["manager"]))


def test_staff_sees_own_moves_but_not_others(japp, jh):
    c = japp.test_client()
    slug, _ = _jproject(c, jh)
    r = c.post(f"/api/v1/projects/{slug}/tasks/J-1/status", json={"status": "todo"},
               headers=jh["staff"])
    assert r.status_code == 200, r.get_json()
    rows = _actors(_jhist(c, slug, "J-1", jh["staff"]))
    assert rows[0] == (None, None)                    # the writer's move
    assert rows[1][0] == STAFF                        # their own move


def test_client_token_is_confined_off_the_history_route(japp, jh):
    """ACCESS-5: the history route is not on the client allow-list, so a client
    token gets the unknown-URL 404 there, membership or not."""
    c = japp.test_client()
    slug, _ = _jproject(c, jh)
    r = _jhist(c, slug, "J-1", jh["client"])
    assert r.status_code == 404
    assert r.get_json() == {"code": 404, "status": "Not Found"}


def test_client_role_never_receives_actor_fields(japp, jh, monkeypatch):
    """The redaction itself, for when a portal route allow-lists the history
    (ACCESS-5 confines clients; their read then needs an attached client, and
    ACCESS-6 a task whose effective client is theirs)."""
    monkeypatch.setattr(helpers, "CLIENT_ALLOWED_ENDPOINTS",
                        helpers.CLIENT_ALLOWED_ENDPOINTS
                        | {("tasks.TaskStatusHistory", "GET")})
    c = japp.test_client()
    slug, pubid = _jproject(c, jh)
    with japp.app_context():
        cid = japp.storage.create_client({"name": "Acme", "currency": "EUR"}).public_id
        japp.storage.attach_client(slug, cid)
        # ACCESS-6: a client reads only its own effective client's tasks.
        japp.storage.update_project(slug, {"client_id": cid})
        japp.storage.add_client_member(cid, CLIENTISH)
    # PORTAL-2 (2a1e9051): the client sees history only from the moment the
    # task became its own, so the interval to compare closes AFTER that.
    assert _jhist(c, slug, pubid, jh["client"]).get_json() == []
    r = c.post(f"/api/v1/projects/{slug}/tasks/J-1/status", json={"status": "in_progress"},
               headers=jh["writer"])
    assert r.status_code == 200, r.get_json()
    internal = _jhist(c, slug, "J-1", jh["reader"])
    # ACCESS-7: a client names a task by public id only (a key is a 404).
    assert _jhist(c, slug, "J-1", jh["client"]).status_code == 404
    redacted = _jhist(c, slug, pubid, jh["client"])
    assert redacted.status_code == 200, redacted.get_json()
    (iv,) = redacted.get_json()
    assert "actor_sub" not in iv and "actor_label" not in iv
    assert WRITER not in redacted.get_data(as_text=True)
    _first, full = internal.get_json()
    # Same row minus the actor, its start clipped to the hand-over.
    assert iv["entered_at"] > full["entered_at"]
    assert {k: v for k, v in iv.items() if k != "entered_at"} == {
        k: v for k, v in full.items() if k not in ("actor_sub", "actor_label", "entered_at")}
    assert redacted.headers["X-Has-More"] == internal.headers["X-Has-More"]


def test_non_member_gets_the_missing_project_404(japp, jh):
    c = japp.test_client()
    slug, pubid = _jproject(c, jh)
    ghost = f"ghost-{uuid.uuid4().hex[:8]}"
    want = _jhist(c, ghost, pubid, jh["outsider"])
    got = _jhist(c, slug, pubid, jh["outsider"])
    assert got.status_code == want.status_code == 404
    assert got.get_data(as_text=True).replace(slug, "S") == \
        want.get_data(as_text=True).replace(ghost, "S")


def test_global_admin_agent_reads_history_without_the_actor(japp, jh):
    """History follows task read (a global admin agent reads both), but the
    actor is per-person time and admin agents never hold billing (H1)."""
    c = japp.test_client()
    slug, pubid = _jproject(c, jh)
    task = c.get(f"/api/v1/projects/{slug}/tasks/{pubid}", headers=jh["admin_agent"])
    hist = _jhist(c, slug, pubid, jh["admin_agent"])
    assert task.status_code == hist.status_code == 200
    assert _actors(hist) == [(None, None)]


def test_deleted_task_is_no_oracle_for_a_member(japp, jh):
    c = japp.test_client()
    slug, pubid = _jproject(c, jh)
    assert c.delete(f"/api/v1/projects/{slug}/tasks/{pubid}",
                    headers=jh["writer"]).status_code == 204
    ghost_id = str(uuid.uuid4())
    gone = _jhist(c, slug, pubid, jh["reader"])
    ghost = _jhist(c, slug, ghost_id, jh["reader"])
    assert gone.status_code == ghost.status_code == 404
    assert gone.get_data(as_text=True).replace(pubid, "X") == \
        ghost.get_data(as_text=True).replace(ghost_id, "X")


# --------------------------------------------------------------------------- #
# the hook itself, per auth mode
# --------------------------------------------------------------------------- #
def test_caller_is_client_per_auth_mode(app):
    from flask import g
    with app.test_request_context("/"):
        cfg = app.config
        old = (cfg.get("COGNITO_ISSUER"), cfg.get("API_KEYS"), cfg.get("AUTH_GROUP_CLIENT"))
        try:
            cfg["COGNITO_ISSUER"], cfg["API_KEYS"] = None, []
            assert helpers.caller_is_client() is False           # open mode
            cfg["API_KEYS"] = ["k"]
            assert helpers.caller_is_client() is False           # shared key
            cfg["COGNITO_ISSUER"], cfg["API_KEYS"] = "https://issuer", []
            assert helpers.caller_is_client() is True            # no claims: redact
            g.cognito_claims = {"sub": "s", "cognito:groups": [G_READ]}
            assert helpers.caller_is_client() is False
            g.cognito_claims = {"sub": "s", "cognito:groups": [G_WRITE, helpers.CLIENT_GROUP]}
            assert helpers.caller_is_client() is True
            g.cognito_claims = {"sub": "s", "cognito:groups": helpers.CLIENT_GROUP}
            assert helpers.caller_is_client() is True
            cfg["AUTH_GROUP_CLIENT"] = "lookhere-clients"            # configurable
            assert helpers.caller_is_client() is False
            g.cognito_claims = {"sub": "s", "cognito:groups": ["lookhere-clients"]}
            assert helpers.caller_is_client() is True
        finally:
            cfg["COGNITO_ISSUER"], cfg["API_KEYS"], cfg["AUTH_GROUP_CLIENT"] = old


# --------------------------------------------------------------------------- #
# the read rule itself: never raises; identical output for both stored shapes
# --------------------------------------------------------------------------- #
from decimal import Decimal  # noqa: E402

from app.storage import status_clock as SC  # noqa: E402


@pytest.mark.parametrize("entered_at,entered_status,seconds", [
    ("0001-01-01T00:00:00+01:00", "todo", {}),          # astimezone overflow
    ("9999-12-31T23:59:59-01:00", "todo", {}),
    ("2026-01-01T00:00:00+00:00", "todo", {"todo": float("inf")}),
    ("2026-01-01T00:00:00+00:00", "todo", {"todo": Decimal("Infinity")}),
    ("2026-01-01T00:00:00+00:00", "todo", {"todo": Decimal("NaN")}),
    ("2026-01-01T00:00:00+00:00", "todo", {"todo": "abc"}),
    ("2026-01-01T00:00:00+00:00", "todo", {"nope": 1}),
    ("2026-01-01T00:00:00+00:00", "todo", ["todo", 1]),
    ("garbage", "todo", {}), ("2026-01-01T00:00:00", "todo", {}),   # naive
    (12345, "todo", {}), ("2026-01-01T00:00:00+00:00", "bogus", {}),
])
def test_read_clock_degrades_a_corrupt_clock_to_null(entered_at, entered_status, seconds):
    """Reliability gate P1: one poisoned task must not 500 every list page."""
    assert SC.read_clock("todo", entered_at, entered_status, seconds) == (None, None)


def test_read_clock_reads_a_huge_dynamodb_number_without_raising():
    """``_pyify`` raised decimal.InvalidOperation on N >= 1E+28; the reader
    now takes the raw Decimal and converts it inside its guard."""
    at, secs = SC.read_clock("todo", "2026-01-01T00:00:00+00:00", "todo",
                             {"todo": Decimal("1E+30")})
    assert at is not None and secs == {"todo": 10 ** 30}


def test_read_clock_is_identical_for_postgres_and_dynamodb_shapes(app):
    """Data-reviewer P2-1: the same clock stored the Postgres way (aware
    datetime, enum, int dict) and the DynamoDB way (``keys.interval_ts``
    string, str status, Decimal map in another key order) reads, and
    serializes, byte-identically."""
    from zoneinfo import ZoneInfo

    from app.models import TaskStatus
    from app.schemas import TaskOut
    pg = SC.read_clock(TaskStatus.todo,
                       datetime(2026, 1, 2, 4, 4, 5, tzinfo=ZoneInfo("Europe/Paris")),
                       TaskStatus.todo, {"todo": 5, "in_progress": 7})
    ddb = SC.read_clock("todo", "2026-01-02T03:04:05.000000Z", "todo",
                        {"in_progress": Decimal("7"), "todo": Decimal("5")})
    assert pg == ddb
    assert pg[0] == datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc)
    only = ("status_entered_at", "status_seconds")
    dump = lambda v: app.json.dumps(TaskOut(only=only).dump(
        {"status_entered_at": v[0], "status_seconds": v[1]}))
    assert app.json.sort_keys is True        # map key order differs per backend
    assert dump(pg) == dump(ddb)
    assert SC.read_clock("todo", "2026-01-02T03:04:05.000000Z", "todo",
                         {"todo": Decimal("5.9")})[1] == {"todo": 5}

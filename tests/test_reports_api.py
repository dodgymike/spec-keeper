"""BILLING-5: the reports routes (``app/blueprints/reports.py``) and the shared
billing service (``app/billing.py``), on both backends (``TEST_BACKENDS``).

* money: rate cascade task -> epic -> project -> client, a rate in another
  currency is skipped (3a39d3a6), effective-dated splits, half-even once per
  row, totals from exact sums, per-currency totals, ``no_rate`` and
  ``unattributed`` flags, open slices never priced;
* who: billing (human manager) sees everyone's time and money; staff see only
  their own tracked seconds and no money (status and per-person grouping 403);
  agents, global admins and non-members get the missing-project 404 (the
  structural walk is tests/test_money_isolation.py);
* the cross-project route covers billing projects only, or the own view;
* CSV comes from the dumped JSON and escapes formula cells;
* limits: 422 ``report_too_large``, never a truncated report; 429 rate limit.
"""
from __future__ import annotations

import csv
import io
import uuid
from datetime import datetime, timedelta, timezone
from fractions import Fraction

import jwt
import pytest
import sqlalchemy as sa
from cryptography.hazmat.primitives.asymmetric import rsa

from app import api_ratelimit, billing as B, helpers
from app.storage import report as RP
from app.storage.dto import RateDTO, ReportTupleDTO
from tests.test_membership_roles import G_ADMIN, G_WRITE, GRANTOR, KID, _BACKENDS, _build, _tok

G_HUMAN = "spec-humans"
UTC = timezone.utc
STAFF, STAFF2, MANAGER, AGENT, OUTSIDER = (str(uuid.uuid4()) for _ in range(5))
#: A past day well inside the report window, whatever the real clock says.
DAY0 = (datetime.now(UTC) - timedelta(days=40)).replace(hour=0, minute=0, second=0,
                                                         microsecond=0)


def at(days=0, hours=0, minutes=0):
    return DAY0 + timedelta(days=days, hours=hours, minutes=minutes)


QS = f"from={DAY0.date()}&to={(DAY0 + timedelta(days=20)).date()}"


# --------------------------------------------------------------------------- #
# Pure billing rules (no backend)
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("num,den,want", [
    (1, 2, 0), (3, 2, 2), (5, 2, 2), (7, 2, 4), (1, 3, 0), (2, 3, 1), (0, 1, 0),
    (10, 1, 10), (-1, 2, 0), (-3, 2, -2),
])
def test_round_half_even(num, den, want):
    assert B.round_half_even(Fraction(num, den)) == want


def _rate(scope_type, scope_id, amount, currency="EUR", kind="tracked", eff=None, n=0):
    eff = eff or at(-100)
    return RateDTO(public_id=f"{n:08d}-0000-4000-8000-000000000000", scope_type=scope_type,
                   scope_id=scope_id, rate_kind=kind, amount_minor_per_hour=amount,
                   currency=currency, effective_from=eff, created_by_sub=MANAGER,
                   created_at=eff)


class _C:  # a ClientDTO stand-in: only name and currency are read
    def __init__(self, name, currency):
        self.name, self.currency = name, currency


TASK, EPIC_ID, PROJ_ID, CL_A, CL_B = (str(uuid.UUID(int=i)) for i in range(1, 6))


def _tuple(seconds, *, start=None, kind="tracked", status=None, open_=False, client=CL_A,
           exists=True, task=TASK, epic=None, who=STAFF):
    start = start or at(1)
    return ReportTupleDTO(project="p", kind=kind, task_pubid=task, epic_key=epic,
                          principal_sub=who if kind == "tracked" else None, status=status,
                          start=start, end=start + timedelta(seconds=seconds),
                          seconds=seconds, open=open_, task_exists=exists,
                          task_client_id=client, epic_client_id=None,
                          project_client_id=None)


def _ctx(rates, clients=None):
    return B.ProjectContext(slug="p", name="P", public_id=PROJ_ID,
                            clients=clients or {CL_A: _C("A", "EUR"), CL_B: _C("B", "USD")},
                            epic_ids={"E": EPIC_ID}, rates=B.RateIndex(rates))


def _agg(ctx, tuples, group_by="client"):
    return B.aggregate([(ctx, tuples)], group_by=group_by, priced=True)


def test_most_specific_rate_wins_and_zero_is_a_rate():
    ctx = _ctx([_rate("project", PROJ_ID, 6000), _rate("task", TASK, 0, n=1),
                _rate("client", CL_A, 9000, n=2)])
    row = _agg(ctx, [_tuple(3600)])["rows"][0]
    assert row["amounts"] == [{"currency": "EUR", "amount_minor": 0, "seconds": 3600,
                               "no_rate_seconds": 0}]
    assert row["price_flags"] == []


def test_a_rate_in_another_currency_is_skipped_up_the_chain():
    # 3a39d3a6: the task's client is B (USD); the project rate is EUR -> skipped.
    ctx = _ctx([_rate("project", PROJ_ID, 6000, "EUR"), _rate("client", CL_B, 1200, "USD", n=1)])
    body = _agg(ctx, [_tuple(3600, client=CL_B)])
    assert body["rows"][0]["amounts"][0]["amount_minor"] == 1200
    assert body["currency_totals"] == [{"currency": "USD", "amount_minor": 1200,
                                        "seconds": 3600, "no_rate_seconds": 0}]


def test_no_matching_currency_is_zero_and_flagged_no_rate():
    ctx = _ctx([_rate("project", PROJ_ID, 6000, "EUR")])
    row = _agg(ctx, [_tuple(3600, client=CL_B)])["rows"][0]
    assert row["amounts"] == [{"currency": "USD", "amount_minor": 0, "seconds": 3600,
                               "no_rate_seconds": 3600}]
    assert row["price_flags"] == ["no_rate"]


def test_status_without_any_rate_is_the_default_zero_not_flagged():
    ctx = _ctx([])
    row = _agg(ctx, [_tuple(3600, kind="status", status="in_progress")])["rows"][0]
    assert row["amounts"][0]["amount_minor"] == 0 and row["price_flags"] == []
    assert row["status_seconds"] == {"in_progress": 3600}
    # ...but a status rate in another currency only is "no_rate".
    ctx = _ctx([_rate("project", PROJ_ID, 100, "EUR", kind="status:in_progress")])
    row = _agg(ctx, [_tuple(3600, kind="status", status="in_progress", client=CL_B)])["rows"][0]
    assert row["price_flags"] == ["no_rate"]


def test_tracked_without_a_rate_is_flagged():
    row = _agg(_ctx([]), [_tuple(60)])["rows"][0]
    assert row["price_flags"] == ["no_rate"] and row["amounts"][0]["no_rate_seconds"] == 60


def test_a_slice_is_split_at_a_rate_change():
    # 3600/h until at(1, 1h), then 7200/h: a 2 h entry from at(1) is 3600 + 7200.
    ctx = _ctx([_rate("project", PROJ_ID, 3600, n=1),
                _rate("project", PROJ_ID, 7200, eff=at(1, hours=1), n=2)])
    assert _agg(ctx, [_tuple(7200)])["rows"][0]["amounts"][0]["amount_minor"] == 10800
    # A change on a LESS specific scope still splits (it can take over when the
    # specific one does not exist yet): task rate starts half-way.
    ctx = _ctx([_rate("client", CL_A, 3600, n=1),
                _rate("task", TASK, 0, eff=at(1, minutes=30), n=2)])
    assert _agg(ctx, [_tuple(3600)])["rows"][0]["amounts"][0]["amount_minor"] == 1800


def test_split_pieces_add_up_to_the_slice_seconds():
    ctx = _ctx([_rate("project", PROJ_ID, 3600, n=1),
                _rate("project", PROJ_ID, 3600, eff=at(1) + timedelta(milliseconds=1500), n=2)])
    amt = _agg(ctx, [_tuple(10)])["rows"][0]["amounts"][0]
    assert amt["seconds"] == 10 and amt["amount_minor"] == 10


def test_a_same_instant_correction_wins():
    ctx = _ctx([_rate("project", PROJ_ID, 100, eff=at(-1), n=1),
                _rate("project", PROJ_ID, 200, eff=at(-1), n=2)])
    assert _agg(ctx, [_tuple(3600)])["rows"][0]["amounts"][0]["amount_minor"] == 200


def test_half_even_once_per_row_and_totals_from_exact_sums():
    ctx = _ctx([_rate("project", PROJ_ID, 1)])
    t1, t2 = str(uuid.UUID(int=11)), str(uuid.UUID(int=12))
    body = _agg(ctx, [_tuple(1800, task=t1), _tuple(1800, task=t2)], group_by="task")
    assert [r["amounts"][0]["amount_minor"] for r in body["rows"]] == [0, 0]  # 0.5 -> 0
    assert body["currency_totals"][0]["amount_minor"] == 1                   # 1.0 exact
    # Per row the exact pieces are summed before the one rounding: 3 x 0.5 = 1.5 -> 2.
    body = _agg(ctx, [_tuple(1800), _tuple(1800, start=at(2)), _tuple(1800, start=at(3))])
    assert body["rows"][0]["amounts"][0]["amount_minor"] == 2


def test_open_slices_are_reported_never_priced():
    ctx = _ctx([_rate("project", PROJ_ID, 3600)])
    row = _agg(ctx, [_tuple(600, open_=True), _tuple(600, start=at(2))])["rows"][0]
    assert row["tracked_seconds"] == 1200 and row["flags"] == ["provisional"]
    assert row["amounts"][0] == {"currency": "EUR", "amount_minor": 600, "seconds": 600,
                                 "no_rate_seconds": 0}


def test_a_detached_client_is_unattributed_never_recascaded():
    # d851eae2 pending: a deleted task's record naming a client that is not
    # attached now is never billed to it, nor to the epic or project client.
    gone = str(uuid.uuid4())
    t = ReportTupleDTO(project="p", kind="tracked", task_pubid=TASK, epic_key=None,
                       principal_sub=STAFF, status=None, start=at(1), end=at(1, 1),
                       seconds=3600, open=False, task_exists=False, task_client_id=gone,
                       epic_client_id=None, project_client_id=CL_A)
    body = _agg(_ctx([_rate("project", PROJ_ID, 3600)]), [t])
    assert body["rows"] == [{"client_id": None, "label": None, "tracked_seconds": 3600,
                             "status_seconds": {}, "flags": [], "amounts": [],
                             "price_flags": ["unattributed"]}]
    assert body["currency_totals"] == []
    assert _agg(_ctx([]), [t], group_by="task")["rows"][0]["flags"] == ["deleted"]


def test_unpriced_aggregate_has_no_money_keys():
    body = B.aggregate([(_ctx([]), [_tuple(60)])], group_by="client", priced=False)
    assert "currency_totals" not in body
    assert set(body["rows"][0]) == {"client_id", "label", "tracked_seconds",
                                    "status_seconds", "flags"}


def test_csv_escapes_formula_cells():
    text = B.to_csv({"rows": [{"client_id": None, "label": "=HYPERLINK(1)",
                               "tracked_seconds": 5, "flags": []}]}, "client")
    rows = list(csv.reader(io.StringIO(text)))
    assert rows == [["client_id", "label", "tracked_seconds", "flags"],
                    ["", "'=HYPERLINK(1)", "5", ""]]


# --------------------------------------------------------------------------- #
# The HTTP routes, both backends
# --------------------------------------------------------------------------- #
@pytest.fixture(scope="module")
def rsa_key():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


@pytest.fixture(autouse=True)
def _patch_jwks(monkeypatch, rsa_key):
    algo = jwt.algorithms.RSAAlgorithm(jwt.algorithms.RSAAlgorithm.SHA256)
    k = algo.to_jwk(rsa_key.public_key(), as_dict=True)
    k.update({"kid": KID, "use": "sig", "alg": "RS256"})
    monkeypatch.setattr(helpers, "_http_get_json", lambda uri: {"keys": [k]})
    helpers._reset_jwks_cache()
    yield
    helpers._reset_jwks_cache()


@pytest.fixture
def h(rsa_key):
    return {
        "grantor": _tok(rsa_key, GRANTOR, [G_ADMIN, G_HUMAN]),
        "staff": _tok(rsa_key, STAFF, [G_WRITE, G_HUMAN]),
        "staff2": _tok(rsa_key, STAFF2, [G_WRITE, G_HUMAN]),
        "manager": _tok(rsa_key, MANAGER, [G_WRITE, G_HUMAN]),
        "manager_agent": _tok(rsa_key, MANAGER, [G_WRITE]),
        "agent": _tok(rsa_key, AGENT, [G_ADMIN]),
        "outsider": _tok(rsa_key, OUTSIDER, [G_WRITE, G_HUMAN]),
        "human_admin": _tok(rsa_key, str(uuid.uuid4()), [G_ADMIN, G_HUMAN]),
    }


@pytest.fixture(params=_BACKENDS)
def rapp(request):
    a = _build(request.param, enforced=True)
    yield a
    a._teardown()


@pytest.fixture
def c(rapp):
    return rapp.test_client()


def _st(app, name, *a, **kw):
    with app.app_context():
        return getattr(app.storage, name)(*a, **kw)


def _project(c, h, members=((STAFF, "staff"), (STAFF2, "staff"), (MANAGER, "manager"),
                            (AGENT, "admin"))):
    slug = f"rep-{uuid.uuid4().hex[:8]}"
    assert c.post("/api/v1/projects", json={"slug": slug, "name": "Rep " + slug},
                  headers=h["grantor"]).status_code == 201
    for sub, role in members:
        r = c.post(f"/api/v1/projects/{slug}/members",
                   json={"principal_sub": sub, "role": role}, headers=h["grantor"])
        assert r.status_code == 201, r.get_json()
    return slug


def _task(c, h, slug, **extra):
    r = c.post(f"/api/v1/projects/{slug}/tasks", json={"title": "t", **extra},
               headers=h["manager"])
    assert r.status_code == 201, r.get_json()
    return r.get_json()["public_id"]


def _client(app, slug, name="Acme", currency="EUR", project=False):
    cl = _st(app, "create_client", {"name": name, "currency": currency})
    _st(app, "attach_client", slug, cl.public_id)
    if project:
        _st(app, "update_project", slug, {"client_id": cl.public_id})
    return cl.public_id


def _rate_on(app, slug, scope_type, scope_id, amount, currency="EUR", kind="tracked",
             eff=None):
    data = {"scope_type": scope_type, "scope_id": scope_id, "rate_kind": kind,
            "amount_minor_per_hour": amount, "currency": currency,
            "effective_from": eff or at(-30)}
    return _st(app, "create_rate", data, actor_sub=MANAGER,
               slug=None if scope_type == "client" else slug)


def _entry(app, slug, task, who, start, minutes):
    return _st(app, "create_time_entry", slug, task,
               {"started_at": start, "ended_at": start + timedelta(minutes=minutes)},
               principal_sub=who)


def _get(c, h, who, url):
    return c.get(url, headers=h[who])


def _pub(app, slug):
    return _st(app, "get_project", slug).public_id


def test_billing_report_per_client_with_money(rapp, c, h):
    slug = _project(c, h)
    cid = _client(rapp, slug, project=True)
    task = _task(c, h, slug)
    _rate_on(rapp, slug, "project", _pub(rapp, slug), 6000)
    _entry(rapp, slug, task, STAFF, at(1, 9), 60)
    _entry(rapp, slug, task, STAFF2, at(2, 9), 30)
    r = _get(c, h, "manager", f"/api/v1/projects/{slug}/reports?{QS}")
    assert r.status_code == 200, r.get_json()
    body = r.get_json()
    assert body["view"] == "billing" and body["projects"] == [slug]
    assert body["rounding"] == "half_even_per_row" and body["truncated"] is False
    assert body["rows"] == [{
        "client_id": cid, "label": "Acme", "tracked_seconds": 5400, "status_seconds": {},
        "flags": [], "price_flags": [],
        "amounts": [{"currency": "EUR", "amount_minor": 9000, "seconds": 5400,
                     "no_rate_seconds": 0}]}]
    assert body["currency_totals"] == body["rows"][0]["amounts"]
    assert body["totals"] == {"tracked_seconds": 5400, "status_seconds": {}}


def test_staff_see_only_their_own_seconds_and_no_money(rapp, c, h):
    slug = _project(c, h)
    _client(rapp, slug, project=True)
    task = _task(c, h, slug)
    _rate_on(rapp, slug, "project", _pub(rapp, slug), 6000)
    _entry(rapp, slug, task, STAFF, at(1, 9), 60)
    _entry(rapp, slug, task, STAFF2, at(2, 9), 30)
    for gb in ("client", "project", "epic", "task"):
        r = _get(c, h, "staff", f"/api/v1/projects/{slug}/reports?{QS}&group_by={gb}")
        assert r.status_code == 200, r.get_json()
        body = r.get_json()
        assert body["view"] == "own"
        assert [row["tracked_seconds"] for row in body["rows"]] == [3600]
        assert body["totals"] == {"tracked_seconds": 3600}
        raw = r.get_data(as_text=True)
        for leak in ("amount", "currency", "price_flags", "status_seconds", STAFF2):
            assert leak not in raw, (gb, leak)
    for q in ("include=tracked,status", "include=status", "group_by=principal"):
        r = _get(c, h, "staff", f"/api/v1/projects/{slug}/reports?{QS}&{q}")
        assert r.status_code == 403, q
    # A manager's membership signed in WITHOUT the human marker is an agent.
    assert _get(c, h, "manager_agent", f"/api/v1/projects/{slug}/reports?{QS}").status_code == 404


def test_non_members_admins_and_agents_get_the_missing_project_404(rapp, c, h):
    slug = _project(c, h)
    ghost = "ghost-" + uuid.uuid4().hex[:8]
    ref = _get(c, h, "grantor", f"/api/v1/projects/{ghost}/reports?{QS}")
    assert ref.status_code == 404
    want = ref.get_json()["message"].replace(ghost, "X")
    for who in ("agent", "human_admin", "outsider"):
        r = _get(c, h, who, f"/api/v1/projects/{slug}/reports?{QS}")
        assert r.status_code == 404, who
        assert r.get_json()["message"].replace(slug, "X") == want
    assert c.get(f"/api/v1/projects/{slug}/reports?{QS}").status_code == 401
    assert _get(c, h, "agent", f"/api/v1/reports?{QS}").status_code == 403
    assert c.get(f"/api/v1/reports?{QS}").status_code == 401


def test_cascade_currency_fallthrough_and_group_by_task(rapp, c, h):
    slug = _project(c, h)
    _client(rapp, slug, "Euro Co", "EUR", project=True)
    usd = _client(rapp, slug, "Dollar Inc", "USD")
    r = c.post(f"/api/v1/projects/{slug}/epics", json={"key": "WEB", "title": "Website"},
               headers=h["manager"])
    assert r.status_code == 201, r.get_json()
    epic_id = r.get_json()["public_id"]
    t_epic = _task(c, h, slug, epic_key="WEB")
    t_usd = _task(c, h, slug)
    t_usd_none = _task(c, h, slug)
    _st(rapp, "update_task", slug, t_usd, {"client_id": usd}, None)
    _st(rapp, "update_task", slug, t_usd_none, {"client_id": usd}, None)
    pid = _pub(rapp, slug)
    _rate_on(rapp, slug, "project", pid, 6000)                 # EUR
    _rate_on(rapp, slug, "epic", epic_id, 12000)               # EUR, beats the project
    _rate_on(rapp, slug, "task", t_usd, 3000, "USD")           # USD
    _entry(rapp, slug, t_epic, STAFF, at(1, 9), 30)            # 6000 EUR at the epic rate
    _entry(rapp, slug, t_usd, STAFF, at(1, 11), 60)            # 3000 USD (task rate)
    _entry(rapp, slug, t_usd_none, STAFF, at(1, 13), 60)       # project EUR rate skipped
    body = _get(c, h, "manager", f"/api/v1/projects/{slug}/reports?{QS}&group_by=task").get_json()
    by_task = {row["task_id"]: row for row in body["rows"]}
    assert by_task[t_epic]["epic_key"] == "WEB"
    assert by_task[t_epic]["amounts"] == [{"currency": "EUR", "amount_minor": 6000,
                                           "seconds": 1800, "no_rate_seconds": 0}]
    assert by_task[t_usd]["amounts"][0]["amount_minor"] == 3000
    assert by_task[t_usd_none]["amounts"] == [{"currency": "USD", "amount_minor": 0,
                                               "seconds": 3600, "no_rate_seconds": 3600}]
    assert by_task[t_usd_none]["price_flags"] == ["no_rate"]
    assert body["currency_totals"] == [
        {"currency": "EUR", "amount_minor": 6000, "seconds": 1800, "no_rate_seconds": 0},
        {"currency": "USD", "amount_minor": 3000, "seconds": 7200, "no_rate_seconds": 3600}]
    # group_by=epic labels the epic; group_by=principal names the person.
    body = _get(c, h, "manager", f"/api/v1/projects/{slug}/reports?{QS}&group_by=epic").get_json()
    assert {(r_["epic_key"], r_["label"]) for r_ in body["rows"]} == {(None, None),
                                                                      ("WEB", "Website")}
    body = _get(c, h, "manager",
                f"/api/v1/projects/{slug}/reports?{QS}&group_by=principal").get_json()
    assert [(r_["principal_sub"], r_["tracked_seconds"]) for r_ in body["rows"]] == [
        (STAFF, 9000)]


def test_rate_change_splits_an_entry_on_the_wire(rapp, c, h):
    slug = _project(c, h)
    _client(rapp, slug, project=True)
    task = _task(c, h, slug)
    pid = _pub(rapp, slug)
    _rate_on(rapp, slug, "project", pid, 3600)
    _rate_on(rapp, slug, "project", pid, 7200, eff=at(1, 10))
    _entry(rapp, slug, task, STAFF, at(1, 9), 120)
    body = _get(c, h, "manager", f"/api/v1/projects/{slug}/reports?{QS}").get_json()
    assert body["currency_totals"][0]["amount_minor"] == 10800


def test_status_time_priced_by_a_status_rate(rapp, c, h):
    slug = _project(c, h)
    _client(rapp, slug, project=True)
    task = _task(c, h, slug)
    _rate_on(rapp, slug, "project", _pub(rapp, slug), 500, kind="status:in_progress")
    _write_interval(rapp, slug, task, "in_progress", at(1, 9), at(1, 11))
    body = _get(c, h, "manager",
                f"/api/v1/projects/{slug}/reports?{QS}&include=tracked,status").get_json()
    row = body["rows"][0]
    assert row["status_seconds"]["in_progress"] == 7200
    assert row["amounts"][0]["amount_minor"] == 1000
    assert body["include"] == ["status", "tracked"]


def _write_interval(app, slug, task, status, entered, left):
    """A closed interval written raw, as the status transaction writes it."""
    from app.extensions import db
    from app.models import Project, StatusInterval, TaskStatus
    from app.storage.dto import StatusIntervalDTO
    with app.app_context():
        if app._backend == "postgres":
            pid = db.session.execute(sa.select(Project.id).where(
                Project.slug == slug)).scalar_one()
            db.session.add(StatusInterval(
                project_id=pid, task_public_id=task, epic_key=None,
                status=TaskStatus(status), entered_at=entered, left_at=left,
                source="patch", task_version=1))
            db.session.commit()
        else:
            from app.storage import keys as K
            st = app.storage
            meta = st.table.get_item(Key={"PK": K.pk(slug), "SK": "META"})["Item"]
            iv = StatusIntervalDTO(task_pubid=task, epic_key=None, status=TaskStatus(status),
                                   entered_at=entered, left_at=left, to_status=None,
                                   actor_sub=None, actor_label=None, source="patch",
                                   task_version=1)
            item = st._interval_item(slug, meta["public_id"], iv)
            st.table.put_item(Item={k: v for k, v in item.items() if v is not None})


def test_totals_come_from_exact_sums_not_rounded_rows(rapp, c, h):
    slug = _project(c, h)
    _client(rapp, slug, project=True)
    t1, t2 = _task(c, h, slug), _task(c, h, slug)
    _rate_on(rapp, slug, "project", _pub(rapp, slug), 1)
    _entry(rapp, slug, t1, STAFF, at(1, 9), 30)
    _entry(rapp, slug, t2, STAFF, at(1, 10), 30)
    body = _get(c, h, "manager", f"/api/v1/projects/{slug}/reports?{QS}&group_by=task").get_json()
    assert [r_["amounts"][0]["amount_minor"] for r_ in body["rows"]] == [0, 0]
    assert body["currency_totals"][0]["amount_minor"] == 1


def test_a_deleted_tasks_time_under_a_detached_client_is_unattributed(rapp, c, h):
    slug = _project(c, h)
    _client(rapp, slug, "Main", project=True)
    other = _client(rapp, slug, "Gone Ltd")
    task = _task(c, h, slug)
    _st(rapp, "update_task", slug, task, {"client_id": other}, None)
    _rate_on(rapp, slug, "project", _pub(rapp, slug), 3600)
    _entry(rapp, slug, task, STAFF, at(1, 9), 60)
    _st(rapp, "delete_task", slug, task)
    _st(rapp, "detach_client", slug, other)
    body = _get(c, h, "manager", f"/api/v1/projects/{slug}/reports?{QS}").get_json()
    assert body["rows"] == [{"client_id": None, "label": None, "tracked_seconds": 3600,
                             "status_seconds": {}, "flags": [], "amounts": [],
                             "price_flags": ["unattributed"]}]
    assert body["currency_totals"] == []


def test_cross_project_report_covers_billing_projects_only(rapp, c, h):
    p1 = _project(c, h)
    p2 = _project(c, h, members=((STAFF, "staff"), (MANAGER, "staff")))
    for slug in (p1, p2):
        _client(rapp, slug, "Shared " + slug, project=True)
        _rate_on(rapp, slug, "project", _pub(rapp, slug), 3600)
        _entry(rapp, slug, _task(c, h, slug), STAFF, at(1, 9), 60)
        _entry(rapp, slug, _task(c, h, slug), MANAGER, at(1, 11), 30)
    r = _get(c, h, "manager", f"/api/v1/reports?{QS}&group_by=project")
    assert r.status_code == 200, r.get_json()
    body = r.get_json()
    assert body["view"] == "billing" and body["projects"] == [p1]
    assert [(r_["project"], r_["tracked_seconds"]) for r_ in body["rows"]] == [(p1, 5400)]
    assert body["currency_totals"][0]["amount_minor"] == 5400
    # Staff hold billing nowhere: their own time in every project, no money.
    body = _get(c, h, "staff", f"/api/v1/reports?{QS}&group_by=project").get_json()
    assert body["view"] == "own" and body["projects"] == sorted([p1, p2])
    assert sorted((r_["project"], r_["tracked_seconds"]) for r_ in body["rows"]) == sorted(
        [(p1, 3600), (p2, 3600)])
    assert "currency_totals" not in body
    assert all("amounts" not in r_ for r_ in body["rows"])
    assert _get(c, h, "staff", f"/api/v1/reports?{QS}&include=status").status_code == 403


def test_csv_follows_the_dump(rapp, c, h):
    slug = _project(c, h)
    _client(rapp, slug, "=cmd|' /C calc'!A0", project=True)
    task = _task(c, h, slug)
    _rate_on(rapp, slug, "project", _pub(rapp, slug), 6000)
    _entry(rapp, slug, task, STAFF, at(1, 9), 60)
    r = _get(c, h, "manager", f"/api/v1/projects/{slug}/reports?{QS}&format=csv")
    assert r.status_code == 200 and r.mimetype == "text/csv"
    assert r.headers["Content-Disposition"].startswith(f'attachment; filename="report-{slug}-')
    rows = list(csv.reader(io.StringIO(r.get_data(as_text=True))))
    assert rows[0] == ["client_id", "label", "tracked_seconds", "amount_EUR_minor", "flags",
                       "price_flags"]
    assert rows[1][1] == "'=cmd|' /C calc'!A0" and rows[1][2:] == ["3600", "6000", "", ""]
    r = _get(c, h, "staff", f"/api/v1/projects/{slug}/reports?{QS}&format=csv")
    rows = list(csv.reader(io.StringIO(r.get_data(as_text=True))))
    assert rows[0] == ["client_id", "label", "tracked_seconds", "flags"]


@pytest.mark.parametrize("q", [
    "from=2026-01-01&to=2027-01-02",                     # 367 days
    "from=2026-02-01&to=2026-01-01",                     # to before from
    "from=2026-01-01",                                   # to missing
    "from=1999-12-31&to=2000-01-02",                     # outside the years
    "from=2999-12-30&to=2999-12-31",
    f"{QS}&include=agent", f"{QS}&include=", f"{QS}&include=money",
    f"{QS}&group_by=principal&include=tracked,status", f"{QS}&group_by=owner",
    f"{QS}&format=xml",
])
def test_bad_queries_are_422(rapp, c, h, q):
    slug = _project(c, h)
    r = _get(c, h, "manager", f"/api/v1/projects/{slug}/reports?{q}")
    assert r.status_code == 422, (q, r.get_json())
    assert "query" in r.get_json()["errors"]


def test_366_days_is_allowed(rapp, c, h):
    slug = _project(c, h)
    r = _get(c, h, "manager", f"/api/v1/projects/{slug}/reports?from=2025-01-01&to=2026-01-01")
    assert r.status_code == 200, r.get_json()


def test_too_many_rows_or_items_is_422_report_too_large(rapp, c, h, monkeypatch):
    slug = _project(c, h)
    _client(rapp, slug, project=True)
    for i in range(2):
        _entry(rapp, slug, _task(c, h, slug), STAFF, at(1, 9 + i), 30)
    monkeypatch.setattr(B, "MAX_REPORT_ROWS", 1)
    r = _get(c, h, "manager", f"/api/v1/projects/{slug}/reports?{QS}&group_by=task")
    assert r.status_code == 422 and r.get_json()["code"] == "report_too_large"
    assert "rows" in r.get_json()["message"]
    monkeypatch.setattr(B, "MAX_REPORT_ROWS", 10_000)
    monkeypatch.setattr(RP, "MAX_SOURCE_ITEMS", 2)
    r = _get(c, h, "manager", f"/api/v1/projects/{slug}/reports?{QS}&format=csv")
    assert r.status_code == 422 and r.get_json()["code"] == "report_too_large"
    monkeypatch.setattr(RP, "MAX_SOURCE_ITEMS", 20_000)
    monkeypatch.setattr(B, "MAX_RESPONSE_BYTES", 10)
    r = _get(c, h, "staff", f"/api/v1/projects/{slug}/reports?{QS}")
    assert r.status_code == 422 and r.get_json()["code"] == "report_too_large"


class _Counter:
    def __init__(self):
        self.items = {}

    def update_item(self, Key, UpdateExpression, ExpressionAttributeNames=None,
                    ExpressionAttributeValues=None, ReturnValues=None):
        item = self.items.setdefault(Key["pk"], {"count": 0})
        item["count"] += ExpressionAttributeValues[":one"]
        return {"Attributes": {"count": item["count"]}}


def test_reports_are_rate_limited_per_person(rapp, c, h):
    slug = _project(c, h)
    rapp.config["REPORT_RATELIMIT_MAX"] = 2
    table = _Counter()
    api_ratelimit.set_table_factory(lambda cfg: table)
    try:
        codes = [_get(c, h, "staff", f"/api/v1/projects/{slug}/reports?{QS}").status_code
                 for _ in range(3)]
        assert codes == [200, 200, 429]
        r = _get(c, h, "staff", f"/api/v1/reports?{QS}")
        assert r.status_code == 429 and int(r.headers["Retry-After"]) >= 1
        # Another person's budget is their own.
        assert _get(c, h, "manager", f"/api/v1/projects/{slug}/reports?{QS}").status_code == 200
        assert any(k.startswith("report#") for k in table.items)
    finally:
        api_ratelimit.set_table_factory(None)


def test_openapi_documents_the_routes_and_marks_money(rapp, c):
    spec = c.get("/openapi.json").get_json()
    assert "/api/v1/projects/{slug}/reports" in spec["paths"]
    assert "/api/v1/reports" in spec["paths"]
    row = spec["components"]["schemas"]["ReportRowOut"]["properties"]
    assert row["amounts"].get("x-money") is True
    assert row["status_seconds"].get("x-money") is True
    assert "x-money" not in row["tracked_seconds"]


def test_declared_money_projects_need_billing_on_every_one(rapp, monkeypatch):
    """``helpers.declare_money_projects`` (the slug-less money decision): money
    only with billing on EVERY declared project; nothing declared strips; a
    ``<slug>`` route ignores declarations; ``money_withheld`` still wins."""
    billing = {"a": True, "b": False}
    monkeypatch.setattr(helpers, "caller_has_project_billing",
                        lambda slug, perm="read": billing.get(slug, False))
    with rapp.test_request_context("/api/v1/reports"):
        assert helpers.response_may_carry_money() is False
        assert helpers.declare_money_projects([]) is False
        assert helpers.response_may_carry_money() is False
        assert helpers.declare_money_projects(["a"]) is True
        assert helpers.response_may_carry_money() is True
        with helpers.money_withheld():
            assert helpers.response_may_carry_money() is False
        assert helpers.declare_money_projects(["a", "b"]) is False
        assert helpers.response_may_carry_money() is False
    with rapp.test_request_context("/api/v1/projects/b/reports"):
        assert helpers.declare_money_projects(["a"]) is True
        assert helpers.response_may_carry_money() is False  # the URL's project decides
    assert helpers.declare_money_projects(["a"]) is False  # no request: fail closed


# --------------------------------------------------------------------------- #
# Gate fixes (reliability F1/F2/F3, performance P1-1/P1-2, data P2-4, security P2)
# --------------------------------------------------------------------------- #
def test_the_size_cap_measures_the_escaped_envelope(rapp, c, h, monkeypatch):
    """A quote-heavy label doubles inside the Lambda envelope: the cap counts
    the ESCAPED size, so such a report is a 422, never a Lambda 5xx."""
    slug = _project(c, h)
    _client(rapp, slug, project=True)
    title = '"' * 3000
    assert c.post(f"/api/v1/projects/{slug}/epics", json={"key": "Q", "title": title},
                  headers=h["manager"]).status_code == 201
    _entry(rapp, slug, _task(c, h, slug, epic_key="Q"), STAFF, at(1, 9), 30)
    url = f"/api/v1/projects/{slug}/reports?{QS}&group_by=epic"
    raw = len(_get(c, h, "manager", url).get_data())
    assert B.envelope_bytes(b'"' * 10) == 22  # quotes count double, plus the wrapping pair
    monkeypatch.setattr(B, "MAX_RESPONSE_BYTES", raw + 100)  # the raw body would fit
    r = _get(c, h, "manager", url)
    assert r.status_code == 422 and r.get_json()["code"] == "report_too_large"
    r = _get(c, h, "manager", url + "&format=csv")
    assert r.status_code == 422 and r.get_json()["code"] == "report_too_large"


def test_responses_are_not_cacheable(rapp, c, h):
    slug = _project(c, h)
    for fmt in ("json", "csv"):
        r = _get(c, h, "manager", f"/api/v1/projects/{slug}/reports?{QS}&format={fmt}")
        assert r.headers["Cache-Control"] == "private, no-store", fmt


def test_past_the_deadline_is_422_report_too_large(rapp, c, h, monkeypatch):
    slug = _project(c, h)
    monkeypatch.setattr(B, "REPORT_DEADLINE_S", -1.0)
    for url in (f"/api/v1/projects/{slug}/reports?{QS}", f"/api/v1/reports?{QS}"):
        r = _get(c, h, "staff", url)
        assert r.status_code == 422 and r.get_json()["code"] == "report_too_large", url


def test_too_many_memberships_is_422_before_any_project_read(rapp, c, h, monkeypatch):
    _project(c, h)
    _project(c, h)
    monkeypatch.setattr(B, "MAX_REPORT_PROJECTS", 1)
    calls = []
    real = rapp.storage.get_membership
    monkeypatch.setitem(vars(rapp.storage), "get_membership",
                        lambda *a, **kw: calls.append(a) or real(*a, **kw))
    r = _get(c, h, "staff", f"/api/v1/reports?{QS}")
    assert r.status_code == 422 and r.get_json()["code"] == "report_too_large"
    # Only the own-time guard's reads ran (none: /reports has no slug).
    assert calls == []


def test_a_project_deleted_mid_report_is_left_out(rapp, c, h, monkeypatch):
    p1, p2 = _project(c, h), _project(c, h)
    for slug in (p1, p2):
        _entry(rapp, slug, _task(c, h, slug), STAFF, at(1, 9), 60)
    real = rapp.storage.report_tuples

    def gone(slug, **kw):
        from app.storage.errors import NotFound
        if slug == p2:
            raise NotFound(f"Project '{slug}' not found.")
        return real(slug, **kw)
    monkeypatch.setitem(vars(rapp.storage), "report_tuples", gone)
    body = _get(c, h, "staff", f"/api/v1/reports?{QS}&group_by=project").get_json()
    assert body["projects"] == [p1]
    assert [r_["project"] for r_ in body["rows"]] == [p1]
    # The single-project route still answers the missing-project 404.
    assert _get(c, h, "staff", f"/api/v1/projects/{p2}/reports?{QS}").status_code == 404


def test_client_scope_rate_and_a_deleted_tasks_task_rate_on_the_wire(rapp, c, h):
    slug = _project(c, h)
    cid = _client(rapp, slug, project=True)
    _rate_on(rapp, slug, "client", cid, 3600)              # client scope, the fallback
    t_client = _task(c, h, slug)
    t_gone = _task(c, h, slug)
    _rate_on(rapp, slug, "task", t_gone, 7200)             # the task's own rate
    _entry(rapp, slug, t_client, STAFF, at(1, 9), 60)      # 3600 at the client rate
    _entry(rapp, slug, t_gone, STAFF, at(1, 11), 60)       # 7200 at the task rate
    _st(rapp, "delete_task", slug, t_gone)                 # the task rate still prices it
    body = _get(c, h, "manager", f"/api/v1/projects/{slug}/reports?{QS}&group_by=task").get_json()
    by_task = {r_["task_id"]: r_ for r_ in body["rows"]}
    assert by_task[t_client]["amounts"][0]["amount_minor"] == 3600
    assert by_task[t_gone]["amounts"][0]["amount_minor"] == 7200
    assert by_task[t_gone]["flags"] == ["deleted"]
    assert body["currency_totals"][0]["amount_minor"] == 10800


def test_context_reads_count_toward_the_budget(rapp, c, h, monkeypatch):
    slug = _project(c, h)
    _client(rapp, slug, project=True)
    pid = _pub(rapp, slug)
    for i in range(3):
        _rate_on(rapp, slug, "project", pid, 100 + i)
    _entry(rapp, slug, _task(c, h, slug), STAFF, at(1, 9), 30)
    # Tuples alone: 1 task + 1 entry + 0 epics = 2 items; clients and rates add 4.
    monkeypatch.setattr(RP, "MAX_SOURCE_ITEMS", 4)
    r = _get(c, h, "manager", f"/api/v1/projects/{slug}/reports?{QS}")
    assert r.status_code == 422 and r.get_json()["code"] == "report_too_large"
    monkeypatch.setattr(RP, "MAX_SOURCE_ITEMS", 50)
    assert _get(c, h, "manager", f"/api/v1/projects/{slug}/reports?{QS}").status_code == 200


def test_rate_index_matches_the_reference_rule():
    """``RateIndex.newest`` is a third implementation of "the rate in force":
    check it against ``rates.newest`` over generated series with ties."""
    import random
    from app.storage import rates as Rmod
    rnd = random.Random(5)
    for _ in range(200):
        rows = []
        for n in range(rnd.randint(0, 6)):
            eff = at(rnd.randint(0, 4))
            rows.append(RateDTO(public_id=f"{rnd.randint(0, 9):08d}-0000-4000-8000-{n:012d}",
                                scope_type="project", scope_id=PROJ_ID, rate_kind="tracked",
                                amount_minor_per_hour=n, currency="EUR", effective_from=eff,
                                created_by_sub=MANAGER, created_at=eff + timedelta(
                                    seconds=rnd.randint(0, 2))))
        idx = B.RateIndex(rows)
        for d in range(-1, 6):
            want = Rmod.newest(rows, at(d))
            got = idx.newest("project", PROJ_ID, "tracked", at(d))
            assert got == want

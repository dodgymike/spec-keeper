"""PORTAL-3 storage: ``client_billing_inputs`` (the client's billing summary
inputs) and ``set_client_portal_settings`` (the audited H3 opt-in setter).
Storage is called directly, on every backend in ``TEST_BACKENDS``.
"""
from __future__ import annotations

import time
import uuid
from datetime import datetime, timedelta, timezone

import pytest

from app.storage import clients as CL
from app.storage import report as RP
from app.storage.dto import ClientBillingInputsDTO
from app.storage.errors import (Conflict, InvalidInput, NotFound, NotPermitted,
                                ReportTooLarge)
from tests.test_client_history_clip import _drop_marker
from tests.test_client_portal_storage import _hand, _task, _world
from tests.test_membership_roles import _BACKENDS, _build  # noqa: F401

SUB = "11111111-2222-4333-8444-555555555555"
P = [f"aaaaaaaa-0000-4000-8000-00000000000{i}" for i in range(1, 9)]
OFF = {"show_amounts": False, "show_hours": False}


@pytest.fixture(scope="module", params=_BACKENDS)
def japp(request):
    a = _build(request.param, enforced=False)
    yield a
    a._teardown()


def _now():
    return datetime.now(timezone.utc)


def _entry(s, slug, task, who, start, secs):
    return s.create_time_entry(
        slug, task, {"started_at": start, "ended_at": start + timedelta(seconds=secs)},
        principal_sub=who)


@pytest.fixture(scope="module")
def world(japp):
    """Clients A and B on one project; see the asserts for what each task is."""
    s = japp.storage
    slug, a, b = _world(japp)
    w = {"slug": slug, "a": a, "b": b}
    with japp.app_context():
        w["pid"] = s.get_project(slug).public_id
        s.create_epic(slug, {"key": "E1", "title": "Visible", "client_id": a})
        s.create_epic(slug, {"key": "E2", "title": "Hidden", "client_id": b})
        w["ta"] = _task(s, slug, "T-A", a, epic_key="E1")
        w["ta2"] = _task(s, slug, "T-A2", a)
        w["tae2"] = _task(s, slug, "T-AE2", a, epic_key="E2")  # A's task in B's epic
        w["tb"] = _task(s, slug, "T-B", b)
        w["tdel"] = _task(s, slug, "T-DEL", a)
        w["tunk"] = _task(s, slug, "T-UNK", a)
        w["tmoved"] = _task(s, slug, "T-MOVED", b)
        w["epic_e1"] = next(e.public_id for e in s.list_epics(slug) if e.key == "E1")
        w["epic_e2"] = next(e.public_id for e in s.list_epics(slug) if e.key == "E2")
        before_move = _now()
        _hand(s, slug, w["tmoved"], a)  # B -> A
        t0 = _now()
        w["t0"] = t0
        # Entries may not end in the future: wait out the longest one first.
        time.sleep(6.0)
        _entry(s, slug, w["ta"], P[0], t0, 2)
        _entry(s, slug, w["ta"], P[0], t0 + timedelta(seconds=2), 3)
        _entry(s, slug, w["tae2"], P[1], t0, 2)
        _entry(s, slug, w["tb"], P[2], t0, 3)
        _entry(s, slug, w["tdel"], P[3], t0, 2)
        _entry(s, slug, w["tunk"], P[4], t0, 2)
        # Wholly before the hand-over, and one straddling it.
        _entry(s, slug, w["tmoved"], P[5], before_move - timedelta(seconds=300), 100)
        _entry(s, slug, w["tmoved"], P[5], before_move - timedelta(seconds=60),
               60 + 5)  # ends 5s after before_move, i.e. after the hand-over marker
        s.start_timer(slug, w["ta"], principal_sub=P[6], actor_kind="human")  # open
        s.delete_task(slug, w["tdel"])
        _drop_marker(japp, slug, "task", w["tunk"])
        # A project-owned rate (a task's: a bare project rate needs a project client).
        s.create_rate({"scope_type": "task", "scope_id": w["ta"],
                       "rate_kind": "tracked", "amount_minor_per_hour": 6000,
                       "currency": "EUR", "effective_from": t0 - timedelta(days=30)},
                      actor_sub=SUB, slug=slug)
        s.create_rate({"scope_type": "client", "scope_id": a, "rate_kind": "tracked",
                       "amount_minor_per_hour": 9000, "currency": "EUR",
                       "effective_from": t0 - timedelta(days=30)}, actor_sub=SUB)
        s.create_rate({"scope_type": "client", "scope_id": b, "rate_kind": "tracked",
                       "amount_minor_per_hour": 1, "currency": "EUR",
                       "effective_from": t0 - timedelta(days=30)}, actor_sub=SUB)
    return w


def _inputs(japp, w, scope=None, **kw):
    s = japp.storage
    now = _now()
    with japp.app_context():
        return s.client_billing_inputs(
            w["slug"], client_scope=scope or w["a"],
            start=kw.get("start", now - timedelta(days=2)),
            end=kw.get("end", now + timedelta(hours=1)))


def test_only_the_clients_effective_tasks_appear(japp, world):
    w = world
    dto = _inputs(japp, w)
    assert isinstance(dto, ClientBillingInputsDTO)
    assert set(dto.tasks) == {w["ta"], w["ta2"], w["tae2"], w["tunk"], w["tmoved"]}
    assert dto.tasks[w["ta"]] == ("T-A", "E1")
    assert dto.tasks[w["ta2"]] == ("T-A2", None)
    assert dto.tasks[w["tae2"]] == ("T-AE2", None)   # B's epic is invisible to A
    assert set(dto.sinces) == set(dto.tasks)
    assert dto.sinces[w["tunk"]] is None
    assert all(dto.sinces[t] is not None for t in dto.tasks if t != w["tunk"])
    assert dto.client.public_id == w["a"] and dto.client.currency == "EUR"
    # The B view is the mirror image.
    b = _inputs(japp, w, scope=w["b"])
    assert set(b.tasks) == {w["tb"]}


def test_epics_visible_only_and_pricing_ids_for_tuple_epics(japp, world):
    w = world
    dto = _inputs(japp, w)
    assert dto.epics == {"E1": (w["epic_e1"], "Visible")}
    # E2 is hidden from A but A's slice sits in it: pricing needs its id.
    assert dto.epic_ids == {"E1": w["epic_e1"], "E2": w["epic_e2"]}


def test_slices_closed_tracked_only_no_other_clients_deleted_unknown_or_person(japp, world):
    w = world
    dto = _inputs(japp, w)
    by_task = {}
    for t in dto.tuples:
        by_task.setdefault(t.task_pubid, []).append(t)
        assert t.kind == "tracked" and not t.open and t.task_exists
        assert t.effective_client_id == w["a"]
        assert t.principal_sub is None            # never a person
        assert t.seconds >= 1
    assert w["tb"] not in by_task                 # B's slices
    assert w["tdel"] not in by_task               # a deleted task
    assert w["tunk"] not in by_task               # since unknown: no history
    assert sum(t.seconds for t in by_task[w["ta"]]) == 5   # the open timer is not in it
    assert [t.seconds for t in by_task[w["tae2"]]] == [2]
    assert set(by_task) == {w["ta"], w["tae2"], w["tmoved"]}


def test_slices_clip_at_the_hand_over(japp, world):
    w = world
    dto = _inputs(japp, w)
    moved = dto.tuples and [t for t in dto.tuples if t.task_pubid == w["tmoved"]]
    since = dto.sinces[w["tmoved"]]
    # The wholly-before entry is gone; the straddling one starts at the hand-over.
    assert len(moved) == 1
    t = moved[0]
    assert t.start == since
    assert t.seconds == int((t.end - t.start).total_seconds()) >= 1
    assert t.end > since


def test_a_slice_ending_in_the_window_before_the_hand_over_is_dropped(japp, world):
    w = world
    dto = _inputs(japp, w, start=w["t0"] - timedelta(days=2),
                  end=w["t0"] - timedelta(seconds=30))
    assert dto.tuples == []


def test_rates_are_project_plus_the_clients_own(japp, world):
    w = world
    dto = _inputs(japp, w)
    assert sorted(r.amount_minor_per_hour for r in dto.rates) == [6000, 9000]
    assert {r.scope_type for r in dto.rates} == {"task", "client"}


def test_scope_is_required_and_inputs_are_checked(japp, world):
    s, w = japp.storage, world
    now = _now()
    with japp.app_context():
        for bad in (None, ""):
            with pytest.raises(NotPermitted):
                s.client_billing_inputs(w["slug"], client_scope=bad,
                                        start=now - timedelta(days=1), end=now)
        with pytest.raises(NotFound):
            s.client_billing_inputs(w["slug"], client_scope="nope",
                                    start=now - timedelta(days=1), end=now)
        with pytest.raises(NotFound):
            s.client_billing_inputs("no-such-project", client_scope=w["a"],
                                    start=now - timedelta(days=1), end=now)
        with pytest.raises(InvalidInput):
            s.client_billing_inputs(w["slug"], client_scope=w["a"], start=now, end=now)


def test_the_read_budget_is_enforced(japp, world, monkeypatch):
    monkeypatch.setattr(RP, "MAX_SOURCE_ITEMS", 3)
    with pytest.raises(ReportTooLarge):
        _inputs(japp, world)


# --------------------------------------------------------------------------- #
# set_client_portal_settings
# --------------------------------------------------------------------------- #
def _audit(s, slug, cid):
    return s.list_audit_entries(project=slug, entity_type="client", entity_id=cid)


def test_a_settings_write_makes_exactly_one_allow_listed_audit_entry(japp):
    s = japp.storage
    slug, a, _b = _world(japp)
    with japp.app_context():
        got = s.set_client_portal_settings(slug, a, {"show_hours": True},
                                           actor_sub=SUB)
        assert got.portal_settings == {"show_hours": True}
        assert s.get_client(a).portal_settings == {"show_hours": True}
        (e,) = _audit(s, slug, a)
        assert (e.entity_type, e.entity_id, e.action, e.actor_sub, e.project) == (
            "client", a, "update", SUB, slug)
        assert e.before == OFF
        assert e.after == {"show_amounts": False, "show_hours": True}
        # Not on the other scopes or entity types.
        assert s.list_audit_entries(client_id=a, entity_type="client",
                                    entity_id=a) == []


def test_a_same_value_write_writes_nothing(japp):
    s = japp.storage
    slug, a, _b = _world(japp)
    with japp.app_context():
        first = s.set_client_portal_settings(slug, a, {"show_hours": True},
                                             actor_sub=SUB)
        again = s.set_client_portal_settings(
            slug, a, {"show_hours": True, "show_amounts": False}, actor_sub=SUB)
        assert len(_audit(s, slug, a)) == 1
        assert again.updated_at == first.updated_at
        # Defaults in any spelling are the same normalised value.
        s.set_client_portal_settings(slug, a, None, actor_sub=SUB)
        assert len(_audit(s, slug, a)) == 2
        for same in (None, {}, {"show_hours": False}):
            s.set_client_portal_settings(slug, a, same, actor_sub=SUB)
        assert len(_audit(s, slug, a)) == 2
        assert s.get_client(a).portal_settings in (None, {})
        s.set_client_portal_settings(slug, a, {"show_hours": True, "show_amounts": True},
                                     actor_sub=SUB)
        last = _audit(s, slug, a)[-1]
        assert last.before == OFF and last.after == {"show_amounts": True, "show_hours": True}


@pytest.mark.parametrize("bad", [{"show_amounts": True}, {"show_hours": "yes"},
                                 {"other": True}, ["show_hours"]])
def test_bad_settings_are_refused_alike_and_leave_nothing(japp, bad):
    s = japp.storage
    slug, a, _b = _world(japp)
    with japp.app_context():
        with pytest.raises(ValueError):
            s.set_client_portal_settings(slug, a, bad, actor_sub=SUB)
        assert _audit(s, slug, a) == []
        assert s.get_client(a).portal_settings is None


def test_the_client_must_be_attached_to_the_project(japp):
    s = japp.storage
    slug, a, _b = _world(japp)
    with japp.app_context():
        loose = s.create_client({"name": f"L-{uuid.uuid4().hex[:6]}",
                                 "currency": "EUR"}).public_id
        msgs = set()
        for cid in (loose, str(uuid.uuid4()), "not-a-uuid"):
            with pytest.raises(NotFound) as ei:
                s.set_client_portal_settings(slug, cid, {"show_hours": True},
                                             actor_sub=SUB)
            msgs.add(str(ei.value))
        assert len(msgs) == 1                       # one body: no oracle
        assert s.get_client(loose).portal_settings is None
        with pytest.raises(NotFound):
            s.set_client_portal_settings("no-such-project", a, {"show_hours": True},
                                         actor_sub=SUB)


def test_the_actor_must_be_a_verified_sub(japp):
    s = japp.storage
    slug, a, _b = _world(japp)
    with japp.app_context():
        with pytest.raises(InvalidInput):
            s.set_client_portal_settings(slug, a, {"show_hours": True},
                                         actor_sub="agent-name")
        assert s.get_client(a).portal_settings is None


def test_attached_within_fences_a_new_attachment(japp):
    s = japp.storage
    slug, a, _b = _world(japp)
    with japp.app_context():
        within = frozenset(s.list_client_projects(a))
        ok = s.set_client_portal_settings(slug, a, {"show_hours": True},
                                          actor_sub=SUB, attached_within=within)
        assert ok.portal_settings == {"show_hours": True}
        # The client gains a project after the caller's billing check.
        other = f"cps2-{uuid.uuid4().hex[:8]}"
        s.create_project({"slug": other, "name": "O"})
        s.attach_client(other, a)
        with pytest.raises(Conflict) as ei:
            s.set_client_portal_settings(slug, a, {"show_hours": False},
                                         actor_sub=SUB, attached_within=within)
        assert "retry" in str(ei.value).lower()
        assert s.get_client(a).portal_settings == {"show_hours": True}
        assert len(_audit(s, slug, a)) == 1        # the refused write left no entry
        # Re-checked against the new set, it lands.
        s.set_client_portal_settings(slug, a, {"show_hours": False}, actor_sub=SUB,
                                     attached_within=frozenset(s.list_client_projects(a)))
        assert len(_audit(s, slug, a)) == 2


def test_a_detaching_marked_attachment_still_accepts_the_setter(japp):
    """The setter creates no reference a detach could orphan, so a detach in
    progress (DynamoDB ``detaching`` mark, no TTL) must not block it: Postgres
    has no mark (the row exists until the detach commits) and just succeeds."""
    s = japp.storage
    slug, a, _b = _world(japp)
    with japp.app_context():
        if hasattr(s, "table"):  # DynamoDB: hold the mark directly
            from app.storage import keys as K
            s.table.update_item(
                Key={"PK": K.pk(slug), "SK": K.project_client_sk(a)},
                UpdateExpression="SET detaching = :t",
                ExpressionAttributeValues={":t": "tok"})
        got = s.set_client_portal_settings(slug, a, {"show_hours": True},
                                           actor_sub=SUB)
        assert got.portal_settings == {"show_hours": True}
        assert len(_audit(s, slug, a)) == 1


def test_a_detached_client_is_not_found_by_the_setter(japp):
    s = japp.storage
    slug, a, _b = _world(japp)
    with japp.app_context():
        s.detach_client(slug, a)
        with pytest.raises(NotFound) as ei:
            s.set_client_portal_settings(slug, a, {"show_hours": True},
                                         actor_sub=SUB)
        assert str(ei.value) == CL.CLIENT_NOT_FOUND
        assert _audit(s, slug, a) == []


def test_the_settings_conflict_uses_the_neutral_message(japp):
    s = japp.storage
    slug, a, _b = _world(japp)
    with japp.app_context():
        within = frozenset(s.list_client_projects(a))
        other = f"cps2-{uuid.uuid4().hex[:8]}"
        s.create_project({"slug": other, "name": "O"})
        s.attach_client(other, a)
        with pytest.raises(Conflict) as ei:
            s.set_client_portal_settings(slug, a, {"show_hours": True},
                                         actor_sub=SUB, attached_within=within)
        assert str(ei.value) == CL.CLIENT_SETTINGS_CHANGED
        assert "currency" not in str(ei.value)


def test_exhausted_retries_without_a_failed_condition_are_unavailable(japp, monkeypatch):
    """DynamoDB only: throttling / TransactionConflict cancellations that never
    carry a failed condition end as a 503, not a (retryable-409) Conflict."""
    s = japp.storage
    if not hasattr(s, "table"):
        pytest.skip("DynamoDB transaction cancellation")
    from app.storage import dynamo as D
    from app.storage.errors import BackendUnavailable
    slug, a, _b = _world(japp)

    def cancelled(actions, **kw):
        exc = Conflict("cancelled")
        exc.cancellation_reasons = [{"Code": "ThrottlingError"}] * len(actions)
        raise exc

    monkeypatch.setattr(s, "_transact_raw", cancelled)
    monkeypatch.setattr(D, "_txn_backoff", lambda attempt: None)
    with japp.app_context():
        with pytest.raises(BackendUnavailable):
            s.set_client_portal_settings(slug, a, {"show_hours": True},
                                         actor_sub=SUB)
        assert s.get_client(a).portal_settings is None


def test_the_client_audit_time_is_the_clients_updated_at(japp):
    s = japp.storage
    slug, a, _b = _world(japp)
    with japp.app_context():
        dto = s.set_client_portal_settings(slug, a, {"show_hours": True},
                                           actor_sub=SUB)
        (entry,) = _audit(s, slug, a)
        assert CL._aware(dto.updated_at) == CL._aware(entry.at)


def test_the_task_read_is_bounded_by_the_request_budget(japp, world):
    s = japp.storage
    with japp.app_context():
        with pytest.raises(ReportTooLarge):
            s._client_task_sinces(world["slug"], world["a"], RP.Budget(2))
        tasks, _ = s._client_task_sinces(world["slug"], world["a"], RP.Budget(500))
        assert world["ta"] in tasks


def test_the_task_budget_charges_the_same_quantity_on_both_backends(japp, world):
    """Data-reviewer round 2 P1-A: a budget the CLIENT's tasks fit in but the
    PROJECT's tasks do not is refused on BOTH backends (both charge every task
    in the project); a budget the project fits in passes on both."""
    from app.storage import report as RP
    from app.storage.errors import ReportTooLarge
    s = japp.storage
    with japp.app_context():
        mine, _ = s._client_task_sinces(world["slug"], world["a"])
        total = len(s.list_tasks(world["slug"], {"limit": 1000, "offset": 0}))
        assert len(mine) < total  # the world holds another client's tasks too
        with pytest.raises(ReportTooLarge):
            s._client_task_sinces(world["slug"], world["a"], RP.Budget(len(mine)))
        tasks, _ = s._client_task_sinces(world["slug"], world["a"], RP.Budget(total))
        assert set(tasks) == set(mine)


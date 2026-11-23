"""PORTAL-3 storage: ``client_billing_inputs`` (the client's billing summary
inputs) and ``set_client_portal_settings`` (the audited H3 opt-in setter).
Storage is called directly, on every backend in ``TEST_BACKENDS``.
"""
from __future__ import annotations

import copy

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


def _ps(s, slug, cid):
    """The pair's stored settings (task 18b3aaaf: per (client, project))."""
    return s.client_portal_settings(slug, cid)


def _second_project(s, cid):
    other = f"cps2-{uuid.uuid4().hex[:8]}"
    s.create_project({"slug": other, "name": "O"})
    s.attach_client(other, cid)
    return other


def test_a_settings_write_makes_exactly_one_allow_listed_audit_entry(japp):
    s = japp.storage
    slug, a, _b = _world(japp)
    with japp.app_context():
        got = s.set_client_portal_settings(slug, a, {"show_hours": True},
                                           actor_sub=SUB)
        assert got.portal_settings == {"show_hours": True}
        assert _ps(s, slug, a) == {"show_hours": True}
        # Per pair: the client itself never carries it.
        assert s.get_client(a).portal_settings is None
        assert {c.public_id: c.portal_settings
                for c in s.list_project_clients(slug)}[a] == {"show_hours": True}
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
        assert _ps(s, slug, a) is None  # hidden reads None on both backends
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
        assert _ps(s, slug, a) is None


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
            with pytest.raises(NotFound) as ei:  # the pair read: the same body
                s.client_portal_settings(slug, cid)
            msgs.add(str(ei.value))
        assert msgs == {CL.CLIENT_NOT_FOUND}          # one body: no oracle
        assert s.get_client(loose).portal_settings is None
        with pytest.raises(NotFound):
            s.set_client_portal_settings("no-such-project", a, {"show_hours": True},
                                         actor_sub=SUB)
        with pytest.raises(NotFound):
            s.client_portal_settings("no-such-project", a)


def test_the_actor_must_be_a_verified_sub(japp):
    s = japp.storage
    slug, a, _b = _world(japp)
    with japp.app_context():
        with pytest.raises(InvalidInput):
            s.set_client_portal_settings(slug, a, {"show_hours": True},
                                         actor_sub="agent-name")
        assert _ps(s, slug, a) is None


def test_the_setter_takes_no_attached_within(japp):
    """The cross-project fence is gone (task 18b3aaaf): the write is per pair."""
    s = japp.storage
    slug, a, _b = _world(japp)
    with japp.app_context():
        with pytest.raises(TypeError):
            s.set_client_portal_settings(slug, a, {"show_hours": True}, actor_sub=SUB,
                                         attached_within=frozenset())
        # A new attachment elsewhere meanwhile no longer conflicts.
        _second_project(s, a)
        s.set_client_portal_settings(slug, a, {"show_hours": True}, actor_sub=SUB)
        assert len(_audit(s, slug, a)) == 1


def test_opt_in_is_per_project_pair(japp):
    """Opting in on A changes nothing on B: pair read, project client list,
    the client row (even its updated_at), and the audit entry lands on A only."""
    s = japp.storage
    slug, a, _b = _world(japp)
    with japp.app_context():
        other = _second_project(s, a)
        before_client = s.get_client(a)
        s.set_client_portal_settings(slug, a, {"show_hours": True, "show_amounts": True},
                                     actor_sub=SUB)
        assert _ps(s, slug, a) == {"show_hours": True, "show_amounts": True}
        assert _ps(s, other, a) is None
        on = {c.public_id: c for c in s.list_project_clients(slug)}
        off = {c.public_id: c for c in s.list_project_clients(other)}
        assert on[a].portal_settings == {"show_hours": True, "show_amounts": True}
        assert off[a].portal_settings is None
        # (d) the client itself is not written.
        after_client = s.get_client(a)
        assert after_client == before_client
        assert after_client.updated_at == before_client.updated_at
        # (c) the audit entry is on the project written, none on the other.
        assert len(_audit(s, slug, a)) == 1
        assert _audit(s, other, a) == []
        # And B can be set independently, with its own audit entry and before.
        s.set_client_portal_settings(other, a, {"show_hours": True}, actor_sub=SUB)
        assert _ps(s, other, a) == {"show_hours": True}
        assert _ps(s, slug, a) == {"show_hours": True, "show_amounts": True}
        (e,) = _audit(s, other, a)
        assert e.before == OFF and e.after == {"show_amounts": False, "show_hours": True}
        assert len(_audit(s, slug, a)) == 1


def test_billing_inputs_carry_this_projects_settings(japp):
    s = japp.storage
    slug, a, _b = _world(japp)
    now = _now()
    with japp.app_context():
        other = _second_project(s, a)
        s.set_client_portal_settings(slug, a, {"show_hours": True}, actor_sub=SUB)
        mine = s.client_billing_inputs(slug, client_scope=a, start=now - timedelta(days=1),
                                       end=now + timedelta(hours=1))
        theirs = s.client_billing_inputs(other, client_scope=a,
                                         start=now - timedelta(days=1),
                                         end=now + timedelta(hours=1))
        assert mine.client.portal_settings == {"show_hours": True}
        assert theirs.client.portal_settings is None


def test_a_new_attachment_starts_hidden_reattach_keeps_detach_resets(japp):
    s = japp.storage
    slug, a, _b = _world(japp)
    with japp.app_context():
        s.set_client_portal_settings(slug, a, {"show_hours": True, "show_amounts": True},
                                     actor_sub=SUB)
        # (b) a project it is newly attached to starts hidden although opted in here.
        other = _second_project(s, a)
        assert _ps(s, other, a) is None
        s.set_client_portal_settings(other, a, {"show_hours": True}, actor_sub=SUB)
        # Re-attaching an attached client keeps its settings.
        s.attach_client(slug, a)
        s.attach_client(other, a)
        assert _ps(s, slug, a) == {"show_hours": True, "show_amounts": True}
        assert _ps(s, other, a) == {"show_hours": True}
        # Detach + re-attach starts hidden (on that project only).
        s.detach_client(other, a)
        s.attach_client(other, a)
        assert _ps(s, other, a) is None
        assert _ps(s, slug, a) == {"show_hours": True, "show_amounts": True}
        assert [c.portal_settings for c in s.list_project_clients(other)] == [None]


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


def test_an_attach_clearing_a_mark_never_reverts_a_settings_write(japp):
    """Data-reviewer P1 (18b3aaaf): an attach that clears a ``detaching`` mark
    re-Puts the whole attachment. If it read the item BEFORE a settings write
    that landed while the mark was held, it must not write the stale settings
    back (Postgres: ON CONFLICT DO NOTHING keeps the row; DynamoDB: the Put is
    pinned on ``portal_seq`` / the attribute and re-reads). The stale read is
    injected on a private COPY of the adapter, never the shared object."""
    s = japp.storage
    slug, a, _b = _world(japp)
    with japp.app_context():
        if not hasattr(s, "table"):
            s.set_client_portal_settings(slug, a, {"show_hours": True}, actor_sub=SUB)
            s.attach_client(slug, a)
            assert _ps(s, slug, a) == {"show_hours": True}
            assert len(_audit(s, slug, a)) == 1
            return
        from app.storage import keys as K
        key = {"PK": K.pk(slug), "SK": K.project_client_sk(a)}
        # fresh: {} and no portal_seq (never written); seq: written before (the
        # reset at the end of each pass leaves portal_seq), the normal case, so
        # the ``#pseq = :old_pseq`` equality pin is the one exercised;
        # legacy: neither attribute (pre-change), inherits the client's.
        for mode in ("fresh", "seq", "legacy"):
            legacy = mode == "legacy"
            if legacy:
                s.table.update_item(Key=key,
                                    UpdateExpression="REMOVE portal_settings, portal_seq")
            s.table.update_item(Key=key, UpdateExpression="SET detaching = :t",
                                ExpressionAttributeValues={":t": "tok"})
            stale = s.table.get_item(Key=key, ConsistentRead=True)["Item"]
            assert ("portal_seq" in stale) == (mode == "seq"), mode
            want = ({"show_hours": True} if legacy
                    else {"show_hours": True, "show_amounts": True})
            s.set_client_portal_settings(slug, a, want, actor_sub=SUB)
            fresh = copy.copy(s)
            real_get, served = type(s)._get, []

            def stale_get(pk, sk, consistent=False, _real=real_get, _f=fresh):
                if sk == key["SK"] and not served:
                    served.append(1)
                    return dict(stale)
                return _real(_f, pk, sk, consistent=consistent)

            fresh._get = stale_get
            type(s).attach_client(fresh, slug, a)
            assert served == [1]  # the stale read was really used
            item = s.table.get_item(Key=key, ConsistentRead=True)["Item"]
            assert "detaching" not in item  # the attach still cleared the mark
            assert _ps(s, slug, a) == want
            assert CL.portal_settings_out(item.get("portal_settings")) == want
            s.set_client_portal_settings(slug, a, None, actor_sub=SUB)  # reset


def test_a_setter_racing_a_detach_and_reattach_never_lands_on_the_new_attachment(japp):
    """Reliability F3 (18b3aaaf): a setter that read the attachment, then lost
    it to a detach + re-attach, must not write onto the NEW attachment (which
    starts hidden). Postgres serialises on the row lock; DynamoDB pins
    ``created_at``. The stale read is injected on a private COPY of the
    adapter, never the shared object."""
    s = japp.storage
    slug, a, _b = _world(japp)
    with japp.app_context():
        if not hasattr(s, "table"):
            s.detach_client(slug, a)
            s.attach_client(slug, a)
            assert _ps(s, slug, a) is None and _audit(s, slug, a) == []
            return
        from app.storage import keys as K
        key = {"PK": K.pk(slug), "SK": K.project_client_sk(a)}
        stale = s.table.get_item(Key=key, ConsistentRead=True)["Item"]
        time.sleep(0.002)  # the re-attach gets a later created_at
        s.detach_client(slug, a)
        s.attach_client(slug, a)
        fresh_item = s.table.get_item(Key=key, ConsistentRead=True)["Item"]
        assert fresh_item["created_at"] != stale["created_at"]
        assert "portal_seq" not in fresh_item and "portal_seq" not in stale
        fresh = copy.copy(s)
        real_get, served = type(s)._get, []

        def stale_get(pk, sk, consistent=False, _real=real_get, _f=fresh):
            if sk == key["SK"] and not served:
                served.append(1)
                return dict(stale)
            return _real(_f, pk, sk, consistent=consistent)

        fresh._get = stale_get
        sent = []

        def counting(actions, _real=type(s)._transact_raw, _f=fresh, **kw):
            sent.append(1)
            return _real(_f, actions, **kw)

        fresh._transact_raw = counting
        got = type(s).set_client_portal_settings(fresh, slug, a, {"show_hours": True},
                                                 actor_sub=SUB)
        assert served == [1]
        # The values match either way (both items read hidden), so the pin is
        # observable only as the refused first transaction: the stale pass was
        # cancelled on ``created_at`` and the retry re-read the NEW attachment
        # and wrote it knowingly (one audit entry, ``before`` = hidden).
        assert len(sent) == 2
        assert got.portal_settings == {"show_hours": True}
        entries = _audit(s, slug, a)
        assert len(entries) == 1 and entries[0].before == OFF
        item = s.table.get_item(Key=key, ConsistentRead=True)["Item"]
        assert item["created_at"] == fresh_item["created_at"]
        assert item.get("portal_seq") == 1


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


def test_exhausted_contention_is_a_retryable_conflict_with_the_neutral_message(
        japp, monkeypatch):
    """DynamoDB only: every attempt losing the ``portal_seq`` pin ends as
    ``Conflict(CLIENT_SETTINGS_CHANGED)`` (the route's retryable 409), not a 503."""
    s = japp.storage
    if not hasattr(s, "table"):
        pytest.skip("DynamoDB transaction cancellation")
    from app.storage import dynamo as D
    slug, a, _b = _world(japp)
    calls = []

    def lost(actions, **kw):
        calls.append(1)
        exc = Conflict("cancelled")
        exc.cancellation_reasons = [{"Code": "ConditionalCheckFailed"}] + [
            {"Code": "None"}] * (len(actions) - 1)
        raise exc

    # A private COPY of the adapter carries the patch: never the shared backend
    # object, nor its class. Call through the class so the copy's own
    # ``_transact_raw`` is the one used.
    fresh = copy.copy(s)
    monkeypatch.setattr(D, "_txn_backoff", lambda attempt: None)
    monkeypatch.setattr(fresh, "_transact_raw", lost)
    with japp.app_context():
        with pytest.raises(Conflict) as ei:
            type(s).set_client_portal_settings(fresh, slug, a, {"show_hours": True},
                                               actor_sub=SUB)
        assert str(ei.value) == CL.CLIENT_SETTINGS_CHANGED
        assert "currency" not in str(ei.value)
        assert len(calls) > 1
    with japp.app_context():
        assert _ps(s, slug, a) is None and _audit(s, slug, a) == []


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


def test_the_setter_never_moves_the_clients_updated_at(japp):
    """Task 18b3aaaf: the client row/item is not written; the audit entry's
    time is its own clock read."""
    s = japp.storage
    slug, a, _b = _world(japp)
    with japp.app_context():
        before = s.get_client(a)
        s.set_client_portal_settings(slug, a, {"show_hours": True}, actor_sub=SUB)
        assert s.get_client(a).updated_at == before.updated_at
        (entry,) = _audit(s, slug, a)
        assert entry.at is not None


def _ddb_only(s):
    if not hasattr(s, "table"):
        pytest.skip("DynamoDB attachment item")
    from app.storage import keys as K
    return K


def test_dynamodb_attachment_item_shape(japp):
    """DynamoDB: a new attachment is written with ``portal_settings: {}``; each
    setter write bumps ``portal_seq``; hidden is written as ``{}``, never REMOVEd."""
    s = japp.storage
    K = _ddb_only(s)
    slug, a, _b = _world(japp)

    def raw():
        return s.table.get_item(Key={"PK": K.pk(slug), "SK": K.project_client_sk(a)},
                                ConsistentRead=True)["Item"]

    with japp.app_context():
        assert raw()["portal_settings"] == {} and "portal_seq" not in raw()
        s.set_client_portal_settings(slug, a, {"show_hours": True}, actor_sub=SUB)
        assert raw()["portal_settings"] == {"show_hours": True, "show_amounts": False} \
            or raw()["portal_settings"] == {"show_hours": True}
        assert int(raw()["portal_seq"]) == 1
        s.set_client_portal_settings(slug, a, None, actor_sub=SUB)
        assert raw()["portal_settings"] == {} and int(raw()["portal_seq"]) == 2


def test_dynamodb_legacy_attachment_inherits_then_writes_explicitly(japp):
    """DynamoDB: a PCLIENT# item with no ``portal_settings`` attribute (pre
    change) inherits the client item's legacy value; the setter then writes the
    attachment explicitly, with the audit ``before`` = the inherited value, and
    the client item is not touched."""
    s = japp.storage
    K = _ddb_only(s)
    slug, a, _b = _world(japp)
    att_key = {"PK": K.pk(slug), "SK": K.project_client_sk(a)}
    cl_key = {"PK": K.client_pk(a), "SK": K.client_sk()}
    with japp.app_context():
        other = _second_project(s, a)  # a NEW attachment: never inherits
        s.table.update_item(Key=cl_key, UpdateExpression="SET portal_settings = :v",
                            ExpressionAttributeValues={":v": {"show_hours": True}})
        s.table.update_item(Key=att_key, UpdateExpression="REMOVE portal_settings")
        client_item = s.table.get_item(Key=cl_key, ConsistentRead=True)["Item"]

        assert _ps(s, slug, a) == {"show_hours": True}            # inherited
        assert _ps(s, other, a) is None                            # explicit {}
        assert {c.public_id: c for c in s.list_project_clients(slug)}[
            a].portal_settings == {"show_hours": True}
        assert s.get_client(a).portal_settings is None
        # Re-attach keeps (still inherits).
        s.attach_client(slug, a)
        assert _ps(s, slug, a) == {"show_hours": True}
        # A same-value write is a no-op: nothing written, attribute still absent.
        s.set_client_portal_settings(slug, a, {"show_hours": True}, actor_sub=SUB)
        assert "portal_settings" not in s.table.get_item(
            Key=att_key, ConsistentRead=True)["Item"]
        assert _audit(s, slug, a) == []
        # A change writes the attachment explicitly; before = the inherited value.
        s.set_client_portal_settings(slug, a, {"show_hours": True, "show_amounts": True},
                                     actor_sub=SUB)
        (e,) = _audit(s, slug, a)
        assert e.before == {"show_amounts": False, "show_hours": True}
        assert e.after == {"show_amounts": True, "show_hours": True}
        item = s.table.get_item(Key=att_key, ConsistentRead=True)["Item"]
        assert item["portal_settings"] == {"show_hours": True, "show_amounts": True}
        assert int(item["portal_seq"]) == 1
        # The client item is untouched (frozen legacy value, same updated_at).
        assert s.table.get_item(Key=cl_key, ConsistentRead=True)["Item"] == client_item
        # Once explicit, hiding is {} and no longer falls back to the client's value.
        s.set_client_portal_settings(slug, a, None, actor_sub=SUB)
        assert _ps(s, slug, a) is None
        assert s.table.get_item(Key=att_key, ConsistentRead=True)["Item"][
            "portal_settings"] == {}


def test_dynamodb_detach_reattach_of_a_legacy_attachment_starts_hidden(japp):
    s = japp.storage
    K = _ddb_only(s)
    slug, a, _b = _world(japp)
    with japp.app_context():
        s.table.update_item(Key={"PK": K.client_pk(a), "SK": K.client_sk()},
                            UpdateExpression="SET portal_settings = :v",
                            ExpressionAttributeValues={":v": {"show_hours": True}})
        s.table.update_item(Key={"PK": K.pk(slug), "SK": K.project_client_sk(a)},
                            UpdateExpression="REMOVE portal_settings")
        assert _ps(s, slug, a) == {"show_hours": True}
        s.detach_client(slug, a)
        s.attach_client(slug, a)
        assert _ps(s, slug, a) is None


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


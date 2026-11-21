"""Cross-backend parity for project membership (ISO-1).

Membership is a DORMANT storage entity — no route wires it up and nothing
enforces authorization from it yet — so these tests drive ``app.storage``
directly (there is no HTTP surface to go through). The ``app`` fixture is
parametrised over both backends, so every assertion below is proven identical on
the Postgres reference adapter AND the DynamoDB adapter (DynamoDB Local), which
is the ISO-1 backend-parity requirement.
"""
from __future__ import annotations


def _norm(m):
    """Comparable view of a MemberDTO, normalising created_at to a naive UTC
    instant. (A freshly-built DTO carries a tz-aware ``utcnow()``; a Postgres
    re-read from a ``TIMESTAMP WITHOUT TIME ZONE`` column is naive — a pre-existing
    codebase quirk, unrelated to membership, so we compare the instant not the
    tzinfo.)"""
    ca = m.created_at.replace(tzinfo=None) if m.created_at else None
    return (m.project_slug, m.principal_sub, m.principal_name, m.role, ca)


def _mk_project(app, slug):
    c = app.test_client()
    assert c.post("/api/v1/projects",
                  json={"slug": slug, "name": slug.title()}).status_code == 201


def test_add_get_and_idempotent_role_update(app, project):
    """add -> get, then a re-add updates role/name in place (idempotent upsert)
    keeping the original created_at — identical on both backends."""
    with app.app_context():
        s = app.storage
        assert s.get_membership("demo", "sub-1") is None

        m = s.add_member("demo", "sub-1", "Alice", "reader")
        assert (m.project_slug, m.principal_sub, m.principal_name, m.role) == \
            ("demo", "sub-1", "Alice", "reader")
        assert m.created_at is not None

        got = s.get_membership("demo", "sub-1")
        assert got is not None
        assert _norm(got) == _norm(m)

        # idempotent re-add: same (project, principal_sub) -> updates role/name,
        # does NOT create a second row, and preserves created_at.
        m2 = s.add_member("demo", "sub-1", "Alice Cooper", "admin")
        assert m2.role == "admin"
        assert m2.principal_name == "Alice Cooper"
        # created_at preserved (same instant; tzinfo normalised, see _norm).
        assert m2.created_at.replace(tzinfo=None) == m.created_at.replace(tzinfo=None)
        assert len(s.list_members("demo")) == 1


def test_list_members_and_remove(app, project):
    with app.app_context():
        s = app.storage
        s.add_member("demo", "sub-b", "Bob", "writer")
        s.add_member("demo", "sub-a", "Ann", "reader")
        s.add_member("demo", "sub-c", None, "admin")

        members = s.list_members("demo")
        assert [m.principal_sub for m in members] == ["sub-a", "sub-b", "sub-c"]
        # principal_name is nullable/informational only.
        assert members[2].principal_name is None
        assert members[0].role == "reader"

        s.remove_member("demo", "sub-b")
        assert s.get_membership("demo", "sub-b") is None
        assert [m.principal_sub for m in s.list_members("demo")] == ["sub-a", "sub-c"]

        # remove is idempotent: removing an absent principal is a no-op.
        s.remove_member("demo", "sub-b")
        assert len(s.list_members("demo")) == 2


def test_list_projects_for_principal_across_projects(app, project):
    """A principal belonging to multiple projects is listed once per project
    (with that project's role), sorted by slug — the GSI6 access pattern, proven
    identical on both backends."""
    _mk_project(app, "alpha")
    _mk_project(app, "beta")
    with app.app_context():
        s = app.storage
        s.add_member("demo", "shared-sub", "Zoe", "reader")
        s.add_member("alpha", "shared-sub", "Zoe", "writer")
        s.add_member("beta", "shared-sub", "Zoe", "admin")
        # a different principal that must NOT appear in shared-sub's listing.
        s.add_member("alpha", "other-sub", "Nate", "reader")

        rows = s.list_projects_for_principal("shared-sub")
        assert [(r.project_slug, r.role) for r in rows] == [
            ("alpha", "writer"), ("beta", "admin"), ("demo", "reader"),
        ]
        assert all(r.principal_sub == "shared-sub" for r in rows)

        # removing one membership drops exactly that project from the listing.
        s.remove_member("alpha", "shared-sub")
        rows = s.list_projects_for_principal("shared-sub")
        assert [r.project_slug for r in rows] == ["beta", "demo"]


def test_members_route_wired_by_iso3(app, project):
    """ISO-3 wires the storage membership methods up as an HTTP surface, so the
    members route now exists (auth off in this suite -> 200 with an empty list
    for a project that has no members yet). The full HTTP behaviour + admin
    gating is covered in ``tests/test_members.py``."""
    c = app.test_client()
    r = c.get("/api/v1/projects/demo/members")
    assert r.status_code == 200, r.get_json()
    assert r.get_json() == []


# --------------------------------------------------------------------------- #
# 2484f2cf: conditional (compare-and-set) membership writes.
#
# The members routes authorize from the membership they READ and then pass it as
# ``expected``; the write must refuse (``MemberChanged`` -> 409) rather than
# overwrite a change that landed in between. Driven at the storage layer so the
# interleaving is deterministic, plus a barrier race for "exactly one winner".
# --------------------------------------------------------------------------- #
import threading  # noqa: E402

import pytest  # noqa: E402

from app.storage import MemberChanged  # noqa: E402


def _state(m):
    return None if m is None else (m.role, m.billing, m.principal_name)


def test_cas_update_refuses_a_concurrent_grant(app, project):
    """The ACCESS-4 race: a manager reads plain staff, a grantor grants billing,
    the manager's write must NOT strip it."""
    with app.app_context():
        s = app.storage
        s.add_member("demo", "sub-r", "Rae", "staff")
        seen = s.get_membership("demo", "sub-r")
        s.add_member("demo", "sub-r", "Rae", "staff", billing=True)  # the grant
        with pytest.raises(MemberChanged):
            s.add_member("demo", "sub-r", "Rae B", "staff", expected=seen)
        assert _state(s.get_membership("demo", "sub-r")) == ("staff", True, "Rae")


@pytest.mark.parametrize("change", [
    ("manager", False, "Rae"),     # promoted
    ("staff", True, "Rae"),        # billing granted
    ("staff", False, "Renamed"),   # renamed
    ("staff", False, None),        # name cleared
])
def test_cas_update_detects_each_field(app, project, change):
    with app.app_context():
        s = app.storage
        s.add_member("demo", "sub-f", "Rae", "staff")
        seen = s.get_membership("demo", "sub-f")
        role, billing, name = change
        s.add_member("demo", "sub-f", name, role, billing=billing)
        with pytest.raises(MemberChanged):
            s.add_member("demo", "sub-f", "X", "staff", expected=seen)
        with pytest.raises(MemberChanged):
            s.remove_member("demo", "sub-f", expected=seen)
        assert _state(s.get_membership("demo", "sub-f")) == change


def test_cas_update_succeeds_when_unchanged_and_keeps_created_at(app, project):
    with app.app_context():
        s = app.storage
        first = s.add_member("demo", "sub-u", None, "staff")
        seen = s.get_membership("demo", "sub-u")
        m = s.add_member("demo", "sub-u", "Named", "staff", expected=seen)
        assert _state(m) == ("staff", False, "Named")
        seen2 = s.get_membership("demo", "sub-u")
        assert _state(seen2) == ("staff", False, "Named")
        assert seen2.created_at.replace(tzinfo=None) == first.created_at.replace(tzinfo=None)
        # and back to a null name, matched from a non-null expectation
        m = s.add_member("demo", "sub-u", None, "staff", expected=seen2)
        assert _state(s.get_membership("demo", "sub-u")) == ("staff", False, None)


def test_cas_insert_refuses_when_created_concurrently(app, project):
    with app.app_context():
        s = app.storage
        assert s.get_membership("demo", "sub-i") is None
        s.add_member("demo", "sub-i", None, "manager")  # lands in between
        with pytest.raises(MemberChanged):
            s.add_member("demo", "sub-i", None, "staff", expected=None)
        assert _state(s.get_membership("demo", "sub-i")) == ("manager", False, None)
        m = s.add_member("demo", "sub-j", "J", "staff", expected=None)
        assert _state(m) == ("staff", False, "J")
        assert _state(s.get_membership("demo", "sub-j")) == ("staff", False, "J")


def test_cas_update_refuses_when_removed_concurrently(app, project):
    with app.app_context():
        s = app.storage
        s.add_member("demo", "sub-d", None, "staff")
        seen = s.get_membership("demo", "sub-d")
        s.remove_member("demo", "sub-d")
        with pytest.raises(MemberChanged):
            s.add_member("demo", "sub-d", None, "staff", expected=seen)
        assert s.get_membership("demo", "sub-d") is None


def test_cas_remove(app, project):
    """Matching -> removed; already gone -> idempotent no-op; expected=None
    (read as absent) -> no write even if one has since appeared."""
    with app.app_context():
        s = app.storage
        s.add_member("demo", "sub-x", None, "staff")
        seen = s.get_membership("demo", "sub-x")
        s.remove_member("demo", "sub-x", expected=seen)
        assert s.get_membership("demo", "sub-x") is None
        s.remove_member("demo", "sub-x", expected=seen)  # already gone: no-op
        s.add_member("demo", "sub-y", None, "manager")
        s.remove_member("demo", "sub-y", expected=None)
        assert _state(s.get_membership("demo", "sub-y")) == ("manager", False, None)


def test_cas_still_404s_a_missing_project(app, project):
    from app.storage import NotFound
    with app.app_context():
        with pytest.raises(NotFound):
            app.storage.add_member("nope", "s", None, "staff", expected=None)
        with pytest.raises(NotFound):
            app.storage.remove_member("nope", "s", expected=None)


@pytest.mark.parametrize("absent", [True, False])
def test_cas_racers_from_one_read_have_exactly_one_winner(app, project, absent):
    """N threads write from the SAME read: exactly one lands, the rest get
    MemberChanged, and the stored row is the winner's. A read-then-write
    implementation lets several (or all) through."""
    n = 8
    with app.app_context():
        if not absent:
            app.storage.add_member("demo", "sub-race", None, "staff")
        seen = app.storage.get_membership("demo", "sub-race")
    start = threading.Barrier(n)
    won, lost, other = [], [], []
    guard = threading.Lock()

    def worker(i):
        with app.app_context():
            start.wait(timeout=10)
            try:
                app.storage.add_member("demo", "sub-race", f"w{i}", "staff",
                                       expected=seen)
                out = won
            except MemberChanged:
                out = lost
            except Exception as exc:  # pragma: no cover - surfaced below
                out = other
                i = repr(exc)
            with guard:
                out.append(i)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    assert other == [], other
    assert len(won) == 1 and len(lost) == n - 1, (won, lost)
    with app.app_context():
        assert app.storage.get_membership("demo", "sub-race").principal_name == f"w{won[0]}"


def test_cas_create_returns_an_aware_created_at(app, project):
    """The create body's created_at is tz-aware on both backends, as the
    unconditional create path always was (data-reviewer P1, 2484f2cf)."""
    with app.app_context():
        m = app.storage.add_member("demo", "sub-tz", None, "staff", expected=None)
        assert m.created_at.tzinfo is not None
    r = app.test_client().post("/api/v1/projects/demo/members",
                               json={"principal_sub": "sub-tz2", "role": "staff"})
    assert r.status_code == 201
    assert r.get_json()["created_at"].endswith("+00:00"), r.get_json()


def test_dynamo_member_write_errors_are_backend_unavailable(app, project, monkeypatch):
    """A non-condition ClientError on any member write is BackendUnavailable
    (-> 503 with the neutral body), never a raw ClientError 500."""
    if app.config.get("STORAGE_BACKEND") != "dynamodb":
        pytest.skip("DynamoDB-only: Postgres errors are covered by its own path")
    from botocore.exceptions import ClientError
    from app.storage import BackendUnavailable

    def boom(**_kw):
        raise ClientError({"Error": {"Code": "ProvisionedThroughputExceededException",
                                     "Message": "secret-ish detail"}}, "Op")

    with app.app_context():
        s = app.storage
        s.add_member("demo", "sub-e", None, "staff")
        seen = s.get_membership("demo", "sub-e")
        for meth in ("put_item", "update_item", "delete_item"):
            monkeypatch.setattr(s.table, meth, boom)
        # f59957e9: a membership upsert is a guarded one-Put transaction now,
        # so the same error is injected on the transaction path too.
        monkeypatch.setitem(vars(s._client), "transact_write_items", boom)
        for call in (lambda: s.add_member("demo", "sub-n", None, "staff"),
                     lambda: s.add_member("demo", "sub-n", None, "staff", expected=None),
                     lambda: s.add_member("demo", "sub-e", "X", "staff", expected=seen),
                     lambda: s.remove_member("demo", "sub-e"),
                     lambda: s.remove_member("demo", "sub-e", expected=seen)):
            with pytest.raises(BackendUnavailable):
                call()
    r = app.test_client().post("/api/v1/projects/demo/members",
                               json={"principal_sub": "sub-h", "role": "staff"})
    assert r.status_code == 503
    assert "secret-ish" not in r.get_data(as_text=True)

"""CLIENT-7: ``scripts/copy_backend.py`` copies clients, their project
attachments, client users (ACCESS-5) and the project / epic / task client
overrides, in both directions, on both backends.

The source is the session backend (``app``) or a fresh DynamoDB table, the
destination the other one, so every run covers a Postgres and a DynamoDB reader
and writer: postgres->dynamodb and dynamodb->postgres under the postgres param,
dynamodb->dynamodb under the dynamodb param. Pins: clients keep their
``public_id``, name, currency and archived_at; the attachment lands before any
override, WITH that project's portal settings (task 18b3aaaf: they live on the
attachment); on DynamoDB it carries the dest project's
public_id, the GSI5 reverse keys and an ``attach_seq`` bump (8f18886d), so a
fenced currency PATCH still works; a re-run is idempotent; a dropped client row
counts in the exit code.
"""
from __future__ import annotations

import importlib.util
import os
import pathlib
import sys
import uuid
from contextlib import nullcontext

import pytest

from app.storage import keys as K

_SPEC = importlib.util.spec_from_file_location(
    "copy_backend",
    pathlib.Path(__file__).resolve().parent.parent / "scripts" / "copy_backend.py",
)
copy_backend = sys.modules.get("copy_backend")
if copy_backend is None:
    copy_backend = importlib.util.module_from_spec(_SPEC)
    sys.modules["copy_backend"] = copy_backend
    _SPEC.loader.exec_module(copy_backend)

SLUG = "demo"
ACTOR = "00000000-0000-4000-8000-0000000000a1"


@pytest.fixture
def fresh_ddb():
    """A DynamoBackend on its own new table (deleted afterwards)."""
    endpoint = os.environ.get("DYNAMODB_ENDPOINT_URL")
    if not endpoint:
        pytest.skip("DynamoDB Local not configured (set DYNAMODB_ENDPOINT_URL).")
    from app.storage.dynamo import DynamoBackend
    from tests.conftest import _create_dynamo_table, _dynamo_clients

    region = os.environ.get("AWS_REGION", "us-east-1")
    name = f"spec-test-cb-{uuid.uuid4().hex[:8]}"
    client, resource = _dynamo_clients(endpoint, region)
    _create_dynamo_table(client, name)
    backend = DynamoBackend(table=name, endpoint_url=endpoint, region=region)
    backend._raw = resource.Table(name)
    yield backend
    client.delete_table(TableName=name)


def _ctx(app, impl):
    return app.app_context() if impl is app.storage and app._backend == "postgres" \
        else nullcontext()


def _seed(st) -> dict:
    """Project ``demo``: A on the project (portal settings set), epic E on B,
    T-1 under E pinned to A, T-2 inheriting; B archived after use and linked to
    one client user; Z attached nowhere."""
    st.create_project({"slug": SLUG, "name": "Demo"})
    a = st.create_client({"name": "A", "currency": "GBP"})
    b = st.create_client({"name": "B", "currency": "EUR"})
    z = st.create_client({"name": "Z", "currency": "USD"})
    st.attach_client(SLUG, a.public_id)
    st.attach_client(SLUG, b.public_id)
    st.set_client_portal_settings(SLUG, a.public_id,
                                  {"show_hours": True, "show_amounts": False},
                                  actor_sub=ACTOR)
    st.update_project(SLUG, {"client_id": a.public_id})
    st.create_epic(SLUG, {"key": "E", "title": "E", "client_id": b.public_id})
    st.create_task(SLUG, {"key": "T-1", "title": "T1", "epic_key": "E",
                          "client_id": a.public_id})
    st.create_task(SLUG, {"key": "T-2", "title": "T2", "epic_key": "E"})
    st.add_client_member(b.public_id, "client-user-1")
    st.archive_client(b.public_id)
    return {"a": a.public_id, "b": b.public_id, "z": z.public_id}


def _client_view(c):
    return (c.public_id, c.name, c.currency, c.portal_settings,
            c.archived_at.isoformat() if c.archived_at else None,
            c.created_at.isoformat())


def _snap(st) -> dict:
    p = st.get_project(SLUG)
    clients = st.list_project_clients(SLUG)
    return {
        "project": p.client_id,
        "clients": sorted(_client_view(c) for c in clients),
        "epics": {e.key: e.client_id for e in st.list_epics(SLUG)},
        "tasks": {t.key: t.client_id for t in st.list_tasks(SLUG, {"offset": 0, "limit": 100})},
        "members": {c.public_id: sorted(m.principal_sub
                                        for m in st.list_client_members(c.public_id))
                    for c in clients},
    }


def _copy(src_impl, dest_impl, src_kind, dest_kind, *, all_clients=False):
    report = copy_backend.Report(dry_run=False)
    copier = copy_backend.Copier(
        copy_backend.Backend(role="source", kind=src_kind, impl=src_impl),
        copy_backend.Backend(role="dest", kind=dest_kind, impl=dest_impl), report)
    if all_clients:
        copier.copy_clients(src_impl.list_clients(include_archived=True))
    copier.copy_project_all(SLUG)
    return report


@pytest.mark.parametrize("direction", ["from_app", "into_app"])
def test_clients_attachments_members_and_overrides_round_trip(app, fresh_ddb, direction):
    app_impl = app.storage
    src, dest = (app_impl, fresh_ddb) if direction == "from_app" else (fresh_ddb, app_impl)
    kind = {id(app_impl): app._backend, id(fresh_ddb): "dynamodb"}
    with _ctx(app, src):
        ids = _seed(src)
        want = _snap(src)
    with _ctx(app, app_impl):
        report = _copy(src, dest, kind[id(src)], kind[id(dest)], all_clients=True)
    failed = {e: s.failed for e, s in report.stats.items() if s.failed}
    assert failed == {}, report.render()
    for entity, n in (("clients", 3), ("client_attachments", 2),
                      ("project_client", 1), ("client_members", 1)):
        assert report.stats[entity].copied == n, (entity, report.render())
    with _ctx(app, dest):
        got = _snap(dest)
        assert got == want
        # Z (attached nowhere) came across under its own id too.
        assert dest.get_client(ids["z"]).name == "Z"
        # The 8f18886d fence works on the dest: a currency PATCH covering A's
        # projects succeeds; one that does not cover them is refused.
        attached = frozenset(dest.list_client_projects(ids["a"]))
        assert {s for s, _ in attached} == {SLUG}
        assert dest.update_client(ids["a"], {"currency": "CHF"},
                                  attached_within=attached).currency == "CHF"
        # Put it back, or the re-run below rightly reports a divergent client.
        dest.update_client(ids["a"], {"currency": "GBP"}, attached_within=attached)
    if dest is fresh_ddb:
        raw = fresh_ddb._raw
        meta = raw.get_item(Key={"PK": K.pk(SLUG), "SK": K.project_sk()})["Item"]
        for cid in (ids["a"], ids["b"]):
            cl = raw.get_item(Key={"PK": K.client_pk(cid), "SK": K.client_sk()})["Item"]
            assert SLUG in cl["attached_slugs"] and int(cl["attach_seq"]) >= 1
            att = raw.get_item(Key={"PK": K.pk(SLUG), "SK": K.project_client_sk(cid)})["Item"]
            assert att["project_public_id"] == meta["public_id"]
            assert att["GSI5PK"] == K.gsi5_client_projects_pk(cid)
            assert "detaching" not in att

    # A re-run is idempotent: nothing new, nothing failed, state unchanged.
    with _ctx(app, app_impl):
        again = _copy(src, dest, kind[id(src)], kind[id(dest)], all_clients=True)
    assert {e: s.failed for e, s in again.stats.items() if s.failed} == {}, again.render()
    for entity in ("clients", "client_attachments", "client_members"):
        assert again.stats[entity].copied == 0, (entity, again.render())
    with _ctx(app, dest):
        assert _snap(dest)["tasks"] == want["tasks"]


def test_a_project_run_copies_only_its_clients(app, fresh_ddb):
    with _ctx(app, app.storage):
        ids = _seed(app.storage)
        report = _copy(app.storage, fresh_ddb, app._backend, "dynamodb")
    assert report.stats["clients"].copied == 2, report.render()
    from app.storage.errors import NotFound
    with pytest.raises(NotFound):
        fresh_ddb.get_client(ids["z"])


def test_a_dropped_client_row_fails_the_run(app, fresh_ddb, monkeypatch):
    """A client that cannot be written is ``failed`` (exit 1), and so is every
    override that names it: never silently copied without its client."""
    with _ctx(app, app.storage):
        ids = _seed(app.storage)
    real = copy_backend._write_client

    def flaky(dest, c):
        if c.public_id == ids["b"]:
            raise RuntimeError("simulated write failure")
        return real(dest, c)

    monkeypatch.setattr(copy_backend, "_write_client", flaky)
    with _ctx(app, app.storage):
        report = _copy(app.storage, fresh_ddb, app._backend, "dynamodb")
    assert report.stats["clients"].failed == 1, report.render()
    assert report.stats["client_attachments"].failed == 1
    assert report.stats["epics"].failed == 1  # E names B
    # B's client user is not linked to a client that never landed: failed.
    assert report.stats["client_members"].failed == 1
    assert fresh_ddb.get_client_member("client-user-1") is None
    assert sum(s.failed for s in report.stats.values()) > 0


def test_dry_run_writes_no_client(app, fresh_ddb):
    with _ctx(app, app.storage):
        _seed(app.storage)
        report = copy_backend.Report(dry_run=True)
        copier = copy_backend.Copier(
            copy_backend.Backend(role="source", kind=app._backend, impl=app.storage),
            copy_backend.Backend(role="dest", kind="dynamodb", impl=fresh_ddb), report)
        copier.copy_project_all(SLUG)
    assert report.stats["clients"].would == 2
    assert report.stats["client_attachments"].would == 2
    assert fresh_ddb.list_clients(include_archived=True) == []


# --------------------------------------------------------------------------- #
# Gate round 1 (reliability-reviewer / data-reviewer on 51449ee)
# --------------------------------------------------------------------------- #
def _failed(report):
    return {e: s.failed for e, s in report.stats.items() if s.failed}


@pytest.mark.parametrize("direction", ["from_app", "into_app"])
def test_a_rerun_fills_unset_overrides_and_refuses_divergent_ones(app, fresh_ddb,
                                                                  direction):
    """A destination copied before CLIENT-7 has the rows but no overrides: a
    re-run sets them (never skips them). One that names a DIFFERENT client, or
    one the source does not have, is a divergence: failed, not overwritten.
    Both destination backends (data-reviewer P3)."""
    app_impl = app.storage
    src, dest = (app_impl, fresh_ddb) if direction == "from_app" else (fresh_ddb, app_impl)
    kind = {id(app_impl): app._backend, id(fresh_ddb): "dynamodb"}

    def copy():
        with _ctx(app, app_impl):
            return _copy(src, dest, kind[id(src)], kind[id(dest)])

    with _ctx(app, src):
        ids = _seed(src)
        want = _snap(src)
    copy()
    with _ctx(app, dest):
        dest.update_task(SLUG, "T-1", {"client_id": None}, None)
        dest.update_epic(SLUG, "E", {"client_id": None})
        dest.update_project(SLUG, {"client_id": None})
    report = copy()
    assert _failed(report) == {}, report.render()
    with _ctx(app, dest):
        got = _snap(dest)
        assert (got["project"], got["epics"], got["tasks"]) == \
            (want["project"], want["epics"], want["tasks"])
        # Divergent: T-1 names B on the dest (A on the source); T-2 has an
        # override only the dest knows (reliability-reviewer P2 on 0ecf062).
        dest.update_task(SLUG, "T-1", {"client_id": ids["b"]}, None)
        dest.update_task(SLUG, "T-2", {"client_id": ids["a"]}, None)
        dest.update_epic(SLUG, "E", {"client_id": ids["a"]})       # B on the source
        dest.update_project(SLUG, {"client_id": ids["b"]})         # A on the source
    report = copy()
    assert _failed(report) == {"tasks": 2, "epics": 1, "project_client": 1}, \
        report.render()
    with _ctx(app, dest):
        assert dest.get_task(SLUG, "T-1").client_id == ids["b"]  # not overwritten
        assert dest.get_task(SLUG, "T-2").client_id == ids["a"]


def test_a_reconcile_write_conflict_is_failed(app, fresh_ddb, monkeypatch):
    """reliability-reviewer P3 on 0ecf062: a concurrent dest edit (412) while
    the reconcile writes is failed, never the idempotent skip."""
    from app.storage.errors import VersionConflict

    with _ctx(app, app.storage):
        _seed(app.storage)
        _copy(app.storage, fresh_ddb, app._backend, "dynamodb")
    fresh_ddb.update_task(SLUG, "T-1", {"client_id": None}, None)

    def raced(*a, **kw):
        raise VersionConflict("simulated")

    monkeypatch.setitem(vars(fresh_ddb), "update_task", raced)
    with _ctx(app, app.storage):
        report = _copy(app.storage, fresh_ddb, app._backend, "dynamodb")
    assert _failed(report) == {"tasks": 1}, report.render()


def test_a_divergent_existing_client_fails_naming_fields_only(app, fresh_ddb):
    with _ctx(app, app.storage):
        ids = _seed(app.storage)
        _copy(app.storage, fresh_ddb, app._backend, "dynamodb")
        app.storage.update_client(ids["a"], {"currency": "JPY"})
        report = _copy(app.storage, fresh_ddb, app._backend, "dynamodb")
    assert report.stats["clients"].failed == 1, report.render()
    text = report.render()
    assert "currency" in text and "JPY" not in text
    assert fresh_ddb.get_client(ids["a"]).currency == "GBP"


def test_an_attach_conflict_is_failed_not_skipped(app, fresh_ddb, monkeypatch):
    from app.storage import clients as CL
    from app.storage.errors import Conflict

    def busy(slug, cid, **kw):
        raise Conflict(CL.CLIENT_DETACH_BUSY)

    with _ctx(app, app.storage):
        _seed(app.storage)
    monkeypatch.setitem(vars(fresh_ddb), "attach_client", busy)
    with _ctx(app, app.storage):
        report = _copy(app.storage, fresh_ddb, app._backend, "dynamodb")
    assert report.stats["client_attachments"].failed == 2, report.render()


def test_all_with_clients_but_no_projects_exits_1_on_a_failed_client(app, fresh_ddb,
                                                                      monkeypatch):
    with _ctx(app, app.storage):
        app.storage.create_client({"name": "Lonely", "currency": "GBP"})
    backends = {"source": copy_backend.Backend(role="source", kind=app._backend,
                                               impl=app.storage),
                "dest": copy_backend.Backend(role="dest", kind="dynamodb", impl=fresh_ddb)}
    monkeypatch.setattr(copy_backend, "build_backend", lambda role, kind: backends[role])

    def boom(dest, c):
        raise RuntimeError("simulated")

    monkeypatch.setattr(copy_backend, "_write_client", boom)
    argv = ["--source", app._backend, "--dest", "dynamodb", "--all"]
    with _ctx(app, app.storage):
        assert copy_backend.main(argv) == 1
    monkeypatch.undo()
    monkeypatch.setattr(copy_backend, "build_backend", lambda role, kind: backends[role])
    with _ctx(app, app.storage):
        assert copy_backend.main(argv) == 0
    assert [c.name for c in fresh_ddb.list_clients()] == ["Lonely"]


def test_a_client_user_linked_to_another_client_on_the_dest_is_failed(app, fresh_ddb):
    """reviewer round 1 (mutant m9): a dropped link counts in the exit code."""
    with _ctx(app, app.storage):
        ids = _seed(app.storage)
    other = fresh_ddb.create_client({"name": "Other", "currency": "GBP"}).public_id
    fresh_ddb.add_client_member(other, "client-user-1")
    with _ctx(app, app.storage):
        report = _copy(app.storage, fresh_ddb, app._backend, "dynamodb")
    assert report.stats["client_members"].failed == 1, report.render()
    assert "linked to another client" in report.render()
    assert fresh_ddb.get_client_member("client-user-1").client_id == other
    assert ids["b"] != other


def test_all_exits_1_when_listing_clients_aborts(app, fresh_ddb, monkeypatch):
    from app.storage.errors import BackendUnavailable

    with _ctx(app, app.storage):
        _seed(app.storage)

    class _Src:
        """The source, except list_clients fails (a backend outage)."""
        def __init__(self, real):
            self._real = real

        def __getattr__(self, name):
            return getattr(self._real, name)

        def list_clients(self, **kw):
            raise BackendUnavailable("simulated")

    backends = {"source": copy_backend.Backend(role="source", kind=app._backend,
                                               impl=_Src(app.storage)),
                "dest": copy_backend.Backend(role="dest", kind="dynamodb", impl=fresh_ddb)}
    monkeypatch.setattr(copy_backend, "build_backend", lambda role, kind: backends[role])
    with _ctx(app, app.storage):
        assert copy_backend.main(["--source", app._backend, "--dest", "dynamodb",
                                  "--all"]) == 1
    # The projects themselves still copied (one bad pass does not abort all).
    assert fresh_ddb.get_project(SLUG).slug == SLUG


def test_a_client_live_on_the_source_but_archived_on_the_dest_is_not_attached(
        app, fresh_ddb):
    """allow_archived only for a SOURCE-archived client (reviewer m14 / m6)."""
    with _ctx(app, app.storage):
        ids = _seed(app.storage)
    # A, live on the source, already on the dest and archived there.
    with _ctx(app, app.storage):
        a = app.storage.get_client(ids["a"])
    copy_backend._write_client(copy_backend.Backend("dest", "dynamodb", fresh_ddb), a)
    fresh_ddb.archive_client(ids["a"])
    with _ctx(app, app.storage):
        report = _copy(app.storage, fresh_ddb, app._backend, "dynamodb")
    assert report.stats["clients"].failed == 1          # differs: archived
    assert report.stats["client_attachments"].failed >= 1
    assert not fresh_ddb.client_attached(SLUG, ids["a"])


def test_a_rerun_clears_a_stale_detaching_mark(app, fresh_ddb):
    """attach_client is always called (reviewer m13): a mark left by a crashed
    detach on a DynamoDB dest is cleared by the next copy."""
    with _ctx(app, app.storage):
        ids = _seed(app.storage)
        _copy(app.storage, fresh_ddb, app._backend, "dynamodb")
    key = {"PK": K.pk(SLUG), "SK": K.project_client_sk(ids["a"])}
    fresh_ddb._raw.update_item(Key=key, UpdateExpression="SET detaching = :t",
                               ExpressionAttributeValues={":t": "stale"})
    with _ctx(app, app.storage):
        report = _copy(app.storage, fresh_ddb, app._backend, "dynamodb")
    assert _failed(report) == {}, report.render()
    assert "detaching" not in fresh_ddb._raw.get_item(Key=key, ConsistentRead=True)["Item"]


@pytest.mark.parametrize("direction", ["from_app", "into_app"])
def test_attachment_portal_settings_fill_hidden_and_refuse_divergent(app, fresh_ddb, direction):
    """Task 18b3aaaf x CLIENT-7: portal settings are copied with the
    ATTACHMENT. A dest attachment reset to hidden is filled again on a re-run
    (counted ``copied``); one sharing something DIFFERENT is ``failed`` and
    left as it is. Both destination backends."""
    app_impl = app.storage
    src, dest = (app_impl, fresh_ddb) if direction == "from_app" else (fresh_ddb, app_impl)
    kind = {id(app_impl): app._backend, id(fresh_ddb): "dynamodb"}

    def copy():
        with _ctx(app, app_impl):
            return _copy(src, dest, kind[id(src)], kind[id(dest)])

    def settings(st, cid):
        return {c.public_id: c.portal_settings for c in st.list_project_clients(SLUG)}[cid]

    with _ctx(app, src):
        ids = _seed(src)
    assert _failed(copy()) == {}
    want = {"show_hours": True, "show_amounts": False}
    with _ctx(app, dest):
        assert settings(dest, ids["a"]) == want
        assert settings(dest, ids["b"]) is None
        dest.set_client_portal_settings(SLUG, ids["a"], None, actor_sub=ACTOR)
    report = copy()
    assert _failed(report) == {}, report.render()
    assert report.stats["client_attachments"].copied == 1, report.render()
    with _ctx(app, dest):
        assert settings(dest, ids["a"]) == want
        dest.set_client_portal_settings(SLUG, ids["a"],
                                        {"show_hours": True, "show_amounts": True},
                                        actor_sub=ACTOR)
    report = copy()
    assert _failed(report) == {"client_attachments": 1}, report.render()
    with _ctx(app, dest):
        assert settings(dest, ids["a"]) == {"show_hours": True, "show_amounts": True}


def _legacy(ddb, cid, client_value):
    """Make ``cid``'s attachment on ``ddb`` a pre-18b3aaaf item: no
    ``portal_settings`` attribute, so it inherits the client item's value."""
    raw = ddb._raw
    raw.update_item(Key={"PK": K.pk(SLUG), "SK": K.project_client_sk(cid)},
                    UpdateExpression="REMOVE portal_settings")
    raw.update_item(Key={"PK": K.client_pk(cid), "SK": K.client_sk()},
                    UpdateExpression="SET portal_settings = :v",
                    ExpressionAttributeValues={":v": client_value})


@pytest.mark.parametrize("direction", ["from_app", "into_app"])
def test_an_explicit_all_false_destination_is_failed_not_overwritten(app, fresh_ddb, direction):
    """Gate round 1 (data-reviewer P1 / reliability P2 / reviewer P2-1): an
    explicit opt-out stored on the dest is a decision, not "nothing stored": the
    copy fails it (same on both backends, every run) and never overwrites it."""
    app_impl = app.storage
    src, dest = (app_impl, fresh_ddb) if direction == "from_app" else (fresh_ddb, app_impl)
    kind = {id(app_impl): app._backend, id(fresh_ddb): "dynamodb"}
    off = {"show_hours": False, "show_amounts": False}
    with _ctx(app, src):
        ids = _seed(src)
    with _ctx(app, app_impl):
        _copy(src, dest, kind[id(src)], kind[id(dest)])
    with _ctx(app, dest):
        dest.set_client_portal_settings(SLUG, ids["a"], off, actor_sub=ACTOR)
    for _ in range(2):
        with _ctx(app, app_impl):
            report = _copy(src, dest, kind[id(src)], kind[id(dest)])
        assert _failed(report) == {"client_attachments": 1}, report.render()
        assert "differ" in report.render()
    with _ctx(app, dest):
        got = {c.public_id: c.portal_settings for c in dest.list_project_clients(SLUG)}
        assert got[ids["a"]] == off


def test_a_legacy_dynamodb_source_attachment_copies_its_inherited_settings(app, fresh_ddb):
    """A source attachment written before 18b3aaaf inherits the client item's
    value; the copy carries that value onto the dest attachment."""
    want = {"show_hours": True, "show_amounts": True}
    ids = _seed(fresh_ddb)
    _legacy(fresh_ddb, ids["a"], want)
    with _ctx(app, app.storage):
        report = _copy(fresh_ddb, app.storage, "dynamodb", app._backend)
        assert _failed(report) == {}, report.render()
        got = {c.public_id: c.portal_settings for c in app.storage.list_project_clients(SLUG)}
    assert got[ids["a"]] == want


def test_a_legacy_dynamodb_destination_inheriting_all_false_is_failed(app, fresh_ddb):
    """The DynamoDB twin of the explicit all-false case: a legacy dest
    attachment inheriting an all-false client value (what ``v24portalpp`` puts
    in the Postgres column) is failed, as Postgres fails it, never filled."""
    with _ctx(app, app.storage):
        ids = _seed(app.storage)
        _copy(app.storage, fresh_ddb, app._backend, "dynamodb")
    _legacy(fresh_ddb, ids["a"], {"show_hours": False, "show_amounts": False})
    with _ctx(app, app.storage):
        report = _copy(app.storage, fresh_ddb, app._backend, "dynamodb")
    assert _failed(report) == {"client_attachments": 1}, report.render()
    raw = fresh_ddb._raw.get_item(Key={"PK": K.pk(SLUG), "SK": K.project_client_sk(ids["a"])})
    assert "portal_settings" not in raw["Item"]

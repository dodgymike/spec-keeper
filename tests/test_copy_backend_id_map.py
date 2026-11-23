"""7fda45b6: ``scripts/copy_backend.py --id-map PATH`` writes a JSON map of
source -> destination ids for projects, epics, tasks and rates.

Human decision 2026-11-21: the copy keeps audit history exactly as recorded
(snapshots name the source's ids) and writes this map so the old ids can be
looked up. It contains every id the run enumerated (None when it did not land)
and never money. Both directions, both backends, as the other copy tests.
"""
from __future__ import annotations

import json
import os
import stat
import uuid
from types import SimpleNamespace

import pytest

from app.storage import keys as K
from app.storage.errors import BackendUnavailable, NotFound
from tests.test_copy_backend_audit_rates_members import SLUG, _seed
from tests.test_copy_backend_clients import _ctx, copy_backend, fresh_ddb  # noqa: F401


def _run(src, dest, src_kind, dest_kind, *, map_ids=True):
    report = copy_backend.Report(dry_run=False)
    copier = copy_backend.Copier(
        copy_backend.Backend(role="source", kind=src_kind, impl=src),
        copy_backend.Backend(role="dest", kind=dest_kind, impl=dest), report,
        map_ids=map_ids)
    copier.copy_project_all(SLUG)
    return report, copier


def _src_ids(st, a):
    return {
        "projects": {st.get_project(SLUG).public_id},
        "epics": {e.public_id for e in st.list_epics(SLUG)},
        "tasks": {t.public_id for t in st.list_tasks(SLUG, {"offset": 0, "limit": 500})},
        "rates": {r.public_id for r in st.list_rates(project=SLUG)
                  + st.list_rates(client_id=a)},
    }


@pytest.mark.parametrize("direction", ["from_app", "into_app"])
def test_id_map_names_every_dest_id_and_no_money(app, fresh_ddb, direction, tmp_path):
    app_impl = app.storage
    src, dest = (app_impl, fresh_ddb) if direction == "from_app" else (fresh_ddb, app_impl)
    kind = {id(app_impl): app._backend, id(fresh_ddb): "dynamodb"}
    with _ctx(app, src):
        ids = _seed(src)
        want = _src_ids(src, ids["a"])
        src_tasks = {t.public_id: t.title
                     for t in src.list_tasks(SLUG, {"offset": 0, "limit": 500})}
        src_epics = {e.public_id: e.key for e in src.list_epics(SLUG)}
    with _ctx(app, app_impl):
        report, copier = _run(src, dest, kind[id(src)], kind[id(dest)])
    assert {e: s.failed for e, s in report.stats.items() if s.failed} == {}, report.render()
    doc = copy_backend.id_map_document(copier, kind[id(src)], kind[id(dest)])
    assert doc["format"] == copy_backend.ID_MAP_FORMAT
    assert (doc["source"], doc["dest"]) == (kind[id(src)], kind[id(dest)])
    for k in copy_backend.ID_MAP_KINDS:
        assert set(doc[k]) == want[k], k  # every source id
        assert all(v is not None for v in doc[k].values()), k
    with _ctx(app, dest):
        assert list(doc["projects"].values()) == [dest.get_project(SLUG).public_id]
        dest_epics = {e.key: e.public_id for e in dest.list_epics(SLUG)}
        assert {s: dest_epics[key] for s, key in src_epics.items()} == doc["epics"]
        dest_tasks = {t.title: t.public_id
                      for t in dest.list_tasks(SLUG, {"offset": 0, "limit": 500})}
        assert {s: dest_tasks[title] for s, title in src_tasks.items()} == doc["tasks"]
        dest_rates = {r.public_id for r in dest.list_rates(project=SLUG)
                      + dest.list_rates(client_id=ids["a"])}
        assert doc["rates"] == {r: r for r in want["rates"]}  # a rate keeps its id
        assert set(doc["rates"].values()) == dest_rates
    path = tmp_path / "map.json"
    copy_backend.write_id_map(str(path), doc)
    assert json.loads(path.read_text()) == doc
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    text = path.read_text()
    for word in ("GBP", "amount", "currency", "Ana", "Sam", "Demo", "T1", "keyless"):
        assert word not in text, word
    # Ids only: every key and value is a uuid, so no amount can hide in one.
    for k in copy_backend.ID_MAP_KINDS:
        for s_id, d_id in doc[k].items():
            assert str(uuid.UUID(s_id)) == s_id and str(uuid.UUID(d_id)) == d_id
    # A re-run maps every keyed entity to the same dest id. A keyless task is
    # re-created by a re-run (not re-run safe), so that run's map names the
    # new copy, which exists on the dest.
    with _ctx(app, app_impl):
        _, again = _run(src, dest, kind[id(src)], kind[id(dest)])
    redo = copy_backend.id_map_document(again, kind[id(src)], kind[id(dest)])
    keyless = next(s for s, title in src_tasks.items() if title == "keyless")
    assert {**redo, "tasks": {**redo["tasks"], keyless: None}} == \
        {**doc, "tasks": {**doc["tasks"], keyless: None}}
    with _ctx(app, dest):
        assert dest.get_task(SLUG, redo["tasks"][keyless]).title == "keyless"


def test_an_entity_that_did_not_land_maps_to_none(app, fresh_ddb, monkeypatch):
    with _ctx(app, app.storage):
        _seed(app.storage)
        t1 = app.storage.get_task(SLUG, "T-1").public_id
        t1_rate = next(r.public_id for r in app.storage.list_rates(project=SLUG)
                       if r.scope_id == t1)
    real = type(fresh_ddb).create_task

    def flaky(slug, data, **kw):
        if data.get("key") == "T-1":
            raise RuntimeError("simulated")
        return real(fresh_ddb, slug, data, **kw)

    # The per-test DynamoDB object only, never the shared app backend.
    monkeypatch.setitem(vars(fresh_ddb), "create_task", flaky)
    with _ctx(app, app.storage):
        report, copier = _run(app.storage, fresh_ddb, app._backend, "dynamodb")
    assert report.stats["tasks"].failed == 1
    doc = copy_backend.id_map_document(copier, app._backend, "dynamodb")
    assert doc["tasks"][t1] is None
    assert doc["rates"][t1_rate] is None
    assert sum(v is None for v in doc["tasks"].values()) == 1
    assert sum(v is None for v in doc["rates"].values()) == 1


def test_a_dry_run_maps_nothing(app, fresh_ddb):
    with _ctx(app, app.storage):
        _seed(app.storage)
        report = copy_backend.Report(dry_run=True)
        copier = copy_backend.Copier(
            copy_backend.Backend(role="source", kind=app._backend, impl=app.storage),
            copy_backend.Backend(role="dest", kind="dynamodb", impl=fresh_ddb), report,
            map_ids=True)
        copier.copy_project_all(SLUG)
    assert copier.id_map == {k: {} for k in copy_backend.ID_MAP_KINDS}


@pytest.mark.parametrize("extra", [["--dry-run"], []])
def test_bad_id_map_arguments_are_refused_before_any_copy(tmp_path, extra):
    base = ["--source", "postgres", "--dest", "dynamodb", "--project", "x"]
    target = str(tmp_path / "m.json") if extra else str(tmp_path)  # dry run / a directory
    with pytest.raises(SystemExit) as exc:
        copy_backend._parse_args(base + extra + ["--id-map", target])
    assert exc.value.code == 2
    with pytest.raises(SystemExit):
        copy_backend._parse_args(base + ["--id-map", str(tmp_path / "no" / "m.json")])
    assert copy_backend._parse_args(base + ["--id-map", str(tmp_path / "m.json")]).id_map


U1, U2 = str(uuid.uuid4()), str(uuid.uuid4())


def _copier():
    return SimpleNamespace(id_map={k: {} for k in copy_backend.ID_MAP_KINDS},
                           id_map_incomplete=[])


@pytest.mark.parametrize("bad", [12000, "GBP 120.00", "r1", U1.upper(), None])
def test_a_non_id_never_reaches_the_file(bad):
    copier = _copier()
    if bad is None:  # a non-id KEY
        copier.id_map["tasks"]["Demo"] = U1
    else:
        copier.id_map["rates"][U1] = bad
    with pytest.raises(TypeError) as exc:
        copy_backend.id_map_document(copier, "postgres", "dynamodb")
    assert "GBP" not in str(exc.value) and "12000" not in str(exc.value)


def test_a_map_that_cannot_be_written_fails_the_run_and_keeps_the_old_file(
        tmp_path, monkeypatch, capsys):
    copier = _copier()
    copier.id_map["tasks"][U1] = U2
    path = tmp_path / "m.json"
    path.write_text("previous run")
    args = SimpleNamespace(id_map=str(path), source="postgres", dest="dynamodb")

    def boom(*a, **kw):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(copy_backend.os, "replace", boom)
    assert copy_backend._emit_id_map(args, copier) == 1
    assert "OSError, ENOSPC" in capsys.readouterr().err
    assert path.read_text() == "previous run"  # untouched
    assert os.listdir(tmp_path) == ["m.json"]  # the temp file is cleaned up
    # A per-project (non-final) write failure only warns.
    assert copy_backend._emit_id_map(args, copier, final=False) == 0
    assert "warning: id map not written" in capsys.readouterr().err
    monkeypatch.undo()
    assert copy_backend._emit_id_map(args, copier, complete=True) == 0
    doc = json.loads(path.read_text())
    assert (doc["tasks"], doc["complete"], doc["incomplete_projects"]) == ({U1: U2}, True, [])
    assert copy_backend._emit_id_map(SimpleNamespace(id_map=None), copier) == 0
    assert copy_backend._emit_id_map(args, None) == 0


def test_an_existing_map_is_refused_unless_overwrite(tmp_path):
    base = ["--source", "postgres", "--dest", "dynamodb", "--project", "x"]
    path = tmp_path / "m.json"
    path.write_text("{}")
    with pytest.raises(SystemExit) as exc:
        copy_backend._parse_args(base + ["--id-map", str(path)])
    assert exc.value.code == 2
    assert copy_backend._parse_args(
        base + ["--id-map", str(path), "--id-map-overwrite"]).id_map_overwrite
    with pytest.raises(SystemExit):
        copy_backend._parse_args(base + ["--id-map-overwrite"])


# --------------------------------------------------------------------------- #
# Gate round 1 (reviewer, data-reviewer, reliability-reviewer)
# --------------------------------------------------------------------------- #
def _main(monkeypatch, src, dest, src_kind, dest_kind, argv):
    backends = {"source": copy_backend.Backend("source", src_kind, src),
                "dest": copy_backend.Backend("dest", dest_kind, dest)}
    monkeypatch.setattr(copy_backend, "build_backend", lambda role, kind: backends[role])
    return copy_backend.main(["--source", src_kind, "--dest", dest_kind] + argv)


def test_main_writes_a_complete_map(app, fresh_ddb, monkeypatch, tmp_path):
    _seed(fresh_ddb)
    path = tmp_path / "m.json"
    with _ctx(app, app.storage):
        rc = _main(monkeypatch, fresh_ddb, app.storage, "dynamodb", app._backend,
                   ["--project", SLUG, "--id-map", str(path)])
        dest_pid = app.storage.get_project(SLUG).public_id
    assert rc == 0
    doc = json.loads(path.read_text())
    assert doc["complete"] is True and doc["incomplete_projects"] == []
    assert doc["projects"] == {fresh_ddb.get_project(SLUG).public_id: dest_pid}
    assert len(doc["tasks"]) == 2 and None not in doc["tasks"].values()
    assert len(doc["rates"]) == 5 and None not in doc["rates"].values()


def test_main_with_no_projects_still_writes_the_map(fresh_ddb, monkeypatch, tmp_path):
    path = tmp_path / "m.json"
    rc = _main(monkeypatch, fresh_ddb, fresh_ddb, "dynamodb", "dynamodb",
               ["--all", "--id-map", str(path)])
    assert rc == 0
    doc = json.loads(path.read_text())
    assert doc["complete"] is True
    assert all(doc[k] == {} for k in copy_backend.ID_MAP_KINDS)


@pytest.mark.parametrize("fault", [RuntimeError, KeyboardInterrupt])
def test_an_interrupted_project_keeps_what_landed(app, fresh_ddb, monkeypatch, tmp_path,
                                                 fault):
    """reliability P2 / reviewer P2: a project that aborts (or a Ctrl-C) after
    its tasks landed still writes the map, marked incomplete: landed ids kept
    (the keyless task's included), every other source id present as null."""
    _seed(fresh_ddb)
    src_pid = fresh_ddb.get_project(SLUG).public_id

    def broken(*a, **kw):
        raise fault("simulated")

    # The per-test SOURCE object only, never the shared app backend.
    monkeypatch.setitem(vars(fresh_ddb), "list_events", broken)
    path = tmp_path / "m.json"
    with _ctx(app, app.storage):
        if fault is KeyboardInterrupt:
            with pytest.raises(KeyboardInterrupt):
                _main(monkeypatch, fresh_ddb, app.storage, "dynamodb", app._backend,
                      ["--project", SLUG, "--id-map", str(path)])
        else:
            assert _main(monkeypatch, fresh_ddb, app.storage, "dynamodb", app._backend,
                         ["--project", SLUG, "--id-map", str(path)]) == 1
        dest_tasks = {t.public_id for t in app.storage.list_tasks(
            SLUG, {"offset": 0, "limit": 500})}
    doc = json.loads(path.read_text())
    assert doc["complete"] is False
    assert doc["incomplete_projects"] == [src_pid]
    assert set(doc["tasks"].values()) == dest_tasks and len(dest_tasks) == 2
    src_rates = {r.public_id for r in fresh_ddb.list_rates(project=SLUG)}
    if fault is KeyboardInterrupt:
        # Ctrl-C makes no source reads on the way out: never reached = absent.
        assert not src_rates & set(doc["rates"])
    else:
        assert src_rates <= set(doc["rates"])  # never reached: present, as null
        assert all(doc["rates"][r] is None for r in src_rates)


def test_a_failed_map_lookup_never_aborts_the_project(app, fresh_ddb, monkeypatch):
    """reliability P2: a transient dest error on the map's own lookup is a
    null + a counted failure, and the rest of the project still copies."""
    with _ctx(app, app.storage):
        _seed(app.storage)
    real = type(fresh_ddb).list_epics
    calls = []

    def flaky(slug, *a, **kw):
        calls.append(slug)
        if len(calls) == 1:
            raise BackendUnavailable("simulated throttle")
        return real(fresh_ddb, slug, *a, **kw)

    monkeypatch.setitem(vars(fresh_ddb), "list_epics", flaky)
    with _ctx(app, app.storage):
        report, copier = _run(app.storage, fresh_ddb, app._backend, "dynamodb")
    assert report.stats["id_map"].failed == 1 and report.aborted == 0
    assert report.stats["tasks"].copied == 2 and report.stats["rates"].copied == 5
    assert list(copier.id_map["epics"].values()) == [None]
    assert "BackendUnavailable" in report.render()


def test_a_task_dropped_mid_run_is_null(app, fresh_ddb, monkeypatch):
    """data-reviewer P2: a task listed but gone on its re-read is in the map,
    as null."""
    _seed(fresh_ddb)
    t1 = fresh_ddb.get_task(SLUG, "T-1").public_id
    real = type(fresh_ddb).get_task

    def gone(slug, ref, *a, **kw):
        if ref == t1:
            raise NotFound("gone")
        return real(fresh_ddb, slug, ref, *a, **kw)

    monkeypatch.setitem(vars(fresh_ddb), "get_task", gone)
    with _ctx(app, app.storage):
        report, copier = _run(fresh_ddb, app.storage, "dynamodb", app._backend)
    assert report.stats["tasks"].failed == 1
    assert copier.id_map["tasks"][t1] is None


def test_a_dead_scope_rate_on_the_dest_maps_to_itself(app, fresh_ddb):
    """data-reviewer P2: one rule, non-null = present on the dest. A rate that
    is on the dest but failed (its scope is dead) maps to its own id."""
    with _ctx(app, app.storage):
        _seed(app.storage)
        _run(app.storage, fresh_ddb, app._backend, "dynamodb")
        src_t1 = app.storage.get_task(SLUG, "T-1").public_id
        rate = next(r for r in app.storage.list_rates(project=SLUG)
                    if r.scope_id == src_t1)
    fresh_ddb._raw.delete_item(Key={"PK": K.pk(SLUG), "SK": next(
        it["SK"] for it in fresh_ddb._raw.scan()["Items"]
        if it.get("type") == "rate" and it["public_id"] == rate.public_id)})
    copy_backend._write_rate(copy_backend.Backend("dest", "dynamodb", fresh_ddb),
                             rate, src_t1, [], slug=SLUG)
    with _ctx(app, app.storage):
        again, copier = _run(app.storage, fresh_ddb, app._backend, "dynamodb")
    assert again.stats["rates"].failed == 1
    assert copier.id_map["rates"][rate.public_id] == rate.public_id


# --------------------------------------------------------------------------- #
# Gate round 2 (reviewer P2, data-reviewer P2)
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("flag", [False, True])
def test_only_an_id_map_run_makes_map_lookups(app, fresh_ddb, monkeypatch, tmp_path, flag):
    """reviewer P2, through main(): without --id-map the copy makes no map
    lookups (so none can fail it); the dest list_epics the map adds is
    counted on the per-test DynamoDB object."""
    with _ctx(app, app.storage):
        _seed(app.storage)
    real = type(fresh_ddb).list_epics
    calls = []

    def counting(slug, *a, **kw):
        calls.append(slug)
        return real(fresh_ddb, slug, *a, **kw)

    monkeypatch.setitem(vars(fresh_ddb), "list_epics", counting)
    extra = ["--id-map", str(tmp_path / "m.json")] if flag else []
    with _ctx(app, app.storage):
        rc = _main(monkeypatch, app.storage, fresh_ddb, app._backend, "dynamodb",
                   ["--project", SLUG] + extra)
    assert rc == 0
    assert len(calls) == (2 if flag else 1)  # the rates step's own read only
    assert (tmp_path / "m.json").exists() is flag


def test_a_failed_clients_landed_rate_maps_to_itself(app, fresh_ddb):
    """data-reviewer P2: a client that differs on the dest fails, but its rate
    an earlier run landed is still on the dest under its id, so it maps."""
    with _ctx(app, app.storage):
        ids = _seed(app.storage)
        _run(app.storage, fresh_ddb, app._backend, "dynamodb")
        crate = app.storage.list_rates(client_id=ids["a"])[0].public_id
    fresh_ddb.update_client(ids["a"], {"name": "Changed on the dest"})
    with _ctx(app, app.storage):
        again, copier = _run(app.storage, fresh_ddb, app._backend, "dynamodb")
    assert again.stats["clients"].failed == 1, again.render()
    assert copier.id_map["rates"][crate] == crate
    assert "id_map" not in again.stats

"""Per-user project folders: ``GET/PUT /api/v1/me/project-folders``.

Runs on BOTH backends (the session ``app`` fixture is parametrised over
``TEST_BACKENDS``; the auth-on apps below are self-built per backend, mirroring
``test_isolation.py``). Covers: empty layout, create/replace round-trip, 412/428,
a concurrent PUT race with exactly one winner (v0 create AND vN replace), every
validation rule, read-time visibility filtering (deleted project, unseen project,
membership removal, ISO flag flip), identity isolation between two users, and
auth off vs auth on.
"""
from __future__ import annotations

import json
import threading
import uuid

import pytest

from tests.test_isolation import (  # noqa: F401  (fixtures re-exported)
    GROUP_ADMIN,
    GROUP_READ,
    GROUP_WRITE,
    _auth,
    _build_app,
    _mint,
    _patch_jwks,
    backend,
    jwks,
    rsa_key,
)

URL = "/api/v1/me/project-folders"


def _put(client, folders, version, headers=None):
    h = dict(headers or {})
    if version is not None:
        h["If-Match"] = f'"v{version}"'
    return client.put(URL, json={"folders": folders}, headers=h)


def _mk(client, slug, headers=None):
    r = client.post("/api/v1/projects", json={"slug": slug, "name": slug},
                    headers=headers or {})
    assert r.status_code == 201, r.get_json()


# =========================================================================== #
# Auth OFF (local default): one fixed principal, both backends.
# =========================================================================== #
def test_empty_layout(client):
    r = client.get(URL)
    assert r.status_code == 200
    assert r.get_json() == {"folders": [], "version": 0}
    assert r.headers["ETag"] == '"v0"'
    assert "no-store" in r.headers["Cache-Control"]


def test_create_replace_round_trip(client):
    _mk(client, "a")
    _mk(client, "b")
    _mk(client, "c")
    fid = str(uuid.uuid4())
    r = _put(client, [
        {"id": fid.upper(), "name": "  Work  ", "position": 7, "projects": ["b", "a"]},
        {"name": "Play", "projects": []},
    ], 0)
    assert r.status_code == 200, r.get_json()
    assert r.headers["ETag"] == '"v1"'
    body = r.get_json()
    assert body["version"] == 1
    work, play = body["folders"]
    assert work == {"id": fid, "name": "Work", "position": 0, "projects": ["b", "a"]}
    assert play["name"] == "Play" and play["position"] == 1 and play["projects"] == []
    uuid.UUID(play["id"])  # server-assigned

    g = client.get(URL)
    assert g.get_json() == body and g.headers["ETag"] == '"v1"'

    # Replace whole: Play's id survives when sent back; Work is gone.
    r2 = _put(client, [{"id": play["id"], "name": "Play", "projects": ["c"]}], 1)
    assert r2.status_code == 200, r2.get_json()
    assert r2.get_json() == {
        "folders": [{"id": play["id"], "name": "Play", "position": 0, "projects": ["c"]}],
        "version": 2,
    }
    # A GET body can be PUT back verbatim (position included).
    r3 = client.put(URL, json={"folders": r2.get_json()["folders"]},
                    headers={"If-Match": '"v2"'})
    assert r3.status_code == 200 and r3.get_json()["version"] == 3
    # Empty layout is a valid replace too.
    r4 = _put(client, [], 3)
    assert r4.status_code == 200 and r4.get_json() == {"folders": [], "version": 4}


def test_if_match_required_428_and_stale_412(client):
    r = _put(client, [], None)
    assert r.status_code == 428
    assert client.get(URL).get_json()["version"] == 0  # nothing written

    assert _put(client, [], 1).status_code == 412      # no layout yet: v1 is stale
    assert _put(client, [], 0).status_code == 200
    assert _put(client, [], 0).status_code == 412      # v0 again: already created
    assert _put(client, [], 5).status_code == 412
    for bad in ("*", '"vabc"', 'w/"v1"', 'W/W/"v1"', '"v-1"', '"v99999999999999999999"',
                '"v\xb2"', '"v\xb9"', '"v' + "1" * 5000 + '"'):
        r = client.put(URL, json={"folders": []}, headers={"If-Match": bad})
        assert r.status_code == 412, (bad, r.get_json())
    assert _put(client, [], 1).status_code == 200
    assert client.get(URL).get_json()["version"] == 2


def test_weak_etag_accepted_and_stale_weak_412(client):
    """Cloudflare weakens ETag "v<n>" to W/"v<n>"; the client echoes it back."""
    def put(v):
        return client.put(URL, json={"folders": []}, headers={"If-Match": f'W/"v{v}"'})
    assert put(0).status_code == 200
    v = client.get(URL).get_json()["version"]
    assert put(v).status_code == 200
    assert put(v).status_code == 412  # stale weak tag still conflicts
    assert put(0).status_code == 412


@pytest.mark.parametrize("start_version", [0, 1])
def test_concurrent_put_exactly_one_wins(app, client, start_version):
    """N racers PUT on the SAME version: exactly one 200, the rest 412, and the
    stored layout is the winner's. Covers the v0 create race and the vN replace."""
    _mk(client, "a")
    if start_version:
        assert _put(client, [], 0).status_code == 200
    n = 8
    barrier = threading.Barrier(n)
    results: list[tuple[int, str]] = []
    lock = threading.Lock()

    def worker(i):
        c = app.test_client()
        barrier.wait()
        r = _put(c, [{"name": f"racer-{i}", "projects": ["a"]}], start_version)
        with lock:
            results.append((r.status_code, f"racer-{i}"))

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    codes = sorted(c for c, _ in results)
    assert codes.count(200) == 1, codes
    assert codes.count(412) == n - 1, codes
    winner = next(name for c, name in results if c == 200)
    doc = client.get(URL).get_json()
    assert doc["version"] == start_version + 1
    assert [f["name"] for f in doc["folders"]] == [winner]


def _folder(name="F", projects=None, **kw):
    return {"name": name, "projects": projects or [], **kw}


@pytest.mark.parametrize("folders", [
    [_folder(f"f{i}") for i in range(101)],                    # > 100 folders
    [_folder("")],                                              # empty name
    [_folder("   ")],                                           # blank after trim
    [_folder("x" * 65)],                                        # 65 chars
    [_folder("bad\x00name")],                                   # control char
    [_folder("tab\tname")],                                     # control char
    [_folder("a\ud800b")],                                      # lone surrogate
    [_folder("\u202eevil")],                                    # bidi override
    [_folder("\u2066x\u2069")],                                 # bidi isolate
    [_folder("\u200b")],                                        # zero-width space
    [_folder("x\ufeff")],                                       # BOM / ZWNBSP
    [_folder("\ue000")],                                        # private use
    [_folder("\u2060")],                                        # word joiner (Cf)
    [_folder("a\u00adb")],                                      # soft hyphen (Cf)
    [_folder("\u180e")],                                        # Mongolian VS (Cf)
    [_folder("a\u2028b")],                                      # line separator
    [_folder("Caf\u00e9"), _folder("Cafe\u0301")],              # dup after NFC
    [_folder("Work"), _folder("work")],                         # dup, case-insens.
    [_folder("Work"), _folder(" WORK ")],                       # dup after trim
    [_folder(projects=["Not A Slug"])],                         # slug shape
    [_folder(projects=["ok", 7])],                              # non-string slug
    [_folder(projects=["-lead"])],                              # slug shape
    [_folder(projects=["x" * 65])],                             # slug too long
    [_folder(projects=["a/b"])],                                # slug shape
    [_folder("A", ["a"]), _folder("B", ["a"])],                 # in two folders
    [_folder(projects=["a", "a"])],                             # dup in one
    [_folder(f"f{i}", [f"s{i}-{j}" for j in range(201)]) for i in range(10)],  # >2000
    [_folder(projects=[f"s{j}" for j in range(2001)])],         # >2000 in one
    [_folder(id="not-a-uuid")],                                 # bad id
    [_folder("A", id="6f1c1c1e-0000-4000-8000-000000000001"),
     _folder("B", id="6F1C1C1E-0000-4000-8000-000000000001")],  # dup id
    [_folder(extra=1)],                                         # unknown field
    [{"projects": []}],                                         # name missing
    [_folder(projects="a")],                                    # not a list
])
def test_validation_422(client, folders):
    r = _put(client, folders, 0)
    assert r.status_code == 422, r.get_json()
    assert client.get(URL).get_json()["version"] == 0


def test_emoji_zwj_name_accepted(client):
    """ZWJ (U+200D, category Cf) is needed by emoji sequences: not rejected."""
    name = "\U0001F468\u200d\U0001F4BB work"
    r = _put(client, [_folder(name)], 0)
    assert r.status_code == 200, r.get_json()
    assert client.get(URL).get_json()["folders"][0]["name"] == name


def test_subdivision_flag_name_accepted(client):
    """Tag characters (Cf) are allowed: subdivision flags need them."""
    name = "\U0001F3F4\U000E0067\U000E0062\U000E0065\U000E006E\U000E0067\U000E007F UK"
    r = _put(client, [_folder(name)], 0)
    assert r.status_code == 200, r.get_json()
    assert r.get_json()["folders"][0]["name"] == name


def test_name_returned_exactly_as_sent_after_trim(client):
    """The stored name is only trimmed — never case-folded or NFC-rewritten — so
    the dashboard can match its unsaved folders to the server-assigned ids."""
    names = ["Cafe\u0301", "MiXeD Case", "Stra\u00dfe"]
    r = _put(client, [_folder(f"  {n}\t") for n in names], 0)
    assert r.status_code == 200, r.get_json()
    assert [f["name"] for f in r.get_json()["folders"]] == names
    assert [f["name"] for f in client.get(URL).get_json()["folders"]] == names


@pytest.mark.parametrize("folders, expected", [
    ([_folder("")], "Folder name must be 1-64 characters after trimming."),
    ([_folder("Work"), _folder("WORK")], "Folder names must be unique (case-insensitive)."),
    ([_folder(projects=["Bad Slug"])], "'Bad Slug' is not a valid project slug."),
    ([_folder(f"f{i}") for i in range(101)], "At most 100 folders."),
    ([_folder("A", ["a"]), _folder("B", ["a"])],
     "Project 'a' appears more than once; a project may be in at most one folder."),
])
def test_422_carries_human_message(client, folders, expected):
    r = _put(client, folders, 0)
    assert r.status_code == 422
    body = r.get_json()
    assert body["message"] == expected
    assert body["code"] == 422 and "errors" in body


def test_412_and_428_carry_message(client):
    for r in (_put(client, [], None), _put(client, [], 3)):
        assert r.status_code in (412, 428)
        assert isinstance(r.get_json()["message"], str) and r.get_json()["message"]


def test_oversized_body_rejected_fast_and_small(client):
    """Pre-auth DoS guard: a ~4 MiB body is capped on the RAW counts before any
    element is parsed -> a quick 422 with a tiny error body, not seconds of CPU
    and a tens-of-MB error envelope."""
    import time
    for folders in (
        [{"name": ""}] * 250_000,
        [{"name": "F", "projects": ["-"] * 700_000}],
        [{"name": f"f{i}", "projects": ["-"] * 14_000} for i in range(50)],
    ):
        t0 = time.monotonic()
        r = _put(client, folders, 0)
        elapsed = time.monotonic() - t0
        assert r.status_code == 422
        assert len(r.data) < 1024, len(r.data)
        assert elapsed < 2.0, elapsed


def test_long_invalid_slugs_do_not_amplify_422(client):
    """Pre-auth: 2000 x 1500-char invalid slugs (~3 MB, under the body limit) and
    a body of thousands of unknown keys must come back as a SMALL 422."""
    for folders in (
        [{"name": "F", "projects": ["-" + "x" * 1499] * 2000}],
        [{"name": f"f{i}", "projects": ["-" + "x" * 1499] * 20} for i in range(100)],
        [{"name": "F", **{f"k{i:06d}": 1 for i in range(150_000)}}],
    ):
        r = _put(client, folders, 0)
        assert r.status_code == 422
        assert len(r.data) < 20_000, len(r.data)
        assert r.get_json()["message"]


def test_id_kept_on_rename(client):
    fid = str(uuid.uuid4())
    assert _put(client, [_folder("Old", id=fid)], 0).status_code == 200
    r = _put(client, [_folder("New", id=fid)], 1)
    assert r.get_json()["folders"][0] == {
        "id": fid, "name": "New", "position": 0, "projects": []}


def test_storage_round_trips_max_size_document(app):
    """The real worst case at every cap goes through BOTH adapters' storage
    (bypassing the visibility filter, which would otherwise drop nonexistent
    slugs): 100 x 64 astral-plane names + 2000 x 64-char slugs, ~217 KB."""
    folders = [
        {"id": str(uuid.uuid4()), "name": "\U0001F600" * 64, "position": i,
         "projects": [f"p{i:02d}-{j:02d}".ljust(64, "x") for j in range(20)]}
        for i in range(100)
    ]
    size = len(json.dumps(folders, separators=(",", ":")).encode())
    assert 200_000 < size < 300_000, size
    with app.app_context():
        st = app.storage
        doc = st.put_project_folders("max-size-sub", folders, expected_version=0)
        assert doc.version == 1
        back = st.get_project_folders("max-size-sub")
        assert back.version == 1 and back.folders == folders


def test_validation_body_shape_422(client):
    for body in ({}, {"folders": None}, {"folders": "x"}, []):
        r = client.put(URL, json=body, headers={"If-Match": '"v0"'})
        assert r.status_code == 422, (body, r.get_json())


def test_caps_accepted_over_http(client):
    """Exactly at every cap over HTTP: 100 folders x 64-char names, 2000 x
    64-char slugs is accepted (not 422). The slugs name no real project, so they
    are dropped on write; the stored worst case is exercised at the storage layer
    by ``test_storage_round_trips_max_size_document``."""
    folders = [
        {"name": f"{i:02d}" + "é" * 62,
         "projects": [f"p{i:02d}-{j:02d}".ljust(64, "x") for j in range(20)]}
        for i in range(100)
    ]
    r = _put(client, folders, 0)
    assert r.status_code == 200, r.get_json()
    # No such projects exist -> all slugs dropped on write; the folders remain.
    assert len(r.get_json()["folders"]) == 100


def test_unseen_and_missing_slugs_dropped_on_write(client):
    _mk(client, "a")
    r = _put(client, [_folder("F", ["ghost", "a", "also-missing"])], 0)
    assert r.status_code == 200
    assert r.get_json()["folders"][0]["projects"] == ["a"]
    assert client.get(URL).get_json()["folders"][0]["projects"] == ["a"]


def test_deleted_project_filtered_on_read(client):
    _mk(client, "a")
    _mk(client, "b")
    assert _put(client, [_folder("F", ["a", "b"])], 0).status_code == 200
    assert client.delete("/api/v1/projects/a").status_code == 204
    doc = client.get(URL).get_json()
    assert doc["folders"][0]["projects"] == ["b"]
    assert doc["version"] == 1  # a read never writes


def test_no_project_event_emitted(client):
    _mk(client, "a")
    before = client.get("/api/v1/projects/a/events").get_json()
    assert _put(client, [_folder("F", ["a"])], 0).status_code == 200
    after = client.get("/api/v1/projects/a/events").get_json()
    assert after == before


def test_route_in_openapi(client):
    spec = client.get("/openapi.json").get_json()
    ops = spec["paths"]["/api/v1/me/project-folders"]
    assert {"get", "put"} <= set(ops)
    assert {"412", "428", "422"} <= set(ops["put"]["responses"])


# =========================================================================== #
# Auth ON (Cognito JWT): identity isolation + visibility, both backends.
# =========================================================================== #
@pytest.fixture
def off(backend):
    app = _build_app(backend, enforced=False)
    yield app
    app._teardown()


@pytest.fixture
def on(backend):
    app = _build_app(backend, enforced=True)
    yield app
    app._teardown()


def test_auth_on_requires_token(off):
    c = off.test_client()
    assert c.get(URL).status_code == 401
    assert c.put(URL, json={"folders": []}, headers={"If-Match": '"v0"'}).status_code == 401


def test_identity_isolation(off, rsa_key):
    """A and B each see and write ONLY their own layout; nothing in a request
    can name another principal."""
    c = off.test_client()
    admin = _mint(rsa_key, sub="admin-sub", groups=[GROUP_ADMIN])
    _mk(c, "shared", _auth(admin))
    a = _auth(_mint(rsa_key, sub="user-a", groups=[GROUP_WRITE]))
    b = _auth(_mint(rsa_key, sub="user-b", groups=[GROUP_WRITE]))

    assert _put(c, [_folder("A-only", ["shared"])], 0, a).status_code == 200
    assert c.get(URL, headers=b).get_json() == {"folders": [], "version": 0}
    # B's v0 create is independent of A's v1 (separate documents).
    assert _put(c, [_folder("B-only")], 0, b).status_code == 200
    assert [f["name"] for f in c.get(URL, headers=a).get_json()["folders"]] == ["A-only"]
    assert [f["name"] for f in c.get(URL, headers=b).get_json()["folders"]] == ["B-only"]
    # A body/query cannot redirect the write to another principal.
    r = c.put(URL + "?principal_sub=user-b",
              json={"folders": [], "principal_sub": "user-b"},
              headers={**a, "If-Match": '"v1"'})
    assert r.status_code == 422  # unknown field rejected outright
    assert [f["name"] for f in c.get(URL, headers=b).get_json()["folders"]] == ["B-only"]
    # Not even a global admin can read another user's layout: it gets its own.
    assert c.get(URL, headers=_auth(admin)).get_json()["version"] == 0


@pytest.mark.parametrize("group", [GROUP_READ, GROUP_WRITE, GROUP_ADMIN])
def test_every_role_manages_own_layout(off, rsa_key, group):
    c = off.test_client()
    h = _auth(_mint(rsa_key, sub=f"u-{group}", groups=[group]))
    r = _put(c, [_folder("Mine")], 0, h)
    assert r.status_code == 200, r.get_json()
    assert c.get(URL, headers=h).get_json()["version"] == 1


def test_no_groups_forbidden(off, rsa_key):
    c = off.test_client()
    h = _auth(_mint(rsa_key, sub="nogroups", groups=[]))
    assert c.get(URL, headers=h).status_code == 403
    assert _put(c, [], 0, h).status_code == 403


def test_iso_on_unseen_project_dropped_like_missing(on, rsa_key):
    """ISO enforced: a project the caller is not a member of behaves EXACTLY like
    a project that does not exist (both dropped) -> no existence oracle."""
    c = on.test_client()
    admin = _mint(rsa_key, sub="admin-sub", groups=[GROUP_ADMIN])
    _mk(c, "mine", _auth(admin))
    _mk(c, "secret", _auth(admin))
    assert c.post("/api/v1/projects/mine/members",
                  json={"principal_sub": "user-a", "role": "reader"},
                  headers=_auth(admin)).status_code == 201
    a = _auth(_mint(rsa_key, sub="user-a", groups=[GROUP_READ]))

    r1 = _put(c, [_folder("F", ["mine", "secret"])], 0, a)
    r2 = _put(c, [_folder("F", ["mine", "nonexistent"])], 1, a)
    assert r1.status_code == r2.status_code == 200
    f1, f2 = r1.get_json()["folders"][0], r2.get_json()["folders"][0]
    assert f1["projects"] == f2["projects"] == ["mine"]


def test_iso_on_membership_removal_hides_on_read(on, rsa_key):
    c = on.test_client()
    admin = _auth(_mint(rsa_key, sub="admin-sub", groups=[GROUP_ADMIN]))
    _mk(c, "p1", admin)
    _mk(c, "p2", admin)
    for slug in ("p1", "p2"):
        assert c.post(f"/api/v1/projects/{slug}/members",
                      json={"principal_sub": "user-a", "role": "writer"},
                      headers=admin).status_code == 201
    a = _auth(_mint(rsa_key, sub="user-a", groups=[GROUP_WRITE]))
    assert _put(c, [_folder("F", ["p1", "p2"])], 0, a).status_code == 200

    assert c.delete("/api/v1/projects/p2/members/user-a",
                    headers=admin).status_code == 204
    doc = c.get(URL, headers=a).get_json()
    assert doc["folders"][0]["projects"] == ["p1"]
    # Re-granting restores it (the stored layout was never rewritten by a read).
    assert c.post("/api/v1/projects/p2/members",
                  json={"principal_sub": "user-a", "role": "writer"},
                  headers=admin).status_code == 201
    assert c.get(URL, headers=a).get_json()["folders"][0]["projects"] == ["p1", "p2"]
    # A global admin sees everything it filed, regardless of membership.
    assert _put(c, [_folder("All", ["p1", "p2"])], 0, admin).status_code == 200
    assert c.get(URL, headers=admin).get_json()["folders"][0]["projects"] == ["p1", "p2"]


def test_iso_flag_flip_filters_at_read_time(off, rsa_key):
    """Layout saved with ISO OFF (everything visible); flipping ISO ON hides the
    non-member project on the very next read; flipping back shows it again."""
    c = off.test_client()
    admin = _auth(_mint(rsa_key, sub="admin-sub", groups=[GROUP_ADMIN]))
    _mk(c, "member-of", admin)
    _mk(c, "not-member", admin)
    assert c.post("/api/v1/projects/member-of/members",
                  json={"principal_sub": "user-a", "role": "reader"},
                  headers=admin).status_code == 201
    a = _auth(_mint(rsa_key, sub="user-a", groups=[GROUP_READ]))
    assert _put(c, [_folder("F", ["member-of", "not-member"])], 0, a).status_code == 200

    off.config["PROJECT_ISOLATION_ENFORCED"] = True
    try:
        assert c.get(URL, headers=a).get_json()["folders"][0]["projects"] == ["member-of"]
    finally:
        off.config["PROJECT_ISOLATION_ENFORCED"] = False
    assert c.get(URL, headers=a).get_json()["folders"][0]["projects"] == [
        "member-of", "not-member"]


def test_iso_on_put_while_revoked_preserves_hidden_slug(on, rsa_key):
    """The UI can only PUT back the filtered layout it was shown. A save while a
    membership is revoked must NOT permanently unfile that project: the stored
    slug is kept in its folder (by id), never returned while hidden, and back on
    re-grant. A hidden slug whose folder was deleted, or whose project was
    deleted, is dropped."""
    c = on.test_client()
    admin = _auth(_mint(rsa_key, sub="admin-sub", groups=[GROUP_ADMIN]))
    for slug in ("p1", "p2", "p3"):
        _mk(c, slug, admin)
        assert c.post(f"/api/v1/projects/{slug}/members",
                      json={"principal_sub": "user-a", "role": "writer"},
                      headers=admin).status_code == 201
    a = _auth(_mint(rsa_key, sub="user-a", groups=[GROUP_WRITE]))
    r = _put(c, [_folder("Keep", ["p1", "p2"]), _folder("Gone", ["p3"])], 0, a)
    keep_id = r.get_json()["folders"][0]["id"]

    for slug in ("p2", "p3"):
        assert c.delete(f"/api/v1/projects/{slug}/members/user-a",
                        headers=admin).status_code == 204
    shown = c.get(URL, headers=a).get_json()
    assert [f["projects"] for f in shown["folders"]] == [["p1"], []]
    # Save what was shown, minus the "Gone" folder, plus a rename.
    r = _put(c, [{**shown["folders"][0], "name": "Kept"}], 1, a)
    assert r.status_code == 200
    assert r.get_json()["folders"] == [
        {"id": keep_id, "name": "Kept", "position": 0, "projects": ["p1"]}]

    for slug in ("p2", "p3"):
        assert c.post(f"/api/v1/projects/{slug}/members",
                      json={"principal_sub": "user-a", "role": "writer"},
                      headers=admin).status_code == 201
    doc = c.get(URL, headers=a).get_json()
    # p2 came back in its folder; p3's folder was deleted, so p3 is unfiled.
    assert doc["folders"] == [
        {"id": keep_id, "name": "Kept", "position": 0, "projects": ["p1", "p2"]}]


def test_iso_on_hidden_deleted_project_not_preserved(on, rsa_key):
    c = on.test_client()
    admin = _auth(_mint(rsa_key, sub="admin-sub", groups=[GROUP_ADMIN]))
    for slug in ("p1", "p2"):
        _mk(c, slug, admin)
        assert c.post(f"/api/v1/projects/{slug}/members",
                      json={"principal_sub": "user-a", "role": "writer"},
                      headers=admin).status_code == 201
    a = _auth(_mint(rsa_key, sub="user-a", groups=[GROUP_WRITE]))
    fid = _put(c, [_folder("F", ["p1", "p2"])], 0, a).get_json()["folders"][0]["id"]
    assert c.delete("/api/v1/projects/p2/members/user-a", headers=admin).status_code == 204
    assert c.delete("/api/v1/projects/p2", headers=admin).status_code == 204
    assert _put(c, [_folder("F", ["p1"], id=fid)], 1, a).status_code == 200
    # Re-create p2 and re-grant: the old filing must NOT resurrect.
    _mk(c, "p2", admin)
    assert c.post("/api/v1/projects/p2/members",
                  json={"principal_sub": "user-a", "role": "writer"},
                  headers=admin).status_code == 201  # membership died with p2
    assert c.get(URL, headers=a).get_json()["folders"][0]["projects"] == ["p1"]


def test_auth_on_token_without_sub_is_401(off, rsa_key):
    """Fail closed: a verified token with no ``sub`` never falls back to the
    shared ``local`` principal."""
    import time as _t

    import jwt as _jwt

    from tests.test_isolation import AUDIENCE, ISSUER, KID
    now = int(_t.time())
    tok = _jwt.encode({
        "iss": ISSUER, "client_id": AUDIENCE, "aud": AUDIENCE,
        "token_use": "access", "iat": now, "nbf": now - 1, "exp": now + 3600,
        "cognito:groups": [GROUP_WRITE],
    }, rsa_key, algorithm="RS256", headers={"kid": KID})
    c = off.test_client()
    r = c.get(URL, headers=_auth(tok))
    assert r.status_code == 401, r.get_json()
    assert _put(c, [], 0, _auth(tok)).status_code == 401


def test_api_keys_mode_shares_local_principal(app):
    """Shared API_KEYS mode has no per-user identity: every key holder is the one
    ``local`` principal (documented: folders are shared, not private, there)."""
    app.config["API_KEYS"] = ["key-one", "key-two"]
    try:
        c = app.test_client()
        assert c.get(URL).status_code == 401
        one = {"Authorization": "Bearer key-one"}
        two = {"Authorization": "Bearer key-two"}
        assert _put(c, [_folder("Shared")], 0, one).status_code == 200
        assert [f["name"] for f in c.get(URL, headers=two).get_json()["folders"]] == ["Shared"]
        with app.app_context():
            assert app.storage.get_project_folders("local").version == 1
    finally:
        app.config["API_KEYS"] = []

"""Cross-backend parity suite (SLS-8).

These tests go through the HTTP API only (``current_app.storage`` under the
hood), so the parametrised ``app`` fixture runs every one against BOTH the
Postgres and DynamoDB adapters. They are the real proof that the two atomic
guarantees + the optimistic-lock contract hold identically on each backend:

* no-collision claim across N threads,
* collision-proof CONTIGUOUS reservation across N threads,
* complete -> done,
* If-Match -> 412,
* expired-lease reclaim.

The pure-ORM versions (driving ``db.session`` directly) live in
``test_claim.py`` / ``test_reservations.py`` / ``test_harden.py`` marked
``postgres_only``; these are their backend-neutral equivalents.
"""
from __future__ import annotations

import threading
import time
from unittest.mock import patch

import pytest

from app.jira_client import JiraClientError
from app.specmd import ParsedSpec, ParsedTask
from app.storage.errors import Conflict

BASE = "/api/v1/projects/demo/tasks"
PROJ = "/api/v1/projects/demo"


def test_create_project_duplicate_slug_conflict(app, project):
    """A duplicate slug returns an identical 409 on BOTH backends (ISO-8).

    Sequential case: the ``demo`` slug already exists, so a second create collides
    and both adapters raise the same Conflict -> 409 with the same message. No
    duplicate/partial project row is left behind."""
    c = app.test_client()
    resp = c.post("/api/v1/projects", json={"slug": "demo", "name": "Other"})
    assert resp.status_code == 409, resp.get_json()
    assert "already exists" in resp.get_json()["message"]

    demos = [p for p in c.get("/api/v1/projects").get_json() if p["slug"] == "demo"]
    assert len(demos) == 1
    assert demos[0]["name"] == "Demo"  # loser did not overwrite the winner


def test_concurrent_duplicate_slug_single_winner(app):
    """N threads racing to create the SAME slug -> exactly one 201, the rest 409,
    NEVER a 500 — identical on both backends (ISO-8).

    This is the real parity proof: concurrency defeats Postgres' racy pre-check
    SELECT so multiple threads reach the UNIQUE(projects.slug) constraint at
    COMMIT. Before ISO-8 the losers surfaced an uncaught IntegrityError -> HTTP
    500 (DynamoDB always returned 409); now Postgres catches it, rolls back, and
    maps it to the same Conflict -> 409."""
    n = 8
    results: list[int] = []
    lock = threading.Lock()

    def worker(idx):
        c = app.test_client()
        r = c.post("/api/v1/projects", json={"slug": "race", "name": f"R{idx}"})
        with lock:
            results.append(r.status_code)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert sorted(results) == [201] + [409] * (n - 1), results
    # Exactly one surviving project row for the contested slug.
    races = [p for p in app.test_client().get("/api/v1/projects").get_json()
             if p["slug"] == "race"]
    assert len(races) == 1


def test_concurrent_duplicate_slug_no_orphan_member(app):
    """The creator-admin path (ISO-4) rolls back cleanly under a racing duplicate:
    the losing creates leave NO orphaned member and NO half-created project, on
    both backends (ISO-8).

    Driven through app.storage with a per-thread ``creator_sub`` so every racer
    also attempts the member write; only the winner's project + its single admin
    member must survive."""
    n = 6
    outcomes: list[str] = []
    lock = threading.Lock()

    def worker(idx):
        with app.app_context():
            try:
                app.storage.create_project(
                    {"slug": "team", "name": f"T{idx}"},
                    creator_sub=f"sub-{idx}", creator_name=f"Owner{idx}")
                with lock:
                    outcomes.append(f"win-{idx}")
            except Conflict:
                with lock:
                    outcomes.append("conflict")

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    wins = [o for o in outcomes if o.startswith("win-")]
    assert len(wins) == 1, outcomes
    assert outcomes.count("conflict") == n - 1, outcomes

    winner_sub = f"sub-{wins[0].split('-')[1]}"
    with app.app_context():
        members = app.storage.list_members("team")
        # Exactly the winner's admin member — no orphans from the rolled-back racers.
        assert [m.principal_sub for m in members] == [winner_sub], \
            [m.principal_sub for m in members]


def test_no_collision_claim_across_threads(app, project):
    """N threads claim from N tasks -> N distinct tasks, zero double-claims,
    zero todo left. The conditional UpdateItem (Dynamo) / SKIP LOCKED (PG) guard
    makes a double-claim impossible on either backend."""
    n = 8
    c0 = app.test_client()
    for i in range(n):
        assert c0.post(BASE, json={"title": f"t{i}", "key": f"C-{i}",
                                   "position": i}).status_code == 201

    claimed: list[str] = []
    lock = threading.Lock()

    def worker(idx):
        c = app.test_client()
        resp = c.post(f"{BASE}/claim-next", json={"agent": f"agent-{idx}"})
        if resp.status_code == 200:
            with lock:
                claimed.append(resp.get_json()["key"])

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert len(claimed) == n
    assert len(set(claimed)) == n  # all distinct — no collisions

    remaining = c0.get(f"{BASE}?status=todo").get_json()
    assert remaining == []


def test_contiguous_reservation_across_threads(app, project):
    """N threads reserving the same namespace get N distinct, CONTIGUOUS values
    (1..N) — the 'two agents both grabbed 024' bug is impossible on either
    backend (atomic ADD / ON CONFLICT + UNIQUE backstop)."""
    n = 20
    values: list[int] = []
    lock = threading.Lock()

    def worker(idx):
        c = app.test_client()
        resp = c.post(f"{PROJ}/reservations",
                      json={"namespace": "migration", "reserved_by": f"a{idx}"})
        assert resp.status_code == 201, resp.get_json()
        with lock:
            values.append(resp.get_json()["value"])

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert len(values) == n
    assert sorted(values) == list(range(1, n + 1))  # distinct & contiguous


def test_namespace_charset_colon_slash_round_trip(app, project):
    """NSCHARSET: ':' and '/' in a reservation namespace round-trip safely
    through BOTH backends' key-building, not just through the charset regex.

    Reserves twice in ``lock:a/b.py``, then once in the prefix-ADJACENT
    ``lock:a`` (a strict string-prefix of the first) -- exercising exactly
    the case a naive prefix-based key scheme would bleed on. Asserts:

    * both namespaces are collision-free and their counters are independent
      (``lock:a`` starts back at 1, it does not "continue" ``lock:a/b.py``'s
      counter);
    * ``GET /reservations?namespace=<ns>`` returns ONLY that namespace's rows
      -- the DynamoDB adapter filters via ``begins_with("RES#<ns>#", ...)``
      while Postgres filters via ``==``; with the prefix-adjacent namespace
      also populated, a bleed would show up here as extra rows;
    * ``GET /counters`` lists both namespaces at their own ``current_value``
      with the namespace strings intact -- on DynamoDB the namespace is
      decoded back out of the ``COUNTER#<ns>`` sort key via
      ``split("#", 1)[1]`` (``app/storage/dynamo.py:list_counters``), which
      is exactly why '#' itself stays excluded from the charset: it is the
      delimiter this decode splits on."""
    c = app.test_client()

    ns_narrow = "lock:a"
    ns_wide = "lock:a/b.py"

    r1 = c.post(f"{PROJ}/reservations", json={"namespace": ns_wide})
    assert r1.status_code == 201, r1.get_json()
    assert r1.get_json()["value"] == 1
    r2 = c.post(f"{PROJ}/reservations", json={"namespace": ns_wide})
    assert r2.status_code == 201, r2.get_json()
    assert r2.get_json()["value"] == 2

    r3 = c.post(f"{PROJ}/reservations", json={"namespace": ns_narrow})
    assert r3.status_code == 201, r3.get_json()
    assert r3.get_json()["value"] == 1  # independent counter, NOT a continuation of ns_wide's

    # No cross-namespace bleed: querying the wide namespace returns ONLY its
    # own rows even though the narrow namespace (also populated) is a strict
    # string prefix of it. The query value must survive URL-encoding intact.
    listed = c.get(f"{PROJ}/reservations", query_string={"namespace": ns_wide}).get_json()
    assert len(listed) == 2
    assert {row["namespace"] for row in listed} == {ns_wide}
    assert sorted(row["value"] for row in listed) == [1, 2]

    listed_narrow = c.get(f"{PROJ}/reservations", query_string={"namespace": ns_narrow}).get_json()
    assert len(listed_narrow) == 1
    assert listed_narrow[0]["namespace"] == ns_narrow

    # PERCENT-ENCODED ':' and '/' in the query value must return the SAME rows
    # as the raw form, because AGENTS_API.md publishes that equivalence and an
    # agent using curl may send either. This assertion has to build the encoded
    # form BY HAND: werkzeug leaves ':' and '/' untouched whether query_string
    # is a dict or a string (both are sub-delims-legal in a query component,
    # RFC 3986 s3.4, so urlencode's safe set keeps them), which means a
    # dict-vs-string comparison is a tautology comparing a request to itself.
    # An earlier revision of this test asserted exactly that and could not fail;
    # the encoded form below is the only thing here that actually exercises
    # percent-decoding. The two forms are unambiguous only because the namespace
    # charset excludes '%', '#', '&', '=' and '+'.
    encoded_wide = ns_wide.replace(":", "%3A").replace("/", "%2F")
    assert "%3A" in encoded_wide and "%2F" in encoded_wide  # guard the guard
    enc = c.get(f"{PROJ}/reservations",
                query_string=f"namespace={encoded_wide}").get_json()
    assert enc == listed, (enc, listed)

    encoded_narrow = ns_narrow.replace(":", "%3A")
    enc_narrow = c.get(f"{PROJ}/reservations",
                       query_string=f"namespace={encoded_narrow}").get_json()
    assert enc_narrow == listed_narrow, (enc_narrow, listed_narrow)

    # Control, so the assertion above cannot pass vacuously: a DOUBLE-encoded
    # value ('%253A' -> literal '%3A', not ':') names a namespace that does not
    # exist and must return NOTHING. If percent-decoding ever broke or stopped
    # happening, `enc` above would degrade to exactly this -- 0 rows -- and go
    # red. Without this control, "the encoded form works" rests on prose.
    double = ns_wide.replace(":", "%253A").replace("/", "%252F")
    dbl = c.get(f"{PROJ}/reservations", query_string=f"namespace={double}").get_json()
    assert dbl == [], dbl

    # ...and the raw form too, sent as literal bytes (what curl does).
    raw = c.get(f"{PROJ}/reservations", query_string=f"namespace={ns_wide}").get_json()
    assert raw == listed, (raw, listed)

    counters = {row["namespace"]: row["current_value"]
                for row in c.get(f"{PROJ}/counters").get_json()}
    assert counters[ns_wide] == 2
    assert counters[ns_narrow] == 1


def test_complete_flips_to_done(app, project):
    c = app.test_client()
    c.post(BASE, json={"title": "t", "key": "D-1"})
    resp = c.post(f"{BASE}/D-1/complete",
                  json={"commit_sha": "abc123", "test_summary": "5/5 pass"})
    assert resp.status_code == 200
    data = resp.get_json()
    assert data["status"] == "done"
    assert data["completed_at"] is not None
    assert data["commits"][0]["sha"] == "abc123"
    assert data["owner"] is None


def test_if_match_optimistic_lock(app, project):
    c = app.test_client()
    c.post(BASE, json={"title": "t", "key": "L-1"})
    bad = c.patch(f"{BASE}/L-1", json={"title": "new"},
                  headers={"If-Match": '"v99"'})
    assert bad.status_code == 412
    ok = c.patch(f"{BASE}/L-1", json={"title": "new"},
                 headers={"If-Match": '"v1"'})
    assert ok.status_code == 200
    assert ok.get_json()["version"] == 2


def test_complete_lease_ownership_race_identical_on_both_backends(app, project):
    """The completion ownership guard's P0 race, end-to-end on BOTH backends:
    agent A claims a task with a short lease, the lease expires, agent B
    legitimately wins it back via ``claim-next``, and A's late ``complete``
    (asserting its own agent slug) gets rejected -- 409 ``lease_not_held``,
    with a BYTE-IDENTICAL ``code`` and ``message`` on Postgres and DynamoDB
    (both adapters build this error from ``LeaseNotHeld.for_completion``, the
    shared, backend-agnostic error factory)."""
    c = app.test_client()
    c.post(BASE, json={"title": "t", "key": "RACE-1"})
    claimed_a = c.post(f"{BASE}/claim-next", json={"agent": "A", "lease_ttl": 2})
    assert claimed_a.status_code == 200
    assert claimed_a.get_json()["owner"] == "A"

    time.sleep(2.5)  # let A's lease expire

    claimed_b = c.post(f"{BASE}/claim-next", json={"agent": "B"})
    assert claimed_b.status_code == 200
    assert claimed_b.get_json()["owner"] == "B"

    late = c.post(f"{BASE}/RACE-1/complete",
                  json={"commit_sha": "stale-a", "agent": "A"})
    assert late.status_code == 409
    body = late.get_json()
    assert body["code"] == "lease_not_held"
    # Byte-identical on both backends: built from the shared
    # ``LeaseNotHeld.for_completion`` factory (app/storage/errors.py), the
    # "owner differs from the asserted agent" branch. The guard no longer
    # consults lease liveness at all, so the wording no longer says "with a
    # live lease" -- it names the actual owner instead.
    assert body["message"] == (
        "Task 'RACE-1' is owned by 'B' — 'A' cannot complete it. Re-claim "
        "it with claim-next, or complete it deliberately with "
        "'on_behalf_of' naming the current owner."
    )

    still = c.get(f"{BASE}/RACE-1").get_json()
    assert still["owner"] == "B"
    assert still["status"] != "done"


def test_already_complete_identical_on_both_backends(app, project):
    """Re-completing an already-done task, end-to-end on BOTH backends: 409
    ``already_complete`` with a BYTE-IDENTICAL ``code`` and ``message`` on
    Postgres and DynamoDB (both adapters build this from the shared
    ``AlreadyComplete.for_task`` factory). Companion to the ownership-race
    parity test above -- together they cover both branches of the completion
    guard's 409 classification identically on both backends."""
    c = app.test_client()
    c.post(BASE, json={"title": "t", "key": "DONE-1"})
    first = c.post(f"{BASE}/DONE-1/complete", json={"commit_sha": "first"})
    assert first.status_code == 200

    second = c.post(f"{BASE}/DONE-1/complete", json={"commit_sha": "second"})
    assert second.status_code == 409
    body = second.get_json()
    assert body["code"] == "already_complete"
    assert body["message"] == (
        "Task 'DONE-1' is already done — completing it again would "
        "overwrite its completion and attribute this commit to whoever "
        "actually finished it. If this is a retry of your own completion, "
        "treat this 409 as success: the task is done, and its recorded "
        "commit is on the task."
    )

    still = c.get(f"{BASE}/DONE-1").get_json()
    assert [cm["sha"] for cm in still["commits"]] == ["first"]


def test_expired_lease_reclaim(app, project):
    """A claimed-but-expired task returns to the pool and is reclaimable — the
    lazy-reclaim path, identical behaviour on both backends."""
    c = app.test_client()
    c.post(BASE, json={"title": "t", "key": "R-1"})
    first = c.post(f"{BASE}/claim-next", json={"agent": "alice", "lease_ttl": 1})
    assert first.get_json()["owner"] == "alice"
    # a fresh claim finds nothing (still leased)
    assert c.post(f"{BASE}/claim-next", json={"agent": "bob"}).status_code == 204
    time.sleep(1.5)  # let the lease expire
    second = c.post(f"{BASE}/claim-next", json={"agent": "bob"})
    assert second.status_code == 200
    body = second.get_json()
    assert body["key"] == "R-1"
    assert body["owner"] == "bob"


# --------------------------------------------------------------------------- #
# Jira auto-sync lifecycle parity (SLS-J5)
#
# These go through the HTTP API + current_app.storage, so the parametrised
# ``app`` fixture proves the best-effort Jira auto-sync (wired into create /
# complete + the retry endpoint) behaves IDENTICALLY on BOTH backends. Jira HTTP
# is mocked at the JiraClient boundary; the transition lookup is stubbed so the
# assertions don't depend on a cached-transition warm-up call. Named without the
# ``test_jira_`` prefix on purpose so conftest keeps them CROSS-BACKEND (the
# postgres_only fall-through only tags genuinely ORM-internal ``test_jira_*``).
# --------------------------------------------------------------------------- #
@pytest.fixture
def _jira_key(monkeypatch):
    """Provide the Fernet key so the config's token can be encrypted at rest."""
    from cryptography.fernet import Fernet

    monkeypatch.setenv("JIRA_TOKEN_ENCRYPTION_KEY", Fernet.generate_key().decode())


def _enable_jira(app, *, enabled=True, project_key="PAR"):
    """Create the ``demo`` project's Jira config via the HTTP API (cross-backend).

    The transition-cache warm-up (which would make a real outbound Jira call on an
    enabled config) is mocked out — this test seeds nothing and stubs
    ``find_transition`` directly where a transition id is needed."""
    c = app.test_client()
    with patch("app.blueprints.jira_config.warm_transition_cache"):
        resp = c.post(f"{PROJ}/jira-config", json={
            "base_url": "https://test.atlassian.net",
            "email": "agent@example.com",
            "api_token": "test-token-not-real",
            "jira_project_key": project_key,
            "enabled": enabled,
        })
    assert resp.status_code == 201, resp.get_json()


def test_autosync_create_sets_issue_key_in_response(app, project, _jira_key):
    """(a) Creating a task with a mocked JiraClient returns the ``jira_issue_key``
    in the TaskOut RESPONSE on BOTH backends — proof the create hook fires through
    the storage lifecycle and the response reflects the write-back."""
    _enable_jira(app)
    c = app.test_client()
    with patch("app.jira_sync.JiraClient.create_issue",
               return_value="PAR-1") as mock_create:
        resp = c.post(BASE, json={"title": "synced task", "key": "JP-1"})

    assert resp.status_code == 201, resp.get_json()
    mock_create.assert_called_once_with(
        project_key="PAR", summary="synced task", description="", issue_type="Task",
    )
    body = resp.get_json()
    assert body["jira_issue_key"] == "PAR-1"   # in the RESPONSE, identically on both
    assert body["jira_sync_error"] is None


def test_autosync_complete_triggers_transition(app, project, _jira_key):
    """(b) Completing a task transitions its Jira issue on BOTH backends."""
    _enable_jira(app)
    c = app.test_client()
    with patch("app.jira_sync.JiraClient.create_issue", return_value="PAR-2"):
        assert c.post(BASE, json={"title": "t", "key": "JP-2"}).status_code == 201

    with patch("app.jira_sync.JiraClient.transition_issue") as mock_transition, \
         patch("app.jira_sync.find_transition",
               return_value={"id": "5", "name": "Done"}):
        resp = c.post(f"{BASE}/JP-2/complete", json={"commit_sha": "abc123"})

    assert resp.status_code == 200
    assert resp.get_json()["status"] == "done"
    mock_transition.assert_called_once_with("PAR-2", "5")


def test_autosync_noop_when_unconfigured(app, project, _jira_key):
    """(c) With NO Jira config, create + complete succeed and make ZERO Jira calls
    on BOTH backends (no outbound call, negligible added latency)."""
    c = app.test_client()
    with patch("app.jira_sync.JiraClient.create_issue") as mock_create, \
         patch("app.jira_sync.JiraClient.transition_issue") as mock_transition:
        r1 = c.post(BASE, json={"title": "plain", "key": "NP-1"})
        assert r1.status_code == 201
        assert r1.get_json()["jira_issue_key"] is None
        r2 = c.post(f"{BASE}/NP-1/complete", json={"commit_sha": "z"})
        assert r2.status_code == 200
        assert r2.get_json()["status"] == "done"

    mock_create.assert_not_called()      # zero outbound Jira calls
    mock_transition.assert_not_called()


def test_autosync_noop_when_disabled(app, project, _jira_key):
    """(c) With a DISABLED Jira config, create + complete succeed and make ZERO
    Jira calls on BOTH backends."""
    _enable_jira(app, enabled=False)
    c = app.test_client()
    with patch("app.jira_sync.JiraClient.create_issue") as mock_create, \
         patch("app.jira_sync.JiraClient.transition_issue") as mock_transition:
        r1 = c.post(BASE, json={"title": "off", "key": "DP-1"})
        assert r1.status_code == 201
        assert r1.get_json()["jira_issue_key"] is None
        r2 = c.post(f"{BASE}/DP-1/complete", json={"commit_sha": "z"})
        assert r2.status_code == 200

    mock_create.assert_not_called()
    mock_transition.assert_not_called()


def test_autosync_retry_clears_prior_error(app, project, _jira_key):
    """(d) The retry endpoint re-runs sync through the storage port and clears a
    prior ``jira_sync_error`` on BOTH backends."""
    _enable_jira(app)
    c = app.test_client()

    # Create with Jira down -> error recorded, no issue key (best-effort; 201).
    with patch("app.jira_sync.JiraClient.create_issue",
               side_effect=JiraClientError(503, "down", "POST", "http://x")):
        r = c.post(BASE, json={"title": "retry me", "key": "RP-1"})
        assert r.status_code == 201
        assert r.get_json()["jira_issue_key"] is None
        assert r.get_json()["jira_sync_error"] is not None

    # Retry with Jira up -> the error is cleared and the issue key is set.
    with patch("app.jira_sync.JiraClient.create_issue",
               return_value="PAR-10") as mock_create:
        resp = c.post(f"{PROJ}/jira/sync")
        assert resp.status_code == 200, resp.get_json()
        data = resp.get_json()
        assert data["synced"] >= 1
        assert data["failed"] == 0
        mock_create.assert_called()

    got = c.get(f"{BASE}/RP-1").get_json()
    assert got["jira_issue_key"] == "PAR-10"
    assert got["jira_sync_error"] is None


def _tagged_spec():
    """A parsed SPEC.md tree whose tasks carry tags — what ``parse_spec`` yields
    for tagged tasks and what the API create-path already accepts. Rebuilt fresh
    each call so callers can mutate it without cross-test bleed."""
    return ParsedSpec(title="Demo", epics={}, tasks=[
        ParsedTask(key="TAG-1", title="First", section="backlog", position=1.0,
                   tags=["urgent", "backend"]),
        ParsedTask(key="TAG-2", title="Second", section="backlog", position=2.0,
                   tags=["frontend"]),
        ParsedTask(key="TAG-3", title="Third", section="backlog", position=3.0,
                   tags=[]),
    ])


def test_import_persists_task_tags_parity(app, project):
    """PORT-7: ``import_spec`` persists parsed task tags IDENTICALLY on BOTH
    backends. Before the fix, Postgres dropped tags on the create-path while
    DynamoDB kept them (a P1 backend-parity violation). Now, on either backend:
    import stores the parsed tags, export re-emits them (the SPEC.md round-trip
    that was lossy on Postgres only), re-import is a genuine no-op with tags in
    the unchanged-detection, and a tag-only change is detected and applied."""
    st = app.storage

    # ``import_spec``/``get_task`` are called directly (not via HTTP) because the
    # SPEC.md *parser* does not itself re-extract tags; the Postgres adapter needs
    # a Flask app context for its scoped session.
    with app.app_context():
        counts = st.import_spec("demo", _tagged_spec())
        assert counts["tasks_created"] == 3
        assert counts["tasks_updated"] == 0
        assert counts["tasks_unchanged"] == 0

        # stored tags == parsed tags (exactly what Postgres used to drop)
        assert set(st.get_task("demo", "TAG-1").tags) == {"urgent", "backend"}
        assert set(st.get_task("demo", "TAG-2").tags) == {"frontend"}
        assert st.get_task("demo", "TAG-3").tags == []

        # export re-emits the tags — the round-trip that was lossy on Postgres
        # only. Tags render in a deterministic (sorted) order, so the exact meta
        # line is byte-identical on BOTH backends (no association-order drift).
        exported = st.render_spec_text("demo")
        assert "- [ ] TAG-1 · First — backend, urgent" in exported
        assert "- [ ] TAG-2 · Second — frontend" in exported

        # idempotent re-import: tags are in the unchanged-detection -> 0 writes
        counts2 = st.import_spec("demo", _tagged_spec())
        assert counts2["tasks_created"] == 0
        assert counts2["tasks_updated"] == 0
        assert counts2["tasks_unchanged"] == 3
        assert set(st.get_task("demo", "TAG-1").tags) == {"urgent", "backend"}

        # a tag-only change IS detected and rewrites the stored tags on both backends
        changed = _tagged_spec()
        changed.tasks[0].tags = ["urgent", "p0-blocker"]  # dropped "backend", +1
        counts3 = st.import_spec("demo", changed)
        assert counts3["tasks_updated"] == 1
        assert counts3["tasks_unchanged"] == 2
        assert set(st.get_task("demo", "TAG-1").tags) == {"urgent", "p0-blocker"}


def test_event_task_pointer_parity(app, project):
    """UI-DELTA-1: an event's task pointer (``EventOut.task_pubid``) is the task's
    stable ``public_id`` and is populated IDENTICALLY on BOTH backends.

    Before the fix, Postgres dumped the internal integer ``task_id`` while
    DynamoDB hardcoded ``None`` — a hard-parity-rule violation, and the integer
    was never a stable cross-backend pointer. Now, on either backend: an event
    that references a task carries that task's ``public_id``; an event with no
    task carries ``null``."""
    c = app.test_client()

    # A task to point at — capture its stable public_id.
    created = c.post(BASE, json={"title": "pointer target", "key": "EV-1"})
    assert created.status_code == 201, created.get_json()
    public_id = created.get_json()["public_id"]
    assert public_id  # non-empty uuid string

    # An event that references the task -> pointer == that task's public_id.
    ev = c.post(f"{PROJ}/events",
                json={"event_type": "note", "agent": "impl",
                      "message": "touching EV-1", "task_key": "EV-1"})
    assert ev.status_code == 201, ev.get_json()
    body = ev.get_json()
    assert "task_id" not in body  # divergent integer id is gone from the response
    assert body["task_pubid"] == public_id  # identical, non-null, == public_id

    # An event with NO task -> pointer is null (identical on both backends).
    ev_none = c.post(f"{PROJ}/events",
                     json={"event_type": "note", "message": "project-wide"})
    assert ev_none.status_code == 201, ev_none.get_json()
    assert ev_none.get_json()["task_pubid"] is None

    # The list/read path agrees with the write path on both backends.
    listed = c.get(f"{PROJ}/events?task=EV-1").get_json()
    assert [e["task_pubid"] for e in listed] == [public_id]


# --------------------------------------------------------------------------- #
# BOARDS-PRE-3: concurrent project / epic PATCH must not lose updates
# --------------------------------------------------------------------------- #
# These helpers patch the SHARED, session-scoped storage instance. They use
# ``monkeypatch.setitem(vars(storage), ...)`` rather than ``setattr``: undoing a
# ``setattr`` re-binds the ORIGINAL bound method as an instance attribute, which
# would then shadow any later test's class-level spy (e.g. on ``DynamoBackend._get``).
# ``setitem`` deletes the instance attribute on undo, restoring class lookup.
def _rendezvous_reads(monkeypatch, app, *, pg_method, ddb_sk):
    """Force the lost-update interleaving deterministically: the first TWO reads
    of the target row (one per racer) wait for each other, so both racers have
    read before either writes. Later reads (a retry) pass straight through. Since
    BOARDS-PRE-5 every adapter reads the row first (DynamoDB project PATCH pins
    the ``updated_at`` it read), so the barrier is always met."""
    barrier = threading.Barrier(2, timeout=10)
    seen = {"n": 0, "met": 0}
    lock = threading.Lock()

    def _meet():
        with lock:
            seen["n"] += 1
            first_two = seen["n"] <= 2
        if first_two:
            try:
                barrier.wait()
            except threading.BrokenBarrierError:
                return  # timed out: the race was NOT forced; "met" stays short
            with lock:
                seen["met"] += 1

    storage = app.storage
    if app._backend == "postgres":
        orig = getattr(storage, pg_method)

        def wrapped(*a, **kw):
            out = orig(*a, **kw)
            _meet()
            return out
        monkeypatch.setitem(vars(storage), pg_method, wrapped)
    else:
        orig_get = storage._get

        def wrapped_get(pk, sk, **kw):
            out = orig_get(pk, sk, **kw)
            if sk == ddb_sk:
                _meet()
            return out
        monkeypatch.setitem(vars(storage), "_get", wrapped_get)
    return seen


def _run_pair(app, fns):
    errors = []

    def run(fn):
        try:
            with app.app_context():
                fn()
        except BaseException as exc:  # surface thread failures in the main thread
            errors.append(exc)

    threads = [threading.Thread(target=run, args=(fn,)) for fn in fns]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)
    assert not any(t.is_alive() for t in threads), "a racer hung"
    assert not errors, errors


def test_concurrent_project_patch_different_fields_both_persist(app, project, monkeypatch):
    """Two PATCHes of DIFFERENT project fields that both read before either
    writes must both persist on BOTH backends. Before BOARDS-PRE-3 DynamoDB put
    the whole read item back unconditionally, so the second write silently
    reverted the first's field."""
    c = app.test_client()
    seen = _rendezvous_reads(monkeypatch, app, pg_method="_project", ddb_sk="META")
    _run_pair(app, [
        lambda: app.storage.update_project("demo", {"name": "Renamed"}),
        lambda: app.storage.update_project("demo", {"description": "described"}),
    ])
    # The race was really forced on both backends (since BOARDS-PRE-5 the
    # DynamoDB project PATCH reads the item again, to pin its change snapshot).
    assert seen["met"] == 2, seen
    body = c.get(PROJ).get_json()
    assert body["name"] == "Renamed", body
    assert body["description"] == "described", body
    # BOARDS-PRE-5: the LAST project change describes both fields, so a delta
    # consumer never replays the lost update.
    changes = c.get(f"{PROJ}/changes?since=0").get_json()["changes"]
    proj = [ch for ch in changes if ch["entity_type"] == "project"]
    assert len(proj) == 2, proj
    last = max(proj, key=lambda ch: ch["seq"])["snapshot"]
    assert (last["name"], last["description"]) == ("Renamed", "described"), last


def test_concurrent_epic_patch_different_fields_both_persist(app, project, monkeypatch):
    """Same race for an epic, plus the change-log snapshot: the LAST upsert entry
    for the epic must describe both fields, or a delta-sync consumer (the UI)
    replays the lost update even though the stored row is right."""
    c = app.test_client()
    r = c.post(f"{PROJ}/epics", json={"key": "E1", "title": "orig"})
    assert r.status_code == 201, r.get_json()
    seen = _rendezvous_reads(monkeypatch, app, pg_method="_epic", ddb_sk="EPIC#E1")
    _run_pair(app, [
        lambda: app.storage.update_epic("demo", "E1", {"title": "retitled"}),
        lambda: app.storage.update_epic("demo", "E1", {"section": "to_do",
                                                       "position": 5.5}),
    ])
    assert seen["met"] == 2, seen  # both racers read before either wrote
    epic = c.get(f"{PROJ}/epics/E1").get_json()
    assert epic["title"] == "retitled", epic
    assert epic["section"] == "to_do", epic
    assert epic["position"] == 5.5, epic

    changes = c.get(f"{PROJ}/changes?since=0").get_json()["changes"]
    epic_changes = [ch for ch in changes if ch["entity_type"] == "epic"]
    assert len(epic_changes) == 3, epic_changes  # create + two PATCHes
    last = max(epic_changes, key=lambda ch: ch["seq"])["snapshot"]
    assert (last["title"], last["section"], last["position"]) == \
        ("retitled", "to_do", 5.5), last


def test_patch_project_and_epic_null_and_missing(app, project):
    """Sequential parity for the UpdateItem path: a null clears the field, an
    unpatched field is untouched, and PATCH of a missing row is 404 (it must not
    create a partial item) on both backends."""
    c = app.test_client()
    assert c.patch(PROJ, json={"description": "d"}).status_code == 200
    r = c.patch(PROJ, json={"description": None})
    assert r.status_code == 200, r.get_json()
    assert r.get_json()["description"] is None
    assert r.get_json()["name"] == "Demo"
    assert c.get(PROJ).get_json()["description"] is None

    c.post(f"{PROJ}/epics", json={"key": "E2", "title": "t", "description": "x"})
    r = c.patch(f"{PROJ}/epics/E2", json={"description": None})
    assert r.status_code == 200, r.get_json()
    assert r.get_json()["description"] is None
    assert r.get_json()["title"] == "t"

    assert c.patch(f"{PROJ}/epics/NOPE", json={"title": "x"}).status_code == 404
    assert c.get(f"{PROJ}/epics/NOPE").status_code == 404
    assert c.patch("/api/v1/projects/nope", json={"name": "x"}).status_code == 404
    assert c.get("/api/v1/projects/nope").status_code == 404


def test_epic_patch_storm_final_snapshot_matches_row(app, project):
    """N concurrent PATCHes of one epic: every one commits (no 503 at this
    size), and the highest-seq change-log entry equals the stored row on both
    backends — the delta feed never replays a stale epic (reliability gate)."""
    c = app.test_client()
    assert c.post(f"{PROJ}/epics", json={"key": "E3", "title": "t"}).status_code == 201
    n = 8
    fields = [{"title": f"t{i}"} if i % 3 == 0 else
              {"description": f"d{i}"} if i % 3 == 1 else
              {"position": float(i)} for i in range(n)]
    barrier = threading.Barrier(n)

    def make(f):
        def fn():
            barrier.wait(timeout=30)
            app.storage.update_epic("demo", "E3", f)
        return fn

    _run_pair(app, [make(f) for f in fields])
    row = c.get(f"{PROJ}/epics/E3").get_json()
    changes = c.get(f"{PROJ}/changes?since=0").get_json()["changes"]
    epic_changes = [ch for ch in changes if ch["entity_type"] == "epic"]
    assert len(epic_changes) == n + 1, epic_changes
    last = max(epic_changes, key=lambda ch: ch["seq"])["snapshot"]
    for k in ("title", "description", "section", "position"):
        assert last[k] == row[k], (k, last, row)


def test_project_patch_storm_final_snapshot_matches_row(app, project):
    """BOARDS-PRE-5: N concurrent project PATCHes all commit, each writes one
    ``project`` change, and the highest-seq one equals the stored row on both
    backends (the epic storm test's twin)."""
    c = app.test_client()
    n = 8
    fields = [{"name": f"n{i}"} if i % 3 == 0 else
              {"description": f"d{i}"} if i % 3 == 1 else
              {"default_branch": f"b{i}"} for i in range(n)]
    barrier = threading.Barrier(n)

    def make(f):
        def fn():
            barrier.wait(timeout=30)
            app.storage.update_project("demo", f)
        return fn

    _run_pair(app, [make(f) for f in fields])
    row = c.get(PROJ).get_json()
    changes = c.get(f"{PROJ}/changes?since=0").get_json()["changes"]
    proj = [ch for ch in changes if ch["entity_type"] == "project"]
    assert len(proj) == n, proj
    last = max(proj, key=lambda ch: ch["seq"])["snapshot"]
    assert last == row, (last, row)


def test_patch_unknown_or_internal_key_rejected(app, project):
    """Patch keys reach the DynamoDB update expression as attribute names, so
    an internal attribute must never be patchable: 422 on both backends and the
    stored row is unchanged (security gate)."""
    c = app.test_client()
    c.post(f"{PROJ}/epics", json={"key": "E4", "title": "t"})
    before_p = c.get(PROJ).get_json()
    before_e = c.get(f"{PROJ}/epics/E4").get_json()
    for body in ({"GSI5PK": "x"}, {"public_id": "x"}, {"slug": "other"}):
        assert c.patch(PROJ, json=body).status_code == 422, body
    for body in ({"type": "task"}, {"public_id": "x"}, {"key": "E9"}):
        assert c.patch(f"{PROJ}/epics/E4", json=body).status_code == 422, body
    assert c.get(PROJ).get_json() == before_p
    assert c.get(f"{PROJ}/epics/E4").get_json() == before_e


def _delete_project_after_first_read(monkeypatch, app, *, pg_method, ddb_sk):
    """After the PATCH's first read of the target row, delete the whole project
    from ANOTHER thread (its own app context / session) and wait for it, so the
    PATCH's write lands on a row that no longer exists."""
    state = {"done": False}

    def _delete_now():
        if state["done"]:
            return
        state["done"] = True

        def run():
            with app.app_context():
                app.storage.delete_project("demo")
        t = threading.Thread(target=run)
        t.start()
        t.join(timeout=30)

    storage = app.storage
    if app._backend == "postgres":
        orig = getattr(storage, pg_method)

        def wrapped(*a, **kw):
            out = orig(*a, **kw)
            _delete_now()
            return out
        monkeypatch.setitem(vars(storage), pg_method, wrapped)
    else:
        orig_get = storage._get

        def wrapped_get(pk, sk, **kw):
            out = orig_get(pk, sk, **kw)
            if sk == ddb_sk:
                _delete_now()
            return out
        monkeypatch.setitem(vars(storage), "_get", wrapped_get)
    return state


@pytest.mark.parametrize("target", ["project", "epic"])
def test_patch_racing_project_delete_is_404_not_resurrected(app, project, monkeypatch,
                                                           target):
    """A PATCH whose row is deleted between its read and its write is 404 on
    BOTH backends (Postgres used to 500 on StaleDataError) and leaves no partial
    project/epic behind (reviewer gate)."""
    from app.storage.errors import NotFound
    c = app.test_client()
    c.post(f"{PROJ}/epics", json={"key": "E5", "title": "t"})
    if target == "project":
        # Since BOARDS-PRE-5 the DynamoDB project PATCH reads the item first (to
        # pin its change snapshot), so the delete is interleaved on both.
        _delete_project_after_first_read(monkeypatch, app, pg_method="_project",
                                         ddb_sk="META")
        call = lambda: app.storage.update_project("demo", {"name": "x"})  # noqa: E731
    else:
        _delete_project_after_first_read(monkeypatch, app, pg_method="_epic",
                                         ddb_sk="EPIC#E5")
        call = lambda: app.storage.update_epic("demo", "E5", {"title": "x"})  # noqa: E731
    with app.app_context(), pytest.raises(NotFound):
        call()
    monkeypatch.undo()
    assert c.get(PROJ).status_code == 404
    assert c.get(f"{PROJ}/epics/E5").status_code == 404


def test_empty_project_patch_bumps_updated_at(app, project):
    """An empty / no-op PATCH bumps ``updated_at`` on both backends (Postgres's
    ``onupdate`` alone skipped an UPDATE that changed nothing)."""
    c = app.test_client()
    before = c.get(PROJ).get_json()["updated_at"]
    time.sleep(0.01)
    r = c.patch(PROJ, json={})
    assert r.status_code == 200, r.get_json()
    assert r.get_json()["updated_at"] > before
    r2 = c.patch(PROJ, json={"name": "Demo"})  # same value as stored
    assert r2.get_json()["updated_at"] > r.get_json()["updated_at"]

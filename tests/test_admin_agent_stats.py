"""Admin AGENT stats tests (AUTH-11): GET /api/v1/admin/agents/stats.

Backend-parity-subject: the stats path reads through the storage port
(list_projects / iter_tasks / iter_project_notes), so this suite runs on BOTH
backends via the parametrised ``app`` fixture (TEST_BACKENDS=postgres,dynamodb).
Cognito + the enrollments table are faked; tasks/notes are seeded through the
HTTP API so the aggregation reads real storage. Completeness is proved by seeding
more rows than any single storage page and asserting the aggregate still counts
every row (no FETCH_LIMIT-style truncation).

AUTH-11-FIX: the prod-scale regression (offset-paged _page_all →
O(n^2) → Lambda timeout) is guarded by ``test_stats_scales_linearly_no_offset_rereads``,
which seeds >1500 tasks + a comparable number of notes and proves the aggregation
is a single O(n) cursor pass (iter_tasks/iter_project_notes called once per
project, offset-paged list_* never called, each row materialised exactly once).
"""
from __future__ import annotations

import datetime as dt

import pytest
from botocore.exceptions import ClientError

from app.blueprints import admin as admin_bp

POOL_ID = "us-east-1_TESTPOOL"
DOMAIN = "agents.spec-server.internal"
AGENT = "botx"
AGENT_USER = f"{AGENT}@{DOMAIN}"


class FakeCognito:
    def __init__(self):
        self.users: dict[str, dict] = {}

    def add_user(self, username, *, email=None, groups=(), enabled=True):
        self.users[username] = {
            "attributes": {"email": email} if email is not None else {},
            "enabled": enabled, "groups": set(groups),
            "created": dt.datetime(2026, 1, 1, tzinfo=dt.timezone.utc),
        }

    def _u(self, username):
        if username not in self.users:
            raise ClientError({"Error": {"Code": "UserNotFoundException"}}, "AdminGetUser")
        return self.users[username]

    def list_users(self, UserPoolId, Limit=None, PaginationToken=None):
        return {"Users": [
            {"Username": name, "Enabled": u["enabled"],
             "Attributes": [{"Name": k, "Value": v} for k, v in u["attributes"].items()],
             "UserCreateDate": u["created"]}
            for name, u in self.users.items()
        ]}

    def admin_list_groups_for_user(self, UserPoolId, Username, Limit=None, NextToken=None):
        return {"Groups": [{"GroupName": g} for g in sorted(self._u(Username)["groups"])]}


class FakeEnrollTable:
    def __init__(self, items):
        self.items = list(items)

    def scan(self, ExclusiveStartKey=None):
        return {"Items": list(self.items)}


def _wire(app, monkeypatch, *, enrollments=None):
    fake = FakeCognito()
    fake.add_user(AGENT_USER, email=AGENT_USER, groups=["spec-writers"])
    fake.add_user("human@gmail.com", email="human@gmail.com", groups=["spec-admins"])
    monkeypatch.setitem(app.config, "COGNITO_USER_POOL_ID", POOL_ID)
    monkeypatch.setitem(app.config, "ENROLL_AGENT_DOMAIN", DOMAIN)
    monkeypatch.setattr(admin_bp, "_cognito_client", lambda cfg: fake)
    monkeypatch.setattr(admin_bp, "_enrollments_table",
                        lambda cfg: FakeEnrollTable(enrollments or []))
    return fake


def _mk_task(client, slug, key, **over):
    body = {"title": key, "key": key}
    body.update(over)
    r = client.post(f"/api/v1/projects/{slug}/tasks", json=body)
    assert r.status_code == 201, r.get_json()
    return r.get_json()


def _patch(client, slug, ident, **fields):
    r = client.patch(f"/api/v1/projects/{slug}/tasks/{ident}", json=fields)
    assert r.status_code == 200, r.get_json()


def _note(client, slug, ident, author, body):
    r = client.post(f"/api/v1/projects/{slug}/tasks/{ident}/notes",
                    json={"author": author, "body": body})
    assert r.status_code == 201, r.get_json()


def _seed(client, slug):
    """Seed a deterministic workload:
      active    = 5 owner-held (in_progress) tasks owned by the agent
      completed = 4 distinct DONE tasks the agent left a note on (one has TWO
                  notes -> proves dedup)
      tokens    = 100 + 1234 + 15 + 0 + 1 = 1350
    Plus non-agent activity (a human-owned active task + a human note on a done
    task) that MUST be excluded."""
    # 5 active tasks owned by the agent.
    for i in range(5):
        t = _mk_task(client, slug, f"ACT-{i}")
        _patch(client, slug, t["key"], status="in_progress", owner=AGENT)

    # 4 done tasks, each with an agent note (one gets a 2nd note -> dedup).
    done = []
    for i in range(4):
        t = _mk_task(client, slug, f"DONE-{i}")
        _patch(client, slug, t["key"], status="done")
        done.append(t["key"])
    _note(client, slug, done[0], AGENT, '{"total_tokens": 100}')
    _note(client, slug, done[1], AGENT, "used 1,234 tokens overall")
    _note(client, slug, done[2], AGENT, '{"input_tokens": 10, "output_tokens": 5}')
    _note(client, slug, done[3], AGENT, "no count in this note")
    _note(client, slug, done[0], AGENT, '{"tokens": 1}')  # 2nd note, same done task

    # Non-agent noise that must NOT appear in agent stats.
    hct = _mk_task(client, slug, "HUMAN-ACT")
    _patch(client, slug, hct["key"], status="in_progress", owner="human")
    _note(client, slug, done[0], "human", '{"total_tokens": 999999}')


def test_stats_aggregation_full_pagination(app, client, project, monkeypatch):
    _wire(app, monkeypatch, enrollments=[
        {"status": "active"}, {"status": "active"}, {"status": "revoked"},
    ])
    _seed(client, project)

    r = client.get("/api/v1/admin/agents/stats")
    assert r.status_code == 200, r.get_json()
    body = r.get_json()

    agents = {a["slug"]: a for a in body["agents"]}
    assert set(agents) == {AGENT}          # human excluded from the inventory
    a = agents[AGENT]
    assert a["username"] == AGENT_USER
    assert a["enabled"] is True
    assert a["active"] == 5                 # every row counted (no truncation)
    assert a["completed"] == 4              # distinct done tasks; dedup held
    assert a["tokens"] == 1350              # human's 999999 note NOT summed
    assert a["last_active"] is not None

    # Per-project rollup mirrors the agent aggregate (agent-only attribution).
    roll = {p["slug"]: p for p in body["projects"]}
    assert roll[project]["active"] == 5
    assert roll[project]["completed"] == 4
    assert roll[project]["tokens"] == 1350

    # Totals the client fan-out can't cheaply produce.
    t = body["totals"]
    assert t["total_agents"] == 1
    assert t["enabled"] == 1
    assert t["disabled"] == 0
    assert t["enrollments_active"] == 2
    assert t["enrollments_revoked"] == 1


def test_stats_zeroed_for_idle_agent(app, client, project, monkeypatch):
    # No seeded activity: the agent still appears, with zeroed counts.
    _wire(app, monkeypatch)
    r = client.get("/api/v1/admin/agents/stats")
    assert r.status_code == 200
    body = r.get_json()
    a = {x["slug"]: x for x in body["agents"]}[AGENT]
    assert (a["active"], a["completed"], a["tokens"], a["last_active"]) == (0, 0, 0, None)
    assert body["totals"]["total_agents"] == 1
    assert body["totals"]["enrollments_active"] == 0


def test_stats_survives_malformed_token_notes(app, client, project, monkeypatch):
    """AUTH-11-FIX-2 regression (BOTH backends).

    Malformed model-usage note bodies must NOT 500 the aggregation. The confirmed
    prod crash was a comma-only ``[\\d,]+`` group -> ``int('')`` ValueError; harden
    every unrecognised/odd token string to contribute 0 while well-formed notes are
    still summed. Seeds through the HTTP API so the aggregation reads real storage.
    """
    _wire(app, monkeypatch)

    good = [('{"total_tokens": 100}', 100), ("used 1,234 tokens overall", 1234)]
    # Each of these previously raised or could raise; each must now yield 0 tokens.
    malformed = [
        ", tokens",                # comma-only group -> int('') ValueError in prod
        "",                        # empty body
        "abc tokens",              # non-numeric before 'tokens'
        "no count in this note",   # missing the 'tokens' substring entirely
    ]

    i = 0
    for body, _ in good:
        t = _mk_task(client, project, f"G-{i}")
        _patch(client, project, t["key"], status="done")
        _note(client, project, t["key"], AGENT, body)
        i += 1
    for body in malformed:
        t = _mk_task(client, project, f"M-{i}")
        _patch(client, project, t["key"], status="done")
        _note(client, project, t["key"], AGENT, body)
        i += 1

    r = client.get("/api/v1/admin/agents/stats")
    assert r.status_code == 200, r.get_json()
    a = {x["slug"]: x for x in r.get_json()["agents"]}[AGENT]
    assert a["tokens"] == 1334                              # only well-formed summed
    assert a["completed"] == len(good) + len(malformed)     # all are notes on done tasks


def test_stats_survives_junk_records(app, client, project, monkeypatch):
    """AUTH-11-FIX-2 (BOTH backends): a None/odd-shaped task, note, or enrolment
    row anywhere in the stream is skipped/coerced — never 500s the endpoint.

    Injects junk directly into the storage-port iterators (the shape prod can
    produce but the HTTP API won't accept): a wholly-None record, a record missing
    every attribute, a None body, a non-string body, a None author, a done task
    with no id, an in-progress task with a None owner, plus a non-dict / statusless
    enrolment row. The real well-formed note is still counted exactly once."""
    from types import SimpleNamespace

    from app.storage.dto import ProjectNoteDTO

    _wire(app, monkeypatch, enrollments=[{"status": "active"}, {}, "not-a-dict"])

    t = _mk_task(client, project, "OK-0")
    _patch(client, project, t["key"], status="done")
    _note(client, project, t["key"], AGENT, '{"tokens": 7}')

    storage = app.storage
    real_tasks = storage.iter_tasks
    real_notes = storage.iter_project_notes

    def junk_tasks(slug):
        yield None                                                    # missing task
        yield SimpleNamespace()                                       # no attributes
        yield SimpleNamespace(status="done", key=None, public_id=None)  # done, no id
        yield SimpleNamespace(status="in_progress", owner=None)         # None owner
        yield from real_tasks(slug)

    def junk_notes(slug, scope):
        yield None                                                    # missing note
        yield ProjectNoteDTO("task", None, None, AGENT, None, None)   # None body/task/ts
        yield ProjectNoteDTO("task", "x", None, AGENT, 12345, "bad")  # non-str body, str ts
        yield ProjectNoteDTO("task", None, None, None, "", None)      # None author
        yield from real_notes(slug, scope)

    monkeypatch.setattr(storage, "iter_tasks", junk_tasks)
    monkeypatch.setattr(storage, "iter_project_notes", junk_notes)

    r = client.get("/api/v1/admin/agents/stats")
    assert r.status_code == 200, r.get_json()
    body = r.get_json()
    a = {x["slug"]: x for x in body["agents"]}[AGENT]
    assert a["tokens"] == 7            # only the real well-formed note counted
    assert a["completed"] == 1         # only the real done task noted on
    # The {} and "not-a-dict" enrolment rows are skipped, not fatal.
    assert body["totals"]["enrollments_active"] == 1


def test_stats_admin_gated_pool_required(app, client, monkeypatch):
    # No pool configured -> 501 (mirrors the other admin surfaces).
    monkeypatch.setattr(admin_bp, "_cognito_client", lambda cfg: None)
    assert client.get("/api/v1/admin/agents/stats").status_code == 501


# Prod-scale volumes: >1500 tasks + a comparable note count (bird-song-sized).
_SCALE_ACTIVE = 200          # agent-owned in_progress  -> active
_SCALE_DONE = 1400           # done tasks, 1 agent note each -> completed + tokens
_SCALE_NOTES = _SCALE_DONE   # 1400 notes of {"tokens": 1}
_SCALE_TASKS = _SCALE_ACTIVE + _SCALE_DONE   # 1600 (> 1500)


def _seed_at_scale(app, slug):
    """Seed >1500 tasks + a comparable note count straight through the storage
    port (per-row HTTP would dominate the test). Deterministic aggregates:
      active    = _SCALE_ACTIVE agent-owned in_progress tasks
      completed = _SCALE_DONE distinct done tasks the agent noted on
      tokens    = _SCALE_NOTES notes of ``{"tokens": 1}`` -> _SCALE_NOTES

    Owner is set via ``update_task`` (not ``create_task``, whose owner is
    server-controlled to None on both backends) so the seed holds on Postgres AND
    DynamoDB — parity applies to the seed too.
    """
    st = app.storage
    with app.app_context():
        for i in range(_SCALE_ACTIVE):
            key = f"A-{i}"
            st.create_task(slug, {"title": f"A{i}", "key": key})
            st.update_task(slug, key, {"status": "in_progress", "owner": AGENT}, None)
        for i in range(_SCALE_DONE):
            key = f"D-{i}"
            st.create_task(slug, {"title": f"D{i}", "key": key, "status": "done"})
            st.append_task_note(slug, key, {"author": AGENT, "body": '{"tokens": 1}'})


def test_stats_scales_linearly_no_offset_rereads(app, client, project, monkeypatch):
    """AUTH-11-FIX regression guard (BOTH backends).

    At prod scale the aggregation must be a single O(n) cursor pass, NOT the
    offset-paged O(n^2) walk that timed the Lambda out. We seed >1500 tasks +
    ~1600 notes and assert:
      * 200 with correct aggregates over every seeded row (no truncation);
      * iter_tasks / iter_project_notes are each called EXACTLY once per project;
      * the offset-paged list_tasks / list_project_notes are NEVER called;
      * each task/note is materialised EXACTLY once (total yielded == n), i.e. no
        page is re-read — the O(n^2) signature is gone.
    """
    _wire(app, monkeypatch)
    _seed_at_scale(app, project)

    storage = app.storage
    counts = {"iter_tasks": 0, "iter_notes": 0, "list_tasks": 0,
              "list_notes": 0, "tasks_yielded": 0, "notes_yielded": 0}
    real_iter_tasks = storage.iter_tasks
    real_iter_notes = storage.iter_project_notes
    real_list_tasks = storage.list_tasks
    real_list_notes = storage.list_project_notes

    def spy_iter_tasks(slug):
        counts["iter_tasks"] += 1
        for t in real_iter_tasks(slug):
            counts["tasks_yielded"] += 1
            yield t

    def spy_iter_notes(slug, scope):
        counts["iter_notes"] += 1
        for n in real_iter_notes(slug, scope):
            counts["notes_yielded"] += 1
            yield n

    def spy_list_tasks(slug, flt):
        counts["list_tasks"] += 1
        return real_list_tasks(slug, flt)

    def spy_list_notes(slug, flt):
        counts["list_notes"] += 1
        return real_list_notes(slug, flt)

    monkeypatch.setattr(storage, "iter_tasks", spy_iter_tasks)
    monkeypatch.setattr(storage, "iter_project_notes", spy_iter_notes)
    monkeypatch.setattr(storage, "list_tasks", spy_list_tasks)
    monkeypatch.setattr(storage, "list_project_notes", spy_list_notes)

    r = client.get("/api/v1/admin/agents/stats")
    assert r.status_code == 200, r.get_json()
    a = {x["slug"]: x for x in r.get_json()["agents"]}[AGENT]
    assert a["active"] == _SCALE_ACTIVE
    assert a["completed"] == _SCALE_DONE
    assert a["tokens"] == _SCALE_NOTES

    # Single O(n) cursor pass per entity set, once per project (one project here).
    assert counts["iter_tasks"] == 1
    assert counts["iter_notes"] == 1
    # The offset-paged O(n^2) path is gone entirely.
    assert counts["list_tasks"] == 0
    assert counts["list_notes"] == 0
    # Every row read EXACTLY once (== n): no page re-read, so not O(n^2).
    assert counts["tasks_yielded"] == _SCALE_TASKS
    assert counts["notes_yielded"] == _SCALE_NOTES


def test_stats_attribute_a_gate_note_to_its_label_not_its_poster(app, client, project,
                                                                monkeypatch):
    """L8 (ACCESS-7): a read-only gate's note is posted by its caller with the
    gate's name as ``author_label``; under Cognito ``author`` is the poster.
    Stats are per role, so the label wins when there is one."""
    from app.storage.dto import ProjectNoteDTO

    _wire(app, monkeypatch)
    real_notes = app.storage.iter_project_notes

    def notes(slug, scope):
        yield ProjectNoteDTO("task", None, None, "spec-keeper", '{"tokens": 5}', None,
                             author_label=AGENT)
        yield from real_notes(slug, scope)

    monkeypatch.setitem(vars(app.storage), "iter_project_notes", notes)
    r = client.get("/api/v1/admin/agents/stats")
    assert r.status_code == 200, r.get_json()
    a = {x["slug"]: x for x in r.get_json()["agents"]}[AGENT]
    assert a["tokens"] == 5

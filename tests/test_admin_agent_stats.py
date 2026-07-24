"""Admin AGENT stats tests (AUTH-11): GET /api/v1/admin/agents/stats.

Backend-parity-subject: the stats path reads through the storage port
(list_projects / list_tasks / list_project_notes), so this suite runs on BOTH
backends via the parametrised ``app`` fixture (TEST_BACKENDS=postgres,dynamodb).
Cognito + the enrollments table are faked; tasks/notes are seeded through the
HTTP API so the aggregation reads real storage. Full-pagination is proved by
shrinking ``admin._STATS_PAGE`` below the seeded row count and asserting the
aggregate still counts every row (no FETCH_LIMIT-style truncation).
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
    # Force full-pagination to walk multiple pages for the seeded volume.
    monkeypatch.setattr(admin_bp, "_STATS_PAGE", 3)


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
    task) that MUST be excluded. All counts exceed _STATS_PAGE (=3)."""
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
    assert a["active"] == 5                 # every page counted (5 > _STATS_PAGE)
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


def test_stats_admin_gated_pool_required(app, client, monkeypatch):
    # No pool configured -> 501 (mirrors the other admin surfaces).
    monkeypatch.setattr(admin_bp, "_cognito_client", lambda cfg: None)
    assert client.get("/api/v1/admin/agents/stats").status_code == 501

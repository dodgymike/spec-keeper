"""d02c8c45 / 0df21f0b — a NEW project slug must match ``PROJECT_SLUG_RE``.

``ProjectIn.slug`` is validated on create (``POST /projects``) and on the other
create path, the enrollment mint that auto-creates a missing project. ``#`` is the
motivating case: the DynamoDB adapter composes keys as ``P#<slug>#...``, so a slug
such as ``a#OWN#q`` can make one project's GSI partition equal another's.

The rule is CREATE-only: a project that already exists with a slug outside the
shape (created before the rule, or by ``copy_backend`` which writes through the
storage layer directly) must stay readable, patchable, mintable and deletable.

Runs on every backend in ``TEST_BACKENDS`` via the parity ``app`` fixture.
"""
from __future__ import annotations

from urllib.parse import quote

import pytest

from app.schemas import PROJECT_FOLDER_SLUG_RE, PROJECT_SLUG_RE
from tests.test_admin_enrollments import _wire_enrollments

PROJECTS = "/api/v1/projects"
MINT = "/api/v1/admin/agent-enrollments"

BAD_SLUGS = [
    "a#OWN#q",          # the reproduced GSI2 collision
    "a#b",
    "#",
    "ab#",
    "",
    "a/b",
    "a b",
    " a",
    "a\n",              # \Z, not $: a trailing newline must not slip through
    ".a",
    "-a",
    "_a",
    "a" * 65,
    "café",        # non-ASCII
    "a%23b",
]
GOOD_SLUGS = ["a", "Z9", "a" * 64, "a.b_c-d", "Bird-Viz.v2", "0"]


def _url(slug: str) -> str:
    return f"{PROJECTS}/{quote(slug, safe='')}"


def test_folder_regex_is_the_project_regex():
    # The two surfaces must not drift: a creatable project is always fileable.
    assert PROJECT_FOLDER_SLUG_RE == PROJECT_SLUG_RE


@pytest.mark.parametrize("slug", BAD_SLUGS)
def test_create_refuses_nonconforming_slug(client, slug):
    r = client.post(PROJECTS, json={"slug": slug, "name": "x"})
    assert r.status_code == 422, r.get_json()
    assert "slug" in r.get_json()["errors"]["json"]
    # Nothing was written.
    slugs = [p["slug"] for p in client.get(PROJECTS).get_json()]
    assert slug not in slugs


@pytest.mark.parametrize("slug", GOOD_SLUGS)
def test_create_accepts_conforming_slug(client, slug):
    r = client.post(PROJECTS, json={"slug": slug, "name": "x"})
    assert r.status_code == 201, r.get_json()
    assert r.get_json()["slug"] == slug
    assert client.get(_url(slug)).status_code == 200


def test_openapi_documents_slug_pattern(client):
    spec = client.get("/openapi.json").get_json()
    slug = spec["components"]["schemas"]["ProjectIn"]["properties"]["slug"]
    assert slug["pattern"] == PROJECT_SLUG_RE


@pytest.mark.parametrize("legacy", ["legacy#hash", "x" * 70])
def test_existing_nonconforming_project_stays_usable(app, client, legacy):
    """A slug created before the rule is never re-validated: GET, PATCH, the
    task surface and DELETE all keep working."""
    with app.app_context():
        app.storage.create_project({"slug": legacy, "name": "Legacy",
                                    "default_branch": "main"})
    u = _url(legacy)
    assert client.get(u).status_code == 200
    r = client.patch(u, json={"name": "Renamed"})
    assert r.status_code == 200, r.get_json()
    assert r.get_json()["name"] == "Renamed"
    assert client.post(f"{u}/tasks", json={"title": "t"}).status_code == 201
    assert client.get(f"{u}/tasks").status_code == 200
    assert legacy in [p["slug"] for p in client.get(PROJECTS).get_json()]
    assert client.delete(u).status_code == 204
    assert client.get(u).status_code == 404


def test_mint_refuses_to_create_nonconforming_project(app, monkeypatch):
    ft = _wire_enrollments(app, monkeypatch)
    c = app.test_client()
    r = c.post(MINT, json={"project_slug": "a#OWN#q", "agent_name": "bot",
                           "role": "writer"})
    assert r.status_code == 422, r.get_json()
    assert c.get(_url("a#OWN#q")).status_code == 404
    assert ft.items == []


def test_mint_for_existing_nonconforming_project_still_works(app, monkeypatch):
    ft = _wire_enrollments(app, monkeypatch)
    with app.app_context():
        app.storage.create_project({"slug": "legacy#mint", "name": "L",
                                    "default_branch": "main"})
    c = app.test_client()
    r = c.post(MINT, json={"project_slug": "legacy#mint", "agent_name": "bot",
                           "role": "writer"})
    assert r.status_code == 201, r.get_json()
    assert r.get_json()["project_created"] is False
    assert len(ft.items) == 1


def test_json_import_never_creates_a_project_from_the_doc_slug(client):
    """Import writes INTO the URL's (existing) project; the document's own
    ``project.slug`` is not a create path, so a ``#`` there creates nothing."""
    assert client.post(PROJECTS, json={"slug": "imp", "name": "I"}).status_code == 201
    doc = {"format": "spec-server-full/v1",
           "project": {"slug": "a#OWN#q", "name": "evil"},
           "epics": [], "tasks": []}
    r = client.post(f"{PROJECTS}/imp/import", json=doc)
    assert r.status_code == 200, r.get_json()
    assert client.get(_url("a#OWN#q")).status_code == 404
    assert client.post(f"{PROJECTS}/a%23OWN%23q/import", json=doc).status_code == 404

"""A task named by a non-canonical spelling of its UUID resolves identically on
both backends (6c9fbe42). The accepted set is PostgreSQL's ``uuid_in`` grammar,
implemented once in ``app.storage.keys.canonical_uuid`` and shared by both adapters."""
from __future__ import annotations

import pytest
import sqlalchemy as sa

from app.storage import keys as K

BASE = "/api/v1/projects/demo/tasks"


def _good_forms(pid: str) -> dict:
    h = pid.replace("-", "")
    return {
        "upper": pid.upper(),
        "unhyphenated": h,
        "upper_unhyphenated": h.upper(),
        "mixed": "".join(c.upper() if i % 2 else c for i, c in enumerate(pid)),
        "braces": "{" + pid + "}",
        "four_group_hyphens": "-".join(h[i:i + 4] for i in range(0, 32, 4)),
    }


def _bad_forms(pid: str) -> dict:
    h = pid.replace("-", "")
    return {
        "garbage": "not-a-uuid",
        "urn": "urn:uuid:" + pid,
        "misplaced_hyphen": h[:3] + "-" + h[3:],
        "padded": " " + pid + " ",
        "unknown_uuid": "00000000-0000-4000-8000-000000000000",
        "half_brace": "{" + pid,
    }


def _make(c) -> str:
    r = c.post(BASE, json={"title": "t", "key": "U-1"})
    assert r.status_code == 201, r.get_json()
    return r.get_json()["public_id"]


@pytest.mark.parametrize("form", list(_good_forms("0123abcd-4567-89ab-cdef-0123456789ab")))
def test_noncanonical_uuid_resolves(app, project, form):
    c = app.test_client()
    pid = _make(c)
    r = c.get(f"{BASE}/{_good_forms(pid)[form]}")
    assert r.status_code == 200, r.get_json()
    assert r.get_json()["public_id"] == pid


@pytest.mark.parametrize("form", list(_bad_forms("0123abcd-4567-89ab-cdef-0123456789ab")))
def test_invalid_or_unknown_uuid_404s(app, project, form):
    c = app.test_client()
    pid = _make(c)
    r = c.get(f"{BASE}/{_bad_forms(pid)[form]}")
    assert r.status_code == 404, (r.status_code, r.get_json())


def test_noncanonical_uuid_on_write_paths(app, project):
    c = app.test_client()
    pid = _make(c)
    odd = pid.replace("-", "").upper()
    r = c.patch(f"{BASE}/{odd}", json={"title": "new"}, headers={"If-Match": '"v1"'})
    assert r.status_code == 200, r.get_json()
    assert r.get_json()["version"] == 2 and r.get_json()["public_id"] == pid
    stale = c.patch(f"{BASE}/{odd}", json={"title": "x"}, headers={"If-Match": '"v1"'})
    assert stale.status_code == 412
    n = c.post(f"{BASE}/{{{pid}}}/notes", json={"body": "hello"})
    assert n.status_code in (200, 201), n.get_json()
    got = c.get(f"{BASE}/{pid}").get_json()
    assert got["title"] == "new" and [x["body"] for x in got["notes"]] == ["hello"]


_CANDIDATES = [
    "0123abcd-4567-89ab-cdef-0123456789ab", "0123ABCD-4567-89AB-CDEF-0123456789AB",
    "0123abcd456789abcdef0123456789ab", "{0123abcd-4567-89ab-cdef-0123456789ab}",
    "{0123abcd456789abcdef0123456789ab}", "0123-abcd-4567-89ab-cdef-0123-4567-89ab",
    "01-23abcd-4567-89ab-cdef-0123456789ab", "urn:uuid:0123abcd-4567-89ab-cdef-0123456789ab",
    " 0123abcd-4567-89ab-cdef-0123456789ab", "0123abcd-4567-89ab-cdef-0123456789ab ",
    "0123abcd-4567-89ab-cdef-0123456789ab\n", "{0123abcd-4567-89ab-cdef-0123456789ab",
    "0123abcd-4567-89ab-cdef-0123456789ab}", "{{0123abcd456789abcdef0123456789ab}}",
    "0123abcd--4567-89ab-cdef-0123456789ab", "0123abcd-4567-89ab-cdef-0123456789a",
    "0123abcd-4567-89ab-cdef-0123456789abc", "0123abcd-4567-89ab-cdef-0123456789ag",
    "0123abcd-4567-89ab-cdef-0123456789ab-", "-0123abcd-4567-89ab-cdef-0123456789ab",
    "0123abcd456789abcdef0123456789a-b", "", "{}", "{", "0123abcd-4567-89ab-cdef-0123456789١b",
    "0123abcd-4567-89ab-cdef-0123456789ab\x00",
]


@pytest.mark.postgres_only
@pytest.mark.parametrize("s", _CANDIDATES)
def test_canonical_uuid_matches_postgres_cast(app, s):
    """The helper cannot drift from Postgres: same accept/reject, same value."""
    from app.models import db
    with app.app_context():
        try:
            row = db.session.execute(sa.text("SELECT CAST(:s AS uuid)::text"), {"s": s}).scalar()
            pg = str(row)
        except Exception:
            pg = None
        finally:
            db.session.rollback()
    assert K.canonical_uuid(s) == pg

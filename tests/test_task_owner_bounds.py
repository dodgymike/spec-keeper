"""Byte- AND character-length bounds on the TASK identity surface (task ca1b5695).

``tasks.owner`` is the tail of the DynamoDB GSI2 partition key
``P#<slug>#OWN#<owner>`` — written on claim/patch and used as the *key condition*
of the ``?owner=`` list filter. DynamoDB caps a partition key at 2048 BYTES;
Postgres stores ``sa.Text``. So a character-only cap leaves a live parity split:
the same request that Postgres accepts (or answers 200/empty) is a DynamoDB
``ValidationException`` -> 503.

Every test here runs against BOTH backends (the ``app`` fixture is parametrised
over ``postgres`` and ``dynamodb``), because the whole point is that oversized
identity fails IDENTICALLY on both.
"""
from __future__ import annotations

import pytest
from marshmallow import ValidationError

from app.schemas import (
    TASK_OWNER_MAX_BYTES,
    TASK_OWNER_MAX_LEN,
    validate_task_owner,
)

BASE = "/api/v1/projects/demo/tasks"

#: A 4-byte UTF-8 code point (U+1D11E MUSICAL SYMBOL G CLEF). The whole reason a
#: character cap is not a byte cap: 1 character, 4 bytes.
WIDE = "\U0001D11E"
assert len(WIDE) == 1 and len(WIDE.encode("utf-8")) == 4

#: Within the CHARACTER cap, over the BYTE cap — the exact input a
#: ``validate.Length(max=...)`` alone would wave through.
OVERSIZED = WIDE * TASK_OWNER_MAX_LEN
assert len(OVERSIZED) <= TASK_OWNER_MAX_LEN
assert len(OVERSIZED.encode("utf-8")) > TASK_OWNER_MAX_BYTES


def _make_task(client, key="T-1", **kw):
    return client.post(BASE, json={"title": "do a thing", "key": key, **kw})


# --------------------------------------------------------------------------- #
# The validator itself, with no HTTP and no backend in the way. These pin the
# RULES; the HTTP cases below pin that the rules are actually WIRED UP to each
# field, on both backends. `validate_task_owner` is the exported entry point (the
# twin of `validate_lock_holder`) for callers outside a Marshmallow schema.
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("good", [
    "alice",
    "feature-runner",
    "agent-é中\U0001F916",
    "a" * TASK_OWNER_MAX_LEN,                    # exactly the character cap
    WIDE * (TASK_OWNER_MAX_BYTES // 4),          # exactly the byte cap
    "a#OWN#b",                                   # the GSI2 separator is not special
])
def test_validate_task_owner_accepts(good):
    assert validate_task_owner(good) == good


@pytest.mark.parametrize("bad, why", [
    ("", "empty string"),
    ("a" * (TASK_OWNER_MAX_LEN + 1), "over the character cap"),
    (WIDE * (TASK_OWNER_MAX_BYTES // 4) + "a", "over the byte cap"),
    ("\ud800", "lone surrogate — unencodable"),
    ("a\x00b", "embedded NUL — Postgres text cannot store it"),
])
def test_validate_task_owner_rejects(bad, why):
    with pytest.raises(ValidationError):
        validate_task_owner(bad)


# --------------------------------------------------------------------------- #
# The three writes/reads that put a caller-supplied owner on the GSI2 key
# --------------------------------------------------------------------------- #
def test_claim_next_rejects_owner_byte_length_over_cap(client, project):
    """``POST /claim-next`` with an oversized agent is a 422, not a claim."""
    _make_task(client, key="CB-1")
    resp = client.post(f"{BASE}/claim-next", json={"agent": OVERSIZED})
    assert resp.status_code == 422, resp.get_data(as_text=True)[:400]
    # ...and the task is untouched: no partial claim, still claimable.
    assert client.get(f"{BASE}/CB-1").get_json()["owner"] is None


def test_patch_rejects_owner_byte_length_over_cap(client, project):
    """``PATCH /tasks/{id}`` cannot assign an oversized owner."""
    _make_task(client, key="PB-1")
    resp = client.patch(f"{BASE}/PB-1", json={"owner": OVERSIZED},
                        headers={"If-Match": '"v1"'})
    assert resp.status_code == 422, resp.get_data(as_text=True)[:400]
    assert client.get(f"{BASE}/PB-1").get_json()["owner"] is None


def test_list_filter_rejects_owner_byte_length_over_cap(client, project):
    """``GET /tasks?owner=`` binds the owner into a GSI2 *key condition*.

    Bounded here for the same reason ``LOCK_RESOURCE_VALIDATORS`` guards the
    ``<path:resource>`` URL segment and not just the acquire body: the read path
    should not hand unbounded caller text to the adapters either. Honest scope
    note — unlike the PATCH write path, DynamoDB *Local* did not reject an
    oversized query key in the pre-fix measurement (it answered 200, as Postgres
    did), so this is fail-closed defence-in-depth plus a guaranteed-identical
    answer on both backends, not a reproduced 503.
    """
    resp = client.get(f"{BASE}?owner={OVERSIZED}")
    assert resp.status_code == 422, resp.get_data(as_text=True)[:400]


def test_renew_rejects_agent_owner_byte_length_over_cap(client, project):
    """The lease-renew ``agent`` is the same identity value; bound identically."""
    _make_task(client, key="RB-1")
    client.post(f"{BASE}/claim-next", json={"agent": "alice"})
    resp = client.post(f"{BASE}/RB-1/renew", json={"agent": OVERSIZED})
    assert resp.status_code == 422, resp.get_data(as_text=True)[:400]


def test_complete_rejects_agent_owner_byte_length_over_cap(client, project):
    """``complete``'s ``agent`` assertion is the same identity value as
    renew/claim-next/patch; bound identically (task 56b312f4)."""
    _make_task(client, key="CPB-1")
    client.post(f"{BASE}/claim-next", json={"agent": "alice"})
    resp = client.post(f"{BASE}/CPB-1/complete", json={"agent": OVERSIZED})
    assert resp.status_code == 422, resp.get_data(as_text=True)[:400]
    assert client.get(f"{BASE}/CPB-1").get_json()["status"] != "done"


def test_complete_rejects_on_behalf_of_owner_byte_length_over_cap(client, project):
    """Same bound applies to the ``on_behalf_of`` assertion."""
    _make_task(client, key="CPB-2")
    client.post(f"{BASE}/claim-next", json={"agent": "alice"})
    resp = client.post(f"{BASE}/CPB-2/complete", json={"on_behalf_of": OVERSIZED})
    assert resp.status_code == 422, resp.get_data(as_text=True)[:400]
    assert client.get(f"{BASE}/CPB-2").get_json()["status"] != "done"


# --------------------------------------------------------------------------- #
# Boundary + the character cap it complements
# --------------------------------------------------------------------------- #
def test_owner_byte_length_boundary_is_exact(client, project):
    """Exactly at the byte cap is accepted; one byte over is not.

    Both probes are built from 4-byte characters so they stay inside the
    CHARACTER cap — otherwise the char rule, not the byte rule, would be doing the
    rejecting and the boundary would prove nothing.
    """
    at_cap = WIDE * (TASK_OWNER_MAX_BYTES // 4)
    assert len(at_cap.encode("utf-8")) == TASK_OWNER_MAX_BYTES
    assert len(at_cap) <= TASK_OWNER_MAX_LEN

    _make_task(client, key="BB-1")
    ok = client.post(f"{BASE}/claim-next", json={"agent": at_cap})
    assert ok.status_code == 200, ok.get_data(as_text=True)[:400]
    assert ok.get_json()["owner"] == at_cap

    one_over = at_cap + "a"
    assert len(one_over.encode("utf-8")) == TASK_OWNER_MAX_BYTES + 1
    assert len(one_over) <= TASK_OWNER_MAX_LEN
    _make_task(client, key="BB-2")
    bad = client.post(f"{BASE}/claim-next", json={"agent": one_over})
    assert bad.status_code == 422, bad.get_data(as_text=True)[:400]


def test_owner_character_cap_still_applies(client, project):
    """The CHARACTER cap is not superseded. 201 ASCII characters is 201 bytes —
    comfortably UNDER the byte cap — so only the character rule can reject it."""
    _make_task(client, key="CC-1")
    long_ascii = "a" * (TASK_OWNER_MAX_LEN + 1)
    assert len(long_ascii.encode("utf-8")) == TASK_OWNER_MAX_LEN + 1
    resp = client.post(f"{BASE}/claim-next", json={"agent": long_ascii})
    assert resp.status_code == 422, resp.get_data(as_text=True)[:400]


def test_empty_owner_is_rejected_identically_on_both_backends(client, project):
    """The empty string is a third state, distinct from ``null``, and it used to
    diverge: measured pre-fix, ``PATCH {"owner": ""}`` stored ``""`` on Postgres
    and ``None`` on DynamoDB (``_apply_task_gsi`` drops a falsy owner). Now 422 on
    both. ``required=True`` alone does not reject ``""`` — hence ``min=1``.
    """
    _make_task(client, key="EO-1")
    patched = client.patch(f"{BASE}/EO-1", json={"owner": ""})
    assert patched.status_code == 422, patched.get_data(as_text=True)[:400]

    _make_task(client, key="EO-2")
    claimed = client.post(f"{BASE}/claim-next", json={"agent": ""})
    assert claimed.status_code == 422, claimed.get_data(as_text=True)[:400]
    assert client.get(f"{BASE}/EO-2").get_json()["owner"] is None


def test_complete_rejects_empty_agent_string(client, project):
    """Pre-fix, ``_completing_agent`` (``app/blueprints/tasks.py``) silently
    STRIPS ``""`` to ``None`` — ``(data.get("agent") or "").strip()`` is falsy
    either way — so a caller who thinks they are asserting an identity asserts
    nothing instead, and the outcome depends on the guard rather than on
    input validation. Post-fix, ``TASK_OWNER_VALIDATORS``' ``min=1`` rejects the
    empty string outright at the schema edge, before that resolution ever runs.
    """
    _make_task(client, key="CEO-1")
    client.post(f"{BASE}/claim-next", json={"agent": "alice"})
    resp = client.post(f"{BASE}/CEO-1/complete", json={"agent": ""})
    assert resp.status_code == 422, resp.get_data(as_text=True)[:400]
    assert client.get(f"{BASE}/CEO-1").get_json()["status"] != "done"


def test_complete_rejects_empty_on_behalf_of_string(client, project):
    """Same rule for ``on_behalf_of`` — it is resolved by the identical
    ``(data.get(...) or "").strip()`` fallback."""
    _make_task(client, key="CEO-2")
    client.post(f"{BASE}/claim-next", json={"agent": "alice"})
    resp = client.post(f"{BASE}/CEO-2/complete", json={"on_behalf_of": ""})
    assert resp.status_code == 422, resp.get_data(as_text=True)[:400]
    assert client.get(f"{BASE}/CEO-2").get_json()["status"] != "done"


def test_null_owner_still_unassigns(client, project):
    """Regression guard for the rule above: ``min=1`` must reject ``""`` WITHOUT
    breaking ``null``, which is the documented way to un-assign an owner."""
    _make_task(client, key="NO-1")
    claimed = client.post(f"{BASE}/claim-next", json={"agent": "alice"})
    assert claimed.status_code == 200, claimed.get_data(as_text=True)[:400]

    unassigned = client.patch(f"{BASE}/NO-1", json={"agent": "alice", "owner": None})
    assert unassigned.status_code == 200, unassigned.get_data(as_text=True)[:400]
    assert unassigned.get_json()["owner"] is None


def test_ordinary_multibyte_owner_still_round_trips(client, project):
    """Regression guard: the bound must not reject legitimate unicode agents.

    Claim with a short multi-byte slug, then find it through the ``?owner=``
    GSI2 filter — the round trip proves the key still encodes on both backends.
    """
    _make_task(client, key="MB-1")
    owner = "agent-é中\U0001F916"
    claimed = client.post(f"{BASE}/claim-next", json={"agent": owner})
    assert claimed.status_code == 200, claimed.get_data(as_text=True)[:400]
    assert claimed.get_json()["owner"] == owner

    mine = client.get(f"{BASE}?owner={owner}")
    assert mine.status_code == 200, mine.get_data(as_text=True)[:400]
    assert [t["display_id"] for t in mine.get_json()] == ["MB-1"]


# --------------------------------------------------------------------------- #
# Unstorable-but-short values: valid-looking text that no length rule can catch,
# and that (pre-fix) was a 500 on Postgres and a silent 200 on DynamoDB.
# --------------------------------------------------------------------------- #
def _json_post(client, path, body):
    return client.post(path, data=body, content_type="application/json")


def _json_patch(client, path, body):
    return client.patch(path, data=body, content_type="application/json")


def test_lone_surrogate_owner_is_422_not_500(client, project):
    """A lone surrogate cannot be UTF-8 encoded at all.

    ``json.loads`` happily produces one from ``"\\ud800"`` on the wire. Pre-fix it
    reached psycopg and raised ``UnicodeEncodeError`` (an unhandled 500) on
    Postgres, while DynamoDB answered 200 and PERSISTED it as the owner.
    """
    _make_task(client, key="LS-1")
    resp = _json_post(client, f"{BASE}/claim-next", '{"agent": "\\ud800"}')
    assert resp.status_code == 422, resp.get_data(as_text=True)[:400]
    assert client.get(f"{BASE}/LS-1").get_json()["owner"] is None


def test_patch_rejects_lone_surrogate_owner_as_422_not_500(client, project):
    """The other WRITE path needs the same guard, not just claim-next."""
    _make_task(client, key="LS-2")
    resp = _json_patch(client, f"{BASE}/LS-2", '{"owner": "\\ud800"}')
    assert resp.status_code == 422, resp.get_data(as_text=True)[:400]
    assert client.get(f"{BASE}/LS-2").get_json()["owner"] is None


def test_renew_rejects_lone_surrogate_agent_as_422_not_500(client, project):
    """Renew never writes a key, but it DOES bind the slug into the Postgres
    owner comparison — where an unencodable value raises rather than matching
    no row. 422 on both backends, not 500-vs-409."""
    _make_task(client, key="LS-3")
    client.post(f"{BASE}/claim-next", json={"agent": "alice"})
    resp = _json_post(client, f"{BASE}/LS-3/renew", '{"agent": "\\ud800"}')
    assert resp.status_code == 422, resp.get_data(as_text=True)[:400]


def test_complete_rejects_lone_surrogate_agent_as_422_not_500(client, project):
    """``complete``'s ``agent`` assertion binds into the same Postgres
    owner-match comparison (``Task.owner == agent``, ``app/storage/
    postgres.py``) as renew/patch — an unencodable value must not reach
    psycopg. 422 on both backends, not 500-vs-409."""
    _make_task(client, key="CLS-1")
    client.post(f"{BASE}/claim-next", json={"agent": "alice"})
    resp = _json_post(client, f"{BASE}/CLS-1/complete", '{"agent": "\\ud800"}')
    assert resp.status_code == 422, resp.get_data(as_text=True)[:400]
    assert client.get(f"{BASE}/CLS-1").get_json()["status"] != "done"


def test_complete_rejects_lone_surrogate_on_behalf_of_as_422_not_500(client, project):
    """Same guard on the ``on_behalf_of`` assertion."""
    _make_task(client, key="CLS-2")
    client.post(f"{BASE}/claim-next", json={"agent": "alice"})
    resp = _json_post(client, f"{BASE}/CLS-2/complete", '{"on_behalf_of": "\\ud800"}')
    assert resp.status_code == 422, resp.get_data(as_text=True)[:400]
    assert client.get(f"{BASE}/CLS-2").get_json()["status"] != "done"


def test_claim_next_rejects_embedded_nul_as_422_not_500(client, project):
    """A NUL is ONE byte of legal UTF-8, so no length rule can see it — but
    Postgres ``text`` physically cannot store it (``psycopg.DataError`` -> 500)
    while DynamoDB stores it happily (200). Same class as the surrogate."""
    _make_task(client, key="NUL-1")
    resp = _json_post(client, f"{BASE}/claim-next", '{"agent": "a\\u0000b"}')
    assert resp.status_code == 422, resp.get_data(as_text=True)[:400]
    assert client.get(f"{BASE}/NUL-1").get_json()["owner"] is None


def test_patch_rejects_embedded_nul_owner_as_422_not_500(client, project):
    """Same guard on the PATCH write path."""
    _make_task(client, key="NUL-2")
    resp = _json_patch(client, f"{BASE}/NUL-2", '{"owner": "a\\u0000b"}')
    assert resp.status_code == 422, resp.get_data(as_text=True)[:400]
    assert client.get(f"{BASE}/NUL-2").get_json()["owner"] is None


def test_complete_rejects_embedded_nul_agent_as_422_not_500(client, project):
    """Same guard on the ``complete`` write path's ``agent`` assertion — a NUL
    is one legal UTF-8 byte, so no length rule sees it, but Postgres ``text``
    cannot store it (``psycopg.DataError`` -> 500) while DynamoDB stores it
    happily (200/409 depending on the match)."""
    _make_task(client, key="CNUL-1")
    client.post(f"{BASE}/claim-next", json={"agent": "alice"})
    resp = _json_post(client, f"{BASE}/CNUL-1/complete", '{"agent": "a\\u0000b"}')
    assert resp.status_code == 422, resp.get_data(as_text=True)[:400]
    assert client.get(f"{BASE}/CNUL-1").get_json()["status"] != "done"


def test_complete_rejects_embedded_nul_on_behalf_of_as_422_not_500(client, project):
    """Same guard on the ``on_behalf_of`` assertion."""
    _make_task(client, key="CNUL-2")
    client.post(f"{BASE}/claim-next", json={"agent": "alice"})
    resp = _json_post(client, f"{BASE}/CNUL-2/complete", '{"on_behalf_of": "a\\u0000b"}')
    assert resp.status_code == 422, resp.get_data(as_text=True)[:400]
    assert client.get(f"{BASE}/CNUL-2").get_json()["status"] != "done"

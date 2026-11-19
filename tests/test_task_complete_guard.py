"""HTTP endpoint tests for the ``complete`` ownership guard (the P0 fix):
``POST /api/v1/projects/{slug}/tasks/{ident}/complete``.

Runs against BOTH backends via the parametrised ``app``/``client``/``project``
fixtures (adapter parity is a hard rule) -- nothing here needs ``db.session``,
so nothing is marked ``postgres_only``.

The single most important behaviour: a task with a LIVE lease can only be
completed by its owner (asserted via ``agent``, defaulting to the verified
caller identity). ``test_complete_lease_ownership_blocks_stale_completer`` is
the regression proof -- it is the actual race this guard closes: agent A
claims a task, its lease lapses, agent B legitimately re-claims it via
``claim-next``, and A's late ``complete`` must not silently overwrite B's
in-progress work. Modelled on ``tests/test_task_lease_renew.py``: same
fixtures, same ``BASE``, same ``_make_task`` helper, same docstring register.
Lease expiry is forced the same backend-neutral way the renew suite uses:
claim with a short ``lease_ttl`` and ``time.sleep``.
"""
from __future__ import annotations

import time

BASE = "/api/v1/projects/demo/tasks"
EVENTS = "/api/v1/projects/demo/events"
CHANGES = "/api/v1/projects/demo/changes"
CHANGES_HEAD = "/api/v1/projects/demo/changes/head"


def _make_task(client, key="G-1", **kw):
    body = {"title": "do a thing", "key": key, **kw}
    resp = client.post(BASE, json=body)
    assert resp.status_code == 201, resp.get_json()
    return resp


def test_complete_lease_ownership_blocks_stale_completer(client, project):
    """The P0 regression proof: agent A claims a task with a short lease, the
    lease expires, agent B legitimately wins it back via ``claim-next``, and
    A's late ``complete`` (still asserting its own agent slug) must 409
    ``lease_not_held`` instead of silently completing B's task out from under
    it. Crucially, B's claim must survive the rejected request untouched: the
    task stays ``owner == "B"``, NOT ``done``, and carries no commit."""
    _make_task(client, key="G-1")
    claimed_a = client.post(f"{BASE}/claim-next",
                            json={"agent": "A", "lease_ttl": 2})
    assert claimed_a.status_code == 200
    assert claimed_a.get_json()["owner"] == "A"

    time.sleep(2.5)  # let A's lease expire

    claimed_b = client.post(f"{BASE}/claim-next", json={"agent": "B"})
    assert claimed_b.status_code == 200
    assert claimed_b.get_json()["owner"] == "B"

    late = client.post(f"{BASE}/G-1/complete",
                       json={"commit_sha": "stale-a", "agent": "A"})
    assert late.status_code == 409
    body = late.get_json()
    assert body["code"] == "lease_not_held"
    assert body["resource"] == "task:G-1"
    assert "message" in body

    still = client.get(f"{BASE}/G-1").get_json()
    assert still["owner"] == "B"           # B's claim was not erased
    assert still["status"] != "done"
    assert still["commits"] == []          # A's commit was not recorded


def test_owner_completes_own_live_lease(client, project):
    """The bread-and-butter case: the CURRENT live owner completes its own
    task with a matching ``agent`` -> 200, ``status`` flips to ``done``,
    ``owner`` is cleared, and the commit is recorded."""
    _make_task(client, key="G-2")
    claimed = client.post(f"{BASE}/claim-next", json={"agent": "alice"})
    assert claimed.status_code == 200

    resp = client.post(f"{BASE}/G-2/complete",
                       json={"commit_sha": "abc123", "agent": "alice"})
    assert resp.status_code == 200
    body = resp.get_json()
    assert body["status"] == "done"
    assert body["owner"] is None
    assert body["commits"][0]["sha"] == "abc123"


def test_wrong_agent_cannot_complete_someone_elses_live_lease(client, project):
    """A live lease held by ``alice``, completed asserting a DIFFERENT agent
    (``bob``) -> 409 ``lease_not_held``; the task is left completely
    untouched (still ``in_progress`` / still owned by ``alice``)."""
    _make_task(client, key="G-3")
    claimed = client.post(f"{BASE}/claim-next", json={"agent": "alice"})
    assert claimed.status_code == 200

    resp = client.post(f"{BASE}/G-3/complete",
                       json={"commit_sha": "x", "agent": "bob"})
    assert resp.status_code == 409
    assert resp.get_json()["code"] == "lease_not_held"

    still = client.get(f"{BASE}/G-3").get_json()
    assert still["status"] == "in_progress"
    assert still["owner"] == "alice"


def test_asserting_no_agent_against_a_live_lease_is_the_strict_case(client, project):
    """Omitting ``agent`` entirely means "the caller asserts nothing", which
    is the STRICTEST possible value -- it can never equal a stored owner. A
    live lease held by ``alice``, completed with NO ``agent`` at all, must
    still 409 ``lease_not_held``; this is not a loophole for skipping the
    guard."""
    _make_task(client, key="G-4")
    claimed = client.post(f"{BASE}/claim-next", json={"agent": "alice"})
    assert claimed.status_code == 200

    resp = client.post(f"{BASE}/G-4/complete", json={"commit_sha": "x"})
    assert resp.status_code == 409
    assert resp.get_json()["code"] == "lease_not_held"

    still = client.get(f"{BASE}/G-4").get_json()
    assert still["status"] == "in_progress"
    assert still["owner"] == "alice"


def test_unclaimed_task_completes_with_no_agent(client, project):
    """The documented carve-out, and the common spec-keeper flow that must
    not regress: a task that was never claimed (``owner is None``, no
    lease) completes fine with no ``agent`` asserted -> 200. There is no
    live claim to erase, so the guard does not fire."""
    _make_task(client, key="G-5")

    resp = client.post(f"{BASE}/G-5/complete", json={"commit_sha": "x"})
    assert resp.status_code == 200
    assert resp.get_json()["status"] == "done"


def test_expired_unreclaimed_lease_completes_by_original_owner(client, project):
    """This passes for a much simpler reason than it looks: the guard's
    ownership term is ``owner IS NULL OR owner = :agent``, with NO
    lease-liveness term at all -- ``lease_expires_at`` is never consulted by
    ``complete`` on either backend (see the guard contract on
    ``StorageBackend.complete_task``). An expired-but-unreclaimed lease still
    has ``owner == "alice"`` (expiry only makes the task eligible for
    ``claim-next`` to reclaim -- it does not clear ``owner`` by itself), so
    ``alice`` completing it passes ``owner = agent`` exactly like the
    live-lease case, regardless of whether the lease has expired. This is
    NOT a lease-expiry carve-out (an earlier version of the guard had one,
    and it was removed -- see
    ``test_strengthened_race_survives_both_leases_expiring`` for why: it
    re-opened the exact P0 defect one lease-expiry later). The moment
    ``claim-next`` hands the task to someone else, THAT owner's live lease
    trips the guard instead (the previous, opposite-outcome test)."""
    _make_task(client, key="G-6")
    claimed = client.post(f"{BASE}/claim-next",
                          json={"agent": "alice", "lease_ttl": 2})
    assert claimed.status_code == 200

    time.sleep(2.5)  # let the lease expire; nobody re-claims it

    resp = client.post(f"{BASE}/G-6/complete",
                       json={"commit_sha": "x", "agent": "alice"})
    assert resp.status_code == 200
    assert resp.get_json()["status"] == "done"


def test_on_behalf_of_matching_live_owner_completes_and_is_recorded(client, project):
    """The documented spec-keeper flow: ``on_behalf_of="alice"`` where ``alice``
    IS the live owner -> 200, and the override is RECORDED in the emitted
    ``completed`` event's payload (the audit trail for who authorized
    completing someone else's claimed work)."""
    _make_task(client, key="G-7")
    claimed = client.post(f"{BASE}/claim-next", json={"agent": "alice"})
    assert claimed.status_code == 200

    resp = client.post(f"{BASE}/G-7/complete",
                       json={"commit_sha": "x", "on_behalf_of": "alice"})
    assert resp.status_code == 200
    assert resp.get_json()["status"] == "done"

    events = client.get(f"{EVENTS}?event_type=completed").get_json()
    matching = [e for e in events if e["payload"].get("on_behalf_of") == "alice"]
    assert matching, events


def test_on_behalf_of_mismatched_owner_is_rejected(client, project):
    """``on_behalf_of="bob"`` where the live owner is actually ``alice`` ->
    409 ``lease_not_held``: the override cannot clobber a claim that has not
    been read, even with the marker set."""
    _make_task(client, key="G-8")
    claimed = client.post(f"{BASE}/claim-next", json={"agent": "alice"})
    assert claimed.status_code == 200

    resp = client.post(f"{BASE}/G-8/complete",
                       json={"commit_sha": "x", "on_behalf_of": "bob"})
    assert resp.status_code == 409
    assert resp.get_json()["code"] == "lease_not_held"

    still = client.get(f"{BASE}/G-8").get_json()
    assert still["owner"] == "alice"
    assert still["status"] == "in_progress"


def test_recompletion_is_already_complete_and_does_not_overwrite(client, project):
    """Re-completing an already-``done`` task -> 409 ``already_complete``,
    NOT a silent overwrite: ``completed_at`` is unchanged from the first
    completion, and no second commit row is appended."""
    _make_task(client, key="G-9")
    first = client.post(f"{BASE}/G-9/complete", json={"commit_sha": "first"})
    assert first.status_code == 200
    first_completed_at = first.get_json()["completed_at"]

    second = client.post(f"{BASE}/G-9/complete", json={"commit_sha": "second"})
    assert second.status_code == 409
    body = second.get_json()
    assert body["code"] == "already_complete"
    assert body["resource"] == "task:G-9"

    still = client.get(f"{BASE}/G-9").get_json()
    assert still["completed_at"] == first_completed_at
    assert [c["sha"] for c in still["commits"]] == ["first"]


def test_if_match_stays_a_separate_412_contract(client, project):
    """``If-Match`` still governs ONLY 412 (optimistic-lock mismatch),
    orthogonal to the 409 ownership/already-complete guard: a stale
    ``If-Match`` on an otherwise-valid complete -> 412, and the correct
    ``If-Match`` -> 200."""
    _make_task(client, key="G-10")

    bad = client.post(f"{BASE}/G-10/complete", json={"commit_sha": "x"},
                      headers={"If-Match": '"v99"'})
    assert bad.status_code == 412

    ok = client.post(f"{BASE}/G-10/complete", json={"commit_sha": "x"},
                     headers={"If-Match": '"v1"'})
    assert ok.status_code == 200
    assert ok.get_json()["status"] == "done"


def test_complete_on_unknown_task_is_404(client, project):
    resp = client.post(f"{BASE}/nope/complete", json={"commit_sha": "x"})
    assert resp.status_code == 404


# --------------------------------------------------------------------------- #
# Coverage added for the SIMPLIFIED/STRENGTHENED guard (post-review pass):
# ``status NOT IN TERMINAL_STATUSES AND (owner IS NULL OR owner = :agent)``,
# with NO lease-liveness term at all. Each test below proves a specific gap
# named by the four reviewers that flagged the previous version.
# --------------------------------------------------------------------------- #
def test_strengthened_race_survives_both_leases_expiring(client, project):
    """THE regression proof for the term that was REMOVED from the guard
    (``lease_expires_at <= now``). If the guard still consulted lease
    liveness at all, this is exactly where it would resurrect the P0 defect
    one lease-expiry later: A claims (short TTL) -> A's lease expires -> B
    legitimately re-claims via ``claim-next`` -> B's lease ALSO expires
    (nothing auto-heartbeats) -> A's late ``complete``, still asserting
    ``agent="A"``, must STILL 409 and B's ownership must survive completely
    untouched. Without this test, re-adding the lease-liveness term would
    silently pass every OTHER test in this file (they all leave the
    re-claimer's lease live)."""
    _make_task(client, key="G-15")
    claimed_a = client.post(f"{BASE}/claim-next",
                            json={"agent": "A", "lease_ttl": 2})
    assert claimed_a.status_code == 200
    assert claimed_a.get_json()["owner"] == "A"

    time.sleep(2.5)  # A's lease expires

    claimed_b = client.post(f"{BASE}/claim-next",
                            json={"agent": "B", "lease_ttl": 2})
    assert claimed_b.status_code == 200
    assert claimed_b.get_json()["owner"] == "B"

    time.sleep(2.5)  # B's lease ALSO expires -- nothing auto-heartbeats it

    late = client.post(f"{BASE}/G-15/complete",
                       json={"commit_sha": "stale-a", "agent": "A"})
    assert late.status_code == 409
    assert late.get_json()["code"] == "lease_not_held"

    still = client.get(f"{BASE}/G-15").get_json()
    assert still["owner"] == "B"           # B's claim survives, unreclaimed
    assert still["status"] != "done"
    assert still["commits"] == []          # A's commit was not recorded


def test_superseded_task_cannot_be_completed(client, project):
    """``supersedes`` flips the DESTINATION task to ``superseded`` (and,
    since BOARDS-PRE-4, clears its ``owner``/lease on both backends -- so the
    ownership term no longer rejects anyone; see the guard contract on
    ``StorageBackend.complete_task``). Before ``TERMINAL_STATUSES`` replaced
    a bare ``status != done`` check, an agent still holding a superseded
    task's owner slug could complete it and silently resurrect replaced
    work. Now: 409 ``already_complete``, naming ``superseded`` (not
    ``done``) in the message, and the task stays ``superseded`` -- it is not
    flipped to ``done``."""
    _make_task(client, key="OLD-1")
    _make_task(client, key="NEW-1")
    rel = client.post(f"{BASE}/NEW-1/relations",
                      json={"target": "OLD-1", "kind": "supersedes"})
    assert rel.status_code == 201, rel.get_json()
    old = client.get(f"{BASE}/OLD-1").get_json()
    assert old["status"] == "superseded"

    resp = client.post(f"{BASE}/OLD-1/complete", json={"commit_sha": "x"})
    assert resp.status_code == 409
    body = resp.get_json()
    assert body["code"] == "already_complete"
    assert body["resource"] == "task:OLD-1"
    assert body["message"] == (
        "Task 'OLD-1' is already 'superseded' — a finished task cannot be "
        "completed. Re-open it with POST /status sending reopen: true first "
        "if that is really what you mean."
    )

    still = client.get(f"{BASE}/OLD-1").get_json()
    assert still["status"] == "superseded"  # NOT flipped to done
    assert still["commits"] == []


def test_owner_via_patch_with_no_lease_still_requires_matching_agent(client, project):
    """The removed ``lease_expires_at IS NULL`` carve-out: a task assigned
    via ``PATCH {"owner": ...}`` (not ``claim-next``) has an ``owner`` but NO
    lease at all. An earlier version of the guard let ANYONE complete such a
    task (no lease to check). Now the ownership term applies regardless of
    whether a lease exists: no ``agent`` asserted -> 409; the matching
    ``agent`` -> 200."""
    _make_task(client, key="G-19")
    patched = client.patch(f"{BASE}/G-19", json={"owner": "alice"})
    assert patched.status_code == 200
    assert patched.get_json()["owner"] == "alice"
    assert patched.get_json()["lease_expires_at"] is None

    no_agent = client.post(f"{BASE}/G-19/complete", json={"commit_sha": "x"})
    assert no_agent.status_code == 409
    assert no_agent.get_json()["code"] == "lease_not_held"

    still = client.get(f"{BASE}/G-19").get_json()
    assert still["owner"] == "alice"
    assert still["status"] != "done"

    ok = client.post(f"{BASE}/G-19/complete",
                     json={"commit_sha": "x", "agent": "alice"})
    assert ok.status_code == 200
    assert ok.get_json()["status"] == "done"


def test_successful_completion_writes_full_side_effects(client, project):
    """The real regression surface of swapping the ORM mutation for a Core
    ``UPDATE`` + ``expire`` (Postgres) / an explicit write (DynamoDB): a
    guarded write that RETURNS 200 must still write everything the old path
    did. Checked entirely through the HTTP surface (no ``db.session``):

    * the ``CommitRef`` is persisted (``commits`` on the re-fetched task),
    * a ``completed`` event is emitted with the right payload,
    * a change-log entry exists at the NEW version,
    * ``version`` is incremented by exactly 1,
    * the returned ``ETag`` matches the new version.

    The per-task lease-HISTORY row (the ``leases`` table backing
    ``uq_one_active_lease``) is not independently observable over HTTP, so
    it is proven indirectly instead of via ``db.session`` (this suite stays
    HTTP-only): if ``close_active_lease`` were skipped, the still-``active``
    history row from THIS claim would collide with the partial unique index
    the moment the task is reopened and re-claimed -- so successfully
    re-claiming a reopened, previously-completed task is itself proof the
    old lease row was closed."""
    _make_task(client, key="G-20")
    claimed = client.post(f"{BASE}/claim-next", json={"agent": "alice"})
    assert claimed.status_code == 200
    before_version = claimed.get_json()["version"]
    head_before = client.get(CHANGES_HEAD).get_json()["cursor"]

    resp = client.post(f"{BASE}/G-20/complete",
                       json={"commit_sha": "sha1", "test_summary": "5 passed",
                             "agent": "alice"})
    assert resp.status_code == 200, resp.get_json()
    body = resp.get_json()
    assert body["version"] == before_version + 1
    assert resp.headers["ETag"] == f'"v{body["version"]}"'
    assert [c["sha"] for c in body["commits"]] == ["sha1"]

    events = client.get(f"{EVENTS}?event_type=completed").get_json()
    matching = [e for e in events if e["task_pubid"] == body["public_id"]]
    assert matching, events
    assert matching[0]["payload"].get("commit_sha") == "sha1"

    changes = client.get(f"{CHANGES}?since=0").get_json()["changes"]
    task_changes = [c for c in changes if c["entity_pubid"] == body["public_id"]]
    assert task_changes, changes
    last = task_changes[-1]
    assert last["op"] == "upsert"
    assert last["version"] == body["version"]

    head_after = client.get(CHANGES_HEAD).get_json()["cursor"]
    assert head_after > head_before

    # Indirect proof the lease-history row was closed (see docstring): reopen
    # and re-claim must succeed, not collide with a still-active history row.
    reopened = client.post(f"{BASE}/G-20/status", json={"status": "todo"})
    assert reopened.status_code == 200
    reclaimed = client.post(f"{BASE}/claim-next", json={"agent": "bob"})
    assert reclaimed.status_code == 200
    assert reclaimed.get_json()["key"] == "G-20"
    assert reclaimed.get_json()["owner"] == "bob"


def test_completion_bumps_updated_at(client, project):
    """``updated_at`` carries ``onupdate=utcnow`` on the Postgres ORM model,
    which does NOT fire automatically on a raw Core ``UPDATE`` unless the
    column is included in the SET list -- ``complete_task`` deliberately
    uses ``sa.update(Task)`` (not ``sa.text``, unlike ``renew_task_lease``)
    specifically so this keeps firing (see the docstring on
    ``PostgresBackend.complete_task``). The DynamoDB adapter writes it
    explicitly. Proves both stay bumped by a successful completion."""
    _make_task(client, key="G-21")
    before = client.get(f"{BASE}/G-21").get_json()
    time.sleep(0.05)

    resp = client.post(f"{BASE}/G-21/complete", json={"commit_sha": "x"})
    assert resp.status_code == 200
    after = resp.get_json()
    assert after["updated_at"] != before["updated_at"]


def test_409_completion_leaves_no_side_effects(client, project):
    """The Postgres rollback and the DynamoDB ``TransactWriteItems`` must be
    genuinely all-or-nothing: a REJECTED completion (409) must not leave any
    partial write behind -- no commit, no ``completed`` event, no
    change-log entry, and ``version`` unchanged. Proven entirely over HTTP:
    the task's own state, the events feed, and the changes-feed head cursor
    (which only advances on a write that actually lands) are all compared
    before/after the rejected call."""
    _make_task(client, key="G-22")
    claimed = client.post(f"{BASE}/claim-next", json={"agent": "alice"})
    assert claimed.status_code == 200
    before = claimed.get_json()
    head_before = client.get(CHANGES_HEAD).get_json()["cursor"]

    resp = client.post(f"{BASE}/G-22/complete",
                       json={"commit_sha": "should-not-land", "agent": "bob"})
    assert resp.status_code == 409

    after = client.get(f"{BASE}/G-22").get_json()
    assert after["version"] == before["version"]
    assert after["status"] == "in_progress"
    assert after["owner"] == "alice"
    assert after["commits"] == []

    events = client.get(f"{EVENTS}?event_type=completed").get_json()
    assert events == []

    head_after = client.get(CHANGES_HEAD).get_json()["cursor"]
    assert head_after == head_before


def test_stale_if_match_wins_over_ownership_conflict(client, project):
    """412 vs 409 ordering: ``_check_version`` (``If-Match``) runs FIRST,
    before the ownership guard's state is even captured (see the guard
    contract on ``StorageBackend.complete_task``) -- deliberately, because
    ``If-Match`` is the caller's explicit precondition and unrelated to
    ownership. A stale ``If-Match`` on a task the caller does NOT own must
    412, not 409."""
    _make_task(client, key="G-23")
    claimed = client.post(f"{BASE}/claim-next", json={"agent": "alice"})
    assert claimed.status_code == 200

    resp = client.post(f"{BASE}/G-23/complete",
                       json={"commit_sha": "x", "agent": "bob"},
                       headers={"If-Match": '"v99"'})
    assert resp.status_code == 412

    still = client.get(f"{BASE}/G-23").get_json()
    assert still["owner"] == "alice"
    assert still["status"] != "done"


def test_agent_and_on_behalf_of_together_is_422(client, project):
    """``agent`` and ``on_behalf_of`` are mutually exclusive assertions --
    sending BOTH is ambiguous (which one is the caller claiming?), so it is
    rejected outright as a 422 rather than silently preferring one."""
    _make_task(client, key="G-24")
    resp = client.post(f"{BASE}/G-24/complete",
                       json={"commit_sha": "x", "agent": "alice",
                             "on_behalf_of": "bob"})
    assert resp.status_code == 422

    still = client.get(f"{BASE}/G-24").get_json()
    assert still["status"] != "done"


def test_no_agent_message_names_owner_and_does_not_render_none(client, project):
    """The ``agent is None`` branch of ``LeaseNotHeld.for_completion``: this
    is reachable on the DEFAULT local config (auth off, no ``agent`` sent),
    so it is the FIRST 409 message a human is likely to see, and it must
    name the actual owner without literally rendering the Python value
    ``None`` into the sentence."""
    _make_task(client, key="G-25")
    claimed = client.post(f"{BASE}/claim-next", json={"agent": "alice"})
    assert claimed.status_code == 200

    resp = client.post(f"{BASE}/G-25/complete", json={"commit_sha": "x"})
    assert resp.status_code == 409
    body = resp.get_json()
    assert body["code"] == "lease_not_held"
    assert body["message"] == (
        "Task 'G-25' is owned by 'alice' and the request asserted no "
        "agent, so it cannot be completed. Send 'agent' naming yourself "
        "as the owner, or 'on_behalf_of' naming the current owner, or "
        "re-claim it with claim-next."
    )
    assert "None" not in body["message"]

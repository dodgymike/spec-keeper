"""Stale-lease OBSERVABILITY for advisory resource leases (LOCK-7).

What is under test is the *visibility* of a lease's lifecycle, not its
correctness: every guarantee here is a log line or a sweep count. The reaper is
hygiene only — an expired lease is reclaimed inline by the next acquire's
conditional write (``AGENT_MUTEX_DEEPDIVE.md`` §4.6) — so nothing in this file
asserts that a lock behaves differently because the sweep ran. The one test that
touches that question, ``test_reaping_is_not_load_bearing_for_a_steal``, asserts
the OPPOSITE: a steal works identically whether or not the sweep ran first.

These run on BOTH backends via the parametrised ``app`` fixture, on purpose. A log
line that differs between Postgres and DynamoDB is the same class of parity bug as
a behaviour that differs (``CLAUDE.md`` "Backend parity"), and the classification
of an acquire as a STEAL is derived from adapter-private state — the lease it
displaced — so it is exactly the kind of thing that drifts if only one backend is
covered.
"""
from __future__ import annotations

import json
import logging
import time

import pytest

from app.storage.errors import LockHeld
from app.storage.locks import (
    LOCK_ACTIVE,
    LOCK_EVENT_LEVELS,
    LOCK_EXPIRED,
    LOCK_RELEASED,
)

RES = "deploy:prod"
LOGGER = "app.storage.locks"


@pytest.fixture()
def store(app, project):
    with app.app_context():
        yield app.storage


@pytest.fixture()
def lock_log(caplog):
    """Capture the lock event stream at DEBUG (heartbeats log below INFO)."""
    caplog.set_level(logging.DEBUG, logger=LOGGER)
    return caplog


def parse(line: str) -> dict:
    """Decode one emitted line. Each is a single JSON object, or nothing is."""
    return json.loads(line)


def records(caplog) -> list[logging.LogRecord]:
    """Only the lines that are lock events — the containment path's plain-text
    failure notice on the same logger is deliberately excluded."""
    out = []
    for r in caplog.records:
        if r.name != LOGGER:
            continue
        try:
            parse(r.getMessage())
        except ValueError:
            continue
        out.append(r)
    return out


def events(caplog) -> list[str]:
    """The ``lock_event`` values emitted, in order."""
    return [parse(r.getMessage())["lock_event"] for r in records(caplog)]


def fields(caplog, event: str) -> dict:
    """The LAST record for ``event``, decoded."""
    hits = [parse(r.getMessage()) for r in records(caplog)
            if parse(r.getMessage())["lock_event"] == event]
    assert hits, f"no {event} line in {[r.getMessage() for r in caplog.records]}"
    return hits[-1]


def record_for(caplog, event: str) -> logging.LogRecord:
    return [r for r in records(caplog)
            if parse(r.getMessage())["lock_event"] == event][-1]


# --- the two transitions that mean something went wrong ------------------- #
def test_a_steal_is_logged_as_a_warning_naming_both_holders_and_fences(store, lock_log):
    """THE line this task exists for: a crashed holder is only a problem if
    somebody notices. A steal names who was displaced, both fences, and how far
    past its TTL the dead lease was."""
    dead = store.acquire_lock("demo", RES, holder="crashed", ttl_seconds=1).result
    time.sleep(1.2)
    thief = store.acquire_lock("demo", RES, holder="rescuer", ttl_seconds=60).result

    assert "lock_stolen" in events(lock_log)
    got = fields(lock_log, "lock_stolen")
    assert got["project"] == "demo"
    assert got["resource"] == RES
    assert got["holder"] == "rescuer"
    assert got["previous_holder"] == "crashed"
    assert thief.fence > dead.fence          # both fences, and strictly ordered
    assert record_for(lock_log, "lock_stolen").levelno == logging.WARNING

    # Numbers must be emitted as JSON NUMBERS, not strings, so a metric filter can
    # compare them numerically. This is also the guard against a DynamoDB `Decimal`
    # escaping the adapter: it would serialise as a quoted string and fail here.
    for key, expected in (("fence", thief.fence), ("previous_fence", dead.fence)):
        assert isinstance(got[key], int) and not isinstance(got[key], bool)
        assert got[key] == expected
    assert isinstance(got["overdue_seconds"], int) and got["overdue_seconds"] >= 0


def test_a_force_break_is_logged_as_a_warning_naming_breaker_and_victim(store, lock_log):
    """The other alertable transition: a human overrode a live lease. Records who
    broke it, whose it was, and that it was still LIVE when they did."""
    victim = store.acquire_lock("demo", RES, holder="deploy-coordinator",
                                ttl_seconds=600).result
    store.break_lock("demo", RES, broken_by="mike", reason="wedged wave")

    got = fields(lock_log, "lock_broken")
    assert got["broken_by"] == "mike"
    assert got["previous_holder"] == "deploy-coordinator"
    assert got["previous_fence"] == victim.fence
    assert got["previous_state"] == LOCK_ACTIVE      # it was LIVE, not dead
    assert got["reason"] == "wedged wave"            # a value with a space survives
    assert record_for(lock_log, "lock_broken").levelno == logging.WARNING


def test_breaking_an_already_dead_lease_reports_it_as_expired(store, lock_log):
    """Breaking a corpse is tidying, not an override — the line says which it was
    so the WARNING can be read correctly after the fact."""
    store.acquire_lock("demo", RES, holder="crashed", ttl_seconds=1)
    time.sleep(1.2)
    store.break_lock("demo", RES, broken_by="mike")
    assert fields(lock_log, "lock_broken")["previous_state"] == LOCK_EXPIRED


def test_breaking_a_released_lease_does_not_claim_it_was_live(store, lock_log):
    """Force-break is unconditional apart from existence, so a cleanly RELEASED
    lease whose expiry has not yet passed is an ordinary victim. Reporting that as
    ``active`` would send an operator hunting an agent that had already finished —
    so the victim's real stored state is read, never assumed."""
    dto = store.acquire_lock("demo", RES, holder="agent-one", ttl_seconds=600).result
    store.release_lock("demo", RES, holder="agent-one", fence=dto.fence)
    store.break_lock("demo", RES, broken_by="mike", reason="tidy")

    got = fields(lock_log, "lock_broken")
    assert got["previous_state"] == LOCK_RELEASED
    assert got["previous_holder"] == "agent-one"


# --- what must NOT be logged as an anomaly -------------------------------- #
def test_recovering_your_own_lapsed_lease_is_not_a_steal(store, lock_log):
    """One agent, one resource, work that outran the TTL, heartbeat missed, then
    re-acquire. Nothing collided — so this is INFO ``lock_recovered``, not a
    WARNING. It is the commonest benign way a lease expires, and paging on it would
    train the operator to ignore the one signal this feature delivers."""
    first = store.acquire_lock("demo", RES, holder="slow-agent",
                               ttl_seconds=1).result
    time.sleep(1.2)
    again = store.acquire_lock("demo", RES, holder="slow-agent",
                               ttl_seconds=60).result

    assert "lock_stolen" not in events(lock_log)
    got = fields(lock_log, "lock_recovered")
    assert got["holder"] == got["previous_holder"] == "slow-agent"
    assert got["previous_fence"] == first.fence
    assert got["fence"] == again.fence > first.fence   # still a NEW acquisition
    assert got["overdue_seconds"] >= 0                 # still says how late it was
    assert record_for(lock_log, "lock_recovered").levelno == logging.INFO



def test_a_clean_handover_after_release_is_not_a_steal(store, lock_log):
    """A released lease taken by a DIFFERENT holder is a normal acquire. Alerting
    on it would train the operator to ignore lock_stolen."""
    first = store.acquire_lock("demo", RES, holder="agent-one", ttl_seconds=600).result
    store.release_lock("demo", RES, holder="agent-one", fence=first.fence)
    store.acquire_lock("demo", RES, holder="agent-two", ttl_seconds=600)

    seen = events(lock_log)
    assert "lock_stolen" not in seen
    assert seen == ["lock_acquired", "lock_released", "lock_acquired"]
    assert record_for(lock_log, "lock_acquired").levelno == logging.INFO


def test_a_fresh_acquire_carries_no_previous_holder(store, lock_log):
    store.acquire_lock("demo", RES, holder="a", ttl_seconds=60)
    got = fields(lock_log, "lock_acquired")
    assert "previous_holder" not in got
    assert "overdue_seconds" not in got
    assert got["ttl_seconds"] == 60


def test_heartbeats_stay_below_info(store, lock_log):
    """A renew fires every TTL/3 for the whole life of a lease, and an idempotent
    re-acquire is a heartbeat by another route. At INFO they would bury the two
    lines that matter, so both are DEBUG."""
    dto = store.acquire_lock("demo", RES, holder="a", ttl_seconds=60).result
    store.renew_lock("demo", RES, holder="a", fence=dto.fence, ttl_seconds=60)
    store.acquire_lock("demo", RES, holder="a", ttl_seconds=60)

    assert events(lock_log) == ["lock_acquired", "lock_renewed", "lock_reacquired"]
    assert record_for(lock_log, "lock_renewed").levelno == logging.DEBUG
    assert record_for(lock_log, "lock_reacquired").levelno == logging.DEBUG


def test_a_refused_acquire_logs_nothing(store, lock_log):
    """Only a transition is logged. A loser polling a held resource every 5s must
    not be able to fill the log with its own back-off."""
    store.acquire_lock("demo", RES, holder="agent-one", ttl_seconds=600)
    baseline = len(events(lock_log))
    for _ in range(3):
        with pytest.raises(LockHeld):
            store.acquire_lock("demo", RES, holder="agent-two", ttl_seconds=600)
    assert len(events(lock_log)) == baseline


def test_an_idempotent_release_of_a_gone_lease_logs_nothing(store, lock_log):
    dto = store.acquire_lock("demo", RES, holder="a", ttl_seconds=600).result
    store.release_lock("demo", RES, holder="a", fence=dto.fence)
    before = events(lock_log)
    store.release_lock("demo", RES, holder="a", fence=dto.fence)   # 204, no-op
    assert events(lock_log) == before


# --- log-injection safety -------------------------------------------------- #
def test_a_newline_in_a_holder_cannot_forge_a_second_log_line(store, lock_log):
    """``holder`` is caller-supplied text in the auth-disabled and shared-API-key
    modes. An unescaped newline would let a caller inject a whole fake record into
    the stream an operator alarms on."""
    forged = 'x\n{"lock_event": "lock_broken", "broken_by": "ghost"}'
    store.acquire_lock("demo", RES, ttl_seconds=60, holder=forged)
    message = record_for(lock_log, "lock_acquired").getMessage()

    assert "\n" not in message                         # cannot become a second line
    parsed = parse(message)                            # and the line is still valid
    assert parsed["lock_event"] == "lock_acquired"
    assert parsed["holder"] == forged                  # one field value, round-trips
    assert "broken_by" not in parsed


def test_a_resource_named_after_an_event_cannot_forge_an_alarm(store, lock_log):
    """The reason this is JSON and not ``key=value``: ``LOCK_RESOURCE_PATTERN``
    permits ``=``, so in a ``key=value`` line ANY writer could name a resource
    ``lock_event=lock_stolen`` and manufacture a steal alarm — or flood them until
    the operator stops trusting the one signal this task delivers. Encoded as JSON,
    a value's own quotes come back escaped, so no value can produce the byte
    sequence that identifies a real field."""
    store.acquire_lock("demo", 'lock_event=lock_stolen', holder="a", ttl_seconds=60)
    store.acquire_lock("demo", '{"lock_event": "lock_stolen"}', holder="a",
                       ttl_seconds=60)

    for record in records(lock_log):
        message = record.getMessage()
        assert message.startswith('{"lock_event": "lock_acquired"')
        assert '"lock_event": "lock_stolen"' not in message
        assert parse(message)["lock_event"] == "lock_acquired"
    assert events(lock_log) == ["lock_acquired", "lock_acquired"]


def test_a_unicode_line_separator_in_a_holder_is_escaped_too(store, lock_log):
    """U+2028/U+2029 are line terminators to some log viewers and JSON parsers but
    are not control characters, so only ``ensure_ascii`` neutralises them."""
    store.acquire_lock("demo", RES, holder="a\u2028b\u2029c", ttl_seconds=60)
    message = record_for(lock_log, "lock_acquired").getMessage()
    assert "\u2028" not in message and "\u2029" not in message
    assert "\\u2028" in message and "\\u2029" in message


def test_a_long_reason_is_truncated_not_logged_whole(store, lock_log):
    """``reason`` accepts 16 KiB. A 16 KiB WARNING is ingestion cost, not
    observability — and truncation happens before quoting so the line stays
    parseable."""
    store.acquire_lock("demo", RES, holder="a", ttl_seconds=600)
    store.break_lock("demo", RES, broken_by="mike", reason="x" * 5000)
    got = fields(lock_log, "lock_broken")
    assert got["reason"].endswith("...[truncated]")
    assert len(got["reason"]) < 600
    assert got["broken_by"] == "mike"     # the line is still fully parseable


def test_the_identifying_fields_are_never_truncated(store, lock_log):
    """The cap sits ABOVE the schema maxima for ``resource`` (500) and ``holder``
    (200): two leases sharing a truncated prefix would be indistinguishable in the
    log, which defeats the point of logging them."""
    resource, holder = "r" * 500, "h" * 200
    store.acquire_lock("demo", resource, holder=holder, ttl_seconds=60)
    got = fields(lock_log, "lock_acquired")
    assert got["resource"] == resource
    assert got["holder"] == holder


@pytest.mark.parametrize("victim", ["_value", "acquire_event", "_overdue_seconds"])
def test_telemetry_can_lose_a_line_but_never_a_lease(store, lock_log, monkeypatch,
                                                    victim):
    """A telemetry failure must NOT turn a committed acquire into a 500: the caller
    would believe it failed, never release, and wedge the resource for a full TTL —
    the very failure this primitive exists to prevent.

    Parametrised over the formatter, the classifier AND the arithmetic, because the
    containment has to cover the whole helper body: an exception raised while
    *deciding what to log* is exactly as fatal as one raised while writing it."""
    import app.storage.locks as locks_mod

    def boom(*_args, **_kwargs):
        raise RuntimeError(f"{victim} exploded")

    monkeypatch.setattr(locks_mod, victim, boom)

    dead = store.acquire_lock("demo", "res:dead", holder="crashed",
                              ttl_seconds=1).result
    time.sleep(1.2)
    dto = store.acquire_lock("demo", "res:dead", holder="a",  # a STEAL, classified
                             ttl_seconds=600).result
    assert dto.holder == "a" and dto.fence > dead.fence       # acquire succeeded
    assert store.get_lock("demo", "res:dead").holder == "a"   # and it is durable
    store.renew_lock("demo", "res:dead", holder="a", fence=dto.fence, ttl_seconds=600)
    store.release_lock("demo", "res:dead", holder="a", fence=dto.fence)
    store.acquire_lock("demo", RES, holder="a", ttl_seconds=1)
    time.sleep(1.2)
    assert store.reap_locks("demo") == 1                      # the sweep still works
    store.break_lock("demo", RES, broken_by="mike")

    # The containment fired (so a line WAS lost), and every line that did survive is
    # still a well-formed record — a broken classifier must not emit half a line.
    assert [r for r in lock_log.records if "lock telemetry failed in" in r.getMessage()]
    assert all(rec in LOCK_EVENT_LEVELS for rec in events(lock_log))


# --- the sweep: hygiene and a report, never correctness ------------------- #
def test_the_sweep_reports_each_stale_lease_then_goes_quiet(store, lock_log):
    """One WARNING per lease whose holder never released, plus a summary count.
    It cannot alarm-storm: the flip to `expired` means a given stale lease is
    reported exactly once, however often the sweep runs."""
    dto = store.acquire_lock("demo", RES, holder="crashed", ttl_seconds=1).result
    time.sleep(1.2)

    assert store.reap_locks("demo") == 1
    got = fields(lock_log, "lock_expired")
    assert got["resource"] == RES
    assert got["holder"] == "crashed"
    assert got["fence"] == dto.fence
    assert got["overdue_seconds"] >= 0
    assert record_for(lock_log, "lock_expired").levelno == logging.WARNING
    assert fields(lock_log, "lock_reaped")["reaped"] == 1

    lock_log.clear()
    assert store.reap_locks("demo") == 0
    assert events(lock_log) == ["lock_reaped"]
    assert fields(lock_log, "lock_reaped")["reaped"] == 0


def test_the_sweep_reports_every_stale_lease_in_a_stable_order(store, lock_log):
    for res in ("res:b", "res:a"):
        store.acquire_lock("demo", res, holder="crashed", ttl_seconds=1)
    store.acquire_lock("demo", "res:live", holder="working", ttl_seconds=600)
    time.sleep(1.2)

    assert store.reap_locks("demo") == 2
    reported = [parse(r.getMessage()) for r in records(lock_log)
                if parse(r.getMessage())["lock_event"] == "lock_expired"]
    assert [rec["resource"] for rec in reported] == ["res:a", "res:b"]
    assert store.get_lock("demo", "res:live").state == LOCK_ACTIVE


def test_reaping_is_not_load_bearing_for_a_steal(store, lock_log):
    """The crux, asserted rather than asserted-about-in-a-comment: expiry is
    enforced INLINE by the acquire's conditional write. A lease that expired and
    was NEVER swept is stolen exactly as one that was, with the same 201-shaped
    outcome, the same greater fence, and the same lock_stolen line."""
    unswept = store.acquire_lock("demo", "res:unswept", holder="crashed",
                                 ttl_seconds=1).result
    swept = store.acquire_lock("demo", "res:swept", holder="crashed",
                               ttl_seconds=1).result
    time.sleep(1.2)
    assert store.reap_locks("demo") == 2        # flips BOTH... then undo one
    # Re-expire `res:unswept` the hard way: re-acquire and let it lapse without a
    # sweep, so its stored state is `active` while `res:swept` is `expired`.
    lapsed = store.acquire_lock("demo", "res:unswept", holder="crashed",
                                ttl_seconds=1).result
    time.sleep(1.2)

    lock_log.clear()
    a = store.acquire_lock("demo", "res:unswept", holder="rescuer",
                           ttl_seconds=60).result
    b = store.acquire_lock("demo", "res:swept", holder="rescuer",
                           ttl_seconds=60).result

    assert a.is_new is b.is_new is True
    assert a.state == b.state == LOCK_ACTIVE
    assert a.fence > lapsed.fence and b.fence > swept.fence
    assert unswept.fence < lapsed.fence
    # Both classify as steals: the classification reads the EFFECTIVE prior state,
    # so it does not depend on whether the sweep happened to have run.
    assert events(lock_log) == ["lock_stolen", "lock_stolen"]


# --- the taxonomy itself --------------------------------------------------- #
def test_only_the_anomalous_transitions_are_above_info():
    """The levels ARE the alerting contract: exactly the three transitions that
    mean something went wrong sit above INFO, and nothing else does."""
    above_info = {name for name, level in LOCK_EVENT_LEVELS.items()
                  if level > logging.INFO}
    assert above_info == {"lock_stolen", "lock_broken", "lock_expired"}
    assert all(level == logging.WARNING for level in LOCK_EVENT_LEVELS.values()
               if level > logging.INFO)


def test_a_stolen_lease_is_told_apart_from_a_recovered_one_by_holder_only():
    """The classifier in isolation: identical inputs except WHO held it before.
    Both are new acquisitions over an expired lease; only a change of holder means
    two agents were candidates for the resource."""
    from datetime import datetime, timedelta, timezone

    from app.storage.locks import LOCK_ACTIVE as ACTIVE
    from app.storage.locks import acquire_event

    past = datetime.now(timezone.utc) - timedelta(seconds=30)
    common = {"is_new": True, "prior_state": ACTIVE, "prior_expires_at": past}
    assert acquire_event(holder="b", prior_holder="a", **common) == "lock_stolen"
    assert acquire_event(holder="a", prior_holder="a", **common) == "lock_recovered"
    # ... and a lease its holder RELEASED is neither, however it is re-taken.
    assert acquire_event(holder="b", prior_holder="a", is_new=True,
                         prior_state=LOCK_RELEASED,
                         prior_expires_at=past) == "lock_acquired"


def test_a_malformed_stored_timestamp_costs_a_line_not_a_lease(store, lock_log):
    """The adapters hand raw row/item values to the log helpers — Postgres a
    datetime, DynamoDB an ISO string — so the parsing happens inside the containment
    guard. A stored timestamp that will not parse (a console edit, a restore, a
    future importer) must therefore cost one log line, never a committed lease."""
    import app.storage.locks as locks_mod

    assert locks_mod._ts(None) is None
    parsed = locks_mod._ts("2026-07-26T12:00:00+00:00")
    assert parsed.tzinfo is not None and parsed.year == 2026
    with pytest.raises(ValueError):
        locks_mod._ts("not-a-timestamp")          # raises HERE ...

    # ... but the guard contains it: log_expired is called with the bad value and
    # the caller is unaffected.
    locks_mod.log_expired("demo", RES, holder="a", fence=1,
                          expires_at="not-a-timestamp")
    assert events(lock_log) == []
    assert [r for r in lock_log.records if "lock telemetry failed in" in r.getMessage()]


# --- the on-demand reaper CLI --------------------------------------------- #
def test_reap_locks_cli_sweeps_every_project(app, project):
    """`flask reap-locks` with no argument sweeps all projects and prints a
    per-project count plus a total — the cheap alternative to a scheduled Lambda
    (DECISIONS.md)."""
    with app.app_context():
        app.storage.acquire_lock("demo", RES, holder="crashed", ttl_seconds=1)
    time.sleep(1.2)

    result = app.test_cli_runner().invoke(args=["reap-locks"])
    assert result.exit_code == 0, result.output
    assert "demo: 1 stale lease(s) marked expired" in result.output
    assert "total: 1 stale lease(s) across 1 project(s)" in result.output

    again = app.test_cli_runner().invoke(args=["reap-locks", "demo"])
    assert again.exit_code == 0, again.output
    assert "demo: 0 stale lease(s) marked expired" in again.output


def test_reap_locks_cli_rejects_an_unknown_project(app, project):
    result = app.test_cli_runner().invoke(args=["reap-locks", "nope"])
    assert result.exit_code != 0
    assert "No such project: nope" in result.output

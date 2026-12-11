"""Transactional service helpers for the concurrency-critical operations.

These encapsulate the two patterns that make the server collision-proof:

* ``reserve_number`` — atomic ``INSERT ... ON CONFLICT DO UPDATE ... RETURNING``
  upsert on the ``counters`` table. The composite primary key serialises
  concurrent callers at the row level, so each gets a distinct, monotonically
  increasing value. (This kills the "two agents both grabbed 024" bug.)

* ``claim_next_task`` — ``SELECT ... FOR UPDATE SKIP LOCKED LIMIT 1`` dequeue.
  Concurrent claimers never see the same row; they skip locked rows and take
  the next, so N agents calling at once receive N distinct tasks (or none).
"""
from __future__ import annotations

from datetime import timedelta

import sqlalchemy as sa
from flask import current_app
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import selectinload

from .extensions import db
from .models import (
    CLAIMABLE_STATUSES,
    Change,
    Epic,
    Event,
    Lease,
    LeaseState,
    Priority,
    ProjectMember,
    RESERVATION_VALUE_UQ,
    Reservation,
    StatusInterval,
    Tag,
    Task,
    TaskStatus,
    TimeEntry,
    _uuid,
    utcnow,
)
from .specmd import (ParsedSpec, resolve_import_positions, validate_doc_task,
                     validate_parsed_task)
from .storage.base import RESERVE_OCCUPIED_MAX_ATTEMPTS, reserve_occupied_message
from .storage import authorship as AUTH
from .storage.changelog import CHANGELOG_NAMESPACE
from .storage import status_clock as SC
from .storage import timers as T
from .storage.base import TIMER_MAX_RUNNERS_PER_TASK
from .storage import clients as CL
from .storage.errors import BackendUnavailable, Conflict, InvalidInput, VersionConflict
from .storage.locks import LOCK_FENCE_NAMESPACE


def log_event(project_id: int, event_type: str, agent=None, task_id=None,
              message=None, payload=None, *, agent_sub=AUTH.DERIVE) -> Event:
    """Append an immutable event to the project's stream.

    L8 (ACCESS-7): ``agent`` is stored as asserted (unchanged); the verified
    caller's sub is ``agent_sub`` on every event type, the one Postgres
    chokepoint (``storage.authorship``). ``agent_sub=`` is for a trusted
    out-of-request copier only."""
    event = Event(
        project_id=project_id, event_type=event_type, agent=agent,
        agent_sub=AUTH.event_agent_sub(agent_sub), task_id=task_id,
        message=message, payload=payload or {},
    )
    db.session.add(event)
    return event

def _next_change_seq(project_id: int) -> int:
    """Allocate the next per-project change-log ``seq`` via the SAME atomic counter
    upsert that backs collision-proof reservation (namespace ``changelog``). Runs in
    the caller's transaction, so the seq bump and the change row commit/roll back
    together — never read-max-plus-one."""
    stmt = (
        sa.text(
            """
            INSERT INTO counters (project_id, namespace, current_value)
            VALUES (:pid, :ns, 1)
            ON CONFLICT (project_id, namespace)
            DO UPDATE SET current_value = counters.current_value + 1
            RETURNING current_value
            """
        )
        .bindparams(pid=project_id, ns=CHANGELOG_NAMESPACE)
    )
    return int(db.session.execute(stmt).scalar_one())


def _next_lock_fence(project_id: int) -> int:
    """Allocate the next monotonic resource-lease fence via the SAME atomic counter
    upsert (namespace ``lock-fence``) — the ``_next_change_seq`` pattern, verbatim.

    Deliberately NOT ``reserve_number()``: that writes a Reservation audit row and
    an Event per call, so every acquire (including every failed retry) would
    pollute ``GET /reservations``. Runs in the caller's transaction, so a lost
    acquire rolls the bump back. Never read-max-plus-one.

    Fences are monotonic but not dense per resource — the counter is
    project-global, and a lost acquire or an idempotent re-acquire consumes a
    value it does not use. That is fine: fencing only needs the fence to strictly
    INCREASE across successive acquisitions of the same resource."""
    stmt = (
        sa.text(
            """
            INSERT INTO counters (project_id, namespace, current_value)
            VALUES (:pid, :ns, 1)
            ON CONFLICT (project_id, namespace)
            DO UPDATE SET current_value = counters.current_value + 1
            RETURNING current_value
            """
        )
        .bindparams(pid=project_id, ns=LOCK_FENCE_NAMESPACE)
    )
    return int(db.session.execute(stmt).scalar_one())


def record_change(project_id: int, entity_type: str, entity_pubid: str, op: str,
                  *, version: int | None = None, snapshot: dict | None = None) -> Change:
    """Append one change-log entry (UI-DELTA) inside the current transaction.

    The entry is NOT committed here — the caller's mutation owns the transaction, so
    the change entry and the entity write are atomic (a rollback drops both). ``seq``
    is the monotonic per-project cursor; ``snapshot`` is the entity's lean DTO for
    ``op=upsert`` and ``None`` for ``op=delete`` (a tombstone)."""
    seq = _next_change_seq(project_id)
    change = Change(
        project_id=project_id, seq=seq, entity_type=entity_type,
        entity_pubid=entity_pubid, op=op, version=version, snapshot=snapshot,
        occurred_at=utcnow(),
    )
    db.session.add(change)
    return change


# Lower index == higher priority. Tasks with no priority sort last.
_PRIORITY_ORDER = {Priority.P0: 0, Priority.P1: 1, Priority.P2: 2, Priority.P3: 3}


def reserve_number(project_id: int, namespace: str, reserved_by=None,
                   task_id=None, note=None, initial_value: int = 0) -> Reservation:
    """Atomically allocate the next number in ``namespace`` for the project.

    ``initial_value`` SEEDS a brand-new namespace: it is the highest number
    already in use outside the server, so the first value handed back is
    ``initial_value + 1`` (the default 0 reproduces the historic "starts at 1").

    The seed can only ever apply to a namespace that does not yet exist, and
    that is *structural*, not a convention: ``:seed + 1`` appears ONLY in the
    INSERT arm of the upsert. The ON CONFLICT arm — the one taken whenever the
    counter already exists — cannot see the seed at all, so an ``initial_value``
    on an established namespace is silently ignored and the counter can never
    move backwards. Still exactly ONE atomic statement, so two racing
    first-callers with different seeds get distinct values: whichever INSERTs
    first wins the seed, the loser falls into the increment arm.

    RES-1 P1-A: the upsert above can allocate a value that collides with a
    pre-existing (orphaned) ``Reservation`` audit row — e.g. the counter row is
    absent (deleted, or never created) while numbers 1..N were already handed
    out by some other means. That trips ``uq_reservation_value`` on the INSERT
    below. The loop retries the WHOLE upsert-plus-audit-insert a bounded
    number of times so a shallow occupied range self-heals within one call,
    instead of bricking the namespace forever.

    Transaction shape (RES-1 P1-1/P1-2): attempt 0 runs the upsert on the
    caller's own ``db.session`` and does NOT commit — it is byte-for-byte the
    historic single-transaction path, so the happy path costs exactly one
    commit (the caller's), owned by the caller, same as before this retry loop
    existed. Only on a RETRY (attempt >= 1, i.e. only after attempt 0's audit
    insert has already collided and been rolled back) does the bump run in an
    AUTONOMOUS transaction on its own connection (``db.engine.begin()``), so
    it commits independently of the request session and survives the
    subsequent audit-row rollback. This function is otherwise
    transaction-neutral: it never commits or otherwise disturbs the caller's
    ambient session, so any future caller holding a pending write of its own
    is safe to call this.

    Deliberate consequence: a crash between a retry's bump-commit and its
    audit-row insert burns a number (a contiguity GAP, never a duplicate or a
    rewind) — the identical trade-off ``app/storage/dynamo.py``'s
    ``reserve_number`` already documents in its "Safe-window note (SLS-13)"
    comment for its own split ADD-then-transact. Reservations are an
    append-only allocator where a gap is harmless; this ALIGNS Postgres with
    DynamoDB rather than diverging from it.
    """
    stmt = (
        sa.text(
            """
            INSERT INTO counters (project_id, namespace, current_value)
            VALUES (:pid, :ns, :seed + 1)
            ON CONFLICT (project_id, namespace)
            DO UPDATE SET current_value = counters.current_value + 1
            RETURNING current_value
            """
        )
        .bindparams(pid=project_id, ns=namespace, seed=initial_value)
    )

    for attempt in range(RESERVE_OCCUPIED_MAX_ATTEMPTS):
        if attempt == 0:
            value = db.session.execute(stmt).scalar_one()
        else:
            # Autonomous transaction, own connection: commits independently
            # of db.session so it survives the rollback below.
            with db.engine.begin() as conn:
                value = conn.execute(stmt).scalar_one()

        reservation = Reservation(
            project_id=project_id,
            namespace=namespace,
            value=value,
            reserved_by=reserved_by,
            task_id=task_id,
            note=note,
        )
        db.session.add(reservation)
        log_event(project_id, "reserved", agent=reserved_by, task_id=task_id,
                  message=f"reserved {namespace} #{value}",
                  payload={"namespace": namespace, "value": value})
        try:
            db.session.flush()
            return reservation
        except IntegrityError as exc:
            constraint = getattr(getattr(exc.orig, "diag", None),
                                 "constraint_name", None)
            if constraint != RESERVATION_VALUE_UQ:
                # Not the value-collision we retry for (e.g. the task_id FK) —
                # propagate unchanged rather than retry and mask it behind a
                # misleading 409.
                db.session.rollback()
                raise
            db.session.rollback()  # rolls back ONLY the failed audit insert
            current_app.logger.warning(
                "reserve_number: namespace=%s attempt=%d value=%d collided "
                "with an existing reservation; retrying",
                namespace, attempt, value,
            )

    current_app.logger.warning(
        "reserve_number: namespace=%s exhausted %d attempts (last value=%d); "
        "returning 409",
        namespace, RESERVE_OCCUPIED_MAX_ATTEMPTS, value,
    )
    raise Conflict(reserve_occupied_message(namespace, RESERVE_OCCUPIED_MAX_ATTEMPTS))


def apply_status_change(task: Task, new_status, *, source: str, now,
                        project_slug: str | None = None,
                        label_hint: str | None = None) -> None:
    """Set ``task.status`` and write its status clock + closed interval in the
    CURRENT transaction (STATUSLOG-2; the contract is ``storage.status_clock``).

    Call it with the task row LOCKED (every caller holds ``FOR UPDATE`` / ``FOR
    NO KEY UPDATE`` / ``SKIP LOCKED``) and BEFORE bumping ``task.version``: the
    pre-transition version is the interval's identity. ``new_status=None``
    closes the open interval for a DELETE (``to_status`` NULL); the caller then
    deletes the row. A no-op when the status does not change.

    The interval is an ``INSERT ... ON CONFLICT DO NOTHING`` on
    ``uq_status_intervals_task_version``: a second interval for the same
    ``(task, version)`` means another writer already transitioned FROM this
    version, i.e. what we read is stale, so roll back and 412 rather than 500."""
    upd = SC.transition(
        project=project_slug or str(task.project_id), task_pubid=task.public_id,
        epic_key=task_epic_key(task),
        from_status=task.status, to_status=new_status,
        task_version=task.version, entered_at=task.status_entered_at,
        entered_status=task.status_entered_status, seconds=task.status_seconds,
        now=now, source=source, actor=SC.current_actor(label_hint))
    from_status = task.status
    if new_status is not None:
        task.status = TaskStatus(new_status)
        # TIME-5 (H10): stop/start timers in this same transaction, under the
        # caller's row lock. A delete (new_status None) runs the stopper itself.
        apply_timer_rules(task, from_status, new_status, project_slug=project_slug)
    if upd is None:
        return
    if new_status is not None:
        task.status_entered_at = upd.status_entered_at
        task.status_entered_status = upd.status_entered_status
        task.status_seconds = upd.status_seconds
    if upd.interval is not None:
        insert_status_interval(task.project_id,
                               None if new_status is None else task.id,
                               upd.interval)


# --------------------------------------------------------------------------- #
# TIME-5: automatic timer start/stop inside the status transaction (H10)
# --------------------------------------------------------------------------- #
def _aware(dt):
    from datetime import timezone
    return dt.astimezone(timezone.utc) if dt is not None else None


def close_time_entry(row: TimeEntry, at) -> None:
    """Close a running row: ``max(now, started_at)``, or the cap (``source=cap``)."""
    end, is_cap = T.close_at(_aware(row.started_at), at)
    row.ended_at = end
    if is_cap:
        row.source = "cap"
    row.version = int(row.version) + 1
    row.updated_at = at


def stop_task_timers(task_id: int, at) -> int:
    """THE STOPPER (TIME-3): close every running entry on the task. The caller
    holds the task row lock (``FOR UPDATE`` or ``FOR NO KEY UPDATE``), which
    conflicts with start's ``FOR NO KEY UPDATE``, so the set read here is
    complete. Each running row is locked too, so a concurrent switch that
    closes it first is seen (READ COMMITTED re-check) and skipped."""
    rows = db.session.execute(
        sa.select(TimeEntry).where(TimeEntry.task_id == task_id,
                                   TimeEntry.ended_at.is_(None))
        .order_by(TimeEntry.id)
        .with_for_update().execution_options(populate_existing=True)
    ).scalars().all()
    for row in rows:
        close_time_entry(row, at)
    if rows:
        db.session.flush()
    return len(rows)


def auto_start_timer(task: Task, starter: tuple, at, *, project_slug=None) -> bool:
    """Start ``starter``'s timer on ``task`` (``source=auto``), switching from
    any timer they run elsewhere, in the CURRENT transaction. The caller holds
    the task row lock, which serialises this against ``start_timer`` and every
    stopper on the task, so the runner count is exact.

    Never refuses the status change for a timer reason: already timing this
    task -> nothing; the per-task runner cap reached -> nothing (logged).
    A lost H9 race (the person's own concurrent start elsewhere committed
    after our read) re-reads and retries, bounded like ``start_timer``.
    Returns True when an entry was started.

    cfd836f3: the starter's membership row, when there is one, is taken FOR KEY
    SHARE BEFORE their running row (lock order task, membership, entry; a
    removal takes membership, entry, and never the task, so no cycle). A
    removal holding it makes us wait and then find no row. No row: no timer
    (the move still commits). aa9c96e0 (human decision 2026-11-19): that holds
    for EVERY starter, a global admin and an isolation-off caller included;
    only a member of the project gets an automatic timer."""
    sub, label = starter
    member = db.session.execute(
        sa.select(ProjectMember.id).where(ProjectMember.project_id == task.project_id,
                                          ProjectMember.principal_sub == sub)
        .with_for_update(read=True, key_share=True)
    ).first()
    if member is None:
        T.auto_start_skipped("not_member", project=str(project_slug),
                             task_pubid=str(task.public_id))
        return False
    for _attempt in range(T.START_ATTEMPTS):
        running = db.session.execute(
            sa.select(TimeEntry).where(TimeEntry.principal_sub == sub,
                                       TimeEntry.ended_at.is_(None))
            .with_for_update().execution_options(populate_existing=True)
        ).scalar_one_or_none()
        if running is not None:
            past_cap = T.is_past_cap(_aware(running.started_at), at)
            if not past_cap and running.task_id == task.id:
                return False  # already timing this task
        live = db.session.execute(
            sa.select(sa.func.count()).select_from(TimeEntry).where(
                TimeEntry.task_id == task.id, TimeEntry.ended_at.is_(None))
        ).scalar_one()
        if running is not None and running.task_id == task.id:
            live -= 1  # the person's own (capped) entry here closes below
        if live >= TIMER_MAX_RUNNERS_PER_TASK:
            T.auto_start_skipped("runner_cap", project=str(project_slug),
                                 task_pubid=str(task.public_id))
            return False
        if running is not None:
            close_time_entry(running, at)   # switch (or a forgotten timer)
            db.session.flush()
        row = TimeEntry(project_id=task.project_id, task_id=task.id,
                        task_public_id=task.public_id, principal_sub=sub,
                        principal_label=label, started_at=at, ended_at=None,
                        source=T.AUTO_SOURCE, note=None, version=1,
                        created_at=at, updated_at=at)
        sp = db.session.begin_nested()
        try:
            db.session.add(row)
            db.session.flush()
            sp.commit()
        except IntegrityError as exc:
            sp.rollback()
            diag = getattr(getattr(exc, "orig", None), "diag", None)
            if getattr(diag, "constraint_name", None) == "uq_one_running_timer":
                continue  # re-read: the winner's committed row is visible now
            raise
        return True
    raise BackendUnavailable("The automatic timer start did not settle; retry.")


def apply_timer_rules(task: Task, from_status, to_status, *, project_slug=None) -> None:
    """H10 for one status change of a LOCKED task, in the current transaction:
    the shared decision is ``timers.status_effect``; the starter is
    ``timers.auto_starter`` (a verified human, never an agent)."""
    if project_slug is not None and not T.slug_ok(project_slug):
        return
    stop, start = T.status_effect(from_status, to_status)
    if stop:
        stop_task_timers(task.id, T.now())
    elif start:
        starter = T.auto_starter()
        if starter is not None:
            auto_start_timer(task, starter, T.now(), project_slug=project_slug)


def task_epic_key(task: Task) -> str | None:
    """The task's epic key, read by id rather than through ``task.epic``:
    loading the relationship would leave it stale for a PATCH that then moves
    the task to another epic."""
    if task.epic_id is None:
        return None
    return db.session.execute(sa.select(Epic.key).where(
        Epic.id == task.epic_id)).scalar_one_or_none()


def insert_status_interval(project_id: int, task_id: int | None, iv) -> None:
    """Write one closed interval (a ``StatusIntervalDTO``) in the current
    transaction; see ``apply_status_change`` for the conflict mapping.
    ``task_id`` is None for a DELETE's interval: the row is about to go, and the
    FK would set it NULL anyway."""
    row = db.session.execute(
        pg_insert(StatusInterval).values(
            project_id=project_id, task_public_id=iv.task_pubid, task_id=task_id,
            epic_key=iv.epic_key, status=iv.status, entered_at=iv.entered_at,
            left_at=iv.left_at, to_status=iv.to_status, actor_sub=iv.actor_sub,
            actor_label=iv.actor_label, source=iv.source,
            task_version=iv.task_version,
        ).on_conflict_do_nothing(
            constraint="uq_status_intervals_task_version",
        ).returning(StatusInterval.id)
    ).first()
    if row is None:
        db.session.rollback()
        raise VersionConflict(
            "Version conflict: this task already changed status from "
            f"v{iv.task_version}. Re-read and retry.")


def _priority_sql_order():
    """SQL ORDER BY fragment: P0..P3 first (in order), NULL priority last."""
    return sa.case(
        (Task.priority == Priority.P0, 0),
        (Task.priority == Priority.P1, 1),
        (Task.priority == Priority.P2, 2),
        (Task.priority == Priority.P3, 3),
        else_=9,
    )


def claim_next_task(project_id: int, agent: str, epic_id=None,
                    priority_max: Priority | None = None,
                    component: str | None = None,
                    lease_ttl: int | None = None,
                    project_slug: str | None = None,
                    sprint_id: int | None = None,
                    sprint_none: bool = False) -> Task | None:
    """Atomically claim the next claimable (todo) task. Returns the task, or
    None if none are available. The row is locked with FOR UPDATE SKIP LOCKED
    so concurrent callers never collide.

    SPRINT-11: ``sprint_id`` keeps only tasks currently in that sprint and
    ``sprint_none`` only tasks in no sprint. They are plain ``WHERE`` filters,
    exactly like ``epic_id``. A row locked by another transaction is skipped
    (SKIP LOCKED, never waited for); a row changed by a transaction that
    committed after this query's snapshot is re-checked against the WHERE when
    it is locked (READ COMMITTED), so a task moved out of the sprint meanwhile
    is skipped, never claimed."""
    now = utcnow()
    claimable = [s for s in CLAIMABLE_STATUSES]
    # A task is claimable if it is todo and unowned (or owned by us), OR it is
    # in_progress but its lease has expired (the reaper path — an abandoned task
    # returns to the pool automatically).
    query = (
        sa.select(Task)
        .where(Task.project_id == project_id)
        .where(
            sa.or_(
                sa.and_(
                    Task.status.in_(claimable),
                    sa.or_(Task.owner.is_(None), Task.owner == agent),
                ),
                sa.and_(
                    Task.status == TaskStatus.in_progress,
                    Task.lease_expires_at.is_not(None),
                    Task.lease_expires_at < now,
                ),
            )
        )
    )
    if epic_id is not None:
        query = query.where(Task.epic_id == epic_id)
    if component is not None:
        query = query.where(Task.component == component)
    if sprint_id is not None:
        query = query.where(Task.sprint_id == sprint_id)
    elif sprint_none:
        query = query.where(Task.sprint_id.is_(None))
    if priority_max is not None:
        cutoff = _PRIORITY_ORDER[priority_max]
        allowed = [p for p, idx in _PRIORITY_ORDER.items() if idx <= cutoff]
        query = query.where(Task.priority.in_(allowed))

    query = (
        query.order_by(_priority_sql_order(), Task.position, Task.id)
        .limit(1)
        .with_for_update(skip_locked=True)
    )

    task = db.session.execute(query).scalar_one_or_none()
    if task is None:
        return None

    ttl = current_app.config["LEASE_DEFAULT_TTL"] if lease_ttl is None else lease_ttl
    return stamp_claim(task, project_id, agent, ttl=ttl, now=now,
                       project_slug=project_slug)


def stamp_claim(task: Task, project_id: int, agent: str, *, ttl: int, now,
                project_slug: str | None = None) -> Task:
    """Write a claim onto a task the caller has ROW-LOCKED and already decided
    is claimable: status ``in_progress``, ``owner``, a fresh lease, the
    ``version`` bump, the ``leases`` row and the ``claimed`` event.

    Shared by ``claim_next_task`` (SKIP LOCKED) and the claim-by-id route
    (9e44bf07, a blocking ``FOR UPDATE`` on one row), so the two can never
    stamp a claim differently. It decides nothing: the caller's lock plus
    its predicate are the exclusivity guarantee."""
    expires = utcnow() + timedelta(seconds=ttl)

    # If we are reclaiming an abandoned (expired) task, retire its stale lease
    # first so the one-active-lease invariant holds.
    close_active_lease(task.id, LeaseState.expired)

    # STATUSLOG-2: todo -> in_progress closes the todo interval (under the
    # SKIP LOCKED row lock, before the version bump). A reclaim keeps the
    # status at in_progress, so it writes no interval and keeps the clock.
    apply_status_change(task, TaskStatus.in_progress, source="claim", now=now,
                        project_slug=project_slug, label_hint=agent)
    task.owner = agent
    task.lease_expires_at = expires
    task.version += 1

    lease = Lease(task_id=task.id, agent=agent, state=LeaseState.active,
                  expires_at=expires)
    db.session.add(lease)
    log_event(project_id, "claimed", agent=agent, task_id=task.id,
              message=f"{agent} claimed {task.display_id}")
    db.session.flush()
    return task


def import_spec(project_id: int, parsed: ParsedSpec, sprints=None) -> dict:
    """Idempotently upsert a parsed SPEC.md tree into the project. Tasks are
    keyed by ``(project_id, key)`` so re-importing the same file is a no-op.

    Batched for full-sized backlogs (PORT-6): existing epics/tasks are loaded in
    two bulk queries (not one round-trip per task), and only genuinely-changed
    rows are written, so a ~1,500-task import is a handful of statements instead
    of ~3,000 round-trips. Per-task validation errors are collected in ``failed``
    (the row is skipped) rather than aborting the whole import."""
    created_epics = updated_epics = 0
    created_tasks = updated_tasks = unchanged_tasks = 0
    failed: list[dict] = []
    now = utcnow()

    # --- epics: bulk-load existing, upsert in memory -----------------------
    existing_epics = {
        e.key: e for e in db.session.execute(
            sa.select(Epic).where(Epic.project_id == project_id)
        ).scalars().all()
    }
    epics_by_key: dict[str, Epic] = {}
    for ekey, pe in parsed.epics.items():
        epic = existing_epics.get(ekey)
        if epic is None:
            epic = Epic(project_id=project_id, key=ekey, title=pe.title,
                        section=pe.section, position=pe.position)
            db.session.add(epic)
            created_epics += 1
        else:
            epic.title = pe.title
            epic.section = pe.section
            epic.position = pe.position
            updated_epics += 1
        epics_by_key[ekey] = epic
    db.session.flush()  # assign epic ids for the FK below (one round-trip)

    # --- tasks: bulk-load existing (with tags), upsert in memory -----------
    # ``selectinload(Task.tags)`` eager-loads every task's tags in ONE extra
    # query (not one lazy round-trip per task), so the tag-parity check below
    # keeps PORT-6's batched-import shape.
    existing_tasks = {
        t.key: t for t in db.session.execute(
            sa.select(Task)
            .where(Task.project_id == project_id)
            .options(selectinload(Task.tags))
        ).scalars().all()
        if t.key is not None
    }
    # Bulk-load existing tags once; ``_tag`` get-or-creates in memory so an
    # import that reuses/adds tags is still a handful of statements. Parsed tags
    # are de-duplicated (order-preserving) to match the many-to-many, which can
    # hold each (task, tag) association only once.
    existing_tags = {
        tag.key: tag for tag in db.session.execute(
            sa.select(Tag).where(Tag.project_id == project_id)
        ).scalars().all()
    }

    def _tag(key: str) -> Tag:
        tag = existing_tags.get(key)
        if tag is None:
            tag = Tag(project_id=project_id, key=key)
            db.session.add(tag)
            existing_tags[key] = tag
        return tag
    # De-duplicate within the same import by key (last occurrence wins), mirroring
    # the old read-then-write path where a later duplicate updated the earlier row.
    deduped: dict[str, object] = {}
    for pt in parsed.tasks:
        try:
            validate_parsed_task(pt)
        except ValueError as exc:
            failed.append({"task_key_or_line": pt.key or pt.title or "<unknown>",
                           "error": str(exc)})
            continue
        deduped[pt.key] = pt
    # 850e6222: a SPEC.md carries order, not positions -- keep each stored
    # position the document's order agrees with (shared with DynamoDB).
    epic_key_by_id = {e.id: e.key for e in existing_epics.values()}
    deduped = resolve_import_positions(deduped, {
        k: (t.section, epic_key_by_id.get(t.epic_id), t.position)
        for k, t in existing_tasks.items()})

    # Parity with DynamoDB's re-read-and-rebuild (data-reviewer, STATUSLOG-2):
    # lock the rows this import will CHANGE (as judged on the unlocked read),
    # re-read them, and let the loop below re-judge them on the locked state,
    # so a transition committed since the bulk read is seen, not merged with.
    # SPRINT-15: the import's sprint placement (``sprint_port`` step 5). The
    # target sprints are locked FOR SHARE BEFORE any task, as a join does.
    sp = sprints if sprints is not None else _NoSprints()
    sp.lock()

    def _sprint_of(key, task, status):
        return sp.want(f"key:{key}", None, task, status.value)

    vanished = _lock_changed(project_id, [
        existing_tasks[k] for k, pt in deduped.items()
        if k in existing_tasks and not (_task_unchanged(
            existing_tasks[k], pt, TaskStatus(pt.status),
            Priority(pt.priority) if pt.priority else None,
            epics_by_key[pt.epic_key].id if pt.epic_key in epics_by_key else None,
            list(dict.fromkeys(pt.tags or []))) and not sp.differs(
                existing_tasks[k], _sprint_of(k, existing_tasks[k], TaskStatus(pt.status))))])
    for key, pt in deduped.items():
        epic_id = epics_by_key[pt.epic_key].id if pt.epic_key in epics_by_key else None
        status = TaskStatus(pt.status)
        priority = Priority(pt.priority) if pt.priority else None
        desired_tags = sorted(dict.fromkeys(pt.tags or []))  # d0aacd6f: sorted
        task = existing_tasks.get(key)
        if task is not None and task.id in vanished:
            sp.forget(f"key:{key}")
            unchanged_tasks += 1  # deleted since the bulk read: stays deleted
            continue
        want = _sprint_of(key, task, status)
        if task is None:
            db.session.add(Task(
                project_id=project_id, key=pt.key, title=pt.title,
                description=pt.description, status=status, priority=priority,
                component=pt.component, proof_cmd=pt.proof_cmd,
                section=pt.section, position=pt.position, epic_id=epic_id,
                tags=[_tag(k) for k in desired_tags],
                **_import_clock(None, status, now), **sp.joined(want, now),
            ))
            created_tasks += 1
        elif (_task_unchanged(task, pt, status, priority, epic_id, desired_tags)
              and not sp.differs(task, want)):
            unchanged_tasks += 1  # no write, no version bump
        else:
            sp.move(task, want)
            task.title = pt.title
            task.description = pt.description
            _import_status(task, status, now)
            task.priority = priority
            task.component = pt.component
            task.proof_cmd = pt.proof_cmd
            task.section = pt.section
            task.position = pt.position
            task.epic_id = epic_id
            task.tags = [_tag(k) for k in desired_tags]
            # STATUSLOG-7 rider: bump from the STORED row in SQL, not from the
            # unlocked read above, so a transition committed since that read
            # can never see its version reused (UNIQUE(task_id, task_version)).
            task.version = Task.version + 1
            updated_tasks += 1
    db.session.flush()
    return {
        "epics_created": created_epics, "epics_updated": updated_epics,
        "tasks_created": created_tasks, "tasks_updated": updated_tasks,
        "tasks_unchanged": unchanged_tasks, "failed": failed,
    }


#: CLIENT-6: a doc row whose ``client_id`` key is absent (an older document):
#: the stored override is left alone, never cleared.
_KEEP = object()


def _doc_client_pk(row: dict, client_pk):
    """CLIENT-6: ``(pk, error)`` for a doc row's ``client_id``. ``pk`` is
    ``_KEEP`` when the key is absent, ``None`` to clear, else the attached
    client's integer id resolved by ``client_pk`` (through the attachment).
    ``error`` is the fixed ``CLIENT_NOT_FOUND`` message (no oracle)."""
    if "client_id" not in row:
        return _KEEP, None
    try:
        return client_pk(row["client_id"]), None
    except InvalidInput as exc:
        return _KEEP, str(exc.args[0] if exc.args else CL.CLIENT_NOT_FOUND)


def _no_client_pk(value):
    """Default resolver: no attachment can be resolved, so any id is rejected."""
    if CL.parse_override_client_id(value) is None:
        return None
    raise CL.override_rejected()


def import_doc(project_id: int, doc: dict, sprints=None, *, client_pk=_no_client_pk,
               client_change_allowed: bool = True) -> dict:
    """Idempotently upsert a full-fidelity JSON document (PORT-8) into the project.

    Unlike ``import_spec`` (which dedups tasks on their human ``key`` and so drops
    KEYLESS tasks), this dedups on the stable ``public_id`` — so every task, keyed
    AND keyless, round-trips losslessly, and re-importing an unchanged document is
    a genuine no-op (no write, no version bump). The supplied ``public_id`` is
    preserved on create so ``import(export(project))`` re-exports identically.

    Batched exactly like ``import_spec``: existing epics/tasks are bulk-loaded in
    a handful of queries (not one round-trip per task), and only genuinely-changed
    rows are written. Per-task validation errors are collected in ``failed`` (the
    row is skipped) rather than aborting the whole import.

    Runtime state (owner/lease/version) is NOT taken from the payload: a fresh
    import starts each task unowned at version 1.

    ``failed_other`` counts the ``failed`` rows that are not tasks (an epic's
    refused client), so ``total`` can stay a TASK count.

    CLIENT-6: an epic's or task's ``client_id`` (the override) is applied
    through ``client_pk`` (resolution through the project's attachment; the
    composite FK backstops a concurrent detach). Absent leaves the stored value
    alone. An unattached, unknown or malformed id is reported in ``failed``: a
    task is then skipped, an epic keeps its stored override (the rest of it
    applies). With ``client_change_allowed=False`` (no billing) a row whose
    override would change is reported the same way with the billing message,
    judged on the locked task row; the column is never written.
    """
    created_epics = updated_epics = 0
    created_tasks = updated_tasks = unchanged_tasks = 0
    failed: list[dict] = []
    failed_other = 0
    now = utcnow()

    # --- epics: bulk-load existing, upsert by key (epics require a key) -----
    existing_epics = {
        e.key: e for e in db.session.execute(
            sa.select(Epic).where(Epic.project_id == project_id)
        ).scalars().all()
    }
    epics_by_key: dict[str, Epic] = dict(existing_epics)
    for pe in doc.get("epics", []) or []:
        ekey = pe.get("key")
        if not ekey:
            continue
        # f59957e9 (data-reviewer, parity): a key repeated in the document is
        # an update of the epic this import just created (last write wins),
        # as on DynamoDB, never a second row (an uncaught IntegrityError).
        epic = epics_by_key.get(ekey)
        if epic is None:
            # Epics dedup on (project, key), NOT public_id, so a fresh public_id
            # is minted here — preserving the payload's would collide across
            # projects (public_id is globally unique) with no idempotency benefit.
            epic = Epic(
                project_id=project_id, key=ekey, title=pe.get("title") or ekey,
                description=pe.get("description"),
                section=pe.get("section") or "backlog",
                position=pe.get("position", 1000.0) if pe.get("position") is not None else 1000.0,
            )
            db.session.add(epic)
            created_epics += 1
        else:
            epic.title = pe.get("title") or epic.title
            epic.description = pe.get("description")
            epic.section = pe.get("section") or "backlog"
            if pe.get("position") is not None:
                epic.position = pe["position"]
            updated_epics += 1
        # CLIENT-6: the epic's override. Without billing the column is never
        # written, so a concurrent billing write since the read cannot be undone.
        want, err = _doc_client_pk(pe, client_pk)
        if err is None and want is not _KEEP and want != epic.client_id:
            if client_change_allowed:
                epic.client_id = want
            else:
                err = CL.CLIENT_CHANGE_NEEDS_BILLING
        if err is not None:
            failed.append({"task_key_or_line": f"epic {ekey}", "error": err})
            failed_other += 1
        epics_by_key[ekey] = epic
    db.session.flush()  # assign epic ids for the FK below (one round-trip)

    # --- tasks: bulk-load existing by public_id, upsert in memory -----------
    existing_tasks = {
        t.public_id: t for t in db.session.execute(
            sa.select(Task)
            .where(Task.project_id == project_id)
            .options(selectinload(Task.tags))
        ).scalars().all()
    }
    existing_tags = {
        tag.key: tag for tag in db.session.execute(
            sa.select(Tag).where(Tag.project_id == project_id)
        ).scalars().all()
    }

    def _tag(key: str) -> Tag:
        tag = existing_tags.get(key)
        if tag is None:
            tag = Tag(project_id=project_id, key=key)
            db.session.add(tag)
            existing_tags[key] = tag
        return tag

    # De-duplicate within this import by public_id (last wins), mirroring
    # ``import_spec``'s per-key dedup — so a payload that repeats a public_id
    # yields one upsert (not an IntegrityError), identically to the DynamoDB
    # adapter's last-write-wins batch. Tasks without a public_id (hand-authored
    # docs) always create, so they are processed as-is under a minted id.
    deduped: dict[str, dict] = {}
    keyless_rows: list[dict] = []
    for t in doc.get("tasks", []) or []:
        try:
            validate_doc_task(t)
        except ValueError as exc:
            failed.append({
                "task_key_or_line": t.get("key") or t.get("title")
                or str(t.get("public_id") or "")[:64] or "<unknown>",
                "error": str(exc),
            })
            continue
        want, err = _doc_client_pk(t, client_pk)
        if err is not None:
            failed.append({"task_key_or_line": _doc_task_label(t), "error": err})
            continue
        t = {**t, "_client_pk": want}
        if t.get("public_id"):
            deduped[t["public_id"]] = t
        else:
            keyless_rows.append(t)

    # SPRINT-15: sprint assignment and placement (``sprint_port`` steps 4-5),
    # target sprints locked FOR SHARE before any task (a join's lock order).
    sp = sprints if sprints is not None else _NoSprints()
    sp.lock()

    def _status_of(t):
        return TaskStatus(t["status"]) if t.get("status") else TaskStatus.todo

    def _sprint_of(pid, t, task):
        return sp.want(pid, t, task, _status_of(t).value)

    # See import_spec: lock and re-read the rows this import will change.
    vanished = _lock_changed(project_id, [
        existing_tasks[pid] for pid, t in deduped.items()
        if pid in existing_tasks and not (_doc_task_unchanged(
            existing_tasks[pid], t, _status_of(t),
            Priority(t["priority"]) if t.get("priority") else None,
            (epics_by_key[t["epic_key"]].id
             if t.get("epic_key") and t["epic_key"] in epics_by_key else None),
            t.get("section") or "backlog",
            t.get("position", 1000.0) if t.get("position") is not None else 1000.0,
            list(dict.fromkeys(t.get("tags") or [])), t["_client_pk"]) and not sp.differs(
                existing_tasks[pid], _sprint_of(pid, t, existing_tasks[pid])))])
    for t in list(deduped.values()) + keyless_rows:
        pubid = t.get("public_id") or _uuid()
        epic_key = t.get("epic_key")
        epic = epics_by_key.get(epic_key) if epic_key else None
        epic_id = epic.id if epic is not None else None
        status = TaskStatus(t["status"]) if t.get("status") else TaskStatus.todo
        priority = Priority(t["priority"]) if t.get("priority") else None
        section = t.get("section") or "backlog"
        position = t.get("position", 1000.0) if t.get("position") is not None else 1000.0
        desired_tags = sorted(dict.fromkeys(t.get("tags") or []))  # d0aacd6f: sorted
        want = t["_client_pk"]

        task = existing_tasks.get(pubid)
        if task is not None and task.id in vanished:
            # Deleted since the bulk read: it stays deleted (never re-created
            # under its old public_id), counted like DynamoDB counts it.
            sp.forget(pubid)
            unchanged_tasks += 1
            continue
        # CLIENT-6: judged on the LOCKED row (see _lock_changed), so a billing
        # holder's override set since the bulk read is never cleared by a
        # caller without billing.
        stored = task.client_id if task is not None else None
        if (not client_change_allowed and want is not _KEEP and want != stored):
            failed.append({"task_key_or_line": _doc_task_label(t),
                           "error": CL.CLIENT_CHANGE_NEEDS_BILLING})
            sp.forget(pubid)
            continue
        # SPRINT-15: the sprint this task ends in (``want`` is the CLIENT-6
        # override above; the two never share a name).
        want_sprint = _sprint_of(pubid, t, task)
        if task is None:
            db.session.add(Task(
                project_id=project_id, public_id=pubid, key=t.get("key"),
                title=t["title"], description=t.get("description"),
                status=status, priority=priority, component=t.get("component"),
                proof_cmd=t.get("proof_cmd"), status_note=t.get("status_note"),
                section=section, position=position, epic_id=epic_id,
                tags=[_tag(k) for k in desired_tags],
                created_at=t.get("created_at") or utcnow(),
                updated_at=t.get("updated_at") or utcnow(),
                completed_at=t.get("completed_at"),
                client_id=None if want is _KEEP else want,
                **_import_clock(None, status, now), **sp.joined(want_sprint, now),
            ))
            created_tasks += 1
        elif (_doc_task_unchanged(task, t, status, priority, epic_id, section,
                                  position, desired_tags, want)
              and not sp.differs(task, want_sprint)):
            unchanged_tasks += 1  # no write, no version bump
        else:
            sp.move(task, want_sprint)
            task.key = t.get("key")
            task.title = t["title"]
            task.description = t.get("description")
            _import_status(task, status, now)
            task.priority = priority
            task.component = t.get("component")
            task.proof_cmd = t.get("proof_cmd")
            task.status_note = t.get("status_note")
            task.section = section
            task.position = position
            task.epic_id = epic_id
            task.tags = [_tag(k) for k in desired_tags]
            if t.get("completed_at") is not None:
                task.completed_at = t.get("completed_at")
            if want is not _KEEP:
                task.client_id = want
            # STATUSLOG-7 rider: bump from the STORED row in SQL, not from the
            # unlocked read above, so a transition committed since that read
            # can never see its version reused (UNIQUE(task_id, task_version)).
            task.version = Task.version + 1
            updated_tasks += 1
    db.session.flush()
    return {
        "epics_created": created_epics, "epics_updated": updated_epics,
        "tasks_created": created_tasks, "tasks_updated": updated_tasks,
        "tasks_unchanged": unchanged_tasks, "failed": failed,
        "failed_other": failed_other,
    }


class _NoSprints:
    """The import's sprint resolver when there is none (a caller outside the
    Postgres adapter): every task keeps its sprint, nothing is placed."""

    def lock(self):
        return None

    def want(self, pubid, row, task, status):
        return None

    def differs(self, task, want):
        return False

    def joined(self, want, now):
        return {}

    def move(self, task, want):
        return None

    def forget(self, pubid):
        return None


def _lock_changed(project_id: int, tasks: list) -> set:
    """Row-lock ``tasks`` (in id order, so two imports cannot deadlock) and
    refresh them in place from the locked rows. ``FOR NO KEY UPDATE``: it
    still serialises against every task mutation but not against the
    ``KEY SHARE`` a supersede's FK check takes. Only the rows being changed
    are locked, so claim-next (SKIP LOCKED) keeps serving the rest.

    Returns the ids that VANISHED (deleted since the bulk read): the caller
    skips them -- updating one would be a 0-row UPDATE (StaleDataError, a 500),
    and the JSON import must not re-create it."""
    ids = sorted(t.id for t in tasks)
    if not ids:
        return set()
    locked = db.session.execute(
        sa.select(Task).where(Task.project_id == project_id, Task.id.in_(ids))
        .order_by(Task.id).with_for_update(key_share=True)
        .options(selectinload(Task.tags))
        .execution_options(populate_existing=True)
    ).scalars().all()
    return set(ids) - {t.id for t in locked}


def _import_clock(task, status, now) -> dict:
    """Clock columns for an imported task. An import is a restore/sync
    transport, not a status transition (DECISIONS.md STATUSLOG-7): it writes no
    interval, and when it sets a status it restarts the clock for that status.
    Closed time already recorded (``status_seconds``) is kept on an update."""
    clock = SC.opened(status, now) if task is None else SC.reset(status, now)
    out = {"status_entered_at": clock.status_entered_at,
           "status_entered_status": clock.status_entered_status}
    if task is None:
        out["status_seconds"] = clock.status_seconds
    return out


def _import_status(task, status, now) -> None:
    """Set an imported status on an existing task, restarting its clock only
    when the status actually changes (an unchanged status keeps its clock)."""
    if task.status != status:
        for col, val in _import_clock(task, status, now).items():
            setattr(task, col, val)
    task.status = status


def _doc_task_label(t: dict) -> str:
    return (t.get("key") or t.get("title")
            or str(t.get("public_id") or "")[:64] or "<unknown>")


def _doc_task_unchanged(task, t, status, priority, epic_id, section, position,
                        desired_tags, client_pk=_KEEP) -> bool:
    """True when every import-controlled field of the stored task already matches
    the JSON payload (so re-importing an unchanged document is a genuine no-op).
    Timestamps and runtime state are not part of change detection — identical to
    the DynamoDB adapter's ``_doc_item_unchanged`` (parity)."""
    return (
        task.key == t.get("key")
        and task.title == t.get("title")
        and task.description == t.get("description")
        and task.status == status
        and task.priority == priority
        and task.component == t.get("component")
        and task.proof_cmd == t.get("proof_cmd")
        and task.status_note == t.get("status_note")
        and task.section == section
        and task.position == position
        and task.epic_id == epic_id
        and {tag.key for tag in task.tags} == set(desired_tags)
        and (client_pk is _KEEP or task.client_id == client_pk)  # CLIENT-6
    )


def _task_unchanged(task, pt, status, priority, epic_id, desired_tags) -> bool:
    """True when every import-controlled field already matches (so re-importing an
    unchanged SPEC.md is a genuine no-op — no write, no version bump). Tags are
    compared as a set (association order is not meaningful) so a tag-only change
    IS detected and updates the task, identically to the DynamoDB adapter."""
    return (
        task.title == pt.title
        and task.description == pt.description
        and task.status == status
        and task.priority == priority
        and task.component == pt.component
        and task.proof_cmd == pt.proof_cmd
        and task.section == pt.section
        and task.position == pt.position
        and task.epic_id == epic_id
        and {t.key for t in task.tags} == set(desired_tags)
    )


def close_active_lease(task_id: int, state: LeaseState) -> None:
    """Mark the task's active lease as resolved (completed/released)."""
    lease = db.session.execute(
        sa.select(Lease)
        .where(Lease.task_id == task_id, Lease.state == LeaseState.active)
        .with_for_update()
    ).scalar_one_or_none()
    if lease is not None:
        lease.state = state
        lease.released_at = utcnow()

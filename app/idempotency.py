"""Idempotency-Key support (HARDEN-3).

Stores the response of a successful, non-idempotent operation keyed by the
caller-supplied ``Idempotency-Key`` header so a retried request replays the
original result instead of performing the action twice (e.g. claiming a second
task or burning a second reservation number).
"""
from __future__ import annotations

from datetime import datetime

import sqlalchemy as sa
from flask import request
from flask_smorest import abort
from sqlalchemy import ForeignKey, UniqueConstraint
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Mapped, mapped_column

from .extensions import db
from .models import utcnow

Base = db.Model

#: The request header agents send to make an operation idempotent.
IDEMPOTENCY_HEADER = "Idempotency-Key"

#: Cap on the caller-supplied key, in BYTES (UTF-8), for EVERY idempotency-guarded
#: endpoint. One constant, one check — see ``idempotency_key_from_request``.
#:
#: 255 is the value ``POST /locks`` already enforced (LOCK task, this file inherits
#: it unchanged) and the usual industry cap: a UUID is 36 bytes, so it leaves
#: generous headroom while staying inside the tightest backend budget. That budget
#: is DynamoDB's: the stored response's sort key is ``IDEM#<endpoint>#<key>``,
#: capped at 1024 bytes, and ``<endpoint>`` differs per route — which is precisely
#: why an unbounded key diverged at a DIFFERENT threshold on each route.
MAX_IDEMPOTENCY_KEY_BYTES = 255


class IdempotencyKey(Base):
    """One stored response per (project, endpoint, key) triple."""

    __tablename__ = "idempotency_keys"
    __table_args__ = (
        UniqueConstraint("project_id", "endpoint", "key", name="uq_idempotency"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    project_id: Mapped[int] = mapped_column(
        ForeignKey("projects.id", ondelete="CASCADE"), nullable=False, index=True
    )
    key: Mapped[str] = mapped_column(sa.Text, nullable=False)
    endpoint: Mapped[str] = mapped_column(sa.Text, nullable=False)  # "claim-next"/"reserve"
    response_json: Mapped[dict] = mapped_column(JSONB, nullable=False)
    status_code: Mapped[int] = mapped_column(default=200, nullable=False)
    created_at: Mapped[datetime] = mapped_column(default=utcnow, nullable=False)


def idempotency_key_from_request() -> str | None:
    """The caller's ``Idempotency-Key``, or None — rejected up front if unstorable.

    The bound is a PARITY requirement, not politeness, and it lives HERE rather
    than in each blueprint because an unbounded key is unstorable in a
    backend-specific way: the key lands inside an INDEXED key on both backends,
    and the two then diverge at thresholds that depend on the endpoint label.
    Measured on ``main`` before this check existed (bytes -> Postgres/DynamoDB):

    * ``claim-next`` — 1009: **200 on Postgres, 503 on DynamoDB**.
    * ``reservations`` — 1009: 201/201, but 1100: **201 on Postgres, 503 on
      DynamoDB** (the shorter endpoint label buys a longer key before the sort
      key blows its 1024-byte cap).
    * Postgres accepted every size tested, up to 3000 bytes, and *performed the
      operation* — a task really was claimed, a number really was burned. Its own
      limit is the ``uq_idempotency`` btree entry (~2704 bytes), and btree entries
      may be compressed, so whether a long key succeeds or 500s depends on how
      COMPRESSIBLE it is. Same request, different outcome per backend: a bug under
      ``CLAUDE.md`` -> "Backend parity", not a backend "difference".

    Rejecting with 422 before anything is read or written makes both backends
    behave identically, and fails closed: nothing is claimed, reserved, or leased.
    Byte length, not character length — the storage-layer budget it protects is in
    bytes, so a multi-byte key must be measured in bytes (a 128-character string of
    4-byte emoji is 512 bytes, and is refused).

    Note the two limits this does NOT replace: ``store_idempotent``'s uniqueness
    race handling, and any guard the storage layer applies in depth (a separate
    task). This is the app-layer bound, applied at the one place every guarded
    endpoint already reads the header."""
    key = request.headers.get(IDEMPOTENCY_HEADER)
    if key is not None and len(key.encode("utf-8")) > MAX_IDEMPOTENCY_KEY_BYTES:
        abort(422, message=(
            f"Idempotency-Key must be at most {MAX_IDEMPOTENCY_KEY_BYTES} bytes."
        ))
    return key


def withhold_money(serialize):
    """Wrap an idempotency-guarded route's ``serialize=`` so the STORED body never
    carries a ``schemas.money_field`` key, whoever the caller is (b25d80dc).

    A stored body is replayed verbatim, not re-dumped, to every later request with
    the same key: on ``claim-next`` and ``reservations`` that is any caller in the
    project, and on every route it may be the original caller after their billing
    was revoked. So the per-caller strip (``schemas.BillingGatedSchema``) cannot be
    decided at store time, and the body is stored with money withheld for
    everyone. The fresh (non-replayed) response is dumped separately and keeps the
    normal per-caller strip. Every ``serialize=`` in ``app/`` (outside the
    storage adapters, which only pass it on) must go through this:
    ``tests/test_idempotency_money.py`` fails otherwise."""
    from .helpers import money_withheld

    def _dump(obj):
        with money_withheld():
            return serialize(obj)
    return _dump


def lookup_idempotent(project_id: int, endpoint: str, key: str) -> IdempotencyKey | None:
    """Return the stored row for this (project, endpoint, key), or None."""
    return db.session.execute(
        sa.select(IdempotencyKey).where(
            IdempotencyKey.project_id == project_id,
            IdempotencyKey.endpoint == endpoint,
            IdempotencyKey.key == key,
        )
    ).scalar_one_or_none()


def store_idempotent(
    project_id: int,
    endpoint: str,
    key: str,
    response_json: dict,
    status_code: int = 200,
) -> tuple[IdempotencyKey, bool]:
    """Persist a response for replay; return ``(row, won)``.

    ``won`` is True when THIS transaction's row was flushed, i.e. this caller's
    effect is the one the key records. Commit it.

    ``won`` is False when a concurrent request with the same key committed first
    (the unique violation on ``uq_idempotency``). The session is then ROLLED
    BACK, which undoes this caller's whole effect (the claimed task, the counter
    bump and reservation row, the lease write, the change-feed row), and ``row``
    is the winner's committed record. The caller MUST return that row as a
    replay and must NOT return its own result: its own result no longer exists.
    Returning it is the bug task 3b2f0a09-3ab8-4dc2-a156-bcc19c91b50b fixed (a
    loser told it owned a task still ``todo``; a reserve number handed out
    twice). For a loser whose own effect was rolled back, this matches the
    DynamoDB adapter, where the ``IDEM#`` record is in the guarded transaction
    and the first commit wins (BOARDS-PRE-2). It does NOT cover a keyed
    claim-next loser that finds no claimable task: on Postgres that loser never
    reaches this function and answers 204, where DynamoDB replays the winner's
    200. That divergence is a separate follow-up.
    """
    row = IdempotencyKey(
        project_id=project_id,
        endpoint=endpoint,
        key=key,
        response_json=response_json,
        status_code=status_code,
    )
    db.session.add(row)
    try:
        db.session.flush()
    except IntegrityError:
        db.session.rollback()
        existing = lookup_idempotent(project_id, endpoint, key)
        if existing is not None:
            return existing, False
        raise
    return row, True

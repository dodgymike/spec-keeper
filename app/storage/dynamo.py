"""DynamoDB storage adapter (SLS-3..SLS-6).

A second, config-selected ``StorageBackend`` over a single DynamoDB table (boto3
resource + client). It returns the SAME frozen DTOs and raises the SAME neutral
errors (``NotFound``/``Conflict``/``VersionConflict``/``BackendUnavailable``) as
the reference ``PostgresBackend`` — the whole point being behavioural + concurrency
parity (SLS-8). The key/GSI design is ``STORAGE_ABSTRACTION_DEEPDIVE.md`` §3 and
mirrors ``infra/terraform/dynamodb.tf``; encoders live in ``keys.py``.

Guarantee mapping (deep-dive §4):
* atomic claim   -> GSI1 candidate Query + conditional ``UpdateItem``
  (``attribute_not_exists(owner) AND status=todo``), retry next candidate on
  ConditionalCheckFailed. Two racers never both win.
* atomic reserve -> per-item atomic ``ADD current_value`` (serialised) +
  conditional-put UNIQUE(namespace,value) backstop, audit+event in one
  ``TransactWriteItems``.
* optimistic lock -> ``ConditionExpression version = :expected`` -> VersionConflict
  (=> 412); every mutation bumps ``version``.
* multi-item atomicity (SLS-5.1) -> ``TransactWriteItems`` for complete
  (task+commit+event) and supersedes (relation + dst flip).

Settings (table/region/endpoint/credentials) are read from ``os.environ`` here in
the storage layer — ``app/config.py`` is intentionally left untouched.

No user input is ever formatted into a DynamoDB *expression* string; values are
bound via ExpressionAttributeValues / the resource layer (the parameterisation
rule, applied to Dynamo).
"""
from __future__ import annotations

import dataclasses
import json
import logging
import os
import random
import time
import uuid
import zlib
import hashlib
from datetime import date, datetime, timedelta, timezone
from functools import reduce
from operator import or_

import boto3
from boto3.dynamodb.conditions import Attr, ConditionExpressionBuilder, Key
from boto3.dynamodb.types import Binary, TypeDeserializer, TypeSerializer
from botocore.config import Config as _BotoConfig
from botocore.exceptions import BotoCoreError, ClientError

from ..models import (
    CLAIMABLE_STATUSES,
    LeaseState,  # noqa: F401  (parity reference; leases are inline on Dynamo)
    Priority,
    RelationKind,
    TaskStatus,
    TERMINAL_STATUSES,
)
from . import agent_runs as AR
from . import audit as AU
from . import client_billing as CBL
from . import authorship as AUTH
from . import model_prices as MP
from . import clients as CL
from . import epic_markers as EM
from . import keys as K
from . import locks as L
from . import milestones as MS
from . import sprints as SP
from . import sprint_close as SC_
from . import sprint_backfill as SB
from . import sprint_progress as SPG
from . import sprint_membership as SM
from . import sprint_port as SPP
from . import rates as RT
from . import reopen as RO
from . import report as RP
from . import status_clock as SC
from . import timers as T
from .base import (
    ANY_MEMBERSHIP,
    RESERVE_AUTOSEED_MAX_ITEMS,
    RESERVE_OCCUPIED_MAX_ATTEMPTS,
    TIMER_MAX_RUNNERS_PER_TASK,
    ListPage,
    folders_conflict_message,
    max_task_key_number,
    reserve_autoseed_scan_exceeded_message,
    reserve_occupied_message,
    shaped_prefix_candidates,
    task_held_by_other,
)
from .changelog import (CHANGELOG_NAMESPACE, epic_snapshot, milestone_snapshot,
                        project_snapshot, sprint_snapshot, task_snapshot)
from .dto import (
    ModelPriceDTO,
    AgentDTO,
    AuditEntryDTO,
    ChainRunDTO,
    ChainStepDTO,
    ChangeDTO,
    ClientApprovalDTO,
    ClientDTO,
    ClientMemberDTO,
    CommitRefDTO,
    CounterDTO,
    DecisionDTO,
    EpicDTO,
    EventDTO,
    IdempotentOutcome,
    JiraConfigDTO,
    LockDTO,
    MemberDTO,
    MilestoneDTO,
    NoteDTO,
    ProjectDTO,
    ProjectFoldersDTO,
    ProjectNoteDTO,
    RateDTO,
    SprintDTO,
    SprintMembershipDTO,
    ReservationDTO,
    StatusIntervalDTO,
    TaskDTO,
    TimeEntryDTO,
)
from .errors import (
    AlreadyComplete,
    BackendUnavailable,
    Conflict,
    InvalidInput,
    LeaseNotHeld,
    LockHeld,
    LockNotHeld,
    MemberChanged,
    NotFound,
    NotPermitted,
    TaskHeld,
    TimerRunning,
    VersionConflict,
    claim_refusal,
    version_token_matches,
)
from .locks import LOCK_FENCE_NAMESPACE

_DEFAULT_LEASE_TTL = int(os.environ.get("LEASE_DEFAULT_TTL", "1800"))
# Hard cap for the task-lease heartbeat (LOCK-10), read from the SAME env name
# app/config.py exposes as LEASE_MAX_TTL so both backends clamp identically.
_MAX_LEASE_TTL = int(os.environ.get("LEASE_MAX_TTL", "3600"))
# 9e44bf07: outer read-classify-claim passes of ``claim_task`` (claim-by-id).
_CLAIM_BY_ID_PASSES = 3
# Advisory resource-lease TTLs (LOCK-3). Read from os.environ like every other
# setting in this adapter, and using the SAME env names app/config.py exposes as
# LOCK_DEFAULT_TTL / LOCK_MAX_TTL, so both backends clamp identically.
_LOCK_DEFAULT_TTL = int(os.environ.get("LOCK_DEFAULT_TTL",
                                       str(L.DEFAULT_TTL_SECONDS)))
_LOCK_MAX_TTL = int(os.environ.get("LOCK_MAX_TTL", str(L.MAX_TTL_SECONDS)))
_CLAIMABLE = {s.value for s in CLAIMABLE_STATUSES}
_ser = TypeSerializer()
_deser = TypeDeserializer()
_log = logging.getLogger(__name__)

# BOARDS-PRE-2: per-candidate attempts in ``_try_claim_partition``. A candidate is
# re-read and re-tried only when it CHANGED under us (a concurrent edit bumped its
# version) or the cancellation was transient; a candidate that is genuinely no
# longer claimable moves on at once. The bound keeps a hot item from pinning a call.
_CLAIM_CANDIDATE_ATTEMPTS = 3
# CLIENT-2: bounded retries of the attach transaction.
_CLIENT_ATTACH_ATTEMPTS = 4
#: Wall-clock budget (monotonic seconds) of one whole ``detach_client`` CALL (all
#: passes). Total detach wall time must stay well under the App Lambda timeout
#: (infra/terraform/lambda.tf ``lambda_timeout_seconds`` = 15), leaving room for
#: the mark release.
_CLIENT_DETACH_BUDGET_S = 6.0


#: 0c2f2109: the cap of the fallback epic open-state read (a project whose epic
#: markers are not backfilled yet): pages of up to 1 MB each, and wall-clock
#: seconds (performance P2-1: at most ~512 strong RCU into the project's
#: partition). The time budget is checked BETWEEN pages, so one slow page can
#: overrun it; the boto3 client's own timeouts bound that page.
_EPIC_SCAN_MAX_PAGES = 2
_EPIC_SCAN_BUDGET_S = 1.0


class _RefBudgetExceeded(Exception):
    """Internal: the detach reference check ran past ``_CLIENT_DETACH_BUDGET_S``."""
# BOARDS-PRE-2: bounded retries of the idempotent lock-acquire transaction when it
# is cancelled with ``TransactionConflict`` (another transaction in flight on the
# same lock item) — the plain ``PutItem`` path it replaces could not see that code.
_LOCK_TXN_ATTEMPTS = 5
#: The ``CancellationReasons`` code a failed ``ConditionExpression`` reports.
_CCF = "ConditionalCheckFailed"
#: SPRINT-6: the epic item's string set of current sprint keys (absent = none;
#: DynamoDB has no empty set).
EPIC_SPRINTS_ATTR = "sprint_keys"
#: The raw client override a ``TGONE#`` record carries (faffc225). Deliberately
#: NOT ``CL.CLIENT_ATTR``: the record is history, not an override, so nothing
#: that looks for overrides naming a client (detach, CLIENT-2) may see it.
GONE_CLIENT_ATTR = "gone_client_id"
#: The per-item code for "another transaction was in flight on this item".
_TXN_CONFLICT = "TransactionConflict"
#: 7e71f6fa: the SK prefix of a GLOBAL model price change's audit entries.
_PRICE_AUDIT_PREFIX = "AUDIT#model_price#"
#: TELEM-2: a failed condition whose ALL_OLD item was not returned (DynamoDB
#: Local versions without it, or an absent item): the caller re-reads.
_MISSING_OLD = object()
# BOARDS-PRE-2 (data-reviewer P1): the idempotency record now rides the guarded
# write's transaction, so it must never be the reason that write fails. A
# claim-next body is the full TaskOut (every note and commit) and could exceed
# DynamoDB's 400 KB item cap, which made EVERY keyed claim 503 while that task led
# the queue (Postgres JSONB has no such cap). The body is therefore stored
# zlib-compressed and, if still large, split across ``IDEMPART#`` items in the
# SAME transaction. 300 KB parts x 10 stays well inside the 4 MB transaction cap
# alongside the guarded write. A body past that compresses to over 3 MB: for
# ordinary text that is far beyond a 6 MB Lambda response, but a near-
# incompressible one (~4 MB raw, 180+ maximum-size random notes on one task) would
# make a KEYED claim 503 where a keyless one succeeds — an accepted extreme.
_IDEM_PART_BYTES = 300_000
_IDEM_MAX_PARTS = 10

# delete_project (d694ce14, 8594dcd8). Read-delete passes before giving up with a
# 503 that asks for a retry: one pass plus a confirming read is normal; more
# happen only if writes keep landing while the partition is being emptied.
_DELETE_PROJECT_MAX_SWEEPS = 5
# 8c8c563d: explicit botocore timeouts and retries for the adapter's client and
# resource. The defaults (60 s connect and read, legacy retries) let one hung
# call outlive the 15 s API Lambda, which for a client detach left the mark held
# (fail closed) and otherwise burned the whole timeout. Standard retry mode
# retries throttling and transient errors with backoff; 3 attempts in all. One
# hung attempt now costs at most 7 s; three in a row plus backoff (about 24 s) can
# still exceed the Lambda, but only when DynamoDB itself is unreachable.
_BOTO_CONNECT_TIMEOUT_S = 2
_BOTO_READ_TIMEOUT_S = 5
_BOTO_MAX_ATTEMPTS = 3


def _boto_config() -> _BotoConfig:
    return _BotoConfig(connect_timeout=_BOTO_CONNECT_TIMEOUT_S,
                       read_timeout=_BOTO_READ_TIMEOUT_S,
                       # total_max_attempts counts the first try too
                       # (botocore's max_attempts would count retries only).
                       retries={"mode": "standard",
                                "total_max_attempts": _BOTO_MAX_ATTEMPTS})

# Keys sent per batch_writer flush, and the wall-clock budget after which the
# delete stops between chunks and returns 503. The Lambda timeout is 15 s; a
# kill there gives the caller a non-JSON 5xx, a 503 at least says "repeat".
# At least one chunk is always deleted per call, so every repeat makes progress.
_DELETE_PROJECT_CHUNK = 500
_DELETE_PROJECT_BUDGET_S = 10.0
# f59957e9: the META attribute a delete sets before it removes anything. While
# it is present, every transactional child write (a Put or Update of an item in
# ``P#<slug>`` other than META, ``_put`` included) fails, because
# ``_send_txn`` puts a ConditionCheck on META, ``attribute_exists(PK) AND
# attribute_not_exists(deleting)``, in its transaction. That ConditionCheck is
# serialised with the marker's own update, so a write either commits before the
# marker (and the next consistent sweep sees it) or fails: a 404. Lock acquire
# (keyless too) and an import's new items go through transactions for this. The
# plain conditional UpdateItems left (lease renew, lock renew/release, member
# role with ``expected``, Jira write-back, superseded_by clear, the agent-run
# open post) all require their item to exist, so none can recreate anything a
# sweep removed. (45429d8a: an agent-run write also checks the marker first,
# in ``agent_run_scope``, so only one racing that read takes this path.)
_DELETING_ATTR = "deleting"
_DELETING_NAME = "#pdg"   # its alias; never generated by boto3 (#n0, ...)
# f59957e9 (reliability R1/R3): set on META by a delete right before it deletes
# its first chunk. A marker without it has deleted nothing, so any refused
# delete may take it back (the project then takes writes again, as after a
# refusal on Postgres); a marker with it stays until a delete finishes.
_BEGUN_ATTR = "deleting_begun"
_BEGUN_NAME = "#pdb"
#: Base-table partition of a project (``keys.pk``). Only GSI keys reuse the
#: prefix with more ``#`` parts; a base ``PK`` starting with it is a project.
_PROJECT_PK_PREFIX = K.pk("")
# f59957e9: META is now in many concurrent transactions, and DynamoDB cancels a
# transaction whose item is in another one in flight (TransactionConflict) even
# when both only ConditionCheck it. Nothing was applied, so the transaction is
# resent as is, a bounded number of times, when the conflict is on META.
_GUARD_CONFLICT_ATTEMPTS = 4
# f59957e9: a counter (change seq, reservations, lock fence) whose item is
# absent is created by a guarded Put, never by an unconditional ADD, so a racing
# write cannot recreate it after a delete. Bounded: lose the create race, ADD.
_COUNTER_CREATE_ATTEMPTS = 4
# f59957e9: an import's new items go in guarded transactions; one action is
# left for the META guard (100-action cap) and the bytes stay under the 4 MB cap.
_IMPORT_TXN_ITEMS = 99
#: SPRINT-15: epic sprint pointers per import transaction (under the 100 cap
#: with the epic's own action and the META guard).
_EPIC_POINTERS_PER_TXN = 90
_IMPORT_TXN_BYTES = 3_500_000
_IMPORT_CHUNK_ATTEMPTS = 4
#: The close of a running time entry (``_te_close_action``). ``_cannot_create``
#: matches it exactly to exempt the close from the META guard.
_TE_CLOSE_COND = ("attribute_exists(PK) AND attribute_not_exists(ended_at)"
                  " AND #v = :rv_v")


class _Remark(Exception):
    """Internal: a delete found the deleting marker gone and must set it again
    and re-read before it deletes anything more."""


class _ProjectGone(Exception):
    """Internal: META is gone or belongs to a re-created project, so the
    project this delete was asked for no longer exists (b55d1498)."""


class _DeleteStopped(BackendUnavailable):
    """A delete_project that stopped part-way (a retry-safe 503). ``reason``
    goes to the per-call log line only, never to the response."""

    def __init__(self, message: str, reason: str):
        super().__init__(message)
        self.reason = reason


def _delete_project_rank(sk: str) -> int:
    """Group order for delete_project. Lower goes first. META is never ranked:
    it is deleted on its own once everything else is gone, and that is the only
    ordering correctness depends on. Client attachments go first, as d694ce14
    asks. Memberships go last so that, during a delete that stopped part-way,
    the project's members keep the access they already had to what is left;
    re-running the DELETE itself needs the global admin permission, which
    bypasses membership -- except for a project with audit entries
    (c3cd9384), whose delete needs a human with billing ON the project, so
    there the memberships going last (after ``AUDIT#``) IS what lets the
    billing member finish an interrupted delete.
    Time entries and ``TRUN#`` items go after the tasks (TIME-3)."""
    if sk.startswith(K.project_client_prefix()):
        return 0
    if sk.startswith(K.member_prefix()):
        # c3cd9384 (reliability P2-2/P2-3): memberships are their OWN last
        # rank, after the audit entries (rank 3), so no chunk mixes the two:
        # a billing member who started a delete that stops part-way keeps the
        # membership that lets them finish it, and a refused delete (an
        # audit entry that landed mid-delete) re-checks before this rank.
        return _MEMBER_RANK
    # ACCESS-2 (data-reviewer P2-2): audit entries go only after the data they
    # describe (tasks, time entries, and BILLING-2's rates in rank 1), so a
    # delete that stops part-way never leaves audited data without its history.
    if sk.startswith(K.audit_prefix()):
        return _AUDIT_RANK
    # TIME-3: time entries and the per-task running index go only after every
    # TASK# chunk (a TRUN# must never go while its task exists, or rv restarts:
    # ABA). The sentinels their running entries name are deleted right AFTER
    # this group, never before (an orphaned running entry never repairs
    # itself; a stale sentinel does).
    if sk.startswith(K.time_entry_prefix()) or sk.startswith(K.task_running_prefix()):
        return _TIME_RANK
    # faffc225: deleted-task records go WITH the time entries they attribute,
    # so a project left half-deleted never has entries without their records.
    if sk.startswith(K.task_gone_prefix()):
        return _TIME_RANK
    return 1


_TIME_RANK = 2
_MEMBER_RANK = 4
_AUDIT_RANK = 3
#: b55d1498: the rank order delete_project streams in. Every rank but 1 is a
#: set of SK prefixes read with ``begins_with``; rank 1 is "everything else",
#: read by paging the whole partition and keeping only its keys.
_DELETE_RANKS = (0, 1, _TIME_RANK, _AUDIT_RANK, _MEMBER_RANK)
# b55d1498: one BatchWriteItem carries at most 25 requests. UnprocessedItems
# (throttling) are re-sent with jittered exponential backoff, at most this many
# times and never past the delete's time budget (boto3's batch_writer re-sent
# them with no backoff and no deadline).
_DELETE_BATCH_MAX = 25
_DELETE_UNPROCESSED_ATTEMPTS = 8


def _after_prefix(p: str) -> str:
    """The smallest string greater than every string starting with ``p``."""
    return p[:-1] + chr(ord(p[-1]) + 1)


def _rank1_ranges():
    """b55d1498 (security P1): the SK ranges holding rank 1 ("everything
    else"), as key conditions over the gaps between the other ranks' prefixes
    and META. Reading rank 1 never pages through another group's keys, so a
    project with millions of time or audit entries still deletes its bulk a
    page at a time. ``between`` is inclusive, so a key equal to a gap's upper
    bound is read and filtered out by its rank."""
    spans = sorted([(p, _after_prefix(p)) for r in _DELETE_RANKS if r != 1
                    for p in _delete_rank_prefixes(r)]
                   + [(K.project_sk(), K.project_sk() + "\x00")])
    conds = [Key("SK").lt(spans[0][0])]
    for (_, end), (start, _) in zip(spans, spans[1:]):
        conds.append(Key("SK").between(end, start))
    conds.append(Key("SK").gte(spans[-1][1]))
    return conds


def _delete_rank_prefixes(rank: int) -> tuple[str, ...]:
    """The SK prefixes of a ``_delete_project_rank`` rank (not rank 1)."""
    return {
        0: (K.project_client_prefix(),),
        _TIME_RANK: (K.time_entry_prefix(), K.task_running_prefix(),
                     K.task_gone_prefix()),
        _AUDIT_RANK: (K.audit_prefix(),),
        _MEMBER_RANK: (K.member_prefix(),),
    }[rank]

#: 03b83b3d: rounds of "close the overflow, re-read" the stopper allows before
#: a 503. Each round closes every overflow entry it read, so one round settles
#: unless a concurrent writer keeps changing the entries.
_STOP_OVERFLOW_ROUNDS = 5


# BOARDS-PRE-4: bounded re-read-and-retry of a ``supersedes`` destination flip
# whose version guard lost to a concurrent write (the request has no If-Match).
_RELATION_FLIP_ATTEMPTS = 8


class _DstFlipLost(Exception):
    """Internal signal: ``add_relation``'s version-guarded destination flip was
    cancelled by a concurrent write (or a transient TransactionConflict), so the
    caller re-reads and retries. Never escapes the adapter."""


#: 39d1ef7d: task attributes written IN PLACE without a ``version`` bump —
#: ``renew_task_lease`` (the lease), ``record_jira_sync`` (the two Jira fields),
#: and the ``superseded_by`` REMOVE on delete / delete_relation. A full-item
#: task Put built from an earlier read would silently put back their old values
#: (e.g. undo a lease renewal, so claim-next reclaims a task whose holder just
#: heartbeated), because the version guard alone cannot see them move. The
#: guarded Put of PATCH / status / release therefore also pins each to the value
#: it read (``complete_task`` gets the same in adde6a5b; ``add_relation``'s
#: supersedes flip is a filed follow-up). Postgres needs no twin: its ORM
#: writes only changed columns, under the row lock.
#: PORTAL-2 (reliability round 3 R3-1): ``client_changed_at`` too, which
#: ``scripts/backfill_client_markers.py`` stamps in place without a version
#: bump. Unpinned, a live Put built from a pre-stamp read would put the old
#: marker back: absent again (fail closed), or under ``--all`` an OLDER value,
#: which shows a client history from before a hand-over. A write that moves
#: the marker itself still works: the pin is the value it READ.
_UNVERSIONED_TASK_ATTRS = ("lease_expires_at", "jira_issue_key",
                           "jira_sync_error", "superseded_by", "client_changed_at",
                           # a0611675: the reconcile script stamps the epic
                           # marker a legacy task owns without a version bump;
                           # a full-item Put from an older read must cancel,
                           # not put back "no marker" and strand the new one.
                           EM.ATTR)


class _GuardLost(VersionConflict):
    """Internal: a task Put's write-time guard (version, or a pinned unversioned
    attribute) failed. ``_retry_unguarded`` re-reads and retries it; if it ever
    escaped it would still map to 412 like its parent."""


class _IdemReplay(Exception):
    """Internal signal: a concurrent request with the SAME Idempotency-Key committed
    first, so this call must replay its stored outcome instead of acting. Never
    escapes the adapter."""

    def __init__(self, outcome):
        super().__init__("idempotency replay")
        self.outcome = outcome


# --------------------------------------------------------------------------- #
# value coercion (float<->Decimal, Decimal->py, iso<->datetime)
# --------------------------------------------------------------------------- #
def _ddbify(v):
    """Recursively make a value DynamoDB-safe (float -> Decimal)."""
    if isinstance(v, float):
        # round-trip through str so 1000.0 stays exact.
        from decimal import Decimal
        return Decimal(str(v))
    if isinstance(v, dict):
        return {k: _ddbify(x) for k, x in v.items()}
    if isinstance(v, (list, tuple)):
        return [_ddbify(x) for x in v]
    return v


def _pyify(v):
    """Recursively convert a read item (Decimal -> int/float)."""
    from decimal import Decimal
    if isinstance(v, Decimal):
        return int(v) if v % 1 == 0 else float(v)
    if isinstance(v, dict):
        return {k: _pyify(x) for k, x in v.items()}
    if isinstance(v, (list, tuple)):
        return [_pyify(x) for x in v]
    return v


def _wire_value(v: dict):
    """One low-level (wire-format) attribute value as plain Python: the run
    item's types (S, N, BOOL, NULL) inline, anything else through the
    TypeDeserializer; a number is an int when integral (as ``_pyify``)."""
    if "S" in v:
        return v["S"]
    if "N" in v:
        n = v["N"]
        return int(n) if n.lstrip("-").isdigit() else _pyify(_deser.deserialize(v))
    if "BOOL" in v:
        return v["BOOL"]
    if "NULL" in v:
        return None
    return _pyify(_deser.deserialize(v))


def _wire_item(raw: dict) -> dict:
    return {k: _wire_value(v) for k, v in raw.items()}


def _strip_none(item: dict) -> dict:
    return {k: v for k, v in item.items() if v is not None}


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _now_iso() -> str:
    return _now().isoformat()


def _dt(s):
    if not s:
        return None
    if isinstance(s, datetime):
        return s
    return datetime.fromisoformat(s)


def _iso(v):
    """Normalise a timestamp to an ISO-8601 string for storage. Accepts a
    ``datetime`` (as ``ExportDocOut`` yields on load) or an already-ISO string;
    ``None`` passes through so ``_strip_none`` drops it."""
    if v is None:
        return None
    if isinstance(v, datetime):
        return v.isoformat()
    return v


# Format marker stamped on / accepted by the full-fidelity JSON document (PORT-8).
_EXPORT_FORMAT = "spec-server-full/v1"


def _uuid() -> str:
    return str(uuid.uuid4())


def _serialize_for_txn(item: dict) -> dict:
    return {k: _ser.serialize(v) for k, v in _strip_none(_ddbify(item)).items()}


# --------------------------------------------------------------------------- #
# Adapter
# --------------------------------------------------------------------------- #

#: CLIENT-6: a doc row with no ``client_id`` key leaves the stored override alone.
_KEEP = object()
#: CLIENT-6: an import ``build`` that refused an override change (no billing).
_IMPORT_REFUSED = object()


def _doc_task_label(t: dict) -> str:
    """The ``failed[].task_key_or_line`` of a JSON import task (as Postgres)."""
    return (t.get("key") or t.get("title")
            or str(t.get("public_id") or "")[:64] or "<unknown>")


class DynamoBackend:
    """``StorageBackend`` over a single DynamoDB table."""

    def __init__(self, table=None, endpoint_url=None, region=None):
        table = table or os.environ.get("DYNAMODB_TABLE", "spec-server")
        endpoint_url = endpoint_url or os.environ.get("DYNAMODB_ENDPOINT_URL")
        region = region or os.environ.get("AWS_REGION", "us-east-1")
        self.table_name = table
        session = boto3.session.Session()
        common = {"region_name": region, "config": _boto_config()}
        if endpoint_url:
            common["endpoint_url"] = endpoint_url
        self._resource = session.resource("dynamodb", **common)
        self._client = session.client("dynamodb", **common)
        self.table = self._resource.Table(table)

    # ----- health ------------------------------------------------------ #
    def ping(self) -> None:
        """Cheap liveness check for /readyz: confirm the app table is reachable
        via a bounded ``DescribeTable``. Returns ``None`` on success; raises the
        neutral ``BackendUnavailable`` on any connectivity/credential error."""
        try:
            self._client.describe_table(TableName=self.table_name)
        except (ClientError, BotoCoreError) as exc:
            raise BackendUnavailable(str(exc)) from exc

    # ----- low-level helpers ------------------------------------------- #
    def _get(self, pk: str, sk: str, *, consistent: bool = False):
        # ConsistentRead makes a same-request post-write reload strong on real
        # AWS (base-table GetItem supports it; GSIs do not). DynamoDB Local is
        # always strongly consistent, so this is a no-op there.
        try:
            resp = self.table.get_item(Key={"PK": pk, "SK": sk},
                                       ConsistentRead=consistent)
        except (ClientError, BotoCoreError) as exc:  # pragma: no cover - infra
            raise BackendUnavailable(str(exc)) from exc
        return resp.get("Item")

    def _put(self, item: dict, condition=None):
        """PutItem. A project child item (``P#<slug>``, not META) goes through
        ``_transact_raw`` instead, so it carries the META guard (f59957e9): a
        write on a deleting or deleted project is ``NotFound``. The caller's
        contract is kept: a failed ``condition`` is still a ``ClientError``
        with code ``ConditionalCheckFailedException``."""
        pk, sk = item.get("PK"), item.get("SK")
        if not (isinstance(pk, str) and pk.startswith(_PROJECT_PK_PREFIX)
                and sk != K.project_sk()):
            kwargs = {"Item": _strip_none(_ddbify(item))}
            if condition is not None:
                kwargs["ConditionExpression"] = condition
            self.table.put_item(**kwargs)
            return
        put = {"TableName": self.table_name, "Item": _serialize_for_txn(item)}
        if condition is not None:
            built = ConditionExpressionBuilder().build_expression(condition)
            put["ConditionExpression"] = built.condition_expression
            put["ExpressionAttributeNames"] = built.attribute_name_placeholders
            if built.attribute_value_placeholders:
                put["ExpressionAttributeValues"] = self._av(
                    built.attribute_value_placeholders)
        try:
            self._send_txn([{"Put": put}])
        except Conflict as exc:
            reasons = getattr(exc, "cancellation_reasons", None) or []
            code = (reasons[0] or {}).get("Code") if reasons else _CCF
            if code != _CCF:
                # data-reviewer F6, performance P3-2: anything else (throttling,
                # a conflict out of resends) is the retry-safe 503, never a raw
                # ClientError that surfaces as a 500.
                raise BackendUnavailable("Storage backend unavailable.") from exc
            raise ClientError({"Error": {"Code": "ConditionalCheckFailedException",
                                         "Message": str(exc)}}, "PutItem") from exc

    def _query(self, *, max_items: int | None = None, budget=None,
               budget_project: str | None = None, **kwargs):
        """Query with automatic pagination -> list of items.

        ``max_items``, when given, stops requesting further pages once the
        running total already read exceeds it and returns what has been read
        so far (which may be more than ``max_items`` by up to one page) —
        callers compare the returned length against their own cap rather
        than this method reading an unbounded partition to completion (RES-
        SEED 2b's auto-seed scan is the first caller; every other existing
        caller passes no ``max_items`` and is unaffected — unbounded, as
        before). ``ConsistentRead=True`` is a plain passthrough kwarg here,
        same as every other ``self.table.query`` call site in this module
        (e.g. ``_load_task_full`` above) — base-table queries only, GSIs
        don't support it."""
        items = []
        while True:
            try:
                resp = self.table.query(**kwargs)
            except (ClientError, BotoCoreError) as exc:  # pragma: no cover
                raise BackendUnavailable(str(exc)) from exc
            page = resp.get("Items", [])
            items.extend(page)
            if budget is not None:  # raises ReportTooLarge as soon as over
                budget.take(sum(1 for i in page if i.get("type") == "task"),
                            project=budget_project)
            if max_items is not None and len(items) > max_items:
                return items
            lek = resp.get("LastEvaluatedKey")
            if not lek:
                return items
            kwargs["ExclusiveStartKey"] = lek

    def _query_first(self, n: int, **kwargs):
        """Query returning at most ``n`` items, pushing ``Limit`` into DynamoDB
        so a pre-sorted (e.g. newest-first) index page is not read in full.

        Only safe on an already-ordered index path with NO post-filter (Limit is
        applied by DynamoDB before any FilterExpression, so a filtered query must
        still read the whole partition — those callers use ``_query`` instead)."""
        items: list = []
        kwargs = dict(kwargs)
        if n <= 0:
            return items
        while True:
            kwargs["Limit"] = n - len(items)
            try:
                resp = self.table.query(**kwargs)
            except (ClientError, BotoCoreError) as exc:  # pragma: no cover
                raise BackendUnavailable(str(exc)) from exc
            items.extend(resp.get("Items", []))
            lek = resp.get("LastEvaluatedKey")
            if not lek or len(items) >= n:
                return items[:n]
            kwargs["ExclusiveStartKey"] = lek

    def _transact(self, puts, raw=()):
        """``TransactWriteItems`` of Put actions.

        ``puts`` is a list of (item, condition_expr, names, values) tuples where
        condition_expr is a plain string (already using #alias / :val), names is
        ExpressionAttributeNames, values is a plain-python dict of
        ExpressionAttributeValues (serialised here).
        """
        self._transact_raw([*self._put_actions(puts), *raw])

    def _put_actions(self, puts) -> list:
        """``_transact``'s ``(item, cond, names, values)`` tuples as raw Put
        actions. ``_transact``'s ``raw`` (pre-built Update/Delete/ConditionCheck
        actions, TIME-5's timer actions) follows them in the same transaction,
        so a caller's indexes into ``puts`` still classify a cancellation."""
        actions = []
        for item, cond, names, values in puts:
            put = {"TableName": self.table_name, "Item": _serialize_for_txn(item)}
            if cond:
                put["ConditionExpression"] = cond
            if names:
                put["ExpressionAttributeNames"] = names
            if values:
                put["ExpressionAttributeValues"] = {
                    k: _ser.serialize(_ddbify(v)) for k, v in values.items()
                }
            actions.append({"Put": put})
        return actions

    def _transact_raw(self, actions, *, client_request_token=None):
        """``TransactWriteItems`` of pre-built action dicts (Put/Update/Delete).

        Used by the change-log write path (UI-DELTA) to bundle an entity Update or
        Delete with the change-entry Put so the two are all-or-nothing. Maps a
        cancelled transaction (a failed ConditionExpression) to the neutral
        ``Conflict`` the callers translate (VersionConflict / dedupe / claim retry).

        RES-1 P1-3: a ``TransactionCanceledException`` is not always a genuine
        ConditionExpression failure — ``CancellationReasons`` (one entry per
        ``TransactItems`` element, in order) can also carry
        ``TransactionConflict``/``ThrottlingError``/``ProvisionedThroughputExceeded``/
        ``ItemCollectionSizeLimitExceeded``/``ValidationError``. A caller that blindly
        retries on every ``Conflict`` (e.g. ``reserve_number``'s occupied-range loop)
        would otherwise burn its retry budget — and the counter it bumps each
        attempt — on a transient/throttling failure that has nothing to do with a
        value collision. Attach the raw reasons (an additive attribute; ``None`` when
        absent, e.g. a bare ``ConditionalCheckFailedException`` with no
        ``CancellationReasons`` at all) so a caller that cares can discriminate;
        every OTHER existing caller of this method still just catches ``Conflict``
        and is unaffected."""
        self._send_txn(actions, client_request_token=client_request_token)

    def _send_txn(self, actions, *, guard: bool = True,
                  client_request_token=None) -> None:
        """``_transact_raw``'s body. Internal writes that are not a caller's
        "durable commit" (``_put``, a counter's create) call this directly, so
        a test that wraps ``_transact_raw`` sees the same calls as before
        f59957e9. ``guard=False`` (a timer stop only) sends no META guard.
        ``client_request_token`` (PORTAL-2, a client approval only): DynamoDB's
        idempotency token, so an SDK resend of the same payload commits once;
        the guard resend below re-sends the same actions with the same token.)"""
        # f59957e9: the META guard goes AFTER the caller's actions, so every
        # index a caller uses to classify a cancellation is unchanged.
        actions, guards = self._guard_actions(actions) if guard else (actions, [])
        for attempt in range(_GUARD_CONFLICT_ATTEMPTS):
            try:
                kw = ({} if client_request_token is None
                      else {"ClientRequestToken": client_request_token})
                self._client.transact_write_items(TransactItems=actions, **kw)
                return
            except ClientError as exc:
                code = exc.response.get("Error", {}).get("Code", "")
                if code not in ("TransactionCanceledException",
                                "ConditionalCheckFailedException"):
                    raise BackendUnavailable(str(exc)) from exc  # pragma: no cover
                reasons = exc.response.get("CancellationReasons")
                codes = [(r or {}).get("Code") for r in reasons or []]
                on_guard = [pk for i, pk, _kind in guards
                            if i < len(codes) and codes[i] == _TXN_CONFLICT]
                if on_guard and _CCF not in codes:
                    # performance P2-1: the new contention is visible in logs.
                    last = attempt + 1 >= _GUARD_CONFLICT_ATTEMPTS
                    _log.log(logging.WARNING if last else logging.INFO, "%s",
                             json.dumps({"guard_event": "exhausted" if last
                                         else "resent", "project": on_guard[0][
                                             len(_PROJECT_PK_PREFIX):],
                                         "attempt": attempt + 1}))
                    if not last:
                        _txn_backoff(attempt)  # applied nothing: resend as is
                        continue
                self._raise_if_project_gone(guards, codes)
                conflict = Conflict("transaction condition failed")
                conflict.cancellation_reasons = reasons
                raise conflict from exc

    def _guard_actions(self, actions):
        """f59957e9: add the META guard for every project partition a
        transaction writes into. A Put or Update of a ``P#<slug>`` item other
        than META gets a ConditionCheck on that project's META,
        ``attribute_exists(PK) AND attribute_not_exists(deleting)``, appended
        after the caller's actions. When the transaction already has an action
        on that META (an override check, a project PATCH), the same condition
        is ANDed into it instead: DynamoDB allows one action per item. A Put or
        Update of META itself is guarded the same way; a META create
        (``attribute_not_exists(PK)``) and a META Delete get nothing.
        Returns ``(actions, guards)``, ``guards`` being ``(index, pk, kind)``
        with kind ``"appended"`` or ``"augmented"``."""
        written: list[str] = []
        meta_at: dict[str, int] = {}
        meta_sk = K.project_sk()
        for i, action in enumerate(actions):
            (op, body), = action.items()
            key = body["Item"] if op == "Put" else body["Key"]
            pk = key["PK"].get("S", "")
            if not pk.startswith(_PROJECT_PK_PREFIX):
                continue
            if key["SK"].get("S") == meta_sk:
                meta_at[pk] = i
                cond = body.get("ConditionExpression") or ""
                creates = op == "Put" and "attribute_not_exists(PK)" in cond
                if op not in ("Put", "Update") or creates:
                    continue
                # A META rewrite on its own is guarded too: a whole-item Put
                # built from an earlier read would drop the marker.
            elif op not in ("Put", "Update") or _cannot_create(op, body):
                continue
            if pk not in written:
                written.append(pk)
        if not written:
            return actions, []
        out = list(actions)
        guards = []
        for pk in written:
            i = meta_at.get(pk)
            if i is None:
                guards.append((len(out), pk, "appended"))
                out.append({"ConditionCheck": {
                    "TableName": self.table_name,
                    "Key": {"PK": _ser.serialize(pk), "SK": _ser.serialize(meta_sk)},
                    "ConditionExpression":
                        f"attribute_exists(PK) AND attribute_not_exists({_DELETING_NAME})",
                    "ExpressionAttributeNames": {_DELETING_NAME: _DELETING_ATTR},
                }})
                continue
            (op, body), = out[i].items()
            cond = body.get("ConditionExpression")
            if op == "Delete" or (op == "Put" and cond
                                  and "attribute_not_exists(PK)" in cond):
                continue
            body = dict(body)
            body["ExpressionAttributeNames"] = {
                **(body.get("ExpressionAttributeNames") or {}),
                _DELETING_NAME: _DELETING_ATTR}
            clause = f"attribute_not_exists({_DELETING_NAME})"
            body["ConditionExpression"] = f"({cond}) AND {clause}" if cond else clause
            out[i] = {op: body}
            guards.append((i, pk, "augmented"))
        return out, guards

    def _raise_if_project_gone(self, guards, codes) -> None:
        """f59957e9: a cancelled transaction whose META guard failed is a 404
        for the project, as on Postgres once the delete has committed, never the
        caller's own 409/412/422 (9b93739f: a client-naming write during a
        part-way delete was 422). An augmented META action can also fail on the
        caller's own condition, so that case, and a cancellation that carries no
        per-item reasons, is decided by a consistent read of META."""
        for i, pk, kind in guards:
            code = codes[i] if i < len(codes) else None
            if codes and code != _CCF:
                continue
            if kind == "appended" and codes:
                gone = True
            else:
                meta = self._get(pk, K.project_sk(), consistent=True)
                gone = meta is None or _DELETING_ATTR in meta
            if gone:
                raise NotFound(f"Project '{pk[len(_PROJECT_PK_PREFIX):]}' not found.")

    # ----- projects ---------------------------------------------------- #
    def _project_item(self, slug: str, *, consistent: bool = False):
        item = self._get(K.pk(slug), K.project_sk(), consistent=consistent)
        if item is None:
            raise NotFound(f"Project '{slug}' not found.")
        return item

    def _project_dto(self, it) -> ProjectDTO:
        return ProjectDTO(
            public_id=it["public_id"], slug=it["slug"], name=it["name"],
            description=it.get("description"),
            default_branch=it.get("default_branch", "main"),
            created_at=_dt(it["created_at"]), updated_at=_dt(it["updated_at"]),
            client_id=it.get(CL.CLIENT_ATTR),
            # SPRINT-11: absent on older items = off (the Postgres default).
            claim_prefers_active_sprint=bool(it.get("claim_prefers_active_sprint", False)),
            # SPRINT-12: absent = never set (NULL on Postgres).
            sprint_policy=it.get("sprint_policy"),
            sprint_enforce_after=_iso_date_or_none(it.get("sprint_enforce_after"),
                                                   it.get("slug")),
        )

    def list_projects(self) -> list[ProjectDTO]:
        rows = self._query(
            IndexName=K.GSI5,
            KeyConditionExpression=Key("GSI5PK").eq(K.gsi5_pk()),
        )
        rows.sort(key=lambda r: r["slug"])
        return [self._project_dto(r) for r in rows]

    def get_project(self, slug: str, *, consistent: bool = False) -> ProjectDTO:
        return self._project_dto(self._project_item(slug, consistent=consistent))

    def create_project(self, data: dict, *, creator_sub: str | None = None,
                       creator_name: str | None = None) -> ProjectDTO:
        slug = data["slug"]
        now = _now_iso()
        item = {
            "PK": K.pk(slug), "SK": K.project_sk(), "type": "project",
            "public_id": _uuid(), "slug": slug, "name": data["name"],
            "description": data.get("description"),
            "default_branch": data.get("default_branch", "main"),
            "created_at": now, "updated_at": now,
            CL.CHANGED_ATTR: now,  # PORTAL-2: client marker, set at create
            "GSI5PK": K.gsi5_pk(), "GSI5SK": K.gsi5_sk(slug),
            # a0611675: a new project has no task without its epic marker.
            EM.READY_ATTR: 1,
        }
        if not creator_sub:
            # No authenticated identity (local/auth-off): unchanged single-put
            # path — byte-for-byte identical to pre-ISO-4 behaviour.
            try:
                self._put(item, condition=Attr("PK").not_exists())
            except ClientError as exc:
                if _is_conditional(exc):
                    raise Conflict(f"Project '{slug}' already exists.") from exc
                raise BackendUnavailable(str(exc)) from exc  # pragma: no cover
            return self._project_dto(item)

        # Creator-auto-admin (ISO-4): write the project row AND the creator's
        # ``admin`` membership atomically (TransactWriteItems) — a project must
        # never exist without an admin member (that is a lockout). The project
        # put keeps the attribute_not_exists(PK) guard, so a duplicate slug fails
        # the whole transaction -> Conflict, exactly like the single-put path.
        member = {
            "PK": K.pk(slug), "SK": K.member_sk(creator_sub),
            "type": "member", "project_slug": slug,
            "principal_sub": creator_sub, "principal_name": creator_name,
            "role": "admin", "created_at": now,
            "GSI6PK": K.gsi6_member_pk(creator_sub), "GSI6SK": K.gsi6_sk(slug),
        }
        try:
            self._transact([
                (item, "attribute_not_exists(PK)", None, None),
                (member, None, None, None),
            ])
        except Conflict as exc:
            raise Conflict(f"Project '{slug}' already exists.") from exc
        return self._project_dto(item)

    def update_project(self, slug: str, patch: dict, *,
                       client_change_allowed: bool = True) -> ProjectDTO:
        """BOARDS-PRE-3: the project Update SETs only the patched attributes (a
        ``None`` value REMOVEs the attribute, matching ``_strip_none`` on put), so
        two concurrent PATCHes of different fields both persist — the Postgres
        adapter's column-level ``UPDATE``. Same-field PATCHes stay last-writer-
        wins on both backends (no If-Match on projects). ``attribute_exists(PK)``
        stops a PATCH racing a DELETE from resurrecting a partial project item.

        BOARDS-PRE-5: the Update now rides a ``TransactWriteItems`` with one
        ``project`` change entry, exactly as ``update_epic`` does (and for the
        same reason): the snapshot must describe the item as written, so each
        attempt pins the ``updated_at`` it read (strong read) and a concurrent
        PATCH in between cancels the transaction -> back off, re-read, retry with
        a fresh ``seq``. Only a failed pin (or a bare cancellation) or a
        transient is retried; anything else is a 503 at once. Out of attempts:
        404 if the project is gone, else 503 (retry-safe: field SETs).

        SPRINT-13: a switch to ``sprint_policy=enforced`` is refused first
        (``sprint_backfill.check_enforce_switch``), before any write."""
        SB.check_enforce_switch(self, slug, patch)
        sk = K.project_sk()
        # SPRINT-12: a date (``sprint_enforce_after``) is stored as ISO text.
        patch = {k: (v.isoformat() if isinstance(v, date) else v) for k, v in patch.items()}
        for attempt in range(_PROJECT_PATCH_ATTEMPTS):
            item = self._get(K.pk(slug), sk, consistent=True)
            if item is None:
                raise NotFound(f"Project '{slug}' not found.")
            if "client_id" in patch:  # CLIENT-4: after the project's 404
                patch = {**patch,
                         "client_id": CL.parse_override_client_id(patch["client_id"])}
                # cb325a28: the project's client IS its effective client; the
                # Update below pins the updated_at this decision read.
                if (not client_change_allowed
                        and patch["client_id"] != item.get(CL.CLIENT_ATTR)):
                    raise CL.change_refused()
            cid = patch.get("client_id")
            now = _now_iso()
            # PORTAL-2: the marker moves in this same Update when the stored
            # client_id value changes (a same-value PATCH leaves it).
            upd, names, vals = _patch_update_expr(
                _with_client_marker(patch, item, now), now)
            cond = "attribute_exists(PK)"
            if "updated_at" in item:
                cond += " AND #upd = :prev_upd"
                vals[":prev_upd"] = item["updated_at"]
            else:
                cond += " AND attribute_not_exists(#upd)"
            if cid:
                # CLIENT-4: pin THIS project (the META check of _override_checks).
                cond += " AND #pid = :pid"
                names["#pid"] = "public_id"
                vals[":pid"] = item["public_id"]
            new = dict(item)
            new.update(patch)
            new["updated_at"] = now
            new = _strip_none(new)
            seq = self._next_change_seq(slug)
            change = self._change_item(slug, seq, "project", new["public_id"],
                                       "upsert", None,
                                       project_snapshot(self._project_dto(new)))
            actions = [
                {"Update": {
                    "TableName": self.table_name,
                    "Key": {"PK": _ser.serialize(K.pk(slug)), "SK": _ser.serialize(sk)},
                    "UpdateExpression": upd,
                    "ConditionExpression": cond,
                    "ExpressionAttributeNames": names,
                    "ExpressionAttributeValues": {
                        k: _ser.serialize(_ddbify(v)) for k, v in vals.items()},
                }},
                {"Put": {"TableName": self.table_name,
                         "Item": _serialize_for_txn(change)}},
            ]
            if cid:  # CLIENT-4: index 2
                actions.append(self._attachment_condition_check(
                    slug, cid, item["public_id"]))
            try:
                self._transact_raw(actions)
            except Conflict as exc:
                if cid and self._override_lost(exc, 2, 1):
                    raise CL.override_rejected() from None
                reasons = getattr(exc, "cancellation_reasons", None) or []
                codes = [r.get("Code") for r in reasons]
                retryable = (not reasons or codes[0] == _CCF or _TXN_CONFLICT in codes
                             or any("Throttl" in (c or "")
                                    or c == "ProvisionedThroughputExceeded"
                                    for c in codes))
                if not retryable:
                    raise BackendUnavailable(
                        f"Project '{slug}' update was rejected: {codes}") from exc
                if attempt + 1 < _PROJECT_PATCH_ATTEMPTS:
                    _txn_backoff(attempt)
                continue
            return self._project_dto(new)
        if self._get(K.pk(slug), sk, consistent=True) is None:
            raise NotFound(f"Project '{slug}' not found.")
        _log.warning("project PATCH out of attempts: project=%s attempts=%d",
                     slug, _PROJECT_PATCH_ATTEMPTS)
        raise BackendUnavailable(
            f"Project '{slug}' update did not commit after {_PROJECT_PATCH_ATTEMPTS} "
            "attempts (concurrent updates); retry.")

    def delete_project(self, slug: str, *, allow_audit_erasure: bool = False,
                       allow_price_audit_erasure: bool = False) -> None:
        """Delete every item in ``P#<slug>``, the ``META`` item LAST.

        DynamoDB cannot delete a whole partition atomically (TransactWriteItems
        caps at 100 items), so this is a multi-step delete that must be safe to
        interrupt anywhere (d694ce14, 8594dcd8). ``META`` is what makes the slug
        "exist": ``create_project`` only checks ``attribute_not_exists(PK)`` on
        it. So META goes only after a consistent read has shown nothing else is
        left. A crash before that leaves the project visible (GET 200) with some
        of its items gone, a re-run of DELETE carries on from what is left, and
        ``create_project`` on the slug is still a 409. Nothing is stranded under
        a slug that reads as free, so a new project with the same slug does not
        inherit old members, client attachments, tasks, locks or intervals.

        f59957e9 (with 9b93739f, 6c656fed, 6454bb46): before deleting anything,
        a ``deleting`` marker is set on META by a conditional update pinned to
        the ``public_id`` read here. From then on every child write fails with
        ``NotFound`` (``_transact_raw``'s META guard), and a counter cannot be
        recreated (``_counter_bump``), so nothing can land after the final
        sweep. A delete that stops part-way leaves the project marked: it still
        reads (GET 200), every write that creates or rewrites an item in it is
        a 404 (as on Postgres once the delete has committed; the exceptions are
        listed at ``_DELETING_ATTR``), and repeating the DELETE finishes it.
        Each sweep re-asserts the marker, each chunk re-reads META first, and
        the final META delete is conditional on the same ``public_id`` and the
        marker, so a delete never sweeps or removes a project re-created on the
        slug meanwhile: it returns, because the project it was asked to delete
        is gone.

        c3cd9384: a delete that may not erase audit entries checks for them
        before it marks anything, so a refusal (403) changes nothing. An entry
        that committed between that check and the marker is seen by the first
        sweep: the delete then removes the marker it set itself and refuses,
        still before deleting anything.

        b55d1498: groups (``_delete_project_rank``) go one after another, and
        each is READ page by page and deleted as it is read (``_rank_pages``),
        so no sweep has to read the whole partition before deleting: a call
        always makes progress, however large the partition. Past the time
        budget the delete stops between pages or chunks with a 503, after at
        least one chunk; throttled deletes are re-sent with backoff, bounded
        by attempts and by the budget. Every call logs one JSON line
        (``delete_project_event``: how it stopped; sweeps, items deleted,
        chunks, elapsed ms). If the META delete is applied but its response is
        lost, the caller sees a 503 and a repeat sees 404: the project is gone
        and nothing is stranded.

        An import writes its new items in guarded transactions too
        (``_import_put_new``), so it cannot strand anything either.
        """
        stats = {"sweeps": 0, "deleted": 0, "chunks": 0, "pages_read": 0,
                 "begun": False}
        started = time.monotonic()
        outcome = "error"
        try:
            outcome = self._delete_project(slug, allow_audit_erasure, stats, started,
                                           allow_price_audit_erasure=allow_price_audit_erasure)
        except NotFound:
            outcome = "not_found"
            raise
        except NotPermitted:
            outcome = "refused_audit"
            raise
        except _DeleteStopped as exc:
            outcome = exc.reason
            raise
        except BackendUnavailable:
            outcome = "unavailable"
            raise
        finally:
            level = (logging.INFO if outcome in ("done", "gone", "not_found",
                                                 "refused_audit")
                     else logging.WARNING)
            # One JSON line per call (the ``*_event`` convention): alert on a
            # ``delete_project_event`` other than done/gone/not_found/refused.
            _log.log(level, "%s", json.dumps({
                "delete_project_event": outcome, "project": slug,
                "sweeps": stats["sweeps"], "deleted": stats["deleted"],
                "chunks": stats["chunks"], "pages_read": stats["pages_read"],
                "elapsed_ms": int((time.monotonic() - started) * 1000)}))

    def _delete_project(self, slug: str, allow_audit_erasure: bool, stats: dict,
                        started: float, *, allow_price_audit_erasure: bool = False) -> str:
        """``delete_project``'s body. Returns how it ended: ``"done"`` (this
        call removed META) or ``"gone"`` (the project was already gone or the
        slug re-created); raises otherwise."""
        pk = K.pk(slug)
        meta = self._get(pk, K.project_sk(), consistent=True)
        if meta is None:
            raise NotFound(f"Project '{slug}' not found.")
        pid = meta["public_id"]
        partial = (f"Project '{slug}' was only partly deleted; repeat the DELETE "
                   "to finish it.")
        refusal = self._audit_refusal(pk, allow_audit_erasure, allow_price_audit_erasure)
        if refusal is not None:
            if _DELETING_ATTR in meta and _BEGUN_ATTR not in meta:
                # A marker left by an earlier refused delete whose take-back
                # failed: nothing was deleted under it, so take it back now.
                self._unmark_project_deleting(slug, partial)
            raise NotPermitted(refusal)
        token = _uuid()
        deadline = started + _DELETE_PROJECT_BUDGET_S
        for sweep in range(_DELETE_PROJECT_MAX_SWEEPS):
            stats["sweeps"] = sweep + 1
            if self._mark_project_deleting(slug, pid, token, partial) is None:
                return "gone"  # gone, or re-created under another public_id
            # c3cd9384: an entry that committed between the check above and
            # the marker. It is refused before anything is deleted, and the
            # marker is taken back while no delete has begun under it.
            refusal = (self._audit_refusal(pk, allow_audit_erasure, allow_price_audit_erasure)
                       if not stats["begun"] else None)
            if refusal is not None:
                if not stats["begun"]:
                    self._unmark_project_deleting(slug, partial)
                raise NotPermitted(refusal)
            if not self._has_children(pk):
                if self._delete_marked_meta(slug, pid, partial):
                    return "done"
                continue  # the marker was removed meanwhile: set it again
            if sweep == _DELETE_PROJECT_MAX_SWEEPS - 1:
                raise _DeleteStopped(partial, "sweeps_exhausted")  # writes keep landing
            try:
                for rank in _DELETE_RANKS:
                    # c3cd9384: memberships go last and never while an audit
                    # entry is left, so a refusal keeps them for the billing
                    # member who has to finish the delete.
                    if (rank == _MEMBER_RANK and not allow_audit_erasure
                            and self._has_audit_entries(pk)):
                        raise NotPermitted(AU.AUDITED_PROJECT_DELETE_MSG)
                    for page in self._rank_pages(pk, rank, deadline, stats, partial):
                        keys = [it["SK"] for it in page]
                        # c3cd9384: never delete an audit entry unless allowed.
                        if rank == _AUDIT_RANK and not allow_audit_erasure:
                            raise NotPermitted(AU.AUDITED_PROJECT_DELETE_MSG)
                        # 7e71f6fa backstop: never delete the audit of a global
                        # price change unless allowed (same stop-part-way shape).
                        if (rank == _AUDIT_RANK and not allow_price_audit_erasure
                                and any(k.startswith(_PRICE_AUDIT_PREFIX) for k in keys)):
                            raise NotPermitted(MP.PRICE_AUDIT_DELETE_MSG)
                        # TIME-3: a running entry's sentinel (outside this
                        # partition) goes right AFTER the entry, never before
                        # (reliability P1-1); a crash in between leaves a stale
                        # sentinel, which the next start repairs. Dropped per
                        # batch, for the keys that batch really deleted, so a
                        # throttled 503 part-way through a page strands none
                        # (reliability re-verify on b55d1498).
                        running = ({K.time_entry_sk(eid): (sub, eid)
                                    for sub, eid in _running_entries(page)}
                                   if rank == _TIME_RANK else {})
                        self._delete_chunk(slug, pid, pk, keys, deadline, stats, partial,
                                           running)
            except _Remark:
                continue
            except _ProjectGone:
                return "gone"
            except (ClientError, BotoCoreError) as exc:
                raise _DeleteStopped(partial, "storage_error") from exc
        raise _DeleteStopped(partial, "sweeps_exhausted")

    def _has_children(self, pk: str) -> bool:
        """Anything but META left in the partition? One consistent read of at
        most two keys (META is one of them at most)."""
        rows = self._query_first(2, KeyConditionExpression=Key("PK").eq(pk),
                                 ConsistentRead=True, ProjectionExpression="PK, SK")
        return any(r["SK"] != K.project_sk() for r in rows)

    def _rank_pages(self, pk: str, rank: int, deadline: float, stats: dict,
                    partial: str):
        """b55d1498: yield the partition's items of ``rank``, one page (at most
        ``_DELETE_PROJECT_CHUNK`` keys read) at a time, consistently, so the
        caller deletes each page before the next is read. Rank 1 pages the
        gaps between the other groups' prefixes (``_rank1_ranges``); the
        others read their prefixes. Paging resumes after the last key read, which the caller has
        just deleted. A page read past the time budget stops the delete (503),
        once at least one chunk has gone in this call."""
        projection = {"ProjectionExpression": "PK, SK"}
        if rank == _TIME_RANK:
            projection = {"ProjectionExpression":
                          "PK, SK, public_id, principal_sub, ended_at, #t",
                          "ExpressionAttributeNames": {"#t": "type"}}
        conditions = ([Key("PK").eq(pk) & c for c in _rank1_ranges()] if rank == 1
                      else [Key("PK").eq(pk) & Key("SK").begins_with(p)
                            for p in _delete_rank_prefixes(rank)])
        for cond in conditions:
            kwargs = {"KeyConditionExpression": cond, "ConsistentRead": True,
                      "Limit": _DELETE_PROJECT_CHUNK, **projection}
            while True:
                if stats["chunks"] and time.monotonic() > deadline:
                    raise _DeleteStopped(partial, "budget")
                try:
                    resp = self.table.query(**kwargs)
                except (ClientError, BotoCoreError) as exc:
                    raise _DeleteStopped(partial, "storage_error") from exc
                stats["pages_read"] += 1
                items = resp.get("Items", [])
                if rank == 1:
                    items = [it for it in items if it["SK"] != K.project_sk()
                             and _delete_project_rank(it["SK"]) == 1]
                if items:
                    yield items
                lek = resp.get("LastEvaluatedKey")
                if not lek:
                    break
                kwargs["ExclusiveStartKey"] = lek

    def _delete_chunk(self, slug: str, pid: str, pk: str, keys: list, deadline: float,
                      stats: dict, partial: str, running: dict | None = None) -> None:
        """Delete one page of keys. Before it: the time budget (after the first
        chunk of the call), and f59957e9's META check: ``_begin_deleting``
        before the call's first chunk, a consistent re-read before the others
        (``_ProjectGone`` / ``_Remark``)."""
        if stats["chunks"] and time.monotonic() > deadline:
            raise _DeleteStopped(partial, "budget")
        state = (self._project_delete_state(slug, pid) if stats["begun"]
                 else self._begin_deleting(slug, pid, partial))
        if state == "gone":
            raise _ProjectGone
        if state == "unmarked":
            raise _Remark
        stats["begun"] = True
        for i in range(0, len(keys), _DELETE_BATCH_MAX):
            self._batch_delete(slug, pid, pk, keys[i:i + _DELETE_BATCH_MAX],
                               deadline, stats, partial, running or {})
        stats["chunks"] += 1

    def _batch_delete(self, slug: str, pid: str, pk: str, sks: list, deadline: float,
                      stats: dict, partial: str, running: dict) -> None:
        """b55d1498: one BatchWriteItem of at most 25 deletes, re-sending
        UnprocessedItems with jittered exponential backoff, at most
        ``_DELETE_UNPROCESSED_ATTEMPTS`` times and never past ``deadline``.
        Every key is gone, or the delete stops with a retry-safe 503."""
        client = self.table.meta.client  # plain python keys, like the resource
        requests = [{"DeleteRequest": {"Key": {"PK": pk, "SK": sk}}} for sk in sks]
        for attempt in range(_DELETE_UNPROCESSED_ATTEMPTS):
            resp = client.batch_write_item(RequestItems={self.table_name: requests})
            left = (resp.get("UnprocessedItems") or {}).get(self.table_name) or []
            stats["deleted"] += len(requests) - len(left)
            if running:
                kept = {r["DeleteRequest"]["Key"]["SK"] for r in left}
                gone = [running.pop(r["DeleteRequest"]["Key"]["SK"])
                        for r in requests
                        if r["DeleteRequest"]["Key"]["SK"] in running
                        and r["DeleteRequest"]["Key"]["SK"] not in kept]
                if gone:
                    self._drop_sentinels(gone)
            if not left:
                return
            requests = left
            if (attempt + 1 >= _DELETE_UNPROCESSED_ATTEMPTS
                    or time.monotonic() > deadline):
                break
            time.sleep(random.uniform(0, min(1.0, 0.05 * (2 ** attempt))))
            # security P2: a backoff widens the window since the chunk's META
            # check, so check again before re-sending (a concurrent delete may
            # have finished and the slug been re-created meanwhile).
            state = self._project_delete_state(slug, pid)
            if state == "gone":
                raise _ProjectGone
            if state == "unmarked":
                raise _Remark
        raise _DeleteStopped(partial, "throttled")

    def _require_not_deleting(self, slug: str) -> None:
        """f59957e9: ``NotFound`` unless META exists and carries no deleting
        marker (one consistent read). An import calls it before its first
        write, so a project already marked gets no partial import."""
        meta = self._get(K.pk(slug), K.project_sk(), consistent=True)
        if meta is None or _DELETING_ATTR in meta:
            raise NotFound(f"Project '{slug}' not found.")

    def _audit_refusal(self, pk: str, allow_audit_erasure: bool,
                       allow_price_audit_erasure: bool) -> str | None:
        """The NotPermitted message a delete of ``pk`` must stop with, or None:
        c3cd9384 (any audit entry) first, then 7e71f6fa (a ``model_price``
        entry, the audit of a GLOBAL change), as Postgres checks them. Run on
        every sweep until a delete has BEGUN: before that a concurrent refused
        delete may take the marker back and let an audited write land (reliability
        re-verify, 7e71f6fa); once begun the marker cannot be taken back, and the
        ``_AUDIT_RANK`` page checks are the backstop."""
        if not allow_audit_erasure and self._has_audit_entries(pk):
            return AU.AUDITED_PROJECT_DELETE_MSG
        if not allow_price_audit_erasure and self._has_price_audit_entries(pk):
            return MP.PRICE_AUDIT_DELETE_MSG
        return None

    def _has_price_audit_entries(self, pk: str) -> bool:
        """7e71f6fa: one consistent read of at most one ``AUDIT#model_price#`` key."""
        return bool(self._query_first(
            1, KeyConditionExpression=Key("PK").eq(pk)
            & Key("SK").begins_with(_PRICE_AUDIT_PREFIX),
            ConsistentRead=True, ProjectionExpression="PK, SK"))

    def _has_audit_entries(self, pk: str) -> bool:
        """c3cd9384: one consistent read of at most one ``AUDIT#`` key."""
        return bool(self._query_first(
            1, KeyConditionExpression=Key("PK").eq(pk)
            & Key("SK").begins_with(K.audit_prefix()),
            ConsistentRead=True, ProjectionExpression="PK, SK"))

    def _mark_project_deleting(self, slug: str, pid: str, token: str,
                               partial: str) -> str | None:
        """f59957e9: set the ``deleting`` marker on META unless it is already
        set (a resumed or concurrent delete keeps the first one), pinned to
        ``pid``. Returns the marker now on META, or ``None`` when META is gone
        or belongs to another project (re-created slug). A plain write on an
        item in a transaction in flight is ``TransactionConflictException``,
        which is retried (``_retry_txn_conflict``)."""
        try:
            resp = _retry_txn_conflict(
                self.table.update_item,
                Key={"PK": K.pk(slug), "SK": K.project_sk()},
                UpdateExpression=f"SET {_DELETING_NAME} = if_not_exists({_DELETING_NAME}, :tok)",
                ConditionExpression="attribute_exists(PK) AND #pid = :pid",
                ExpressionAttributeNames={_DELETING_NAME: _DELETING_ATTR,
                                          "#pid": "public_id"},
                ExpressionAttributeValues={":tok": token, ":pid": pid},
                ReturnValues="ALL_NEW")
        except ClientError as exc:
            if _is_conditional(exc):
                return None
            raise BackendUnavailable(partial) from exc
        except BotoCoreError as exc:  # pragma: no cover - infra
            raise BackendUnavailable(partial) from exc
        return resp["Attributes"][_DELETING_ATTR]

    def _unmark_project_deleting(self, slug: str, partial: str) -> None:
        """f59957e9 (reliability R1/R3): take back the marker of a delete that
        is refused before ANY delete deleted under it (no ``deleting_begun``),
        so the project takes writes again, as after a refusal on Postgres. A
        failed condition (a delete has begun, or no marker) leaves it. Any other
        failure is a 503 rather than the 403, so the caller repeats the DELETE
        and the next refusal takes it back (the pre-check does too)."""
        try:
            _retry_txn_conflict(
                self.table.update_item,
                Key={"PK": K.pk(slug), "SK": K.project_sk()},
                UpdateExpression=f"REMOVE {_DELETING_NAME}",
                ConditionExpression=(f"attribute_exists({_DELETING_NAME}) AND "
                                     f"attribute_not_exists({_BEGUN_NAME})"),
                ExpressionAttributeNames={_DELETING_NAME: _DELETING_ATTR,
                                          _BEGUN_NAME: _BEGUN_ATTR})
        except ClientError as exc:
            if _is_conditional(exc):
                return
            _log.warning("%s", json.dumps({"delete_project_event": "unmark_failed",
                                           "project": slug}))
            raise BackendUnavailable(partial) from exc
        except BotoCoreError as exc:  # pragma: no cover - infra
            raise BackendUnavailable(partial) from exc

    def _begin_deleting(self, slug: str, pid: str, partial: str) -> str:
        """f59957e9 (reliability R1): before this call's first chunk, record on
        META that deleting has begun under the marker (in place of that chunk's
        META re-read). Same answers as ``_project_delete_state``."""
        try:
            _retry_txn_conflict(
                self.table.update_item,
                Key={"PK": K.pk(slug), "SK": K.project_sk()},
                UpdateExpression=f"SET {_BEGUN_NAME} = :t",
                ConditionExpression=(f"attribute_exists({_DELETING_NAME}) "
                                     "AND #pid = :pid"),
                ExpressionAttributeNames={_DELETING_NAME: _DELETING_ATTR,
                                          _BEGUN_NAME: _BEGUN_ATTR,
                                          "#pid": "public_id"},
                ExpressionAttributeValues={":t": True, ":pid": pid})
        except ClientError as exc:
            if _is_conditional(exc):
                return self._project_delete_state(slug, pid)
            raise BackendUnavailable(partial) from exc
        except BotoCoreError as exc:  # pragma: no cover - infra
            raise BackendUnavailable(partial) from exc
        return "marked"

    def _project_delete_state(self, slug: str, pid: str) -> str:
        """``"gone"`` (absent, or another project's META), ``"unmarked"`` or
        ``"marked"``, from one consistent read of META."""
        meta = self._get(K.pk(slug), K.project_sk(), consistent=True)
        if meta is None or meta.get("public_id") != pid:
            return "gone"
        return "marked" if _DELETING_ATTR in meta else "unmarked"

    def _delete_marked_meta(self, slug: str, pid: str, partial: str) -> bool:
        """f59957e9 (9b93739f): delete META only while it is still THIS project
        and still marked, so nothing can have been written since the final
        sweep. ``True`` when the project is gone; ``False`` when the marker was
        removed meanwhile (the caller marks and sweeps again)."""
        try:
            _retry_txn_conflict(
                self.table.delete_item,
                Key={"PK": K.pk(slug), "SK": K.project_sk()},
                ConditionExpression=f"#pid = :pid AND attribute_exists({_DELETING_NAME})",
                ExpressionAttributeNames={"#pid": "public_id",
                                          _DELETING_NAME: _DELETING_ATTR},
                ExpressionAttributeValues={":pid": pid})
        except ClientError as exc:
            if _is_conditional(exc):
                return self._project_delete_state(slug, pid) == "gone"
            raise BackendUnavailable(partial) from exc
        except BotoCoreError as exc:  # pragma: no cover - infra
            raise BackendUnavailable(partial) from exc
        return True

    # ----- clients (CLIENT-2) ------------------------------------------- #
    # Shared rules (validators, fixed messages, sort order) live in
    # app/storage/clients.py so Postgres behaves identically. Item shapes:
    #   client      PK=CLIENT#<id>  SK=META          (+ GSI5PK=CLIENTS; attach_seq
    #               and the string set attached_slugs, both written only by
    #               attach_client, never shrunk: the currency fence, 8f18886d)
    #   attachment  PK=P#<slug>     SK=PCLIENT#<id>  (project_public_id, optional
    #               ``detaching`` token, + GSI5PK=CLIENT#<id>#PROJECTS; task
    #               18b3aaaf: ``portal_settings`` map, the pair's H3 opt-in, and
    #               ``portal_seq``, bumped by every settings write)
    @staticmethod
    def _client_dto(it, portal_settings=None) -> ClientDTO:
        """``portal_settings`` is the ATTACHMENT's (task 18b3aaaf), passed by a
        read made through a project; a global read leaves it ``None``."""
        return ClientDTO(
            public_id=it["public_id"], name=it["name"], currency=it["currency"],
            portal_settings=CL.portal_settings_out(portal_settings),
            archived_at=_dt(it.get("archived_at")),
            created_at=_dt(it["created_at"]), updated_at=_dt(it["updated_at"]),
        )

    @staticmethod
    def _client_unavailable(exc) -> BackendUnavailable:
        # Never surface the DynamoDB error text.
        return BackendUnavailable("Storage backend unavailable.")

    def list_clients(self, *, include_archived: bool = False) -> list[ClientDTO]:
        """GSI5 is eventually consistent (as ``list_projects``): a just-created
        client may be missing, an archive may lag. Postgres is read-your-writes."""
        rows = self._query(IndexName=K.GSI5,
                           KeyConditionExpression=Key("GSI5PK").eq(K.gsi5_clients_pk()))
        return CL.sort_clients([self._client_dto(r) for r in rows
                                if include_archived or not r.get("archived_at")])

    def get_client(self, client_id: str) -> ClientDTO:
        cid = CL.parse_client_id(client_id)
        it = self._get(K.client_pk(cid), K.client_sk(), consistent=True)
        if it is None:
            raise NotFound(CL.CLIENT_NOT_FOUND)
        return self._client_dto(it)

    def create_client(self, data: dict) -> ClientDTO:
        clean = CL.validate_client_fields(data, partial=False)
        cid, now = _uuid(), _now_iso()
        item = {
            "PK": K.client_pk(cid), "SK": K.client_sk(), "type": "client",
            "public_id": cid, "name": clean["name"], "currency": clean["currency"],
            "created_at": now, "updated_at": now,
            "GSI5PK": K.gsi5_clients_pk(), "GSI5SK": K.gsi5_client_sk(cid),
        }
        try:
            self._put(item, condition=Attr("PK").not_exists())
        except ClientError as exc:
            if _is_conditional(exc):
                raise Conflict("Client could not be created; retry.") from None
            raise self._client_unavailable(exc) from None
        except BotoCoreError as exc:
            raise self._client_unavailable(exc) from None
        return self._client_dto(_strip_none(item))

    def _client_attached_projects(self, cid: str, client_item) -> set[tuple[str, str]]:
        """``(slug, project public_id)`` of every project ``cid`` is attached to
        NOW (8f18886d), excluding stranded attachments. Candidates are the client
        item's ``attached_slugs`` (written by every attach in its transaction, so
        it is never behind a committed attach) UNION the GSI5 reverse lookup
        (covers attachments made before ``attached_slugs`` existed). The GSI only
        ever ADDS candidates: each candidate is confirmed by consistent reads of
        the project META and the ``PCLIENT#`` item (``_attachment``, the same
        check detach uses), so a GSI row that is stale, or a slug left in
        ``attached_slugs`` by a detach or a project delete, is dropped. A
        detaching-marked attachment still counts (fail closed: it is attached
        until the delete lands).

        Two separate consistent GetItems (META, then ``PCLIENT#``), not the
        TransactGetItems keys.py asks of exact readers: a torn read here can only
        DROP an attachment through a detach or a project delete (a legitimate
        shrink), or through a delete + re-create + re-attach, and that re-attach
        bumps ``attach_seq``, which ``update_client``'s fence catches. Only an
        attach can grow the set, and every attach is seq-fenced."""
        cand = set(client_item.get("attached_slugs") or ())
        cand.update(r["GSI5SK"] for r in self._query(
            IndexName=K.GSI5,
            KeyConditionExpression=Key("GSI5PK").eq(K.gsi5_client_projects_pk(cid))))
        out = set()
        for slug in cand:
            meta = self._get(K.pk(slug), K.project_sk(), consistent=True)
            if meta is not None and self._attachment(slug, cid, meta["public_id"]):
                out.add((slug, meta["public_id"]))
        return out

    def list_client_projects(self, client_id: str) -> list[tuple[str, str]]:
        cid = CL.parse_client_id(client_id)
        try:
            it = self._get(K.client_pk(cid), K.client_sk(), consistent=True)
            return [] if it is None else sorted(self._client_attached_projects(cid, it))
        except (ClientError, BotoCoreError) as exc:
            raise self._client_unavailable(exc) from None

    def update_client(self, client_id: str, patch: dict, *,
                      attached_within: frozenset | None = None) -> ClientDTO:
        clean = CL.validate_client_fields(patch, partial=True)
        cid = CL.parse_client_id(client_id)
        names = {"#upd": "updated_at"}
        values = {":upd": _now_iso()}
        sets, removes = ["#upd = :upd"], []
        for i, (k, v) in enumerate(clean.items()):
            alias = f"#f{i}"
            names[alias] = k
            if v is None:
                removes.append(alias)
            else:
                values[f":f{i}"] = _ddbify(v)
                sets.append(f"{alias} = :f{i}")
        expr = "SET " + ", ".join(sets)
        if removes:
            expr += " REMOVE " + ", ".join(removes)
        key = {"PK": K.client_pk(cid), "SK": K.client_sk()}
        if attached_within is not None:
            return self._update_client_fenced(cid, key, expr, names, values,
                                              attached_within)
        try:
            # attach_client now writes the client item in its transaction, so a
            # plain UpdateItem racing it gets TransactionConflictException (not
            # retried by botocore); retry it as Postgres would block and succeed.
            resp = _retry_txn_conflict(
                self.table.update_item,
                Key=key, UpdateExpression=expr, ConditionExpression="attribute_exists(PK)",
                ExpressionAttributeNames=names, ExpressionAttributeValues=values,
                ReturnValues="ALL_NEW")
        except ClientError as exc:
            if _is_conditional(exc):
                raise NotFound(CL.CLIENT_NOT_FOUND) from None
            raise self._client_unavailable(exc) from None
        except BotoCoreError as exc:
            raise self._client_unavailable(exc) from None
        return self._client_dto(resp["Attributes"])

    def _update_client_fenced(self, cid, key, expr, names, values,
                              attached_within: frozenset) -> ClientDTO:
        """The 8f18886d fence. Each pass reads ``attach_seq`` FIRST, then the
        attachments: an attach committed before that read is in
        ``attached_slugs`` (same transaction as its bump); one committed after it
        changes ``attach_seq``, so the conditional write fails instead of
        landing. A failed write (condition, or a TransactionConflict with an
        in-flight attach) re-reads and re-validates, so an attach that left the
        set inside ``attached_within`` (a mark clear, an idempotent re-put)
        succeeds as it does on Postgres, which blocks and re-reads. A set that
        grew is ``Conflict(CLIENT_ATTACH_CHANGED)``; so is running out of
        attempts (retryable 409, never a 503 for contention)."""
        for attempt in range(_CLIENT_ATTACH_ATTEMPTS):
            if attempt:
                _txn_backoff(attempt)
            try:
                it = self._get(key["PK"], key["SK"], consistent=True)
                if it is None:
                    raise NotFound(CL.CLIENT_NOT_FOUND)
                current = self._client_attached_projects(cid, it)
            except (ClientError, BotoCoreError) as exc:
                raise self._client_unavailable(exc) from None
            if not current <= attached_within:
                raise Conflict(CL.CLIENT_ATTACH_CHANGED)
            n = {**names, "#seq": "attach_seq"}
            v = dict(values)
            if "attach_seq" in it:
                cond = "attribute_exists(PK) AND #seq = :seq"
                v[":seq"] = it["attach_seq"]
            else:
                cond = "attribute_exists(PK) AND attribute_not_exists(#seq)"
            try:
                resp = self.table.update_item(
                    Key=key, UpdateExpression=expr, ConditionExpression=cond,
                    ExpressionAttributeNames=n, ExpressionAttributeValues=v,
                    ReturnValues="ALL_NEW")
                return self._client_dto(resp["Attributes"])
            except ClientError as exc:
                code = exc.response.get("Error", {}).get("Code", "")
                if not (_is_conditional(exc) or code == "TransactionConflictException"):
                    raise self._client_unavailable(exc) from None
                # Re-read: client gone -> NotFound; seq moved -> re-validate.
            except BotoCoreError as exc:
                raise self._client_unavailable(exc) from None
        raise Conflict(CL.CLIENT_ATTACH_CHANGED)

    @staticmethod
    def _pclient_settings(att, client_item):
        """The stored settings of an attachment (task 18b3aaaf). An item without
        the attribute predates the change and inherits the client item's legacy
        ``portal_settings``, which nothing writes any more (so it is the value at
        migration time; Postgres copied the same value in ``v24portalpp``)."""
        if CL.PCLIENT_SETTINGS_ATTR in att:
            return att[CL.PCLIENT_SETTINGS_ATTR]
        return (client_item or {}).get("portal_settings")

    def client_portal_settings(self, slug: str, client_id: str) -> dict | None:
        """Task 18b3aaaf; contract on ``StorageBackend``. Consistent reads."""
        try:
            meta = self._get(K.pk(slug), K.project_sk(), consistent=True)
            if meta is None:
                raise NotFound(f"Project '{slug}' not found.")
            cid = CL.parse_client_id(client_id)  # after the project lookup
            att = self._attachment(slug, cid, meta["public_id"])
            if att is None:
                raise NotFound(CL.CLIENT_NOT_FOUND)
            it = None
            if CL.PCLIENT_SETTINGS_ATTR not in att:  # legacy: inherit
                it = self._get(K.client_pk(cid), K.client_sk(), consistent=True)
                if it is None:
                    raise NotFound(CL.CLIENT_NOT_FOUND)
        except (ClientError, BotoCoreError) as exc:
            raise self._client_unavailable(exc) from None
        return CL.portal_settings_out(self._pclient_settings(att, it))

    def set_client_portal_settings(self, slug: str, client_id: str, settings, *,
                                   actor_sub: str) -> ClientDTO:
        """PORTAL-3, the H3 opt-in setter, per (client, project) pair (task
        18b3aaaf); contract on ``StorageBackend``. ONE ``TransactWriteItems``:
        the ATTACHMENT's Update (present, this project's, and pinned on the
        ``portal_seq`` this pass read so ``before`` is exactly what it
        replaced; deliberately NOT the ``detaching`` clause of
        ``_override_checks``: this write creates no reference a detach could
        orphan, and Postgres commits it too), a ConditionCheck on the project
        META, for an attachment still inheriting the legacy value a
        ConditionCheck pinning the client item's ``updated_at`` (``before`` came
        from it), and the ``client`` audit Put LAST. The client item is never
        written. A write that changes nothing (same normalised settings) sends
        nothing. Settings are always SET, never REMOVEd (``{}`` = hidden): an
        absent attribute would inherit the legacy value."""
        clean = CBL.validate_settings(settings)
        AU.require_actor(actor_sub)
        last_ccf = True  # did the last cancellation carry a failed condition?
        for attempt in range(_CLIENT_ATTACH_ATTEMPTS):
            if attempt:
                _txn_backoff(attempt)
            try:
                meta = self._get(K.pk(slug), K.project_sk(), consistent=True)
                if meta is None:
                    raise NotFound(f"Project '{slug}' not found.")
                cid = CL.parse_client_id(client_id)  # after the project lookup
                pid = meta["public_id"]
                att = self._attachment(slug, cid, pid)
                if att is None:
                    raise NotFound(CL.CLIENT_NOT_FOUND)
                it = self._get(K.client_pk(cid), K.client_sk(), consistent=True)
                if it is None:
                    raise NotFound(CL.CLIENT_NOT_FOUND)
            except (ClientError, BotoCoreError) as exc:
                raise self._client_unavailable(exc) from None
            legacy = CL.PCLIENT_SETTINGS_ATTR not in att
            stored = self._pclient_settings(att, it)
            before = CBL.settings_snapshot(stored)
            after = CBL.settings_snapshot(clean)
            if before == after:
                return self._client_dto(it, stored)
            now = AU.now()  # ONE clock read
            entry = AU.new_entry(actor_sub=actor_sub, entity_type="client",
                                 entity_id=cid, action="update", before=before,
                                 after=after, at=now)
            names = {"#ps": CL.PCLIENT_SETTINGS_ATTR, "#seq": "portal_seq",
                     "#ppid": "project_public_id"}
            values = {":ps": _ser.serialize(_ddbify(clean) if clean else {}),
                      ":one": _ser.serialize(1), ":ppid": _ser.serialize(pid)}
            # Pin ``created_at`` too (reliability F3): a detach + re-attach in
            # between makes a new item that must start hidden, not take this write.
            names["#cat"] = "created_at"
            cond = "attribute_exists(PK) AND #ppid = :ppid"
            if "created_at" in att:
                cond += " AND #cat = :cat"
                values[":cat"] = _ser.serialize(att["created_at"])
            else:
                cond += " AND attribute_not_exists(#cat)"
            if "portal_seq" in att:
                cond += " AND #seq = :seq"
                values[":seq"] = _ser.serialize(att["portal_seq"])
            else:
                cond += " AND attribute_not_exists(#seq)"
            if legacy:
                cond += " AND attribute_not_exists(#ps)"
            actions = [
                {"Update": {
                    "TableName": self.table_name,
                    "Key": {"PK": _ser.serialize(K.pk(slug)),
                            "SK": _ser.serialize(K.project_client_sk(cid))},
                    "UpdateExpression": "SET #ps = :ps ADD #seq :one",
                    "ConditionExpression": cond,
                    "ExpressionAttributeNames": names,
                    "ExpressionAttributeValues": values}},
                self._override_checks(slug, cid, pid)[0],  # META is this project
            ]
            if legacy:  # ``before`` came from the client item: pin it
                actions.append({"ConditionCheck": {
                    "TableName": self.table_name,
                    "Key": {"PK": _ser.serialize(K.client_pk(cid)),
                            "SK": _ser.serialize(K.client_sk())},
                    "ConditionExpression": "attribute_exists(PK) AND #upd = :oldupd",
                    "ExpressionAttributeNames": {"#upd": "updated_at"},
                    "ExpressionAttributeValues": {
                        ":oldupd": _ser.serialize(it["updated_at"])}}})
            actions.append(self._audit_put(entry, slug=slug, project_public_id=pid))  # LAST
            try:
                self._transact_raw(actions)
            except Conflict as exc:
                codes = [(r or {}).get("Code") for r in
                         (getattr(exc, "cancellation_reasons", None) or [])]
                audit_idx = len(actions) - 1
                last_ccf = (not codes) or any(c == _CCF for c in codes)
                if len(codes) > audit_idx and codes[audit_idx] == _CCF:
                    _log.error("client audit Put refused (entry %s): never retried",
                               entry.public_id)
                    raise BackendUnavailable(
                        "Portal settings were not saved (audit entry refused); "
                        "retry.") from None
                # Re-read and re-validate: a gone attachment / project is
                # NotFound at the top, a moved pin -> retry.
                continue
            except (ClientError, BotoCoreError) as exc:
                raise self._client_unavailable(exc) from None
            return self._client_dto(it, clean)
        if not last_ccf:  # throttling / TransactionConflict / validation only
            raise BackendUnavailable("Storage backend unavailable.")
        raise Conflict(CL.CLIENT_SETTINGS_CHANGED)

    def archive_client(self, client_id: str) -> ClientDTO:
        cid = CL.parse_client_id(client_id)
        now = _now_iso()
        try:
            # attach_client writes the client item in its transaction (8f18886d),
            # so this plain UpdateItem can hit TransactionConflictException, which
            # botocore does not retry; retry it as Postgres's FOR UPDATE would
            # block behind attach's FOR SHARE and then succeed (b41e3855).
            resp = _retry_txn_conflict(
                self.table.update_item,
                Key={"PK": K.client_pk(cid), "SK": K.client_sk()},
                UpdateExpression="SET #arc = :now, #upd = :now",
                ConditionExpression="attribute_exists(PK) AND attribute_not_exists(#arc)",
                ExpressionAttributeNames={"#arc": "archived_at", "#upd": "updated_at"},
                ExpressionAttributeValues={":now": now}, ReturnValues="ALL_NEW")
            return self._client_dto(resp["Attributes"])
        except ClientError as exc:
            if not _is_conditional(exc):
                raise self._client_unavailable(exc) from None
        except BotoCoreError as exc:
            raise self._client_unavailable(exc) from None
        # Already archived (idempotent: return the stored DTO) or absent.
        it = self._get(K.client_pk(cid), K.client_sk(), consistent=True)
        if it is None:
            raise NotFound(CL.CLIENT_NOT_FOUND)
        return self._client_dto(it)

    def _attachment(self, slug: str, client_id: str, project_public_id: str):
        """Consistent read of the attachment, or ``None``. An item whose stored
        ``project_public_id`` is not the live project's is a STRANDED attachment
        (partial delete + slug reuse): treated as NOT attached everywhere."""
        it = self._get(K.pk(slug), K.project_client_sk(client_id), consistent=True)
        if it is None or it.get("project_public_id") != project_public_id:
            return None
        return it

    def _attachment_condition_check(self, slug: str, client_id: str,
                                    project_public_id: str) -> dict:
        """A ``TransactWriteItems`` ConditionCheck: the client is attached to THIS
        project and NOT being detached. EVERY write whose resulting item names
        client X (CLIENT-4 override writes, CLIENT-6 import, any whole-item re-put
        that carries ``client_id``) MUST include this in the same transaction. A
        cancellation caused by it on an OVERRIDE write maps to
        ``CL.override_rejected()`` (422, CLIENT-4), never a 404: see
        ``_override_checks`` / ``_override_lost``."""
        return {"ConditionCheck": {
            "TableName": self.table_name,
            "Key": {"PK": _ser.serialize(K.pk(slug)),
                    "SK": _ser.serialize(K.project_client_sk(client_id))},
            "ConditionExpression":
                "attribute_exists(PK) AND attribute_not_exists(#det) AND #ppid = :ppid",
            "ExpressionAttributeNames": {"#det": "detaching",
                                         "#ppid": "project_public_id"},
            "ExpressionAttributeValues": {":ppid": _ser.serialize(project_public_id)},
        }}

    def _override_checks(self, slug: str, client_id: str,
                         project_public_id: str) -> list:
        """CLIENT-4: the two ConditionChecks EVERY override write naming
        ``client_id`` carries in its transaction (CLIENT-2 detach protocol,
        da0b7c48): the project META is still THIS project (never strand an
        override under a deleted / re-created slug) and the attachment. A
        cancellation at either index is ``CL.override_rejected()`` (see
        ``_override_lost``). A project PATCH cannot ConditionCheck its own META
        (one item per transaction), so it pins ``public_id`` on its Update and
        uses only the second check."""
        return [
            {"ConditionCheck": {
                "TableName": self.table_name,
                "Key": {"PK": _ser.serialize(K.pk(slug)),
                        "SK": _ser.serialize(K.project_sk())},
                "ConditionExpression": "attribute_exists(PK) AND #pid = :pid",
                "ExpressionAttributeNames": {"#pid": "public_id"},
                "ExpressionAttributeValues": {":pid": _ser.serialize(project_public_id)}}},
            self._attachment_condition_check(slug, client_id, project_public_id),
        ]

    def _snapshot(self, keys) -> list:
        """cb325a28: ONE serializable read (``TransactGetItems``) of ``(PK, SK)``
        keys, as plain dicts (``None`` when absent), so an effect check never
        mixes two moments. A read cancelled by an in-flight transaction on one of
        the items is retried (bounded), then a retry-safe 503."""
        req = [{"Get": {"TableName": self.table_name,
                        "Key": {"PK": _ser.serialize(pk), "SK": _ser.serialize(sk)}}}
               for pk, sk in keys]
        for attempt in range(_CLIENT_ATTACH_ATTEMPTS):
            try:
                resp = self._client.transact_get_items(TransactItems=req)
                return [{k: _deser.deserialize(v) for k, v in r["Item"].items()}
                        if r.get("Item") else None for r in resp["Responses"]]
            except ClientError as exc:
                code = exc.response.get("Error", {}).get("Code", "")
                reasons = [(r or {}).get("Code") for r in
                           exc.response.get("CancellationReasons") or []]
                if (code != "TransactionCanceledException"
                        or (reasons and _TXN_CONFLICT not in reasons)):
                    raise BackendUnavailable(str(exc)) from exc
            except BotoCoreError as exc:  # pragma: no cover - infra
                raise BackendUnavailable(str(exc)) from exc
            if attempt + 1 < _CLIENT_ATTACH_ATTEMPTS:
                _txn_backoff(attempt)
        raise BackendUnavailable("Client snapshot read kept conflicting; retry.")

    @staticmethod
    def _override_lost(exc, first: int, count: int) -> bool:
        """True when the cancelled transaction failed a CLIENT-4 override check
        (``ConditionalCheckFailed`` at index ``first`` .. ``first+count-1``) AND
        the entity write at index 0 did not fail its own condition: a lost
        version / pin / existence guard wins, so the caller's re-read decides
        412 / 404 / 409 exactly as Postgres does (it checks those first). A
        ``TransactionConflict`` at the check is NOT a loss: the caller retries."""
        reasons = getattr(exc, "cancellation_reasons", None) or []
        if reasons and (reasons[0] or {}).get("Code") == _CCF:
            return False
        return any((reasons[i] or {}).get("Code") == _CCF
                   for i in range(first, min(first + count, len(reasons))))

    def list_project_clients(self, slug: str) -> list[ClientDTO]:
        pid = self._get(K.pk(slug), K.project_sk(), consistent=True)
        if pid is None:
            raise NotFound(f"Project '{slug}' not found.")
        pid = pid["public_id"]
        rows = self._query(
            KeyConditionExpression=Key("PK").eq(K.pk(slug))
            & Key("SK").begins_with(K.project_client_prefix()),
            ConsistentRead=True)
        out = []
        for r in rows:
            if r.get("project_public_id") != pid:
                continue  # stranded
            cl = self._get(K.client_pk(r["client_id"]), K.client_sk(), consistent=True)
            if cl is not None:
                out.append(self._client_dto(cl, self._pclient_settings(r, cl)))
        return CL.sort_clients(out)

    def attach_client(self, slug: str, client_id: str, *,
                      allow_archived: bool = False) -> None:
        """Idempotent, except an archived (or unknown) client -> NotFound. May
        raise ``Conflict(CLIENT_DETACH_BUSY)`` (retryable 409) under contention.
        ``allow_archived`` (CLIENT-7, copy_backend only, never a route) also
        attaches an archived client, as the source backend had it."""
        for attempt in range(_CLIENT_ATTACH_ATTEMPTS):
            if attempt:
                _txn_backoff(attempt)
            try:
                meta = self._get(K.pk(slug), K.project_sk(), consistent=True)
                if meta is None:
                    raise NotFound(f"Project '{slug}' not found.")
                cid = CL.parse_client_id(client_id)  # after the project lookup
                pid = meta["public_id"]
                cl = self._get(K.client_pk(cid), K.client_sk(), consistent=True)
                if cl is None or (cl.get("archived_at") and not allow_archived):
                    raise NotFound(CL.CLIENT_NOT_FOUND)
                att = self._get(K.pk(slug), K.project_client_sk(cid), consistent=True)
            except (ClientError, BotoCoreError) as exc:
                raise self._client_unavailable(exc) from None
            if (att is not None and att.get("project_public_id") == pid
                    and "detaching" not in att):
                return  # already attached: idempotent no-op
            names = {"#ppid": "project_public_id", "#det": "detaching"}
            values: dict = {}
            created_at = _now_iso()
            # Task 18b3aaaf: a NEW attachment (or one replacing a stranded item)
            # starts hidden, written EXPLICITLY ({}): an absent attribute would
            # inherit the client's legacy value. Clearing a ``detaching`` mark on
            # this project's own attachment keeps its settings as they are
            # (Postgres: the row survives; absent stays absent = still inherits).
            carry = {CL.PCLIENT_SETTINGS_ATTR: {}}
            if att is not None and att.get("project_public_id") == pid:
                carry = {k: att[k] for k in (CL.PCLIENT_SETTINGS_ATTR, "portal_seq")
                         if k in att}
            if att is None:
                cond = "attribute_not_exists(PK)"
                names = {}
            else:
                if att.get("project_public_id") == pid and att.get("created_at"):
                    created_at = att["created_at"]  # clearing a mark: keep it
                if "project_public_id" in att:
                    cond = "#ppid = :old_ppid"
                    values[":old_ppid"] = att["project_public_id"]
                else:
                    cond = "attribute_not_exists(#ppid)"
                if "detaching" in att:
                    cond += " AND #det = :old_tok"
                    values[":old_tok"] = att["detaching"]
                else:
                    cond += " AND attribute_not_exists(#det)"
                # Task 18b3aaaf (data-reviewer P1): this whole-item Put carries
                # the settings it READ, so pin them: a settings write committed
                # since (allowed while the mark is held) bumps ``portal_seq`` or
                # adds the attribute, fails this condition, and the re-read
                # carries the new value instead of reverting an audited change.
                names["#pseq"] = "portal_seq"
                if "portal_seq" in att:
                    cond += " AND #pseq = :old_pseq"
                    values[":old_pseq"] = att["portal_seq"]
                else:
                    cond += " AND attribute_not_exists(#pseq)"
                if CL.PCLIENT_SETTINGS_ATTR not in att:
                    names["#ps"] = CL.PCLIENT_SETTINGS_ATTR
                    cond += " AND attribute_not_exists(#ps)"
            put = {"TableName": self.table_name,
                   "Item": _serialize_for_txn({
                       "PK": K.pk(slug), "SK": K.project_client_sk(cid),
                       "type": "project_client", "client_id": cid,
                       "project_public_id": pid, "created_at": created_at,
                       "GSI5PK": K.gsi5_client_projects_pk(cid),
                       "GSI5SK": K.gsi5_sk(slug), **carry}),
                   "ConditionExpression": cond}
            if names:
                put["ExpressionAttributeNames"] = names
            if values:
                put["ExpressionAttributeValues"] = {
                    k: _ser.serialize(v) for k, v in values.items()}
            actions = [
                {"Put": put},
                # Never strand an attachment under a deleted / re-created project.
                {"ConditionCheck": {
                    "TableName": self.table_name,
                    "Key": {"PK": _ser.serialize(K.pk(slug)),
                            "SK": _ser.serialize(K.project_sk())},
                    "ConditionExpression": "attribute_exists(PK) AND #pid = :pid",
                    "ExpressionAttributeNames": {"#pid": "public_id"},
                    "ExpressionAttributeValues": {":pid": _ser.serialize(pid)}}},
                # Never attach a client that was archived (or vanished) meanwhile.
                # 8f18886d: in the same step, bump the client's attach_seq and
                # record the slug, so a concurrent currency PATCH (which fences
                # on attach_seq and reads attached_slugs consistently) cannot
                # miss this attach. Stays at index 2 (the NotFound mapping below).
                {"Update": {
                    "TableName": self.table_name,
                    "Key": {"PK": _ser.serialize(K.client_pk(cid)),
                            "SK": _ser.serialize(K.client_sk())},
                    "UpdateExpression": "ADD #seq :one, #slugs :slug",
                    "ConditionExpression": (
                        "attribute_exists(PK)" if allow_archived else
                        "attribute_exists(PK) AND attribute_not_exists(#arc)"),
                    "ExpressionAttributeNames": {
                        "#seq": "attach_seq", "#slugs": "attached_slugs",
                        **({} if allow_archived else {"#arc": "archived_at"})},
                    "ExpressionAttributeValues": {":one": _ser.serialize(1),
                                                  ":slug": _ser.serialize({slug})}}},
            ]
            try:
                self._transact_raw(actions)
                return
            except Conflict as exc:
                reasons = getattr(exc, "cancellation_reasons", None) or []
                if len(reasons) > 2 and (reasons[2] or {}).get("Code") == _CCF:
                    raise NotFound(CL.CLIENT_NOT_FOUND) from None
                continue  # CCF / TransactionConflict / throttling: re-read, retry
            except (BackendUnavailable, ClientError, BotoCoreError):
                raise self._client_unavailable(None) from None
        raise Conflict(CL.CLIENT_DETACH_BUSY)

    def _client_referenced(self, slug: str, client_id: str,
                           deadline: float | None = None) -> bool:
        """True if the project META, or any epic or task of the project, names
        ``client_id``. Strongly consistent, bounded to the project partition
        (never a Scan); stops at the first page with a match.

        CLIENT-4 MUST store an override under exactly ``CL.CLIENT_ATTR`` on the
        META / EPIC / TASK item, or this check will not see it. ``deadline`` is a
        ``time.monotonic()`` instant; passing it between pages raises
        ``_RefBudgetExceeded``."""
        try:
            meta = self._get(K.pk(slug), K.project_sk(), consistent=True)
        except (ClientError, BotoCoreError) as exc:
            raise self._client_unavailable(exc) from None
        if meta is not None and meta.get(CL.CLIENT_ATTR) == client_id:
            return True
        for prefix, typ in (("EPIC#", "epic"), ("TASK#", "task")):
            kwargs = {
                "KeyConditionExpression": Key("PK").eq(K.pk(slug))
                & Key("SK").begins_with(prefix),
                "FilterExpression": Attr("type").eq(typ)
                & Attr(CL.CLIENT_ATTR).eq(client_id),
                "ProjectionExpression": "PK",
                "ConsistentRead": True,
            }
            while True:
                if deadline is not None and time.monotonic() > deadline:
                    raise _RefBudgetExceeded()
                try:
                    resp = self.table.query(**kwargs)
                except (ClientError, BotoCoreError) as exc:
                    raise self._client_unavailable(exc) from None
                if resp.get("Items"):
                    return True
                lek = resp.get("LastEvaluatedKey")
                if not lek:
                    break
                kwargs["ExclusiveStartKey"] = lek
        return False

    def _detach_release_mark(self, key, token, slug, cid) -> None:
        """Best-effort, bounded: REMOVE our mark. Ends with the mark removed, no
        longer ours, or a warning that it may still be held. Never raises, never
        logs the raw client id or backend error text."""
        for attempt in range(_CLIENT_ATTACH_ATTEMPTS):
            if attempt:
                _txn_backoff(attempt)
            try:
                _retry_txn_conflict(
                    self.table.update_item,
                    Key=key, UpdateExpression="REMOVE #det, #dat",
                    ConditionExpression="#det = :tok",
                    ExpressionAttributeNames={"#det": "detaching",
                                              "#dat": "detaching_at"},
                    ExpressionAttributeValues={":tok": token})
                return
            except ClientError as exc:
                if _is_conditional(exc):
                    return  # another detach/attach owns the mark now
            except BotoCoreError:
                pass
        self._detach_mark_warning(slug, cid)

    @staticmethod
    def _detach_mark_warning(slug, cid) -> None:
        _log.warning("client detach exited while its mark may still be held: "
                     "project=%s client=%s",
                     slug, hashlib.sha256(cid.encode()).hexdigest()[:12])

    def detach_client(self, slug: str, client_id: str) -> None:
        """Detach with a token-guarded ``detaching`` mark (no TTL).

        a. attachment must exist and belong to this project, else 404.
        b. SET ``detaching`` = token (+ ``detaching_at``) on the attachment,
           taking over a mark left by a crashed detach. From here on every
           override write's ``_attachment_condition_check`` fails.
        c. strongly consistent reference check (META, EPIC#, TASK#), time-boxed
           by the per-call ``_CLIENT_DETACH_BUDGET_S`` deadline.
        d. referenced -> best-effort clear of our mark, ``Conflict(CLIENT_REFERENCED)``;
           else delete the attachment conditioned on our token.

        If a concurrent attach/detach changes the attachment under us the whole
        protocol re-runs from (a), at most ``_CLIENT_ATTACH_ATTEMPTS`` times with
        backoff (like Postgres serialising); only then ``Conflict(CLIENT_DETACH_BUSY)``.
        Every attempt ends with our mark removed, deleted, no longer ours, or a
        logged warning that it may still be held (fail closed: overrides are
        refused until a later detach takes over or an attach clears it)."""
        try:
            meta = self._get(K.pk(slug), K.project_sk(), consistent=True)
        except (ClientError, BotoCoreError) as exc:
            raise self._client_unavailable(exc) from None
        if meta is None:
            raise NotFound(f"Project '{slug}' not found.")
        cid = CL.parse_client_id(client_id)  # after the project lookup
        pid = meta["public_id"]
        deadline = time.monotonic() + _CLIENT_DETACH_BUDGET_S  # ONE per call
        for attempt in range(_CLIENT_ATTACH_ATTEMPTS):
            if attempt:
                _txn_backoff(attempt)
            if time.monotonic() > deadline:  # no mark of ours is held here
                raise BackendUnavailable("Detach did not finish in time; retry.")
            if not self._detach_once(slug, cid, pid, deadline):
                return
        raise Conflict(CL.CLIENT_DETACH_BUSY)

    def _detach_once(self, slug: str, cid: str, pid: str,
                     deadline: float | None = None) -> bool:
        """One pass of the protocol. Returns True when it lost a race and the
        caller should re-run from (a); False on success."""
        try:
            att = self._attachment(slug, cid, pid)
        except (ClientError, BotoCoreError) as exc:
            raise self._client_unavailable(exc) from None
        if att is None:
            raise NotFound(CL.CLIENT_NOT_FOUND)
        key = {"PK": K.pk(slug), "SK": K.project_client_sk(cid)}
        token = _uuid()
        names = {"#det": "detaching", "#dat": "detaching_at",
                 "#ppid": "project_public_id"}
        values = {":tok": token, ":dat": _now_iso(), ":pid": pid}
        cond = "attribute_exists(PK) AND #ppid = :pid AND "
        if "detaching" in att:
            cond += "#det = :old"
            values[":old"] = att["detaching"]
        else:
            cond += "attribute_not_exists(#det)"
        try:
            _retry_txn_conflict(
                self.table.update_item,
                Key=key, UpdateExpression="SET #det = :tok, #dat = :dat",
                ConditionExpression=cond, ExpressionAttributeNames=names,
                ExpressionAttributeValues=values)
        except ClientError as exc:
            if not _is_conditional(exc):
                # Response may be lost: token-guarded, safe if the SET never landed.
                self._detach_release_mark(key, token, slug, cid)
                raise self._client_unavailable(exc) from None
            try:
                cur = self._attachment(slug, cid, pid)
            except (ClientError, BotoCoreError, BackendUnavailable):
                self._detach_mark_warning(slug, cid)
                raise self._client_unavailable(None) from None
            if cur is None:
                raise NotFound(CL.CLIENT_NOT_FOUND) from None
            if cur.get("detaching") != token:
                return True  # lost the race: re-run from (a)
            # Our own SET landed (lost response + SDK retry): continue.
        except BotoCoreError as exc:
            self._detach_release_mark(key, token, slug, cid)
            raise self._client_unavailable(exc) from None

        try:
            referenced = self._client_referenced(slug, cid, deadline)
        except _RefBudgetExceeded:
            self._detach_release_mark(key, token, slug, cid)
            raise BackendUnavailable("Detach did not finish in time; retry.") from None
        except Exception:
            self._detach_release_mark(key, token, slug, cid)
            raise
        if referenced:
            self._detach_release_mark(key, token, slug, cid)
            raise Conflict(CL.CLIENT_REFERENCED)

        try:
            _retry_txn_conflict(
                self.table.delete_item,
                Key=key, ConditionExpression="#det = :tok",
                ExpressionAttributeNames={"#det": "detaching"},
                ExpressionAttributeValues={":tok": token})
        except ClientError as exc:
            if not _is_conditional(exc):
                self._detach_release_mark(key, token, slug, cid)
                raise self._client_unavailable(exc) from None
            try:
                cur = self._get(key["PK"], key["SK"], consistent=True)
            except (ClientError, BotoCoreError, BackendUnavailable):
                raise self._client_unavailable(None) from None
            if cur is None:
                # Item absent: a takeover finished the detach, delete_project
                # swept it, or the project was deleted/re-created without a
                # re-attach. The end state is identical (not attached), but OUR
                # delete did not remove it: NotFound, like Postgres's 0-row DELETE.
                raise NotFound(CL.CLIENT_NOT_FOUND) from None
            # The mark is no longer ours (an attach cleared it): re-run.
            return True
        except BotoCoreError as exc:
            self._detach_release_mark(key, token, slug, cid)
            raise self._client_unavailable(exc) from None
        return False

    # ----- client users (ACCESS-5) -------------------------------------- #
    # Items: ``PRINCIPAL#<sub>/CLIENTOF`` {client_id} -- the AUTHORITATIVE link,
    # whose ``attribute_not_exists(PK)`` put is the one-client-per-principal
    # rule (Postgres: the PK) -- and ``CLIENT#<id>/CMEMBER#<sub>`` for the
    # per-client listing. Both are written and deleted in ONE TransactWriteItems.
    @staticmethod
    def _client_member_dto(it) -> ClientMemberDTO:
        return ClientMemberDTO(principal_sub=it["principal_sub"],
                               client_id=it["client_id"],
                               created_at=_dt(it["created_at"]))

    def add_client_member(self, client_id: str, principal_sub: str, *,
                          allow_archived: bool = False) -> ClientMemberDTO:
        sub = CL.parse_member_sub(principal_sub)
        cid = CL.parse_client_id(client_id)
        for attempt in range(_CLIENT_ATTACH_ATTEMPTS):
            if attempt:
                _txn_backoff(attempt)
            # Same order as Postgres: an unknown/archived client is NotFound even
            # when the link already exists; then an existing link decides.
            cl = self._get(K.client_pk(cid), K.client_sk(), consistent=True)
            if cl is None or (cl.get("archived_at") and not allow_archived):
                raise NotFound(CL.CLIENT_NOT_FOUND)
            cur = self._get(K.principal_pk(sub), K.client_of_sk(), consistent=True)
            if cur is not None:
                if cur.get("client_id") == cid:
                    return self._client_member_dto(cur)  # idempotent
                raise Conflict(CL.CLIENT_MEMBER_TAKEN)
            now = _now_iso()
            link = {"PK": K.principal_pk(sub), "SK": K.client_of_sk(),
                    "type": "client_of", "principal_sub": sub, "client_id": cid,
                    "created_at": now}
            member = {"PK": K.client_pk(cid), "SK": K.client_member_sk(sub),
                      "type": "client_member", "principal_sub": sub,
                      "client_id": cid, "created_at": now}
            actions = [
                {"Put": {"TableName": self.table_name,
                         "Item": _serialize_for_txn(link),
                         "ConditionExpression": "attribute_not_exists(PK)"}},
                {"Put": {"TableName": self.table_name,
                         "Item": _serialize_for_txn(member)}},
                # Atomic against archive_client (Postgres: FOR SHARE).
                {"ConditionCheck": {
                    "TableName": self.table_name,
                    "Key": {"PK": _ser.serialize(K.client_pk(cid)),
                            "SK": _ser.serialize(K.client_sk())},
                    **({"ConditionExpression": "attribute_exists(PK)"}
                       if allow_archived else {
                           "ConditionExpression":
                               "attribute_exists(PK) AND attribute_not_exists(#arc)",
                           "ExpressionAttributeNames": {"#arc": "archived_at"}})}},
            ]
            try:
                self._transact_raw(actions)
                return self._client_member_dto(link)
            except Conflict as exc:
                reasons = getattr(exc, "cancellation_reasons", None) or []
                if len(reasons) > 2 and (reasons[2] or {}).get("Code") == _CCF:
                    raise NotFound(CL.CLIENT_NOT_FOUND) from None
                if not _member_txn_retryable(reasons):
                    raise self._client_unavailable(None) from None
                continue  # a racing link (index 0) or a txn conflict: re-read
            except (BackendUnavailable, ClientError, BotoCoreError):
                raise self._client_unavailable(None) from None
        raise Conflict(CL.CLIENT_MEMBER_BUSY)

    def remove_client_member(self, client_id: str, principal_sub: str) -> None:
        sub = CL.parse_member_sub(principal_sub)
        cid = CL.parse_client_id(client_id)
        for attempt in range(_CLIENT_ATTACH_ATTEMPTS):
            if attempt:
                _txn_backoff(attempt)
            cur = self._get(K.principal_pk(sub), K.client_of_sk(), consistent=True)
            if cur is None or cur.get("client_id") != cid:
                return  # idempotent: not linked to THIS client
            actions = [
                {"Delete": {
                    "TableName": self.table_name,
                    "Key": {"PK": _ser.serialize(K.principal_pk(sub)),
                            "SK": _ser.serialize(K.client_of_sk())},
                    "ConditionExpression": "#cid = :cid",
                    "ExpressionAttributeNames": {"#cid": "client_id"},
                    "ExpressionAttributeValues": {":cid": _ser.serialize(cid)}}},
                {"Delete": {
                    "TableName": self.table_name,
                    "Key": {"PK": _ser.serialize(K.client_pk(cid)),
                            "SK": _ser.serialize(K.client_member_sk(sub))}}},
            ]
            try:
                self._transact_raw(actions)
                return
            except Conflict as exc:
                if not _member_txn_retryable(
                        getattr(exc, "cancellation_reasons", None) or []):
                    raise self._client_unavailable(None) from None
                continue  # re-read: already gone, relinked, or a txn conflict
            except (BackendUnavailable, ClientError, BotoCoreError):
                raise self._client_unavailable(None) from None
        raise Conflict(CL.CLIENT_MEMBER_BUSY)

    def get_client_member(self, principal_sub: str) -> ClientMemberDTO | None:
        try:
            sub = CL.parse_member_sub(principal_sub)
        except InvalidInput:
            return None
        it = self._get(K.principal_pk(sub), K.client_of_sk(), consistent=True)
        return None if it is None else self._client_member_dto(it)

    def list_client_members(self, client_id: str) -> list[ClientMemberDTO]:
        cid = CL.parse_client_id(client_id)
        rows = self._query(
            KeyConditionExpression=Key("PK").eq(K.client_pk(cid))
            & Key("SK").begins_with(K.client_member_prefix()),
            ConsistentRead=True)
        return CL.sort_client_members(self._client_member_dto(r) for r in rows
                                      if r.get("type") == "client_member")

    def client_attached(self, slug: str, client_id: str) -> bool:
        try:
            cid = CL.parse_client_id(client_id)
        except NotFound:
            return False
        meta = self._get(K.pk(slug), K.project_sk(), consistent=True)
        if meta is None:
            return False
        # Stranded attachments (another project's public_id) are not attached;
        # a detaching-marked one still is, as on Postgres until detach commits.
        return self._attachment(slug, cid, meta["public_id"]) is not None

    # ----- agents ------------------------------------------------------ #
    def _agent_dto(self, slug, it) -> AgentDTO:
        return AgentDTO(
            public_id=it["public_id"], project=slug, slug=it["slug"],
            display_name=it.get("display_name"), kind=it.get("kind", "agent"),
            created_at=_dt(it["created_at"]),
        )

    def list_agents(self, slug: str) -> list[AgentDTO]:
        self._project_item(slug)
        rows = self._query(
            KeyConditionExpression=Key("PK").eq(K.pk(slug))
            & Key("SK").begins_with("AGENT#")
        )
        rows.sort(key=lambda r: r["slug"])
        return [self._agent_dto(slug, r) for r in rows]

    def upsert_agent(self, slug: str, data: dict) -> AgentDTO:
        self._project_item(slug)
        aslug = data["slug"]
        existing = self._get(K.pk(slug), K.agent_sk(aslug))
        if existing is None:
            item = {
                "PK": K.pk(slug), "SK": K.agent_sk(aslug), "type": "agent",
                "public_id": _uuid(), "slug": aslug,
                "display_name": data.get("display_name"),
                "kind": data.get("kind", "agent"), "created_at": _now_iso(),
            }
        else:
            item = existing
            for k, v in data.items():
                item[k] = v
        self._put(item)
        return self._agent_dto(slug, item)

    # ----- project membership (ISO-1; dormant) ------------------------- #
    def _member_dto(self, it) -> MemberDTO:
        return MemberDTO(
            project_slug=it["project_slug"], principal_sub=it["principal_sub"],
            principal_name=it.get("principal_name"), role=it["role"],
            created_at=_dt(it["created_at"]),
            # ACCESS-4: absent on items written before the attribute existed ->
            # False, matching the Postgres column's server_default.
            billing=bool(it.get("billing", False)),
        )

    def get_membership(self, project_slug: str, principal_sub: str) -> MemberDTO | None:
        self._project_item(project_slug)
        # 7fed3218 (data-reviewer P1): strongly consistent, as Postgres reads
        # committed data. The members route fills omitted fields from this
        # read and decides 201/200/422/403 on it; a stale "absent" or stale
        # billing would give a 422 or a 403 where Postgres gives 200 (the CAS
        # protects the data, not the status code). It also makes every
        # membership-based authorization read immediate.
        it = self._get(K.pk(project_slug), K.member_sk(principal_sub), consistent=True)
        return self._member_dto(it) if it is not None else None

    def list_members(self, project_slug: str) -> list[MemberDTO]:
        self._project_item(project_slug)
        rows = self._query(
            KeyConditionExpression=Key("PK").eq(K.pk(project_slug))
            & Key("SK").begins_with(K.member_prefix())
        )
        rows.sort(key=lambda r: r["principal_sub"])
        return [self._member_dto(r) for r in rows]

    @staticmethod
    def _member_matches(expected: MemberDTO):
        """Condition: the stored item still has ``expected``'s role, billing and
        name (2484f2cf). Mirrors the Postgres predicate: a missing ``billing``
        is False (legacy items) and a missing ``principal_name`` is None (it is
        stripped on write). Values bind via boto3's ExpressionAttributeValues."""
        cond = Attr("role").eq(expected.role)
        if expected.billing:
            cond = cond & Attr("billing").eq(True)
        else:
            cond = cond & (Attr("billing").not_exists() | Attr("billing").eq(False))
        if expected.principal_name is None:
            cond = cond & (Attr("principal_name").not_exists()
                           | Attr("principal_name").attribute_type("NULL"))
        else:
            cond = cond & Attr("principal_name").eq(expected.principal_name)
        return cond

    @staticmethod
    def _member_write_error(exc) -> Exception:
        """A failed member write -> ``MemberChanged`` for a lost condition, else
        the neutral ``BackendUnavailable`` (parity with Postgres: never a raw
        ``ClientError`` -> 500, never the DynamoDB error text)."""
        if (isinstance(exc, ClientError)
                and exc.response.get("Error", {}).get("Code")
                == "ConditionalCheckFailedException"):
            return MemberChanged()
        # The 503 handler logs this text server-side and never returns it.
        return BackendUnavailable(str(exc))

    def add_member(self, project_slug: str, principal_sub: str,
                   principal_name: str | None, role: str,
                   billing: bool = False, *,
                   expected=ANY_MEMBERSHIP) -> MemberDTO:
        self._project_item(project_slug)
        pk, sk = K.pk(project_slug), K.member_sk(principal_sub)
        if expected is not ANY_MEMBERSHIP and expected is not None:
            # 2484f2cf: one conditional UpdateItem. It keeps created_at and the
            # GSI6 keys in place, so no read is needed to rebuild the item.
            # Placeholders are prefixed so they can never meet the ones boto3
            # generates for the Attr condition (#n0, :v0, ...).
            names = {"#m_role": "role", "#m_billing": "billing",
                     "#m_name": "principal_name"}
            values = {":m_role": role, ":m_billing": bool(billing)}
            expr = "SET #m_role = :m_role, #m_billing = :m_billing"
            if principal_name is None:
                expr += " REMOVE #m_name"
            else:
                expr += ", #m_name = :m_name"
                values[":m_name"] = principal_name
            try:
                resp = self.table.update_item(
                    Key={"PK": pk, "SK": sk}, UpdateExpression=expr,
                    ExpressionAttributeNames=names,
                    ExpressionAttributeValues=values,
                    ConditionExpression=self._member_matches(expected),
                    ReturnValues="ALL_NEW")
            except (ClientError, BotoCoreError) as exc:
                raise self._member_write_error(exc) from exc
            return self._member_dto(resp["Attributes"])
        if expected is None:
            existing = None
            condition = Attr("PK").not_exists()  # insert only if still absent
        else:
            existing = self._get(pk, sk)
            condition = None
        # idempotent upsert: keep the original created_at, update role/name.
        created_at = existing["created_at"] if existing else _now_iso()
        item = {
            "PK": pk, "SK": sk,
            "type": "member", "project_slug": project_slug,
            "principal_sub": principal_sub, "principal_name": principal_name,
            "role": role, "billing": bool(billing), "created_at": created_at,
            "GSI6PK": K.gsi6_member_pk(principal_sub),
            "GSI6SK": K.gsi6_sk(project_slug),
        }
        try:
            self._put(item, condition=condition)
        except (ClientError, BotoCoreError) as exc:
            raise self._member_write_error(exc) from exc
        return self._member_dto(item)

    def remove_member(self, project_slug: str, principal_sub: str, *,
                      expected=ANY_MEMBERSHIP) -> None:
        if expected is None:
            self._project_item(project_slug)
            # Read as absent: removing it is a no-op that linearizes at that
            # read, so there is nothing to write (parity with Postgres).
            return
        # ConsistentRead, as every timer path reads META: a stale public_id would
        # miss this incarnation's running entry (data-reviewer P2).
        meta = self._get(K.pk(project_slug), K.project_sk(), consistent=True)
        if meta is None:
            raise NotFound(f"Project '{project_slug}' not found.")
        key = {"PK": K.pk(project_slug), "SK": K.member_sk(principal_sub)}
        cond = None
        if expected is not ANY_MEMBERSHIP:
            # Already gone is still the idempotent no-op; present must match.
            cond = Attr("PK").not_exists() | self._member_matches(expected)
        try:
            sub = T.require_principal(principal_sub)
        except InvalidInput:
            sub = None  # not a Cognito uuid: it can never have held a timer
        if sub is None:
            kwargs = {"Key": key}
            if cond is not None:
                kwargs["ConditionExpression"] = cond
            try:
                # idempotent: deleting an absent item is a no-op on DynamoDB.
                self.table.delete_item(**kwargs)
            except (ClientError, BotoCoreError) as exc:
                raise self._member_write_error(exc) from exc
            return
        # cfd836f3: the membership Delete and the stop of this person's running
        # timer in THIS project are ONE TransactWriteItems (at most 4 actions:
        # the Delete, the entry close, the sentinel Delete, the TRUN# rewrite).
        delete = {"TableName": self.table_name,
                  "Key": {"PK": _ser.serialize(key["PK"]),
                          "SK": _ser.serialize(key["SK"])}}
        if cond is not None:
            built = ConditionExpressionBuilder().build_expression(cond)
            delete["ConditionExpression"] = built.condition_expression
            delete["ExpressionAttributeNames"] = built.attribute_name_placeholders
            if built.attribute_value_placeholders:
                delete["ExpressionAttributeValues"] = self._av(
                    built.attribute_value_placeholders)
        for attempt in range(_TIMER_TXN_ATTEMPTS):
            try:
                actions = [{"Delete": delete},
                           *self._member_timer_stop_actions(project_slug, meta,
                                                            sub, T.now())]
                self._transact_raw(actions)
                return
            except Conflict as exc:
                reasons = getattr(exc, "cancellation_reasons", None) or []
                if reasons and (reasons[0] or {}).get("Code") == _CCF:
                    raise MemberChanged() from exc
                if not self._timer_retryable(exc):
                    raise BackendUnavailable(
                        f"remove_member rejected: {reasons!r}") from exc
            except (ClientError, BotoCoreError) as exc:
                raise BackendUnavailable(str(exc)) from exc
            if attempt + 1 < _TIMER_TXN_ATTEMPTS:
                _txn_backoff(attempt)
        _log.warning("remove_member did not settle: project=%s", project_slug)
        raise BackendUnavailable("remove_member did not settle after "
                                 f"{_TIMER_TXN_ATTEMPTS} attempts; retry.")

    def _member_timer_stop_actions(self, slug: str, meta: dict, sub: str, at) -> list:
        """cfd836f3: the actions that leave ``sub`` with no running timer in
        ``slug``, for the removal's transaction. Running here: close it, release
        the sentinel and drop the TRUN# runner (as stop does). Otherwise: a
        ConditionCheck pinning the sentinel exactly as read, so a start that
        commits after the read cancels the removal, which re-reads and closes
        it. (A member-checked start that loses to the removal fails its own
        ConditionCheck on the membership item: ``start_timer``.)"""
        sent, running, rslug, _check = self._sentinel_state(sub)
        pid = meta.get("public_id")
        if (running is not None and rslug == slug
                and running.get("project_public_id") == pid):
            return self._te_remove_actions(
                slug, pid, running,
                remove_op=self._te_close_action(slug, running, at))
        check = {"TableName": self.table_name,
                 "Key": {"PK": _ser.serialize(K.timer_pk(sub)),
                         "SK": _ser.serialize(K.timer_sk())}}
        if sent is None:
            check["ConditionExpression"] = "attribute_not_exists(PK)"
        elif sent.get("entry_id") is None:
            check["ConditionExpression"] = ("attribute_exists(PK) AND "
                                            "attribute_not_exists(entry_id)")
        else:
            check["ConditionExpression"] = "entry_id = :old"
            check["ExpressionAttributeValues"] = self._av(
                {":old": sent.get("entry_id")})
        return [{"ConditionCheck": check}]

    def list_projects_for_principal(self, principal_sub: str) -> list[MemberDTO]:
        rows = self._query(
            IndexName=K.GSI6,
            KeyConditionExpression=Key("GSI6PK").eq(
                K.gsi6_member_pk(principal_sub)),
        )
        rows.sort(key=lambda r: r["project_slug"])
        return [self._member_dto(r) for r in rows]

    # ----- per-principal project folders (/me/project-folders) --------- #
    # ONE item per principal: PK=PRINCIPAL#<sub>, SK=PROJECT_FOLDERS. The layout
    # is stored as a JSON STRING (``layout``) rather than a native List/Map: it is
    # the same JSON document Postgres keeps in JSONB (parity by construction, no
    # Decimal round-trip), and it is the compact encoding against the 400 KB item
    # cap -- at the schema caps (100 folders x 64 astral-plane chars, each 12 bytes
    # escaped, + 2000 x 64-char slugs) the document is ~217 KB.
    def get_project_folders(self, principal_sub: str) -> ProjectFoldersDTO:
        it = self._get(K.principal_pk(principal_sub), K.project_folders_sk(),
                       consistent=True)
        if it is None:
            return ProjectFoldersDTO(folders=[], version=0, updated_at=None)
        return ProjectFoldersDTO(
            folders=json.loads(it["layout"]),
            version=int(_pyify(it["version"])),
            updated_at=_dt(it.get("updated_at")),
        )

    def put_project_folders(self, principal_sub: str, folders: list, *,
                            expected_version: int) -> ProjectFoldersDTO:
        now_iso = _now_iso()
        new_version = expected_version + 1
        item = {
            "PK": K.principal_pk(principal_sub), "SK": K.project_folders_sk(),
            "type": "project_folders", "principal_sub": principal_sub,
            "layout": json.dumps(folders, separators=(",", ":")),
            "version": new_version, "updated_at": now_iso,
        }
        # ONE conditional PutItem, mirroring Postgres' INSERT ON CONFLICT DO
        # NOTHING (v0) / UPDATE ... WHERE version = :expected. The v0 create is
        # race-free because ``attribute_not_exists(PK)`` is evaluated atomically
        # with the write: of N racing creators exactly one lands.
        if expected_version == 0:
            kwargs = {"ConditionExpression": "attribute_not_exists(PK)"}
        else:
            kwargs = {
                "ConditionExpression": "#v = :expected",
                "ExpressionAttributeNames": {"#v": "version"},
                "ExpressionAttributeValues": _ddbify({":expected": expected_version}),
            }
        try:
            self.table.put_item(Item=_strip_none(_ddbify(item)), **kwargs)
        except ClientError as exc:
            if _is_conditional(exc):
                raise VersionConflict(folders_conflict_message(
                    lambda: self.get_project_folders(principal_sub).version,
                    expected_version)) from exc
            raise BackendUnavailable(str(exc)) from exc  # pragma: no cover
        except BotoCoreError as exc:  # pragma: no cover - infra
            raise BackendUnavailable(str(exc)) from exc
        return ProjectFoldersDTO(folders=list(folders), version=new_version,
                                 updated_at=_dt(now_iso))

    # ----- epics ------------------------------------------------------- #
    def _epic_item(self, slug: str, key: str, *, consistent: bool = False):
        item = self._get(K.pk(slug), K.epic_sk(key), consistent=consistent)
        if item is None:
            raise NotFound(f"Epic '{key}' not found.")
        return item

    def _epic_dto(self, it, meta=None) -> EpicDTO:
        """``meta`` (the project META item) resolves ``effective_client_id``
        (CLIENT-4); without it (change snapshots) that stays None."""
        own = it.get(CL.CLIENT_ATTR)
        return EpicDTO(
            public_id=it["public_id"], key=it["key"], title=it["title"],
            description=it.get("description"), section=it.get("section", "backlog"),
            position=_pyify(it.get("position", 1000.0)),
            client_id=own,
            effective_client_id=CL.effective_client_id(
                own, None, meta.get(CL.CLIENT_ATTR) if meta else None),
            sprints=sorted(it.get(EPIC_SPRINTS_ATTR) or ()),
        )

    def list_epics(self, slug: str, *, client_scope: str | None = None) -> list[EpicDTO]:
        meta = self._project_item(slug)
        return self._epics_in_scope(slug, meta, client_scope)

    def _epics_in_scope(self, slug: str, meta, client_scope: str | None) -> list[EpicDTO]:
        rows = self._query(
            KeyConditionExpression=Key("PK").eq(K.pk(slug))
            & Key("SK").begins_with("EPIC#"),
            FilterExpression=Attr("type").eq("epic"),
        )
        rows.sort(key=lambda r: (_pyify(r.get("position", 1000.0)), r["key"]))
        dtos = [self._epic_dto(r, meta) for r in rows]
        # ACCESS-6: over the whole (unpaged) list, as Postgres does.
        return [d for d in dtos if CL.in_scope(d.effective_client_id, client_scope)]

    def _scoped_epic_item(self, slug: str, key: str, meta, client_scope: str | None):
        """ACCESS-6: ``_epic_item``, but an epic outside ``client_scope`` is the
        SAME missing-epic NotFound (no existence oracle)."""
        item = self._epic_item(slug, key)
        if client_scope is not None and not CL.in_scope(
                self._epic_dto(item, meta).effective_client_id, client_scope):
            raise NotFound(f"Epic '{key}' not found.")
        return item

    def _visible_epic_keys(self, slug: str, meta, client_scope: str | None) -> frozenset:
        """ACCESS-6: keys of the project's epics whose effective client is
        ``client_scope`` (empty when unscoped; callers skip it then)."""
        if client_scope is None:
            return frozenset()
        return frozenset(d.key for d in self._epics_in_scope(slug, meta, client_scope))

    def create_epic(self, slug: str, data: dict, *,
                    client_change_allowed: bool = True) -> EpicDTO:
        meta = self._project_item(slug)
        # CLIENT-4: the duplicate-key 409 wins over a bad client id (Postgres
        # checks the existing epic first); the conditional Put still backstops it.
        if self._get(K.pk(slug), K.epic_sk(data["key"]), consistent=True) is not None:
            raise Conflict(f"Epic '{data['key']}' already exists.")
        cid = CL.parse_override_client_id(data.get("client_id"))
        if cid:
            # 6f8752fc: ANY explicit epic override needs billing, even one
            # equal to the project's client (it would stop following a later
            # project change). Before the META read: nothing to compare.
            if not client_change_allowed:
                raise CL.change_refused()
            meta = self._get(K.pk(slug), K.project_sk(), consistent=True)
            if meta is None:
                raise NotFound(f"Project '{slug}' not found.")
        now = _now_iso()
        item = {
            "PK": K.pk(slug), "SK": K.epic_sk(data["key"]), "type": "epic",
            "public_id": _uuid(), "key": data["key"], "title": data["title"],
            "description": data.get("description"),
            "section": data.get("section", "backlog"),
            "position": data.get("position", 1000.0),
            "created_at": now, "updated_at": now,
            CL.CHANGED_ATTR: now,  # PORTAL-2: client marker, set at create
        }
        if cid:
            item[CL.CLIENT_ATTR] = cid
        checks = self._override_checks(slug, cid, meta["public_id"]) if cid else []
        # SPRINT-6: the initial sprints (after the duplicate-key and client
        # checks), each pinned open by a ConditionCheck in this transaction.
        pid = meta["public_id"]
        targets = {}
        for ref in SM.parse_ref_list(data.get("sprints")):
            it = self._join_sprint_item(slug, pid, ref)
            SM.require_joinable(it["key"], it.get("state"), it.get("kind"))
            targets.setdefault(it["key"], it)
        sprint_actions = []
        if targets:
            item[EPIC_SPRINTS_ATTR] = set(targets)
            joined = _now()
            for it in targets.values():
                sprint_actions += self._sprint_join_actions(
                    slug, pid, it, item["public_id"], joined, entity_type=SM.ENTITY_EPIC)
        for attempt in range(_EPIC_PATCH_ATTEMPTS):
            seq = self._next_change_seq(slug)
            change = self._change_item(slug, seq, "epic", item["public_id"], "upsert",
                                       None, epic_snapshot(self._epic_dto(item)))
            try:
                self._transact([
                    (item, "attribute_not_exists(PK)", None, None),
                    (change, None, None, None),
                ], raw=[*checks, *sprint_actions])
                return self._epic_dto(item, meta)
            except Conflict as exc:
                if checks and self._override_lost(exc, 2, 2):
                    raise CL.override_rejected() from None
                failed = self._failed_sprint_check(exc, 2 + len(checks), sprint_actions)
                if failed:
                    raise SM.not_open(failed) from None
                codes = [(r or {}).get("Code") for r in
                         (getattr(exc, "cancellation_reasons", None) or [])]
                # SPRINT-6: a transient conflict on a SPRINT# item (concurrent
                # joins) is retried below, never reported as a duplicate key.
                if (not checks and not sprint_actions) or (codes and codes[0] == _CCF):
                    raise Conflict(f"Epic '{data['key']}' already exists.") from exc
                # CLIENT-4: a TransactionConflict on the attachment (a concurrent
                # override or detach mark) or throttling is transient: back off
                # and retry; anything else (or out of attempts) is a 503.
                transient = any(c == _TXN_CONFLICT or "Throttl" in (c or "")
                                or c == "ProvisionedThroughputExceeded" for c in codes)
                if transient and attempt + 1 < _EPIC_PATCH_ATTEMPTS:
                    _txn_backoff(attempt)
                    continue
                raise BackendUnavailable(
                    f"Epic '{data['key']}' create did not commit; retry.") from exc
        raise AssertionError("unreachable")  # pragma: no cover

    def get_epic(self, slug: str, key: str, *, client_scope: str | None = None,
                 consistent: bool = False) -> EpicDTO:
        meta = self._project_item(slug, consistent=consistent)
        if client_scope is None:
            return self._epic_dto(self._epic_item(slug, key, consistent=consistent), meta)
        return self._epic_dto(self._scoped_epic_item(slug, key, meta, client_scope), meta)

    # ----- epics: sprint membership (SPRINT-6) -------------------------- #
    # Shared rules: app/storage/sprint_membership.py. One TransactWriteItems
    # per change: the epic Update (string-set ADD/DELETE of the sprint key,
    # SET updated_at, pinned to the updated_at it read, exactly as update_epic
    # pins it, so the change snapshot is never built from a stale read), the
    # change entry, then the join ConditionCheck + pointer Put (add) or the
    # pointer Delete + history Put (remove).
    def add_epic_sprint(self, slug: str, key: str, sprint_ref: str) -> EpicDTO:
        return self._epic_membership(slug, key, sprint_ref, add=True)

    def remove_epic_sprint(self, slug: str, key: str, sprint_ref: str) -> EpicDTO:
        return self._epic_membership(slug, key, sprint_ref, add=False)

    def _epic_membership(self, slug: str, key: str, sprint_ref: str, *, add: bool) -> EpicDTO:
        meta = self._project_item(slug)
        pid = meta["public_id"]
        sk = K.epic_sk(key)
        if self._get(K.pk(slug), sk, consistent=True) is None:
            raise NotFound(f"Epic '{key}' not found.")
        ref = SM.require_ref(sprint_ref)
        target = (self._join_sprint_item(slug, pid, ref) if add
                  else self._sprint_item(slug, pid, ref))
        skey = target["key"]
        for attempt in range(_EPIC_PATCH_ATTEMPTS):
            item = self._get(K.pk(slug), sk, consistent=True)
            if item is None:
                raise NotFound(f"Epic '{key}' not found.")
            current = set(item.get(EPIC_SPRINTS_ATTR) or ())
            if (skey in current) == add:   # idempotent: nothing to change
                return self._epic_dto(item, meta)
            now = _now()
            new = dict(item)
            new["updated_at"] = now.isoformat()
            if add:
                SM.require_joinable(skey, target.get("state"), target.get("kind"))
                SM.require_trackable_task(item["public_id"])
                new[EPIC_SPRINTS_ATTR] = current | {skey}
                tail = self._sprint_join_actions(slug, pid, target, item["public_id"], now,
                                                 entity_type=SM.ENTITY_EPIC)
                expr = "ADD #sp :s SET #upd = :now"
            else:
                rest = current - {skey}
                if rest:
                    new[EPIC_SPRINTS_ATTR] = rest
                else:
                    new.pop(EPIC_SPRINTS_ATTR, None)
                tail = self._epic_leave_actions(slug, pid, item, target, now)
                expr = "DELETE #sp :s SET #upd = :now"
            names = {"#sp": EPIC_SPRINTS_ATTR, "#upd": "updated_at"}
            vals = {":s": {skey}, ":now": new["updated_at"]}
            cond = "attribute_exists(PK)"
            if "updated_at" in item:
                cond += " AND #upd = :prev_upd"
                vals[":prev_upd"] = item["updated_at"]
            else:
                cond += " AND attribute_not_exists(#upd)"
            seq = self._next_change_seq(slug)
            change = self._change_item(slug, seq, "epic", item["public_id"], "upsert",
                                       None, epic_snapshot(self._epic_dto(new)))
            try:
                self._transact_raw([
                    {"Update": {
                        "TableName": self.table_name,
                        "Key": {"PK": _ser.serialize(K.pk(slug)), "SK": _ser.serialize(sk)},
                        "UpdateExpression": expr, "ConditionExpression": cond,
                        "ExpressionAttributeNames": names,
                        "ExpressionAttributeValues": {
                            k: _ser.serialize(_ddbify(v)) for k, v in vals.items()}}},
                    {"Put": {"TableName": self.table_name, "Item": _serialize_for_txn(change)}},
                    *tail,
                ])
                return self._epic_dto(new, meta)
            except Conflict as exc:
                codes = self._txn_codes(exc)
                # The pinned epic Update (index 0) losing wins: re-read first.
                if add and codes[:1] != [_CCF] and len(codes) > 2 and codes[2] == _CCF:
                    raise SM.not_open(skey) from None
                if not (codes[:1] == [_CCF] or self._transient(codes)):
                    raise BackendUnavailable(
                        f"Epic '{key}' sprint change was rejected: {codes}") from exc
                if attempt + 1 < _EPIC_PATCH_ATTEMPTS:
                    _txn_backoff(attempt)
        if self._get(K.pk(slug), sk, consistent=True) is None:
            raise NotFound(f"Epic '{key}' not found.")
        raise BackendUnavailable(
            f"Epic '{key}' sprint change did not commit after {_EPIC_PATCH_ATTEMPTS} "
            "attempts (concurrent updates); retry.")

    def _epic_leave_actions(self, slug: str, pid: str, epic: dict, sprint_it: dict,
                            now: datetime) -> list:
        """[Delete: the epic's pointer, Put: its closed history interval]. The
        interval's ``joined_at`` is the pointer's (strong read; ``now`` if the
        pointer was lost to drift, L7)."""
        skey, pubid = sprint_it["key"], epic["public_id"]
        SM.require_trackable_task(pubid)
        psk = K.sprint_item_sk(skey, SM.ENTITY_EPIC, pubid)
        pointer = self._get(K.pk(slug), psk, consistent=True)
        joined = self._epic_joined_at(pointer, epic)
        iv = SM.interval(
            entity_type=SM.ENTITY_EPIC, entity_pubid=pubid, entity_key=epic.get("key"),
            sprint_key=skey, sprint_pubid=sprint_it.get("public_id"), joined_at=joined,
            left_at=now, left_reason=SM.REMOVED, to_sprint_key=None, entity_version=None,
            actor=SC.current_actor())
        return [
            {"Delete": {"TableName": self.table_name,
                        "Key": {"PK": _ser.serialize(K.pk(slug)), "SK": _ser.serialize(psk)}}},
            {"Put": {"TableName": self.table_name,
                     "Item": _serialize_for_txn(self._sprint_hist_item(slug, pid, iv)),
                     "ConditionExpression": "attribute_not_exists(PK)"}},
        ]

    def update_epic(self, slug: str, key: str, patch: dict, *,
                    client_change_allowed: bool = True) -> EpicDTO:
        """BOARDS-PRE-3: the epic Update SETs only the patched attributes, so two
        concurrent PATCHes of different fields both persist (Postgres parity).

        The change-log entry (UI-DELTA) carries a full snapshot and commits in the
        SAME transaction, so the snapshot must describe the item as written. EVERY
        attempt therefore pins the ``updated_at`` it read (strong read): if another
        PATCH committed in between, the transaction cancels and we back off,
        re-read and retry, so a committed snapshot is never built from a stale
        read (Postgres gets the same by refreshing under the row lock). A fresh
        change ``seq`` per attempt is REQUIRED, not waste: it is allocated after
        that attempt's read, so seq order matches commit order; the feed tolerates
        the gaps (a cursor is "after seq N", never "seq N+1").

        Only a failed pin (``ConditionalCheckFailed`` on the Update, or a bare
        cancellation with no reasons) or a transient (``TransactionConflict``,
        throttling, ``ProvisionedThroughputExceeded``) is retried; any other
        cancellation raises at once. Out of attempts: 404 if the epic is gone,
        else 503 — retry-safe, the patch is idempotent field SETs."""
        meta = self._project_item(slug)
        sk = K.epic_sk(key)
        gated = "client_id" in patch and not client_change_allowed
        for attempt in range(_EPIC_PATCH_ATTEMPTS):
            if gated:
                # cb325a28: the epic and META from ONE snapshot (no separate
                # reads); the Update below pins this item's updated_at.
                item, snap_meta = self._snapshot([(K.pk(slug), sk),
                                                  (K.pk(slug), K.project_sk())])
            else:
                item, snap_meta = self._get(K.pk(slug), sk, consistent=True), None
            if item is None:
                raise NotFound(f"Epic '{key}' not found.")
            if "client_id" in patch:  # CLIENT-4: after the epic's 404
                patch = {**patch,
                         "client_id": CL.parse_override_client_id(patch["client_id"])}
                # Strong: the META check below must name the CURRENT project,
                # and the response's effective client must see a fresh override.
                meta = (snap_meta if gated
                        else self._get(K.pk(slug), K.project_sk(), consistent=True))
                if meta is None:
                    raise NotFound(f"Project '{slug}' not found.")
                if gated and patch["client_id"] is not None:
                    # 6f8752fc: setting ANY explicit override needs billing.
                    raise CL.change_refused()
                if gated and item.get(CL.CLIENT_ATTR):
                    # 90788b5e (2026-11-21): clearing an explicit override needs
                    # billing whatever its effect; null on an epic with no
                    # override is a no-op and passes. ``item`` is the snapshot
                    # the Update below pins by updated_at.
                    raise CL.change_refused()
            cid = patch.get("client_id")
            now = _now_iso()
            # PORTAL-2: marker moves in this same Update when client_id changes.
            upd, names, vals = _patch_update_expr(
                _with_client_marker(patch, item, now), now)
            cond = "attribute_exists(PK)"
            if "updated_at" in item:
                cond += " AND #upd = :prev_upd"
                vals[":prev_upd"] = item["updated_at"]
            else:
                cond += " AND attribute_not_exists(#upd)"
            new = dict(item)
            new.update(patch)
            new["updated_at"] = now
            new = _strip_none(new)
            seq = self._next_change_seq(slug)
            change = self._change_item(slug, seq, "epic", new["public_id"], "upsert",
                                       None, epic_snapshot(self._epic_dto(new)))
            checks = (self._override_checks(slug, cid, meta["public_id"])
                      if cid else [])
            actions = [
                {"Update": {
                    "TableName": self.table_name,
                    "Key": {"PK": _ser.serialize(K.pk(slug)), "SK": _ser.serialize(sk)},
                    "UpdateExpression": upd,
                    "ConditionExpression": cond,
                    "ExpressionAttributeNames": names,
                    "ExpressionAttributeValues": {
                        k: _ser.serialize(_ddbify(v)) for k, v in vals.items()},
                }},
                {"Put": {"TableName": self.table_name,
                         "Item": _serialize_for_txn(change)}},
                *checks,  # CLIENT-4: indexes 2, 3
            ]
            try:
                self._transact_raw(actions)
            except Conflict as exc:
                if checks and self._override_lost(exc, 2, 2):
                    raise CL.override_rejected() from None
                reasons = getattr(exc, "cancellation_reasons", None) or []
                codes = [r.get("Code") for r in reasons]
                retryable = (not reasons or codes[0] == _CCF or _TXN_CONFLICT in codes
                             or any("Throttl" in (c or "")
                                    or c == "ProvisionedThroughputExceeded"
                                    for c in codes))
                if not retryable:
                    raise BackendUnavailable(
                        f"Epic '{key}' update was rejected: {codes}") from exc
                if attempt + 1 < _EPIC_PATCH_ATTEMPTS:
                    _txn_backoff(attempt)
                continue
            return self._epic_dto(new, meta)
        if self._get(K.pk(slug), sk, consistent=True) is None:
            raise NotFound(f"Epic '{key}' not found.")
        _log.warning("epic PATCH out of attempts: project=%s epic=%s attempts=%d",
                     slug, key, _EPIC_PATCH_ATTEMPTS)
        raise BackendUnavailable(
            f"Epic '{key}' update did not commit after {_EPIC_PATCH_ATTEMPTS} "
            "attempts (concurrent updates); retry.")

    def list_epic_notes(self, slug: str, key: str, *,
                        client_scope: str | None = None) -> list[NoteDTO]:
        meta = self._project_item(slug)
        epic = self._scoped_epic_item(slug, key, meta, client_scope)
        rows = self._query(
            KeyConditionExpression=Key("PK").eq(K.pk(slug))
            & Key("SK").begins_with(f"EPIC#{key}#NOTE#")
        )
        notes = [self._note_dto(r) for r in rows]
        if client_scope is None:
            return notes
        # ACCESS-7: a scoped (client) read gets client-visible notes only,
        # PORTAL-2: clipped at the epic's hand-over (unknown: none).
        def mark(it):
            return _dt(it[CL.CHANGED_ATTR]) if it.get(CL.CHANGED_ATTR) else None
        since = CL.epic_since(mark(epic), bool(epic.get(CL.CLIENT_ATTR)), mark(meta))
        if since is None:
            CL.log_history_unknown("list_epic_notes")
        return CL.clip_notes(notes, since, client_scope)

    def append_epic_note(self, slug: str, key: str, data: dict, *,
                         author_label=AUTH.DERIVE) -> NoteDTO:
        self._project_item(slug)
        epic = self._epic_item(slug, key)
        note_item = self._build_note_item(slug, kind="epic", ref_key=key,
                                          epic_key=key, data=data,
                                          author_label=author_label)
        seq = self._next_change_seq(slug)
        change = self._change_item(slug, seq, "epic", epic["public_id"], "upsert",
                                   None, epic_snapshot(self._epic_dto(epic)))
        # ACCESS-7 (reliability F1): the note event commits in the SAME
        # transaction as the note and its change entry, as on Postgres, so a
        # (client-visible) note can never exist without its audit event.
        event = self._event_item(
            slug, "note", note_item["created_at"], _uuid(), agent=data.get("author"),
            message=f"note on epic {key}: {data['body'][:120]}",
            payload={"visibility": note_item[CL.NOTE_VISIBILITY_ATTR]})
        self._transact([(note_item, None, None, None), (change, None, None, None),
                        (event, None, None, None)])
        return self._note_dto(note_item)

    # ----- notes (shared) ---------------------------------------------- #
    def _note_dto(self, it) -> NoteDTO:
        return NoteDTO(author=it.get("author"), body=it["body"],
                       created_at=_dt(it["created_at"]),
                       visibility=CL.stored_note_visibility(
                           it.get(CL.NOTE_VISIBILITY_ATTR)),
                       author_label=it.get("author_label"),
                       client_id=it.get(CL.CLIENT_ATTR))  # PORTAL-2

    def _build_note_item(self, slug, *, kind, ref_key, data,
                         task_display=None, epic_key=None, author_label=AUTH.DERIVE,
                         client_id=None):
        """Build (do not write) a note item; the caller writes it together with its
        parent-entity change entry in one TransactWriteItems (UI-DELTA atomicity)."""
        ts = _now().isoformat()
        uid = _uuid()
        if kind == "task":
            sk = K.task_note_sk(ref_key, ts, uid)
            feed = K.FEED_TASK_NOTE
            ntype = "task_note"
        else:
            sk = K.epic_note_sk(ref_key, ts, uid)
            feed = K.FEED_EPIC_NOTE
            ntype = "epic_note"
        # L8 (ACCESS-7): verified author + asserted label (storage.authorship).
        author, label = AUTH.note_author(data.get("author"), author_label)
        return {
            "PK": K.pk(slug), "SK": sk, "type": ntype,
            "author": author, "author_label": label, "body": data["body"],
            "created_at": ts,
            # ACCESS-7: always written; an ABSENT attribute (older notes) reads
            # as internal, so no backfill.
            CL.NOTE_VISIBILITY_ATTR: CL.note_visibility_for_write(data.get("visibility")),
            "scope": "task" if kind == "task" else "epic",
            "task": task_display, "epic": epic_key,
            # PORTAL-2: the client a portal comment was made AS (absent = staff).
            CL.CLIENT_ATTR: client_id,
            "GSI4PK": K.gsi4_feed_pk(slug, feed), "GSI4SK": K.gsi4_sk(ts, uid),
        }

    # ----- tasks: item build / dto ------------------------------------- #
    def _priority_rank(self, priority):
        if not priority:
            return K.NO_PRIORITY_RANK
        return K.PRIORITY_RANK.get(priority, K.NO_PRIORITY_RANK)

    def _apply_task_gsi(self, item: dict) -> dict:
        """(Re)compute GSI attributes from the task's current fields."""
        slug = item["project_slug"]
        pubid = item["public_id"]
        status = item["status"]
        rank = self._priority_rank(item.get("priority"))
        pos = _pyify(item.get("position", 1000.0))
        item["priority_rank"] = rank
        item["GSI1PK"] = K.gsi1_status_pk(slug, status)
        item["GSI1SK"] = K.gsi1_sk(rank, pos, pubid)
        # sparse key index
        if item.get("key"):
            item["GSI3PK"] = K.gsi3_key_pk(slug, item["key"])
            item["GSI3SK"] = K.gsi3_sk(pubid)
        else:
            item.pop("GSI3PK", None)
            item.pop("GSI3SK", None)
        # sparse owner index
        if item.get("owner"):
            item["GSI2PK"] = K.gsi2_owner_pk(slug, item["owner"])
            item["GSI2SK"] = K.gsi2_sk(pubid)
        else:
            item.pop("GSI2PK", None)
            item.pop("GSI2SK", None)
            item.pop("owner", None)
        return item

    def _eptask_actions(self, item: dict) -> list:
        """a0611675: the epic task marker move for writing ``item`` as it is now
        (``epic_markers.plan``: Delete the marker it names, Put the one its
        epic and status need; sets ``EM.ATTR`` on ``item``). Raw actions to
        append LAST to the transaction that writes ``item`` (no condition, so
        they never change how a caller classifies a cancellation). Call after
        every field of ``item`` is final and before it is serialised."""
        old, new = EM.plan(item)
        acts = []
        if old:
            acts.append({"Delete": {"TableName": self.table_name, "Key": {
                "PK": _ser.serialize(item["PK"]), "SK": _ser.serialize(old)}}})
        if new:
            acts.append({"Put": {"TableName": self.table_name, "Item": _serialize_for_txn(
                EM.marker_item(item["PK"], new, item))}})
        return acts

    def _eptask_delete_actions(self, item: dict) -> list:
        """a0611675: a deleted task's markers: the one it names and the one its
        state needs (the same key unless it drifted), unconditional Deletes."""
        sks = dict.fromkeys(s for s in (item.get(EM.ATTR), EM.expected_sk(item)) if s)
        return [{"Delete": {"TableName": self.table_name, "Key": {
            "PK": _ser.serialize(item["PK"]), "SK": _ser.serialize(sk)}}} for sk in sks]

    def _load_task_full(self, slug: str, pubid: str, *, consistent: bool = False):
        rows = self._query(
            KeyConditionExpression=Key("PK").eq(K.pk(slug))
            & Key("SK").begins_with(K.task_prefix(pubid)),
            ConsistentRead=consistent,
        )
        base = None
        commits, notes = [], []
        for r in rows:
            sk = r["SK"]
            if sk == K.task_sk(pubid):
                base = r
            elif "#COMMIT#" in sk:
                commits.append(r)
            elif "#NOTE#" in sk:
                notes.append(r)
        if base is None:
            raise NotFound(f"Task '{pubid}' not found.")
        return base, commits, notes

    def _get_task_base(self, slug: str, ident: str, *, consistent: bool = False):
        """Resolve a task by human key (GSI3) then public_id (GetItem).

        The GSI3 key lookup is always eventually consistent (GSIs cannot be read
        strongly), but the authoritative item is then fetched from the base table
        where ``consistent`` yields a strong read-after-write for mutators."""
        rows = self._query(
            IndexName=K.GSI3,
            KeyConditionExpression=Key("GSI3PK").eq(K.gsi3_key_pk(slug, ident)),
        )
        # A task item always carries type="task" (every create path writes it); a
        # missing type is tolerated on the key-derived paths below (GSI3 / the
        # canonical uuid, which contains no '#') but NOT on the verbatim path.
        def _is_task(item, strict=False):
            t = item.get("type")
            return t == "task" or (t is None and not strict)

        if rows:
            pubid = rows[0]["SK"].split("#", 1)[1]
            base = self._get(K.pk(slug), K.task_sk(pubid), consistent=consistent)
            if base is not None and _is_task(base):
                return base
        # Postgres casts ident to uuid, so any spelling its uuid_in accepts names
        # the task; try the canonical form first, then the verbatim ident (LEGACY
        # items imported with a non-canonical public_id stay reachable). The
        # verbatim read is skipped when ident contains '#' (a request-supplied
        # ``<pubid>%23NOTE%23...`` would otherwise read a CHILD item's SK) and its
        # result must be a task item.
        canon = K.canonical_uuid(ident)
        base = None
        if canon is not None:
            base = self._get(K.pk(slug), K.task_sk(canon), consistent=consistent)
            if base is not None and not _is_task(base):
                base = None
        if base is None and canon != ident and "#" not in ident:
            base = self._get(K.pk(slug), K.task_sk(ident), consistent=consistent)
            if base is not None and not _is_task(base, strict=True):
                base = None
        if base is None:
            raise NotFound(f"Task '{ident}' not found.")
        return base

    def _task_dto(self, base, commits=None, notes=None, *,
                  effective: str | None = None) -> TaskDTO:
        """``effective`` is the resolved ``effective_client_id`` (CLIENT-4; see
        ``_effective_for``). Change snapshots and ``iter_tasks`` leave it None."""
        commits = commits or []
        notes = notes or []
        commits = sorted(commits, key=lambda c: c["created_at"])
        notes = sorted(notes, key=lambda n: n["created_at"])
        priority = base.get("priority")
        return TaskDTO(
            public_id=base["public_id"],
            display_id=base.get("key") or base["public_id"],
            key=base.get("key"), epic_key=base.get("epic_key"),
            title=base["title"], description=base.get("description"),
            status=TaskStatus(base["status"]),
            priority=Priority(priority) if priority else None,
            component=base.get("component"), proof_cmd=base.get("proof_cmd"),
            status_note=base.get("status_note"),
            section=base.get("section", "backlog"),
            owner=base.get("owner"),
            lease_expires_at=_dt(base.get("lease_expires_at")),
            position=_pyify(base.get("position", 1000.0)),
            version=int(_pyify(base.get("version", 1))),
            jira_issue_key=base.get("jira_issue_key"),
            jira_sync_error=base.get("jira_sync_error"),
            tags=sorted(base.get("tags") or []),  # d0aacd6f: sorted on read, legacy items too
            commits=[CommitRefDTO(sha=c["sha"], repo=c.get("repo"),
                                  test_summary=c.get("test_summary"),
                                  created_at=_dt(c["created_at"])) for c in commits],
            notes=[self._note_dto(n) for n in notes],
            created_at=_dt(base.get("created_at")),
            updated_at=_dt(base.get("updated_at")),
            completed_at=_dt(base.get("completed_at")),
            **self._clock_fields(base),
            client_id=base.get(CL.CLIENT_ATTR),
            effective_client_id=effective,
            sprint_key=base.get("sprint_key"),
            sprint_entered_at=_dt(base.get("sprint_entered_at")),
        )

    @staticmethod
    def _clock_fields(base) -> dict:
        """STATUSLOG-3: the item's status clock as a response shows it (the
        shared read rule, ``status_clock.read_clock``; Postgres builds it the
        same way). RAW attributes in, Decimals included (no ``_pyify``, which
        can raise on a huge number): the reader converts and degrades."""
        at, secs = SC.read_clock(base["status"], base.get("status_entered_at"),
                                 base.get("status_entered_status"),
                                 base.get("status_seconds"))
        return {"status_entered_at": at, "status_seconds": secs}

    def _effective_for(self, slug: str, item: dict) -> str | None:
        """CLIENT-4: ``task ?? epic ?? project`` for ONE task item, computed on
        read. Short-circuits on the task's own override; otherwise at most two
        strongly consistent GetItems (the epic, then META), as Postgres reads them
        in-transaction. An epic hop is always in the task's own project here (the
        epic is keyed under the task's partition)."""
        own = item.get(CL.CLIENT_ATTR)
        if own:
            return own
        epic_cid = None
        if item.get("epic_key"):
            ep = self._get(K.pk(slug), K.epic_sk(item["epic_key"]), consistent=True)
            if ep is not None and ep.get("type") == "epic":
                epic_cid = ep.get(CL.CLIENT_ATTR)
        if epic_cid:
            return epic_cid
        meta = self._get(K.pk(slug), K.project_sk(), consistent=True)
        return CL.effective_client_id(None, None, meta.get(CL.CLIENT_ATTR) if meta else None)

    def _client_view(self, slug: str, item: dict):
        """PORTAL-2: ``(effective client, since, epic item, META item)`` of ONE
        task item from ONE read set: the task item as passed (the caller read it
        strongly) plus at most the epic and META GetItems (strong), the levels
        ``_effective_for`` walks. The scope check and ``CL.client_since`` both
        come from these same items, so they cannot disagree. A marker is read off
        the item; absent = None (unknown)."""
        def mark(it):
            return _dt(it.get(CL.CHANGED_ATTR)) if it and it.get(CL.CHANGED_ATTR) else None

        task_own = item.get(CL.CLIENT_ATTR) or None
        ep = meta = None
        if not task_own and item.get("epic_key"):
            ep = self._get(K.pk(slug), K.epic_sk(item["epic_key"]), consistent=True)
            if ep is not None and ep.get("type") != "epic":
                ep = None
        epic_own = (ep.get(CL.CLIENT_ATTR) or None) if ep else None
        if not task_own and not epic_own:
            meta = self._get(K.pk(slug), K.project_sk(), consistent=True)
        effective = CL.effective_client_id(
            task_own, epic_own, meta.get(CL.CLIENT_ATTR) if meta else None)
        since = CL.client_since(mark(item), bool(task_own), ep is not None, mark(ep),
                                bool(epic_own), mark(meta))
        return effective, since, ep, meta

    def _client_task(self, slug: str, ident: str, scope: str, *, read: str | None = None):
        """A task for a client-scoped read: resolved and read STRONGLY, scope
        checked, ``since`` from the same read set. Out of scope = the missing
        task's NotFound. ``read`` names the caller for the unknown-since log
        (None: the caller logs itself). Returns ``(base, effective, since)``."""
        base = self._get_task_base(slug, ident, consistent=True)
        effective, since, _, _ = self._client_view(slug, base)
        if not CL.in_scope(effective, scope):
            raise NotFound(f"Task '{ident}' not found.")
        if since is None and read:
            CL.log_history_unknown(read)
        return base, effective, since

    def _effective_map(self, slug: str, rows: list, meta=None,
                       since_out: dict | None = None) -> dict:
        """CLIENT-4: ``{task public_id: effective_client_id}`` for a LIST page:
        at most one META GetItem and ONE ``EPIC#`` Query per request (only when a
        row inherits), never a read per row. Eventually consistent, like the list
        Query itself.

        PORTAL-2: with ``since_out`` (a dict, filled ``{public_id: since}``, None =
        unknown) the SAME epic Query also returns each epic's marker (all epics,
        not only overridden ones; the filtered-out items are read either way, so
        no extra read), and META supplies the project marker: ``CL.client_since``
        per row with no read per row."""
        def mark(it):
            return _dt(it.get(CL.CHANGED_ATTR)) if it and it.get(CL.CHANGED_ATTR) else None

        inherit = [r for r in rows if not r.get(CL.CLIENT_ATTR)]
        out = {r["public_id"]: r[CL.CLIENT_ATTR] for r in rows if r.get(CL.CLIENT_ATTR)}
        if since_out is not None:
            for r in rows:
                if r.get(CL.CLIENT_ATTR):
                    since_out[r["public_id"]] = CL.client_since(
                        mark(r), True, False, None, False, None)
        if not inherit:
            return out
        epic_map: dict = {}
        epics: dict = {}
        if any(r.get("epic_key") for r in inherit):
            if since_out is None:
                for ep in self._query(
                        KeyConditionExpression=Key("PK").eq(K.pk(slug))
                        & Key("SK").begins_with("EPIC#"),
                        FilterExpression=Attr("type").eq("epic")
                        & Attr(CL.CLIENT_ATTR).exists(),
                        ProjectionExpression="#k, #c, #t",
                        ExpressionAttributeNames={"#k": "key", "#c": CL.CLIENT_ATTR,
                                                  "#t": "type"}):
                    epic_map[ep["key"]] = ep[CL.CLIENT_ATTR]
            else:
                for ep in self._query(
                        KeyConditionExpression=Key("PK").eq(K.pk(slug))
                        & Key("SK").begins_with("EPIC#"),
                        FilterExpression=Attr("type").eq("epic"),
                        ProjectionExpression="#k, #c, #t, #m",
                        ExpressionAttributeNames={"#k": "key", "#c": CL.CLIENT_ATTR,
                                                  "#t": "type", "#m": CL.CHANGED_ATTR}):
                    epics[ep["key"]] = ep
                    if ep.get(CL.CLIENT_ATTR):
                        epic_map[ep["key"]] = ep[CL.CLIENT_ATTR]
        if meta is None:
            meta = self._get(K.pk(slug), K.project_sk())
        project_cid = meta.get(CL.CLIENT_ATTR) if meta else None
        for r in inherit:
            out[r["public_id"]] = CL.effective_client_id(
                None, epic_map.get(r.get("epic_key")), project_cid)
            if since_out is not None:
                ep = epics.get(r.get("epic_key"))
                since_out[r["public_id"]] = CL.client_since(
                    mark(r), False, ep is not None, mark(ep),
                    bool(ep and ep.get(CL.CLIENT_ATTR)), mark(meta))
        return out

    def _written_dto(self, slug, written) -> TaskDTO:
        """The response DTO for a task item THIS call just wrote (0047dc1e).

        The scalar fields come from ``written`` — exactly what committed — not
        from a post-commit re-read, which could already show a later racer's
        version and fields (so two racers reported the same version, and the
        ETag could name a version the caller never wrote). Postgres returns
        the in-transaction DTO, which this matches. Commits and notes are
        separate items that the task write does not touch, so they are loaded
        strongly as before."""
        _, commits, notes = self._load_task_full(
            slug, written["public_id"], consistent=True)
        return self._task_dto(written, commits, notes,
                              effective=self._effective_for(slug, written))

    def _dto_for(self, slug, base, *, consistent: bool = False) -> TaskDTO:
        base, commits, notes = self._load_task_full(
            slug, base["public_id"], consistent=consistent)
        return self._task_dto(base, commits, notes,
                              effective=self._effective_for(slug, base))

    # ----- tasks: status clock + intervals (STATUSLOG-2) ---------------- #
    # The writer contract lives in ``status_clock``; these only translate it
    # to items. Every caller passes the task item AS READ (before changing
    # it), and writes the interval Put in the SAME TransactWriteItems as a task
    # write conditioned on ``#v = <that read's version>`` -- the version the
    # interval records -- so a status change and its interval are
    # all-or-nothing, and two writers can never both close the same interval.
    def _status_change(self, slug: str, read: dict, to_status, *, source: str,
                       now: datetime, label_hint: str | None = None):
        """``status_clock.transition`` over a task item as read."""
        return SC.transition(
            project=slug, task_pubid=read["public_id"],
            epic_key=read.get("epic_key"),
            from_status=read["status"], to_status=to_status,
            task_version=int(_pyify(read["version"])),
            # Raw, not ``_dt``: the shared contract parses it and degrades a
            # malformed value to "no clock" instead of raising.
            entered_at=read.get("status_entered_at"),
            entered_status=read.get("status_entered_status"),
            seconds=_pyify(read.get("status_seconds")),
            now=now, source=source, actor=SC.current_actor(label_hint))

    @staticmethod
    def _clock_attrs(upd) -> dict:
        """The task-item clock attributes for a ``ClockUpdate``. Timestamps use
        ``keys.interval_ts`` (fixed-width UTC); ``status_seconds`` is the whole
        integer map, rewritten in full."""
        out = {"status_entered_at": K.interval_ts(upd.status_entered_at),
               "status_entered_status": TaskStatus(upd.status_entered_status).value}
        if upd.status_seconds is not None:
            out["status_seconds"] = {k: int(v) for k, v in upd.status_seconds.items()}
        return out

    def _interval_item(self, slug: str, project_pubid, iv) -> dict:
        return {
            "PK": K.pk(slug),
            "SK": K.status_interval_sk(iv.left_at, iv.task_pubid, iv.task_version),
            "type": "status_interval",
            # Items stranded by an interrupted delete_project must never surface
            # under a reused slug: readers keep only the current META's id.
            "project_public_id": project_pubid,
            "task_pubid": iv.task_pubid, "epic_key": iv.epic_key,
            "status": TaskStatus(iv.status).value,
            "entered_at": K.interval_ts(iv.entered_at),
            "left_at": K.interval_ts(iv.left_at),
            "to_status": TaskStatus(iv.to_status).value if iv.to_status else None,
            "actor_sub": iv.actor_sub, "actor_label": iv.actor_label,
            "source": iv.source, "task_version": int(iv.task_version),
            "GSI1PK": K.gsi1_status_task_pk(slug, iv.task_pubid),
            "GSI1SK": K.gsi1_status_task_sk(iv.entered_at, iv.task_version),
        }

    def _interval_put(self, slug: str, project_pubid, iv) -> dict:
        """The interval as a ``TransactWriteItems`` Put action. Its condition is
        defence in depth only: the version-conditioned task write in the same
        transaction is what guarantees one interval per (task, version)."""
        return {"Put": {
            "TableName": self.table_name,
            "Item": _serialize_for_txn(self._interval_item(slug, project_pubid, iv)),
            "ConditionExpression": "attribute_not_exists(PK)",
        }}

    def _interval_tuple(self, slug: str, project_pubid, iv) -> tuple:
        """The interval for ``_transact`` (``(item, cond, names, values)``)."""
        return (self._interval_item(slug, project_pubid, iv),
                "attribute_not_exists(PK)", None, None)

    def _apply_clock(self, slug: str, meta: dict, item: dict, upd) -> list:
        """Write a ``ClockUpdate`` onto a task item about to be Put, and return
        the ``_transact`` tuples to add to that Put's transaction (the interval,
        or nothing). ``upd is None`` (no status change) leaves the clock alone."""
        if upd is None:
            return []
        item.update(self._clock_attrs(upd))
        if upd.interval is None:
            return []
        return [self._interval_tuple(slug, meta.get("public_id"), upd.interval)]

    @staticmethod
    def _interval_dto(it) -> StatusIntervalDTO:
        return StatusIntervalDTO(
            task_pubid=it["task_pubid"], epic_key=it.get("epic_key"),
            status=TaskStatus(it["status"]),
            entered_at=_dt(it["entered_at"]), left_at=_dt(it["left_at"]),
            to_status=TaskStatus(it["to_status"]) if it.get("to_status") else None,
            actor_sub=it.get("actor_sub"), actor_label=it.get("actor_label"),
            source=it["source"], task_version=int(_pyify(it["task_version"])))

    def list_status_intervals(self, slug: str, *, start, end) -> list[StatusIntervalDTO]:
        meta = self._project_item(slug)
        # Upper bound: the END of the STINT# collection, not ``now``. It reads
        # the same items as ``now`` would (nothing closes in the future) except
        # an interval whose ``left_at`` was clamped forward to another server's
        # clock, which Postgres (``left_at >= start`` only) returns too. Still
        # bounded: ``STINT#~`` sorts before every ``TASK#`` item. Cost is
        # O(intervals closed since ``start``), the bound DECISIONS.md STATUSLOG-1
        # chose over the deep-dive's ``to + MAX_INTERVAL`` (there is no maximum
        # interval); STATUSLOG-3 / STATUSLOG-9 add paging and a maximum span.
        lo = K.status_interval_range(start, start)[0]
        hi = K.status_interval_prefix() + "~"
        rows = self._query(
            KeyConditionExpression=Key("PK").eq(K.pk(slug))
            & Key("SK").between(lo, hi),
        )
        end_ts = K.interval_ts(end)
        return [self._interval_dto(r) for r in rows
                if r.get("type") == "status_interval"
                and r.get("project_public_id") == meta.get("public_id")
                and r["entered_at"] <= end_ts]

    def list_task_status_intervals(self, slug: str, task_pubid: str, *,
                                   client_scope: str | None = None
                                   ) -> list[StatusIntervalDTO]:
        meta = self._project_item(slug)
        if not SC.is_trackable(task_pubid):
            return []
        rows = self._query(
            IndexName=K.GSI1,
            KeyConditionExpression=Key("GSI1PK").eq(
                K.gsi1_status_task_pk(slug, task_pubid)),
        )
        dtos = [self._interval_dto(r) for r in rows
                if r.get("type") == "status_interval"
                and r.get("project_public_id") == meta.get("public_id")]
        if client_scope is None:
            return dtos
        # ACCESS-6 (architecture P1-1): confine by the task itself, so a caller
        # holding only a pubid never gets another client's timeline. A task
        # that is gone (deleted, history kept) is never shown to a client.
        # PORTAL-2: scope AND since from one strongly consistent read set; clip
        # to when the task became this client's (fails closed on an unknown
        # marker).
        _, _, since = self._client_task(slug, task_pubid, client_scope,
                                        read="list_task_status_intervals")
        dtos = CL.clip_intervals(dtos, since)
        # ACCESS-6: the epic a task left a status under is shown to a scoped
        # reader only if that epic is in its scope now (the task-row rule).
        visible = self._visible_epic_keys(slug, meta, client_scope)
        return [d if CL.scoped_epic_key(d.epic_key, visible, client_scope) == d.epic_key
                else dataclasses.replace(d, epic_key=None) for d in dtos]

    # ----- report tuples (BILLING-4; contract on StorageBackend, rules: report)
    #: Attributes a report reads off a task item (aliased: ``type``, ``status``
    #: and ``version`` are reserved words; the client attribute is CLIENT_ATTR).
    _RPT_TASK_PROJ = ("#t, public_id, #s, epic_key, #c, status_entered_at, "
                      "status_entered_status, #v")
    _RPT_TASK_NAMES = {"#t": "type", "#s": "status", "#c": CL.CLIENT_ATTR,
                       "#v": "version"}
    #: BatchGetItem rounds before unprocessed keys fail the report closed.
    _RPT_BATCH_ATTEMPTS = 5

    def _rpt_task_src(self, r):
        return RP.TaskSrc(
            task_pubid=r["public_id"], epic_key=r.get("epic_key"),
            client_id=str(r[CL.CLIENT_ATTR]) if r.get(CL.CLIENT_ATTR) else None,
            status=r["status"],
            open_since=SC.read_clock(r["status"], r.get("status_entered_at"),
                                     r.get("status_entered_status"), None)[0],
            version=int(_pyify(r.get("version", 1))))

    def _rpt_tasks_by_key(self, slug: str, pubids, budget) -> list:
        """Task items by key with ConsistentRead (the GSI1 read can miss a
        task mid-move). Absent keys are deleted tasks. Unprocessed keys are
        retried a bounded number of times, then the report fails closed (503)
        rather than misattribute a live task as deleted."""
        keys = [{"PK": K.pk(slug), "SK": K.task_sk(p)} for p in sorted(pubids)]
        rows = self._rpt_batch_get(slug, keys, budget, self._RPT_TASK_PROJ,
                                   self._RPT_TASK_NAMES)
        return [self._rpt_task_src(r) for r in rows if r.get("type") == "task"]

    def _rpt_batch_get(self, slug: str, keys, budget, proj: str, names: dict) -> list:
        """ConsistentRead BatchGetItem of ``keys`` in chunks of 100; every row
        returned counts toward ``budget``. Unprocessed keys are retried a
        bounded number of times, then the report fails closed (503)."""
        found = []
        for i in range(0, len(keys), 100):
            pending = keys[i:i + 100]
            for attempt in range(self._RPT_BATCH_ATTEMPTS):
                if attempt:  # UnprocessedKeys: back off (capped, jittered)
                    time.sleep(random.uniform(0, min(1.0, 0.05 * 2 ** attempt)))
                try:
                    resp = self._resource.batch_get_item(RequestItems={
                        self.table_name: {
                            "Keys": pending, "ConsistentRead": True,
                            "ProjectionExpression": proj,
                            "ExpressionAttributeNames": names}})
                except (ClientError, BotoCoreError) as exc:  # pragma: no cover
                    raise BackendUnavailable(str(exc)) from exc
                rows = resp.get("Responses", {}).get(self.table_name, [])
                budget.take(len(rows), project=slug)
                found.extend(rows)
                pending = (resp.get("UnprocessedKeys", {})
                           .get(self.table_name, {}).get("Keys", []))
                if not pending:
                    break
            else:
                raise BackendUnavailable("report: by-key reads were throttled; retry.")
        return found

    def _rpt_gone_by_key(self, slug: str, pid, pubids, budget) -> list:
        """The ``TGONE#`` records of deleted tasks (faffc225), consistent, by
        key. A record stranded from another incarnation of the slug is
        dropped, as every other report read drops it."""
        keys = [{"PK": K.pk(slug), "SK": K.task_gone_sk(p)} for p in sorted(pubids)]
        rows = self._rpt_batch_get(
            slug, keys, budget, "#t, project_public_id, task_pubid, epic_key, #c",
            {"#t": "type", "#c": GONE_CLIENT_ATTR})
        return [RP.GoneSrc(task_pubid=r["task_pubid"], epic_key=r.get("epic_key"),
                           client_id=(str(r[GONE_CLIENT_ATTR])
                                      if r.get(GONE_CLIENT_ATTR) else None))
                for r in rows
                if r.get("type") == "task_gone" and r.get("project_public_id") == pid]

    def report_tuples(self, slug: str, *, start, end, include=None,
                      principal_sub=None, now=None, budget=None) -> list:
        meta = self._te_meta(slug)
        pid = meta.get("public_id")
        start, end = RP.check_range(start, end)
        inc = RP.check_include(include)
        sub = T.require_principal(principal_sub) if principal_sub is not None else None
        at = T.aware(now) if now is not None else T.now()
        budget = budget if budget is not None else RP.Budget()

        def bounded(**kwargs):
            # Every item a Query returns counts, so the bound is on what is
            # read and matched, as on Postgres.
            rows = self._query(max_items=budget.remaining, **kwargs)
            budget.take(len(rows), project=slug)
            return rows

        # 1. Epics (the FilterExpression drops epic notes before they count).
        epic_keys, epic_clients = set(), {}
        for r in bounded(
                KeyConditionExpression=Key("PK").eq(K.pk(slug))
                & Key("SK").begins_with("EPIC#"),
                FilterExpression=Attr("type").eq("epic"),
                ProjectionExpression="#t, #k, #c",
                ExpressionAttributeNames={"#t": "type", "#k": "key",
                                          "#c": CL.CLIENT_ATTR}):
            if r.get("type") != "epic":
                continue
            epic_keys.add(r["key"])
            if r.get(CL.CLIENT_ATTR):
                epic_clients[r["key"]] = str(r[CL.CLIENT_ATTR])
        # 2. Open-slice tasks through their NON-terminal GSI1 status
        # partitions (status reports only): task items only, never the
        # notes/commits/relations that share the TASK# prefix. Every other
        # task is read by key in step 5.
        tasks = []
        for st in TaskStatus:
            if RP.KIND_STATUS not in inc or st.value in RP.TERMINAL_STATUSES:
                continue
            for r in bounded(
                    IndexName=K.GSI1,
                    KeyConditionExpression=Key("GSI1PK").eq(K.gsi1_status_pk(slug, st.value)),
                    ProjectionExpression=self._RPT_TASK_PROJ,
                    ExpressionAttributeNames=self._RPT_TASK_NAMES):
                if r.get("type") == "task" and r.get("status") == st.value:
                    tasks.append(self._rpt_task_src(r))
        # 3. Entries by start time: "<ts>#<id>" > "<ts>", so started_at < end.
        entries = []
        if RP.KIND_TRACKED in inc:
            lo = K.interval_ts(start - RP.entry_lookback())
            hi = K.interval_ts(end)
            proj = {"ProjectionExpression": ("#t, project_public_id, public_id, "
                                             "task_pubid, principal_sub, "
                                             "started_at, ended_at"),
                    "ExpressionAttributeNames": {"#t": "type"}}
            if sub is not None:
                rows = bounded(IndexName=K.GSI2, KeyConditionExpression=Key("GSI2PK").eq(
                    K.gsi2_time_user_pk(slug, sub)) & Key("GSI2SK").between(lo, hi), **proj)
            else:
                rows = bounded(IndexName=K.GSI4, KeyConditionExpression=Key("GSI4PK").eq(
                    K.gsi4_feed_pk(slug, K.FEED_TIME_ENTRY))
                    & Key("GSI4SK").between(lo, hi), **proj)
            entries = [RP.EntrySrc(r["public_id"], r["task_pubid"], r["principal_sub"],
                                   _dt(r["started_at"]), _dt(r.get("ended_at")))
                       for r in rows
                       if r.get("type") == "time_entry"
                       and r.get("project_public_id") == pid
                       and (sub is None or r.get("principal_sub") == sub)]
        # 4. Overlapping closed intervals, LAST and strongly consistent, so a
        # change the task read already saw is here too.
        intervals = []
        if RP.KIND_STATUS in inc:
            rows = bounded(
                KeyConditionExpression=Key("PK").eq(K.pk(slug)) & Key("SK").between(
                    K.status_interval_range(start, start)[0],
                    K.status_interval_prefix() + "~"),
                FilterExpression=Attr("entered_at").lt(K.interval_ts(end)),
                ConsistentRead=True,
                ProjectionExpression=("#t, project_public_id, task_pubid, epic_key, "
                                      "#s, entered_at, left_at, task_version"),
                ExpressionAttributeNames={"#t": "type", "#s": "status"})
            intervals = [RP.IntervalSrc(r["task_pubid"], r.get("epic_key"), r["status"],
                                        _dt(r["entered_at"]), _dt(r["left_at"]),
                                        int(_pyify(r["task_version"])))
                         for r in rows
                         if r.get("type") == "status_interval"
                         and r.get("project_public_id") == pid]
        # 5. By key, the SHARED key set (RP.by_key_reads): tasks the reads
        # name that GSI1 did not return (finished, mid-move, created since, or
        # a tracked-only report) and step-2 tasks that moved since step 2,
        # whose GSI1 copy may be stale (data-reviewer P1, 061273c8).
        have = {t.task_pubid for t in tasks}
        missing = {p for p in RP.by_key_reads(tasks, entries, intervals)
                   if SC.is_trackable(p)}
        gone = []
        if missing:
            tasks.extend(self._rpt_tasks_by_key(slug, missing, budget))
            # 6. Still missing: deleted. What each was attributed to (faffc225).
            have = {t.task_pubid for t in tasks}
            dead = missing - have
            if dead:
                gone = self._rpt_gone_by_key(slug, pid, dead, budget)
        return RP.build(slug, project_client_id=(str(meta[CL.CLIENT_ATTR])
                                                 if meta.get(CL.CLIENT_ATTR) else None),
                        epic_clients=epic_clients, epic_keys=epic_keys, tasks=tasks,
                        entries=entries, intervals=intervals, gone=gone,
                        start=start, end=end, now=at, include=inc)

    # ----- time entries and running timers (TIME-3) --------------------- #
    # Contract: base.py "time entries and running timers"; shared rules:
    # ``timers``. H9 is the sentinel ``PRINCIPAL#<sub>/TIMER``; the per-task
    # running index ``TRUN#<task>`` (a runner set plus a counter ``rv`` that
    # EVERY write conditions on and increments) is how a stopper sees every
    # runner. Every item carries ``project_public_id``; readers drop
    # mismatches. A cancelled transaction re-reads and retries (bounded),
    # never 412.
    def _te_meta(self, slug: str) -> dict:
        T.require_slug(slug)
        meta = self._get(K.pk(slug), K.project_sk(), consistent=True)
        if meta is None:
            raise NotFound(f"Project '{slug}' not found.")
        return meta

    def _te_get(self, slug: str, pid, entry_id):
        """The entry by id in ``slug`` (ConsistentRead), or None when absent or
        stranded from another incarnation of the slug."""
        eid = T.require_entry_id(entry_id)
        if eid is None:
            return None
        it = self._get(K.pk(slug), K.time_entry_sk(eid), consistent=True)
        if (it is None or it.get("type") != "time_entry"
                or it.get("project_public_id") != pid):
            return None
        return it

    @staticmethod
    def _te_dto(it, slug: str, *, is_new: bool = False) -> TimeEntryDTO:
        return TimeEntryDTO(
            public_id=it["public_id"], project=slug, task_pubid=it["task_pubid"],
            principal_sub=it["principal_sub"],
            principal_label=it.get("principal_label"),
            started_at=_dt(it["started_at"]), ended_at=_dt(it.get("ended_at")),
            source=it["source"], note=it.get("note"),
            invoiced_at=_dt(it.get("invoiced_at")),
            version=int(_pyify(it["version"])),
            created_at=_dt(it["created_at"]), updated_at=_dt(it["updated_at"]),
            is_new=is_new)

    @staticmethod
    def _te_gsi(slug: str, task_pubid: str, sub: str, started_at, eid: str) -> dict:
        sk = K.time_entry_gsi_sk(started_at, eid)
        return {"GSI1PK": K.gsi1_time_task_pk(slug, task_pubid), "GSI1SK": sk,
                "GSI2PK": K.gsi2_time_user_pk(slug, sub), "GSI2SK": sk,
                "GSI4PK": K.gsi4_feed_pk(slug, K.FEED_TIME_ENTRY), "GSI4SK": sk}

    def _te_new_item(self, slug: str, pid, task_pubid: str, sub: str, *,
                     label, started_at, ended_at, source: str, note, at) -> dict:
        eid = _uuid()
        return {
            "PK": K.pk(slug), "SK": K.time_entry_sk(eid), "type": "time_entry",
            "public_id": eid, "project_public_id": pid, "task_pubid": task_pubid,
            "principal_sub": sub, "principal_label": label,
            "started_at": K.interval_ts(started_at),
            "ended_at": K.interval_ts(ended_at) if ended_at is not None else None,
            "source": source, "note": note, "invoiced_at": None, "version": 1,
            "created_at": K.interval_ts(at), "updated_at": K.interval_ts(at),
            **self._te_gsi(slug, task_pubid, sub, started_at, eid),
        }

    def _av(self, values: dict) -> dict:
        return {k: _ser.serialize(_ddbify(v)) for k, v in values.items()}

    @staticmethod
    def _te_past_cap(it, at) -> bool:
        """TIME-6: has this running entry run past the cap? A missing or
        unparseable ``started_at`` (only an import or a hand edit writes one)
        counts as not past it, so ``cap_only`` never closes such an entry
        (returning it then fails, as every read of it already does)."""
        try:
            return T.is_past_cap(_dt(it.get("started_at")), at)
        except (TypeError, ValueError, OverflowError):
            return False

    def _te_close_action(self, slug: str, it, at) -> dict:
        """Close a running entry: ``attribute_not_exists(ended_at)`` so a
        repeated or racing close can never move an end that is already set."""
        try:
            end, is_cap = T.close_at(_dt(it.get("started_at")), at)
        except (TypeError, ValueError, OverflowError):
            # 03b83b3d: a missing, unparseable or out-of-range ``started_at`` (only an import
            # or a hand edit can write one) closes the entry at ``at``, never
            # a 500 that would block every move off the task.
            end, is_cap = at, False
        expr = "SET ended_at = :e, updated_at = :u, #v = #v + :one"
        vals = {":e": K.interval_ts(end), ":u": K.interval_ts(at), ":one": 1,
                ":rv_v": it["version"]}
        if is_cap:
            expr += ", #src = :cap"
            vals[":cap"] = "cap"
        names = {"#v": "version"}
        if is_cap:
            names["#src"] = "source"
        return {"Update": {
            "TableName": self.table_name,
            "Key": {"PK": _ser.serialize(K.pk(slug)),
                    "SK": _ser.serialize(K.time_entry_sk(it["public_id"]))},
            "UpdateExpression": expr,
            # TIME-5 (reliability P2-1): AND the version as read, so an edit
            # of ``started_at`` landing after the read cancels this close (the
            # caller re-reads and retries) instead of committing an end
            # computed from the stale start (an uncapped or negative span).
            # Postgres has the same guarantee from the entry's row lock.
            "ConditionExpression": _TE_CLOSE_COND,
            "ExpressionAttributeNames": names,
            "ExpressionAttributeValues": self._av(vals),
        }}

    def _sentinel_release_actions(self, sub: str, eid: str) -> list:
        """Release ``sub``'s sentinel for entry ``eid`` (stop, delete-entry, the
        stopper). Read it (ConsistentRead): when it names ``eid``, delete it
        conditioned on still naming it; when it is absent or names another
        entry, leave it OUT (reliability P1-1). A sentinel can never come to
        name an old entry id, so leaving it out is safe, and a sentinel that
        moved on (an interrupted delete, an import) must never make a stop,
        an entry delete or a task delete impossible."""
        sent = self._get(K.timer_pk(sub), K.timer_sk(), consistent=True)
        if sent is None or sent.get("entry_id") != eid:
            return []
        return [{"Delete": {
            "TableName": self.table_name,
            "Key": {"PK": _ser.serialize(K.timer_pk(sub)),
                    "SK": _ser.serialize(K.timer_sk())},
            "ConditionExpression": "entry_id = :e",
            "ExpressionAttributeValues": self._av({":e": eid}),
        }}]

    def _trun_read(self, slug: str, task_pubid: str):
        return self._get(K.pk(slug), K.task_running_sk(task_pubid), consistent=True)

    def _trun_rv_condition(self, read) -> tuple[str, dict]:
        if read is None or "rv" not in read:
            # Absent, or a hand-written/imported item without a counter.
            return "attribute_not_exists(rv)", {}
        return "rv = :rv", {":rv": read.get("rv", 0)}

    def _trun_write_action(self, slug: str, task_pubid: str, read, pid,
                           runners: set[str]) -> dict:
        """Rewrite ``TRUN#<task>``'s runner set, conditioned on the ``rv`` read
        (or on its absence) and ADD rv 1: an UpdateItem, never a Put (a Put
        would restart rv: ABA). Also re-stamps ``project_public_id``, which is
        how a stale TRUN# from an earlier incarnation of the slug is
        overwritten rather than skipped."""
        cond, vals = self._trun_rv_condition(read)
        vals = dict(vals)
        vals[":one"] = 1
        vals[":pid"] = pid
        vals[":t"] = "task_running"
        vals[":task"] = task_pubid
        sets = "SET project_public_id = :pid, #type = :t, task_pubid = :task"
        if runners:
            sets += ", runners = :r"
            vals[":r"] = set(runners)
            expr = f"{sets} ADD rv :one"
        else:
            expr = f"{sets} REMOVE runners ADD rv :one"
        return {"Update": {
            "TableName": self.table_name,
            "Key": {"PK": _ser.serialize(K.pk(slug)),
                    "SK": _ser.serialize(K.task_running_sk(task_pubid))},
            "UpdateExpression": expr,
            "ConditionExpression": cond,
            "ExpressionAttributeNames": {"#type": "type"},
            "ExpressionAttributeValues": self._av(vals),
        }}

    def _trun_runners(self, read, pid) -> set[str]:
        """The runner set of a TRUN# as read; empty for an absent or stale one."""
        if read is None or read.get("project_public_id") != pid:
            return set()
        return {str(v) for v in (read.get("runners") or ())}

    def _sentinel_state(self, sub: str):
        """``(sentinel, live_entry, entry_slug, stale_check)`` for ``sub``, all
        ConsistentRead. ``live_entry`` is set only when the entry the sentinel
        names exists, runs, is this principal's and matches its project's
        META. Otherwise the sentinel is stale and ``stale_check`` is the
        ConditionCheck that re-proves the staleness inside the replacing
        transaction (the ``attribute_not_exists`` arm is required: a comparison
        against a missing item is false)."""
        sent = self._get(K.timer_pk(sub), K.timer_sk(), consistent=True)
        if sent is None:
            return None, None, None, None
        eslug = sent.get("project")
        try:
            T.require_slug(eslug)
        except InvalidInput:
            eslug = None  # never build a key from a non-conforming stored slug
        eid = T.require_entry_id(sent.get("entry_id"))
        entry = meta = None
        if isinstance(eslug, str) and eid:
            entry = self._get(K.pk(eslug), K.time_entry_sk(eid), consistent=True)
            meta = self._get(K.pk(eslug), K.project_sk(), consistent=True)
        live = (entry is not None and entry.get("type") == "time_entry"
                and not entry.get("ended_at")
                and entry.get("principal_sub") == sub
                and meta is not None
                and entry.get("project_public_id") == meta.get("public_id"))
        if live:
            return sent, entry, eslug, None
        if not (isinstance(eslug, str) and eid):
            check = None  # a malformed sentinel: ``entry_id = :old`` alone
        elif entry is None or entry.get("ended_at"):
            check = {"ConditionCheck": {
                    "TableName": self.table_name,
                    "Key": {"PK": _ser.serialize(K.pk(eslug)),
                            "SK": _ser.serialize(K.time_entry_sk(eid))},
                    "ConditionExpression":
                        "attribute_not_exists(PK) OR attribute_exists(ended_at)",
                }}
        elif meta is None or entry.get("project_public_id") != meta.get("public_id"):
            check = {"ConditionCheck": {
                "TableName": self.table_name,
                "Key": {"PK": _ser.serialize(K.pk(eslug)),
                        "SK": _ser.serialize(K.project_sk())},
                "ConditionExpression": "attribute_not_exists(PK) OR public_id <> :pid",
                "ExpressionAttributeValues": self._av(
                    {":pid": entry.get("project_public_id") or ""}),
            }}
        else:
            # A running entry of another principal, or not an entry at all
            # (corruption): ``entry_id = :old`` alone guards the replacement.
            check = None
        return sent, None, eslug, check

    def _live_runners(self, slug: str, pid, runners: set[str]) -> set[str]:
        """Drop phantom runners (their entry is gone, closed or stranded): a
        stop that left an absent TRUN# out of its transaction, then an import,
        can otherwise leave one counting against the cap forever."""
        live = set()
        for r in runners:
            eid_sub = T.parse_runners([r])
            for eid, rsub in eid_sub.items():
                it = self._get(K.pk(slug), K.time_entry_sk(eid), consistent=True)
                if (it is not None and it.get("project_public_id") == pid
                        and not it.get("ended_at") and it.get("principal_sub") == rsub):
                    live.add(r)
        return live

    def _timer_stop_actions(self, slug: str, meta: dict, task_pubid: str, at, *,
                            delete_index: bool = False) -> list:
        """THE STOPPER: the actions that stop every running timer on a task,
        for the caller's own transaction. Reads TRUN# (ConsistentRead) and
        conditions on its rv (or its absence), so a start that commits first
        cancels the caller, which re-reads. ``delete_index`` deletes TRUN#
        (only delete_task may: rv must not restart while the task exists).
        Used by delete_task; TIME-5 calls it from a status change. At most
        ``1 + 2 * TIMER_MAX_RUNNERS_PER_TASK`` actions.

        03b83b3d (parity with Postgres, which closes them all): more running
        entries than ``TIMER_MAX_RUNNERS_PER_TASK`` (only an import can put
        them there; start caps at it) are not a 503. The overflow is closed
        first, one entry per transaction (``_close_overflow_entry``: the close
        is ``attribute_not_exists(ended_at)``-guarded, so idempotent), then
        everything is re-read and the rest go in the caller's transaction.
        Those pre-pass closes commit even if the caller's transaction then
        fails (a 412, a lost guard): a timer on such a task is closed early,
        never left running or closed twice."""
        if not SC.is_trackable(task_pubid):
            return []  # a non-uuid task id can never have had a timer
        pid = meta.get("public_id")
        for _round in range(_STOP_OVERFLOW_ROUNDS):
            read = self._trun_read(slug, task_pubid)
            live = []
            for eid, rsub in sorted(T.parse_runners(self._trun_runners(read, pid)).items()):
                it = self._get(K.pk(slug), K.time_entry_sk(eid), consistent=True)
                if (it is None or it.get("project_public_id") != pid
                        or it.get("ended_at") or it.get("principal_sub") != rsub):
                    continue  # phantom (or corrupt): nothing running to stop
                live.append((eid, rsub, it))
            if len(live) <= TIMER_MAX_RUNNERS_PER_TASK:
                break
            overflow = live[TIMER_MAX_RUNNERS_PER_TASK:]
            _log.warning("%s", json.dumps({"timer_event": "overflow_closed",
                                           "project": slug, "task": task_pubid,
                                           "running": len(live), "closing": len(overflow)}))
            for eid, rsub, it in overflow:
                self._close_overflow_entry(slug, eid, rsub, it, at)
        else:
            _log.warning("%s", json.dumps({"timer_event": "overflow_unsettled",
                                           "project": slug, "task": task_pubid}))
            raise BackendUnavailable(
                f"task {task_pubid}: closing its running timers did not settle; retry.")
        actions = []
        subs: set[str] = set()
        for eid, rsub, it in live:
            actions.append(self._te_close_action(slug, it, at))
            if rsub not in subs:  # one action per sentinel item, ever
                subs.add(rsub)
                actions.extend(self._sentinel_release_actions(rsub, eid))
        cond, vals = self._trun_rv_condition(read)
        key = {"PK": _ser.serialize(K.pk(slug)),
               "SK": _ser.serialize(K.task_running_sk(task_pubid))}
        if delete_index:
            op = {"Delete": {"TableName": self.table_name, "Key": key,
                             "ConditionExpression": cond}}
            if vals:
                op["Delete"]["ExpressionAttributeValues"] = self._av(vals)
            actions.append(op)
        elif read is not None and actions:
            actions.append(self._trun_write_action(slug, task_pubid, read,
                                                   pid, set()))
        else:
            op = {"ConditionCheck": {"TableName": self.table_name, "Key": key,
                                     "ConditionExpression": cond}}
            if vals:
                op["ConditionCheck"]["ExpressionAttributeValues"] = self._av(vals)
            actions.append(op)
        return actions

    def _close_overflow_entry(self, slug: str, eid: str, rsub: str, it, at) -> None:
        """03b83b3d: close ONE running entry beyond the per-task runner cap in
        its own transaction (the close plus its sentinel release), ahead of
        the stopper. Idempotent: the close is conditioned on
        ``attribute_not_exists(ended_at)`` and the version read, so a repeat,
        or a race with a stop or an edit, cancels it (ignored here: the
        stopper re-reads and decides again). TRUN# is not touched; the
        stopper's own TRUN# write drops the closed entries from its set."""
        try:
            self._transact_raw([self._te_close_action(slug, it, at),
                                *self._sentinel_release_actions(rsub, eid)])
        except Conflict as exc:
            if not self._timer_retryable(exc):   # as stop_timer (reliability P2-2)
                raise BackendUnavailable(
                    "time-entry transaction rejected: "
                    f"{getattr(exc, 'cancellation_reasons', None)!r}") from exc
            return

    def _drop_sentinels(self, running: list[tuple[str, str]]) -> None:
        """Delete each sentinel only while it still names that entry: never a
        timer the person started since."""
        for sub, eid in running:
            try:
                _retry_txn_conflict(
                    self.table.delete_item,
                    Key={"PK": K.timer_pk(sub), "SK": K.timer_sk()},
                    ConditionExpression="entry_id = :e",
                    ExpressionAttributeValues={":e": eid})
            except ClientError as exc:
                if not _is_conditional(exc):
                    raise

    @staticmethod
    def _timer_retryable(exc) -> bool:
        reasons = getattr(exc, "cancellation_reasons", None) or []
        codes = [(r or {}).get("Code") for r in reasons]
        return (not reasons or all(
            c in (None, "None", _CCF, _TXN_CONFLICT) or "Throttl" in (c or "")
            or c == "ProvisionedThroughputExceeded" for c in codes))

    def start_timer(self, slug: str, task_pubid: str, *, principal_sub: str,
                    actor_kind: str, principal_label=None, source: str = "manual",
                    switch: bool = False, idempotency_key=None,
                    serialize=None, require_member: bool = False) -> IdempotentOutcome:
        meta = self._te_meta(slug)
        sub = T.require_principal(principal_sub)
        T.require_human(actor_kind)
        if source not in ("manual", "auto"):
            raise InvalidInput("source must be manual or auto.")
        label = T.clean_label(principal_label)
        pid = meta.get("public_id")
        if T.require_entry_id(task_pubid) is None:
            raise NotFound(f"Task '{task_pubid}' not found.")
        if require_member and self._get(K.pk(slug), K.member_sk(sub),
                                        consistent=True) is None:
            # cfd836f3: before the idempotency replay too (parity with Postgres).
            raise NotFound(f"Project '{slug}' not found.")
        endpoint = T.start_idem_endpoint(sub, task_pubid)
        if idempotency_key:
            stored = self._lookup_idem(slug, endpoint, idempotency_key, consistent=True)
            if stored is not None:
                return IdempotentOutcome(replay_body=stored["response_json"],
                                         replay_status=int(stored["status_code"]))
        member_key = {"PK": _ser.serialize(K.pk(slug)),
                      "SK": _ser.serialize(K.member_sk(sub))}
        for attempt in range(_TIMER_TXN_ATTEMPTS):
            if require_member and self._get(K.pk(slug), K.member_sk(sub),
                                            consistent=True) is None:
                # cfd836f3: not (or no longer) a member: the guard's 404.
                raise NotFound(f"Project '{slug}' not found.")
            task = self._get(K.pk(slug), K.task_sk(task_pubid), consistent=True)
            if task is None or task.get("type", "task") != "task":
                raise NotFound(f"Task '{task_pubid}' not found.")
            if task.get("status") in _TERMINAL:
                raise Conflict(f"Task is '{task['status']}'; a finished task "
                               "cannot be timed.")
            at = T.now()
            plan = self._start_plan(slug, pid, task_pubid, sub, label=label,
                                    source=source, switch=switch, at=at)
            if plan[0] == "running":
                running, rslug = plan[1], plan[2]
                dto = self._te_dto(running, slug)
                if idempotency_key and serialize is not None:
                    out = self._timer_commit(
                        slug, endpoint, idempotency_key, serialize, dto, [])
                    if out is not None:
                        return out
                    if attempt + 1 < _TIMER_TXN_ATTEMPTS:
                        _txn_backoff(attempt)
                    continue
                return IdempotentOutcome(result=dto)
            _, head, tail, item = plan
            actions = [
                *head,
                # The FK's twin: the task still exists and is not finished.
                {"ConditionCheck": {
                    "TableName": self.table_name,
                    "Key": {"PK": _ser.serialize(K.pk(slug)),
                            "SK": _ser.serialize(K.task_sk(task_pubid))},
                    "ConditionExpression": "attribute_exists(PK) AND NOT (#s IN ("
                        + ", ".join(f":t{i}" for i in range(len(_TERMINAL))) + "))",
                    "ExpressionAttributeNames": {"#s": "status"},
                    "ExpressionAttributeValues": self._av(
                        {f":t{i}": v for i, v in enumerate(sorted(_TERMINAL))}),
                }},
                # cfd836f3: still a member when the start commits. A removal
                # that commits first cancels this (the loop re-reads: 404); a
                # removal that reads first is cancelled by our sentinel Put.
                *([{"ConditionCheck": {
                    "TableName": self.table_name, "Key": member_key,
                    "ConditionExpression": "attribute_exists(PK)"}}]
                  if require_member else []),
                *tail,
            ]
            dto = self._te_dto(item, slug, is_new=True)
            out = self._timer_commit(slug, endpoint, idempotency_key, serialize,
                                     dto, actions)
            if out is not None:
                return out
            if attempt + 1 < _TIMER_TXN_ATTEMPTS:
                _txn_backoff(attempt)
        _log.warning("start_timer out of attempts: project=%s task=%s", slug, task_pubid)
        raise BackendUnavailable("start_timer did not settle after "
                                 f"{_TIMER_TXN_ATTEMPTS} attempts; retry.")

    def _start_plan(self, slug: str, pid, task_pubid: str, sub: str, *, label,
                    source: str, switch: bool, at):
        """ONE attempt's reads and actions for starting ``sub``'s timer on the
        task, shared by ``start_timer`` and the automatic start (TIME-5).

        Returns ``("running", entry, entry_slug)`` when the person already
        times THIS task (nothing to write), else ``("new", head, tail, item)``:
        ``head`` is the sentinel Put and the entry Put, ``tail`` the switch's
        close (and stale-sentinel check) and the ``TRUN#`` writes. The caller
        puts its own guard on the task between them: ``start_timer`` a
        ConditionCheck; a status change its version-guarded task write (one
        transaction cannot touch the task item twice). Raises
        ``TimerRunning`` (running elsewhere, no ``switch``) and ``Conflict``
        (the per-task runner cap)."""
        sent, running, rslug, stale_check = self._sentinel_state(sub)
        actions: list = []
        truns: dict[tuple, list] = {}   # (slug, task) -> [read, pid, runners, write]
        sentinel_cond = "attribute_not_exists(PK)"
        sentinel_vals: dict = {}
        if sent is not None and sent.get("entry_id") is None:
            # Malformed (no entry_id): ``entry_id = :old`` could never hold.
            sentinel_cond = "attribute_exists(PK) AND attribute_not_exists(entry_id)"
        elif sent is not None:
            sentinel_cond = "entry_id = :old"
            sentinel_vals = {":old": sent.get("entry_id")}
        if running is not None:
            past_cap = T.is_past_cap(_dt(running["started_at"]), at)
            if (not past_cap and running.get("task_pubid") == task_pubid
                    and rslug == slug):
                return ("running", running, rslug)
            if not past_cap and not switch:
                raise TimerRunning(self._te_dto(running, rslug))
            # Switch (or a forgotten timer past the cap): close it in this
            # transaction and take its runner out of its TRUN#.
            actions.append(self._te_close_action(rslug, running, at))
            okey = (rslug, running["task_pubid"])
            oread = self._trun_read(rslug, running["task_pubid"])
            opid = running.get("project_public_id")
            oruns = self._trun_runners(oread, opid)
            oruns.discard(T.runner(sub, running["public_id"]))
            truns[okey] = [oread, opid, oruns, oread is not None]
        elif stale_check is not None:
            actions.append(stale_check)
        key = (slug, task_pubid)
        if key in truns:
            read, _, runners, _ = truns[key]
        else:
            read = self._trun_read(slug, task_pubid)
            runners = self._trun_runners(read, pid)
        runners = {r for r in runners if not r.startswith(f"{sub}#")}
        if len(runners) >= TIMER_MAX_RUNNERS_PER_TASK:
            runners = self._live_runners(slug, pid, runners)
        if len(runners) >= TIMER_MAX_RUNNERS_PER_TASK:
            raise Conflict(f"At most {TIMER_MAX_RUNNERS_PER_TASK} people can "
                           "time one task at once.")
        item = self._te_new_item(slug, pid, task_pubid, sub, label=label,
                                 started_at=at, ended_at=None, source=source,
                                 note=None, at=at)
        eid = item["public_id"]
        runners.add(T.runner(sub, eid))
        truns[key] = [read, pid, runners, True]
        sentinel = {"PK": K.timer_pk(sub), "SK": K.timer_sk(), "type": "timer",
                    "entry_id": eid, "project": slug, "project_public_id": pid,
                    "task_pubid": task_pubid, "principal_sub": sub}
        put_sentinel = {"Put": {"TableName": self.table_name,
                                "Item": _serialize_for_txn(sentinel),
                                "ConditionExpression": sentinel_cond}}
        if sentinel_vals:
            put_sentinel["Put"]["ExpressionAttributeValues"] = self._av(sentinel_vals)
        head = [
            put_sentinel,
            {"Put": {"TableName": self.table_name,
                     "Item": _serialize_for_txn(item),
                     "ConditionExpression": "attribute_not_exists(PK)"}},
        ]
        tail = list(actions)
        for (tslug, tpub), (tread, tpid, truns_set, write) in truns.items():
            if write:
                tail.append(self._trun_write_action(tslug, tpub, tread,
                                                    tpid, truns_set))
        return ("new", head, tail, item)

    def _timer_status_actions(self, slug: str, meta: dict, read: dict,
                              to_status, at) -> list:
        """TIME-5 (H10): the timer actions a status change of the task item
        ``read`` (AS READ) to ``to_status`` adds to ITS OWN TransactWriteItems,
        after every action whose index the caller classifies (the task write,
        the idempotency main record). Decision: ``timers.status_effect``.

        * Leaving ``in_progress`` (or finishing): THE STOPPER, conditioned on
          ``TRUN#`` ``rv`` (or its absence), so a start that commits first
          cancels the status change, whose loop re-reads and retries; never
          412 (the caller's If-Match was right).
        * Entering ``in_progress``, mover a verified human
          (``timers.auto_starter``): ``_start_plan`` with ``switch`` and
          WITHOUT start's task ConditionCheck: the version-guarded task write
          in the same transaction is the task's guard. Already timing this
          task, or the runner cap reached: nothing (the move still commits).
        At most ``1 + 2 * TIMER_MAX_RUNNERS_PER_TASK`` actions (stop) or 7
        (start: sentinel, entry, old close, stale check, two TRUN#, and the
        cfd836f3 membership check)."""
        if not T.slug_ok(slug):
            return []
        pubid = read.get("public_id")
        if not SC.is_trackable(pubid):
            return []  # a non-uuid task id can never have had a timer
        stop, start = T.status_effect(read.get("status"), to_status)
        if stop:
            return self._timer_stop_actions(slug, meta, pubid, at)
        if not start:
            return []
        starter = T.auto_starter()
        if starter is None:
            return []
        sub, label = starter
        # cfd836f3: the starter's membership, read strongly and ConditionChecked
        # in the status transaction, so a removal that commits first cancels it
        # (every caller retries a cancellation in the timer actions) and the
        # re-read skips the start. No membership: no timer, for every starter
        # (aa9c96e0: a global admin and an isolation-off caller included).
        member_key = {"PK": _ser.serialize(K.pk(slug)),
                      "SK": _ser.serialize(K.member_sk(sub))}
        is_member = self._get(K.pk(slug), K.member_sk(sub), consistent=True) is not None
        if not is_member:
            T.auto_start_skipped("not_member", project=slug, task_pubid=pubid)
            return []
        try:
            plan = self._start_plan(slug, meta.get("public_id"), pubid, sub,
                                    label=label, source=T.AUTO_SOURCE,
                                    switch=True, at=at)
        except Conflict:
            T.auto_start_skipped("runner_cap", project=slug, task_pubid=pubid)
            return []
        if plan[0] == "running":
            return []
        _, head, tail, _item = plan
        guard = [{"ConditionCheck": {"TableName": self.table_name, "Key": member_key,
                                     "ConditionExpression": "attribute_exists(PK)"}}]
        return [*head, *tail, *guard]

    def _timer_commit(self, slug, endpoint, idempotency_key, serialize, dto,
                      actions) -> IdempotentOutcome | None:
        """Commit ``actions`` (plus the idempotency record, LAST, so its index
        is known). Returns the outcome, or None when the transaction was
        cancelled by a race the caller should re-read and retry."""
        idem_index = len(actions)
        if idempotency_key and serialize is not None:
            actions = actions + self._idem_put_actions(
                slug, endpoint, idempotency_key, serialize(dto),
                201 if dto.is_new else 200)
        if not actions:
            return IdempotentOutcome(result=dto)
        try:
            self._transact_raw(actions)
        except Conflict as exc:
            if idempotency_key and serialize is not None:
                replay = self._idem_replay_after_cancel(
                    slug, endpoint, idempotency_key, exc, index=idem_index)
                if replay is not None:
                    return replay
            if not self._timer_retryable(exc):
                raise BackendUnavailable(
                    "time-entry transaction rejected: "
                    f"{getattr(exc, 'cancellation_reasons', None)!r}") from exc
            return None
        return IdempotentOutcome(result=dto)

    def _te_remove_actions(self, slug: str, pid, it, *, remove_op: dict) -> list:
        """``remove_op`` (a close or a Delete of a RUNNING entry) plus the
        sentinel delete and the TRUN# runner removal, as stop does. TRUN# is
        left out when the read found none, or found it without this runner."""
        sub, eid = it["principal_sub"], it["public_id"]
        actions = [remove_op, *self._sentinel_release_actions(sub, eid)]
        read = self._trun_read(slug, it["task_pubid"])
        runners = self._trun_runners(read, pid)
        mine = T.runner(sub, eid)
        if read is not None and mine in runners:
            runners.discard(mine)
            actions.append(self._trun_write_action(slug, it["task_pubid"], read,
                                                   pid, runners))
        return actions

    def stop_timer(self, slug: str, entry_id: str, *, principal_sub: str,
                   cap_only: bool = False) -> TimeEntryDTO:
        meta = self._te_meta(slug)
        sub = T.require_principal(principal_sub)
        pid = meta.get("public_id")
        for attempt in range(_TIMER_TXN_ATTEMPTS):
            it = self._te_get(slug, pid, entry_id)
            if it is None or it.get("principal_sub") != sub:
                raise NotFound("Time entry not found.")
            if it.get("ended_at"):
                return self._te_dto(it, slug)
            at = T.now()
            # TIME-6: ``cap_only`` decides on this strong read; the close is
            # conditioned on its ``version``, so a PATCH of ``started_at``
            # after it cancels the close and the re-read decides again.
            if cap_only and not self._te_past_cap(it, at):
                return self._te_dto(it, slug)
            actions = self._te_remove_actions(
                slug, pid, it, remove_op=self._te_close_action(slug, it, at))
            try:
                # f59957e9: a stop works on a part-deleted project too, so a
                # person is never left unable to free their one running slot
                # (H9) until someone finishes the delete. It needs no META
                # guard: the close is conditioned on the entry's version, so
                # it cannot commit once the sweep has removed the entry, and
                # the TRUN# it rewrites is swept by the same or a later pass.
                self._send_txn(actions, guard=False)
            except Conflict as exc:
                if not self._timer_retryable(exc):
                    raise BackendUnavailable(
                        f"stop_timer rejected: {exc.cancellation_reasons!r}") from exc
                if attempt + 1 < _TIMER_TXN_ATTEMPTS:
                    _txn_backoff(attempt)
                continue
            done = self._te_get(slug, pid, entry_id)
            if done is not None:
                return self._te_dto(done, slug)
        _log.warning("stop_timer did not settle: project=%s entry=%s", slug, entry_id)
        raise BackendUnavailable(f"stop_timer did not settle after "
                                 f"{_TIMER_TXN_ATTEMPTS} attempts; retry.")

    def get_running_timer(self, principal_sub: str) -> TimeEntryDTO | None:
        sub = T.require_principal(principal_sub)
        _sent, running, rslug, _check = self._sentinel_state(sub)
        if running is None:
            return None
        return T.capped(self._te_dto(running, rslug))

    def get_time_entry(self, slug: str, entry_id: str) -> TimeEntryDTO:
        meta = self._te_meta(slug)
        it = self._te_get(slug, meta.get("public_id"), entry_id)
        if it is None:
            raise NotFound("Time entry not found.")
        return T.capped(self._te_dto(it, slug))

    def list_time_entries(self, slug: str, *, start, end,
                          principal_sub=None) -> list[TimeEntryDTO]:
        meta = self._te_meta(slug)
        pid = meta.get("public_id")
        lo, hi = K.time_entry_gsi_range(T.aware(start), T.aware(end))
        if principal_sub is not None:
            sub = T.require_principal(principal_sub)
            rows = self._query(
                IndexName=K.GSI2,
                KeyConditionExpression=Key("GSI2PK").eq(K.gsi2_time_user_pk(slug, sub))
                & Key("GSI2SK").between(lo, hi))
        else:
            sub = None
            rows = self._query(
                IndexName=K.GSI4,
                KeyConditionExpression=Key("GSI4PK").eq(
                    K.gsi4_feed_pk(slug, K.FEED_TIME_ENTRY))
                & Key("GSI4SK").between(lo, hi))
        at = T.now()
        # The key alone proves nothing (a legacy '#' slug can collide with
        # another project's partition): keep only this project's entries.
        return [T.capped(self._te_dto(r, slug), at) for r in rows
                if r.get("type") == "time_entry"
                and r.get("project_public_id") == pid
                and (sub is None or r.get("principal_sub") == sub)]

    def list_task_time_entries(self, slug: str, task_pubid: str) -> list[TimeEntryDTO]:
        meta = self._te_meta(slug)
        if T.require_entry_id(task_pubid) is None:
            return []
        pid = meta.get("public_id")
        rows = self._query(
            IndexName=K.GSI1,
            KeyConditionExpression=Key("GSI1PK").eq(K.gsi1_time_task_pk(slug, task_pubid)))
        at = T.now()
        return [T.capped(self._te_dto(r, slug), at) for r in rows
                if r.get("type") == "time_entry"
                and r.get("project_public_id") == pid
                and r.get("task_pubid") == task_pubid]

    def create_time_entry(self, slug: str, task_pubid: str, data: dict, *,
                          principal_sub: str, principal_label=None) -> TimeEntryDTO:
        meta = self._te_meta(slug)
        sub = T.require_principal(principal_sub)
        extra = set(data) - {"started_at", "ended_at", "note"}
        if extra:
            raise InvalidInput(f"Unknown time-entry field(s): {', '.join(sorted(extra))}.")
        at = T.now()
        started, ended = T.check_manual_times(data.get("started_at"),
                                              data.get("ended_at"), at)
        note = T.clean_note(data.get("note"))
        if T.require_entry_id(task_pubid) is None:
            raise NotFound(f"Task '{task_pubid}' not found.")
        item = self._te_new_item(slug, meta.get("public_id"), task_pubid, sub,
                                 label=T.clean_label(principal_label),
                                 started_at=started, ended_at=ended, source="edit",
                                 note=note, at=at)
        actions = [
            {"Put": {"TableName": self.table_name,
                     "Item": _serialize_for_txn(item),
                     "ConditionExpression": "attribute_not_exists(PK)"}},
            {"ConditionCheck": {
                "TableName": self.table_name,
                "Key": {"PK": _ser.serialize(K.pk(slug)),
                        "SK": _ser.serialize(K.task_sk(task_pubid))},
                "ConditionExpression": "attribute_exists(PK)"}},
        ]
        for attempt in range(_TIMER_TXN_ATTEMPTS):
            try:
                self._transact_raw(actions)
                return self._te_dto(item, slug)
            except Conflict as exc:
                reasons = getattr(exc, "cancellation_reasons", None) or []
                codes = [(r or {}).get("Code") for r in reasons]
                if not reasons or (len(codes) > 1 and codes[1] == _CCF):
                    raise NotFound(f"Task '{task_pubid}' not found.") from exc
                if not self._timer_retryable(exc):
                    raise BackendUnavailable(
                        f"create_time_entry rejected: {reasons!r}") from exc
                if attempt + 1 < _TIMER_TXN_ATTEMPTS:
                    _txn_backoff(attempt)
        _log.warning("create_time_entry out of attempts: project=%s task=%s",
                     slug, task_pubid)
        raise BackendUnavailable("create_time_entry did not settle; retry.")

    def _te_guarded(self, slug: str, pid, entry_id, expected_version: int):
        """Read for an edit/delete: NotFound, then 412 on a stale version."""
        it = self._te_get(slug, pid, entry_id)
        if it is None:
            raise NotFound("Time entry not found.")
        v = int(_pyify(it["version"]))
        if v != int(expected_version):
            raise VersionConflict(f"Version conflict: time entry is at v{v}, "
                                  f"you sent v{expected_version}. Re-read and retry.")
        return it

    def update_time_entry(self, slug: str, entry_id: str, patch: dict, *,
                          expected_version: int) -> TimeEntryDTO:
        meta = self._te_meta(slug)
        pid = meta.get("public_id")
        for attempt in range(_TIMER_TXN_ATTEMPTS):
            it = self._te_guarded(slug, pid, entry_id, expected_version)
            cur = self._te_dto(it, slug)
            at = T.now()
            changes = T.plan_update(cur, patch, at)
            sets = ["updated_at = :u", "#v = :nv"]
            removes = []
            vals: dict = {":u": K.interval_ts(at), ":nv": cur.version + 1,
                          ":ev": cur.version}
            names = {"#v": "version"}
            for f, v in changes.items():
                names[f"#{f}"] = f  # alias every name: no reserved-word surprises
                if f in ("started_at", "ended_at", "invoiced_at"):
                    sets.append(f"#{f} = :{f}")
                    vals[f":{f}"] = K.interval_ts(v)
                elif v is None:
                    removes.append(f"#{f}")
                else:
                    sets.append(f"#{f} = :{f}")
                    vals[f":{f}"] = v
            if "started_at" in changes:
                gsk = K.time_entry_gsi_sk(changes["started_at"], cur.public_id)
                sets.append("GSI1SK = :gsk, GSI2SK = :gsk, GSI4SK = :gsk")
                vals[":gsk"] = gsk
            expr = "SET " + ", ".join(sets)
            if removes:
                expr += " REMOVE " + ", ".join(removes)
            running = cur.ended_at is None
            cond = ("attribute_exists(PK) AND #v = :ev AND attribute_not_exists(invoiced_at) AND "
                    + ("attribute_not_exists(ended_at)" if running
                       else "attribute_exists(ended_at)"))
            try:
                self._transact_raw([{"Update": {
                    "TableName": self.table_name,
                    "Key": {"PK": _ser.serialize(K.pk(slug)),
                            "SK": _ser.serialize(K.time_entry_sk(cur.public_id))},
                    "UpdateExpression": expr, "ConditionExpression": cond,
                    "ExpressionAttributeNames": names,
                    "ExpressionAttributeValues": self._av(vals)}}])
            except Conflict as exc:
                if not self._timer_retryable(exc):
                    raise BackendUnavailable(
                        f"update_time_entry rejected: {exc.cancellation_reasons!r}") from exc
                if attempt + 1 < _TIMER_TXN_ATTEMPTS:
                    _txn_backoff(attempt)
                continue  # the re-read answers 404 / 412 / 409 or retries
            done = self._te_get(slug, pid, cur.public_id)
            if done is not None:
                return self._te_dto(done, slug)
            raise NotFound("Time entry not found.")
        _log.warning("update_time_entry did not settle: project=%s entry=%s", slug, entry_id)
        raise BackendUnavailable("update_time_entry did not settle; retry.")

    def delete_time_entry(self, slug: str, entry_id: str, *,
                          expected_version: int) -> None:
        meta = self._te_meta(slug)
        pid = meta.get("public_id")
        for attempt in range(_TIMER_TXN_ATTEMPTS):
            it = self._te_guarded(slug, pid, entry_id, expected_version)
            if it.get("invoiced_at"):
                raise Conflict("This time entry has been invoiced and is locked.")
            running = not it.get("ended_at")
            op = {"Delete": {
                "TableName": self.table_name,
                "Key": {"PK": _ser.serialize(K.pk(slug)),
                        "SK": _ser.serialize(K.time_entry_sk(it["public_id"]))},
                "ConditionExpression": ("#v = :ev AND attribute_not_exists(invoiced_at) AND "
                                        + ("attribute_not_exists(ended_at)" if running
                                           else "attribute_exists(ended_at)")),
                "ExpressionAttributeNames": {"#v": "version"},
                "ExpressionAttributeValues": self._av({":ev": int(_pyify(it["version"]))}),
            }}
            actions = (self._te_remove_actions(slug, pid, it, remove_op=op)
                       if running else [op])
            try:
                self._transact_raw(actions)
                return
            except Conflict as exc:
                if not self._timer_retryable(exc):
                    raise BackendUnavailable(
                        f"delete_time_entry rejected: {exc.cancellation_reasons!r}") from exc
                if attempt + 1 < _TIMER_TXN_ATTEMPTS:
                    _txn_backoff(attempt)
        _log.warning("delete_time_entry did not settle: project=%s entry=%s", slug, entry_id)
        raise BackendUnavailable("delete_time_entry did not settle; retry.")

    # ----- tasks: CRUD ------------------------------------------------- #
    def _filtered_sorted_tasks(self, slug: str, flt: dict, client_scope: str | None = None,
                               since_out: dict | None = None, budget=None
                               ) -> tuple[list[dict], dict | None]:
        """The WHOLE filtered+sorted (but un-paged) row set for ``list_tasks``.

        Factored out so ``list_tasks_page`` can reuse it: the total is simply
        ``len()`` of what this returns, BEFORE the offset/limit slice — free,
        since ``list_tasks`` already materializes and sorts every filtered row
        before slicing. Never a second partition read.

        Returns ``(rows, eff)``: ``eff`` is the CLIENT-5 effective-client map the
        ``client`` filter decided on (None without that filter), for the caller
        to reuse on the page, so a row is shown with the very map that selected
        it and META/``EPIC#`` are read once per request.

        ``client_scope`` (ACCESS-6) is the server-forced client confinement,
        separate from the reader's ``flt["client"]`` and applied in addition to
        it, over the same whole set before the caller slices it."""
        meta = self._project_item(slug)
        epic_key = None
        if "epic" in flt:
            # 404 if absent, or (ACCESS-6) outside the client scope.
            self._scoped_epic_item(slug, flt["epic"], meta, client_scope)
            epic_key = flt["epic"]
        # SPRINT-8: ``none`` filters the usual read; ``active``/a key read the
        # sprint's base-table pointers (ConsistentRead, L8) and batch-get only
        # those task items, never the whole TASK# collection.
        sprint_mode, sprint_key = None, None
        if "sprint" in flt:
            sprint_mode = SM.parse_filter(flt["sprint"])
            if sprint_mode != SM.FILTER_NONE:
                pid = meta["public_id"]
                if sprint_mode == SM.FILTER_ACTIVE:
                    sprint_key = self._active_sprint_key(slug, pid)
                else:
                    sprint_key = self._sprint_item(slug, pid, sprint_mode)["key"]

        if sprint_mode not in (None, SM.FILTER_NONE):
            rows = (self._sprint_task_items(slug, meta["public_id"], sprint_key, budget)
                    if sprint_key else [])
        elif "owner" in flt:
            rows = self._query(
                IndexName=K.GSI2,
                KeyConditionExpression=Key("GSI2PK").eq(
                    K.gsi2_owner_pk(slug, flt["owner"])),
                budget=budget, budget_project=slug,
            )
        elif "status" in flt:
            rows = self._query(
                IndexName=K.GSI1,
                KeyConditionExpression=Key("GSI1PK").eq(
                    K.gsi1_status_pk(slug, flt["status"])),
                budget=budget, budget_project=slug,
            )
        else:
            rows = self._query(
                KeyConditionExpression=Key("PK").eq(K.pk(slug))
                & Key("SK").begins_with("TASK#"),
                FilterExpression=Attr("type").eq("task"),
                budget=budget, budget_project=slug,
            )

        def keep(r):
            # Only task items are tasks (5a96bfd4). A GSI2 owner partition can
            # collide with a TIME-2 time-entry partition through a '#' in a
            # slug or owner, and the base-partition read also returns a task's
            # child items; neither may ever be served as a task row.
            if r.get("type") != "task":
                return False
            if "status" in flt and r["status"] != flt["status"]:
                return False
            if "owner" in flt and r.get("owner") != flt["owner"]:
                return False
            if "priority" in flt and r.get("priority") != flt["priority"]:
                return False
            if epic_key is not None and r.get("epic_key") != epic_key:
                return False
            if sprint_mode == SM.FILTER_NONE and r.get("sprint_key"):
                return False
            if sprint_key is not None and r.get("sprint_key") != sprint_key:
                return False  # a stale pointer (drift, L7) is never a member
            if "tag" in flt and flt["tag"] not in (r.get("tags") or []):
                return False
            if "q" in flt:
                needle = flt["q"].lower()
                hay = f"{r.get('title', '')} {r.get('description') or ''}".lower()
                if needle not in hay:
                    return False
            return True

        if sprint_key is not None:
            # Reliability F2: drift (L7) is invisible to this pointer read in one
            # direction; log what it CAN see, a pointer whose task is gone or
            # has moved, so a reconcile (SPRINT-15) is prompted.
            stale = sum(1 for r in rows if r.get("sprint_key") != sprint_key)
            if stale:
                _log.warning("%s", json.dumps({"sprint_event": "pointer_drift",
                                               "project": slug, "sprint": sprint_key,
                                               "stale_pointers": stale}))
        rows = [r for r in rows if keep(r)]
        eff = None
        if "client" in flt or client_scope is not None:
            # CLIENT-5: effective client over the WHOLE filtered set, before the
            # caller slices it, so the total and has-more describe the filtered
            # set (Postgres: COALESCE in the SQL). The META read above plus at
            # most one EPIC# Query, eventually consistent like the list Query.
            eff = self._effective_map(
                slug, rows, meta=meta,
                since_out=since_out if client_scope is not None else None)
            if "client" in flt:
                rows = [r for r in rows if eff[r["public_id"]] == flt["client"]]
            if client_scope is not None:
                # ACCESS-6: the same map, forced by the server for a client.
                rows = [r for r in rows
                        if CL.in_scope(eff[r["public_id"]], client_scope)]
        rows.sort(key=lambda r: (_pyify(r.get("position", 1000.0)),
                                 r.get("created_at", ""), r["public_id"]))
        return rows, eff

    _SPRINT_BATCH_ATTEMPTS = 6
    #: Total back-off one sprint read may spend on throttled BatchGetItem keys
    #: before a retry-safe 503, so it never outlives the 29 s API Gateway limit
    #: (security P3-1).
    _SPRINT_BATCH_SLEEP_BUDGET_S = 3.0

    def _active_sprint_key(self, slug: str, pid: str) -> str | None:
        """The project's active-or-closing iteration (H-S4): ONE strong GetItem
        of the ``SPACTIVE`` guard (O(1), performance/data P2), which holds the
        sprint's key while it is active or closing. A guard of another project
        incarnation is ignored, as ``start_sprint`` ignores it."""
        g = self._get(K.pk(slug), K.sprint_active_sk(), consistent=True)
        if not g or g.get("project_public_id") != pid:
            return None
        return g.get("sprint_key")

    def epic_open_state(self, slug: str, key: str) -> str:
        """SPRINT-12 (``StorageBackend.epic_open_state``). a0611675: once the
        project's markers are complete (``EM.READY_ATTR`` on META), ONE strong
        ``Limit 1`` query of the epic's ``EPTASK#`` markers, whatever the
        project's size. Before that, the capped subtree read (0c2f2109)."""
        meta = self._project_item(slug)
        self._epic_item(slug, key)  # 404 for an unknown epic
        if not meta.get(EM.READY_ATTR):
            return self._epic_open_state_scan(slug, key)
        return self._eptask_state(slug, key)

    def sprint_enforce_state(self, slug: str) -> tuple:
        """SPRINT-13: ``(stored sprint_policy, eptask_ready)`` from ONE strong
        META read (data/reliability P2: an eventually consistent read could see
        a stale ``enforced`` and skip the precondition). 404 for an unknown
        project. The ready flag only goes from absent to set."""
        meta = self._get(K.pk(slug), K.project_sk(), consistent=True)
        if meta is None:
            raise NotFound(f"Project '{slug}' not found.")
        return (meta.get("sprint_policy"), bool(meta.get(EM.READY_ATTR)))

    def task_sprint_state(self, slug: str, pubid: str):
        """SPRINT-13: ``(status, sprint key, version)`` of task ``pubid`` from
        one strong GetItem of the task item by public_id (no GSI3 lookup; notes
        and commits are separate items, never read), or None when it is gone.
        404 for an unknown project."""
        it = self._get(K.pk(slug), K.task_sk(pubid), consistent=True)
        if it is None or it.get("type") != "task":
            self._project_item(slug)   # 404 when the project itself is gone
            return None
        return (it.get("status"), it.get("sprint_key") or None, int(_pyify(it["version"])))

    def task_sprint_states(self, slug: str, pubids) -> dict:
        """SPRINT-13 (performance r3): ``{public_id: (status, sprint key,
        version)}`` for the tasks of ``pubids`` that exist, by STRONG
        ``BatchGetItem`` in chunks of 100 (projected; ``UnprocessedKeys``
        retried a bounded number of times, then 503). 404 for an unknown
        project."""
        self._project_item(slug)
        keys = [{"PK": K.pk(slug), "SK": K.task_sk(p)} for p in dict.fromkeys(pubids)]
        out: dict = {}
        for i in range(0, len(keys), 100):
            pending = keys[i:i + 100]
            for attempt in range(self._RPT_BATCH_ATTEMPTS):
                if attempt:  # UnprocessedKeys: back off (capped, jittered)
                    time.sleep(random.uniform(0, min(1.0, 0.05 * 2 ** attempt)))
                try:
                    resp = self._resource.batch_get_item(RequestItems={
                        self.table_name: {
                            "Keys": pending, "ConsistentRead": True,
                            "ProjectionExpression": "#t, public_id, #st, sprint_key, #v",
                            "ExpressionAttributeNames": {"#t": "type", "#st": "status",
                                                         "#v": "version"}}})
                except (ClientError, BotoCoreError) as exc:
                    raise BackendUnavailable(str(exc)) from exc
                for r in resp.get("Responses", {}).get(self.table_name, []):
                    if r.get("type") == "task":
                        out[r["public_id"]] = (r.get("status"), r.get("sprint_key") or None,
                                               int(_pyify(r["version"])))
                pending = (resp.get("UnprocessedKeys", {})
                           .get(self.table_name, {}).get("Keys", []))
                if not pending:
                    break
            else:
                raise BackendUnavailable("Task reads were throttled; retry.")
        return out

    def unscheduled_open(self, slug: str) -> SB.Unscheduled:
        """SPRINT-13 (``sprint_backfill``). Tasks: the NON-terminal GSI1 status
        partitions (task items only, projected; eventually consistent, so the
        backfill's version-guarded move re-reads a stale row). Epics: one strong
        read of the ``EPIC#`` items, then, only for an epic in no open sprint,
        its open state (one marker query when the project is ready; the capped
        fallback otherwise, which may raise ``EpicStateUnknown``). The GSI1 read
        is eventually consistent: a task written within about a second may be
        missed (or a stale row counted); DynamoDB Local is always consistent, so
        no test sees it."""
        meta = self._project_item(slug)
        pid = meta["public_id"]
        gone = {it["key"] for it in self._sprint_items(slug, pid)
                if it.get("state") in SB.GONE}
        terminal = {s.value for s in TERMINAL_STATUSES}
        tasks = []
        for st in TaskStatus:
            if st.value in terminal:
                continue
            rows = self._query(
                IndexName=K.GSI1,
                KeyConditionExpression=Key("GSI1PK").eq(K.gsi1_status_pk(slug, st.value)),
                ProjectionExpression="#t, public_id, #v, #st, sprint_key",
                ExpressionAttributeNames={"#t": "type", "#v": "version", "#st": "status"})
            for r in rows:
                if (r.get("type") == "task" and r.get("status") == st.value
                        and SB.task_unscheduled(st.value, r.get("sprint_key"), gone)):
                    tasks.append((r["public_id"], int(_pyify(r["version"]))))
        tasks.sort()
        rows = self._query(
            KeyConditionExpression=Key("PK").eq(K.pk(slug)) & Key("SK").begins_with("EPIC#"),
            FilterExpression=Attr("type").eq("epic"), ConsistentRead=True)
        ready = bool(meta.get(EM.READY_ATTR))
        epics = []
        for e in sorted(rows, key=lambda r: r["key"]):
            k = e["key"]
            state = ((lambda k=k: self._eptask_state(slug, k)) if ready
                     else (lambda k=k: self._epic_open_state_scan(slug, k)))
            if SB.epic_unscheduled(e.get(EPIC_SPRINTS_ATTR), gone, state):
                epics.append((k, e.get("public_id")))
        return SB.Unscheduled(tasks=tasks, epics=epics)

    def _eptask_state(self, slug: str, key: str) -> str:
        """a0611675 (performance P3-1): the epic's HIGHEST marker, one strong
        keys-only ``Limit 1`` query in descending order with no filter (so
        ``Limit 1`` cannot stop on a non-match). ``o`` sorts after ``c``, so it
        is an open marker whenever one exists: the Postgres EXISTS pair."""
        try:
            resp = self.table.query(
                KeyConditionExpression=Key("PK").eq(K.pk(slug))
                & Key("SK").begins_with(K.epic_task_prefix(key)),
                ProjectionExpression="PK, SK", ConsistentRead=True,
                ScanIndexForward=False, Limit=1)
        except (ClientError, BotoCoreError) as exc:
            raise BackendUnavailable(str(exc)) from exc
        items = resp.get("Items") or []
        if not items:
            return "empty"
        return ("open" if K.epic_task_state(items[0]["SK"], key) == K.EPIC_TASK_OPEN
                else "closed")

    def _epic_open_state_scan(self, slug: str, key: str, *, max_pages=None,
                              budget_s=None, page_items=None) -> str:
        """SPRINT-12's read, for a project whose markers are not backfilled yet:
        a strong, paginated read of the project's ``TASK#`` items (filtered to
        this epic's task items, ``status`` projected), stopping at the first
        non-terminal task. 0c2f2109: capped at ``_EPIC_SCAN_MAX_PAGES`` pages
        and ``_EPIC_SCAN_BUDGET_S`` seconds (DynamoDB bills the whole subtree,
        notes and commits included, before the filter); over the cap it raises
        ``EpicStateUnknown`` rather than run an epic PATCH into the Lambda
        timeout. ``page_items`` (tests) sets the query ``Limit``."""
        max_pages = _EPIC_SCAN_MAX_PAGES if max_pages is None else max_pages
        budget_s = _EPIC_SCAN_BUDGET_S if budget_s is None else budget_s
        deadline = time.monotonic() + budget_s
        kwargs = {
            "KeyConditionExpression": Key("PK").eq(K.pk(slug))
            & Key("SK").begins_with("TASK#"),
            "FilterExpression": Attr("type").eq("task") & Attr("epic_key").eq(key),
            "ProjectionExpression": "#st",
            "ExpressionAttributeNames": {"#st": "status"},
            "ConsistentRead": True,
        }
        if page_items:
            kwargs["Limit"] = page_items
        terminal = {s.value for s in TERMINAL_STATUSES}
        seen = False
        pages = 0
        while True:
            if pages >= max_pages or (pages and time.monotonic() > deadline):
                # Log the server-resolved names only (slug and epic key are
                # stored identifiers, not the caller's raw path).
                _log.warning("epic open-state scan over its cap: project=%r epic=%r "
                             "pages=%d (markers not backfilled: run "
                             "scripts/reconcile_epic_markers.py)", slug, key, pages)
                raise EM.EpicStateUnknown(
                    "Could not decide whether the epic has open work within the "
                    "read budget; retry.")
            try:
                resp = self.table.query(**kwargs)
            except (ClientError, BotoCoreError) as exc:
                raise BackendUnavailable(str(exc)) from exc
            pages += 1
            for it in resp.get("Items", []):
                seen = True
                if it.get("status") not in terminal:
                    return "open"
            lek = resp.get("LastEvaluatedKey")
            if not lek:
                return "closed" if seen else "empty"
            kwargs["ExclusiveStartKey"] = lek

    def list_sprint_epics(self, slug: str, ref: str) -> list[EpicDTO]:
        """SPRINT-8: the epics in sprint ``ref`` now (``parse_filter``: a key or
        public_id, ``none`` = in no sprint, ``active`` = the active iteration's,
        empty when none). A STRONG read of the project's epics (data-reviewer
        P1: the plain epic list is eventually consistent, the sprint views are
        not), filtered on the epic's ``sprint_keys``; ``list_epics`` order."""
        meta = self._project_item(slug)
        pid = meta["public_id"]
        mode = SM.parse_filter(ref)
        key = None
        if mode == SM.FILTER_ACTIVE:
            key = self._active_sprint_key(slug, pid)
            if key is None:
                return []
        elif mode != SM.FILTER_NONE:
            key = self._sprint_item(slug, pid, mode)["key"]
        rows = self._query(
            KeyConditionExpression=Key("PK").eq(K.pk(slug)) & Key("SK").begins_with("EPIC#"),
            FilterExpression=Attr("type").eq("epic"), ConsistentRead=True)
        rows.sort(key=lambda r: (_pyify(r.get("position", 1000.0)), r["key"]))
        keep = [r for r in rows
                if (key in (r.get(EPIC_SPRINTS_ATTR) or ()) if key is not None
                    else not r.get(EPIC_SPRINTS_ATTR))]
        return [self._epic_dto(r, meta) for r in keep]

    def _sprint_task_items(self, slug: str, pid: str, sprint_key: str, budget=None) -> list:
        """The task items of one sprint (SPRINT-8): its ``SPITEM#<S>#T#``
        pointers (base table, ConsistentRead), then ConsistentRead BatchGetItem
        of those task items, 100 keys per call; unprocessed keys are retried
        (bounded, jittered), then a retry-safe 503. Pointers of another
        incarnation of the slug are dropped."""
        return self._batch_get_tasks(
            slug, self._sprint_task_pubids(slug, pid, sprint_key, budget=budget),
            budget=budget)

    def _sprint_task_pubids(self, slug: str, pid: str, sprint_key: str, budget=None) -> list:
        """The task public_ids of one sprint's ``SPITEM#<S>#T#`` pointers (base
        table, ConsistentRead); pointers of another incarnation are dropped."""
        ptrs = self._query(
            KeyConditionExpression=Key("PK").eq(K.pk(slug))
            & Key("SK").begins_with(K.sprint_item_prefix(sprint_key, SM.ENTITY_TASK)),
            ConsistentRead=True, ProjectionExpression="entity_pubid, project_public_id",
            budget=budget, budget_project=slug)
        return [p["entity_pubid"] for p in ptrs
                if p.get("project_public_id") == pid and p.get("entity_pubid")]

    def _batch_get_tasks(self, slug: str, pubids, *, budget=None, projection=None,
                         names=None, deadline=None) -> list:
        """ConsistentRead BatchGetItem of task items, 100 keys per call;
        unprocessed keys are retried (bounded, jittered, within a 3 s back-off
        budget), then a retry-safe 503. ``projection`` (with ``names``) trims
        what comes back (SPRINT-10: statuses only; the read units are the
        same)."""
        keys = [{"PK": K.pk(slug), "SK": K.task_sk(p)} for p in pubids]
        spec = {"ConsistentRead": True}
        if projection:
            spec["ProjectionExpression"] = projection
            if names:
                spec["ExpressionAttributeNames"] = names
        found = []
        slept = 0.0
        for i in range(0, len(keys), 100):
            pending = keys[i:i + 100]
            if deadline is not None and time.monotonic() > deadline:
                raise BackendUnavailable("Sprint task reads ran out of time; retry.")
            for attempt in range(self._SPRINT_BATCH_ATTEMPTS):
                if attempt:
                    pause = random.uniform(0, min(1.0, 0.05 * 2 ** attempt))
                    if slept + pause > self._SPRINT_BATCH_SLEEP_BUDGET_S:
                        raise BackendUnavailable("Sprint task reads were throttled; retry.")
                    time.sleep(pause)
                    slept += pause
                try:
                    resp = self._resource.batch_get_item(RequestItems={
                        self.table_name: {"Keys": pending, **spec}})
                except (ClientError, BotoCoreError) as exc:
                    raise BackendUnavailable(str(exc)) from exc
                rows = resp.get("Responses", {}).get(self.table_name, [])
                if budget is not None:
                    budget.take(len(rows), project=slug)
                found.extend(rows)
                pending = (resp.get("UnprocessedKeys", {})
                           .get(self.table_name, {}).get("Keys", []))
                if not pending:
                    break
            else:
                raise BackendUnavailable("Sprint task reads were throttled; retry.")
        return found

    def list_tasks(self, slug: str, flt: dict, *,
                   client_scope: str | None = None) -> list[TaskDTO]:
        """LIST projection: ``_task_dto`` builds straight off the already-fetched
        base item (scalar fields + ``tags``, no ``commits``/``notes``) — NOT
        ``_dto_for``, which fires one extra ``Query`` per row to hydrate those
        two collections. Matches the Postgres adapter's ``_task_core_dto`` use."""
        sinces: dict = {}
        rows, eff = self._filtered_sorted_tasks(slug, flt, client_scope, sinces)
        offset, limit = flt["offset"], flt["limit"]
        rows = rows[offset:offset + limit]
        if eff is None:
            eff = self._effective_map(slug, rows)
        return self._clamp_rows(self._scope_rows(
            slug, [self._task_dto(r, effective=eff[r["public_id"]]) for r in rows],
            client_scope), client_scope, sinces, "list_tasks")

    @staticmethod
    def _clamp_rows(dtos: list, client_scope, sinces: dict, read: str) -> list:
        """PORTAL-2: clamp each client-visible row's timestamps to its ``since``
        (``sinces`` from ``_effective_map``); one log line per call when any is
        unknown. Staff rows pass unchanged."""
        if client_scope is None:
            return dtos
        got = [sinces.get(d.public_id) for d in dtos]
        if any(sn is None for sn in got):
            CL.log_history_unknown(read)
        return [CL.clamp_task_times(d, sn) for d, sn in zip(dtos, got)]

    # ----- PORTAL-3: client billing inputs (contract on StorageBackend) -- #
    def client_billing_inputs(self, slug: str, *, client_scope, start, end):
        return CBL.build(self, slug, client_scope=client_scope, start=start, end=end)

    def _client_task_sinces(self, slug: str, client_scope: str,
                            budget=None) -> tuple[dict, dict]:
        """``({task public_id: (title, epic_key or None)}, {task public_id:
        since or None})`` of every existing task whose effective client is
        ``client_scope``: ONE partition Query plus the META/``EPIC#`` reads
        ``_effective_map`` makes (never a read per row). ``epic_key`` is None for
        an epic the client cannot see (ACCESS-6)."""
        meta = self._project_item(slug)
        since_all: dict = {}
        # The partition Query charges ``budget`` per page (every task item read,
        # before the client filter: the scope filter is applied after the read).
        rows, _eff = self._filtered_sorted_tasks(slug, {}, client_scope, since_all,
                                                 budget)
        visible = self._visible_epic_keys(slug, meta, client_scope)
        tasks = {r["public_id"]: (r["title"], CL.scoped_epic_key(
            r.get("epic_key"), visible, client_scope)) for r in rows}
        return tasks, {pid: since_all.get(pid) for pid in tasks}

    def _scope_rows(self, slug: str, dtos: list, client_scope: str | None,
                    meta=None) -> list:
        """ACCESS-6: a scoped reader sees a task under an epic outside its scope
        ungrouped (``epic_key`` None). Rows are already in scope."""
        if client_scope is None:
            return dtos
        if meta is None:
            meta = self._project_item(slug)
        visible = self._visible_epic_keys(slug, meta, client_scope)
        return [d if CL.scoped_epic_key(d.epic_key, visible, client_scope) == d.epic_key
                else dataclasses.replace(d, epic_key=None) for d in dtos]

    def list_tasks_page(self, slug: str, flt: dict, *,
                        client_scope: str | None = None) -> ListPage:
        """Same filtering/ordering/paging as ``list_tasks``, plus a count
        (ignoring limit/offset) for the ``X-Total-Count`` truncation header —
        advisory only, see ``ListPage``. The count is FREE here:
        ``_filtered_sorted_tasks`` already materializes and sorts the whole
        filtered row set before slicing, so this is its length before the
        slice — no second partition read. Rows use ``_task_dto`` (LIST
        projection, no notes/commits, no per-row hydration query) — see
        ``list_tasks``."""
        sinces: dict = {}
        rows, eff = self._filtered_sorted_tasks(slug, flt, client_scope, sinces)
        total = len(rows)
        offset, limit = flt["offset"], flt["limit"]
        page = rows[offset:offset + limit]
        if eff is None:  # CLIENT-5: a client filter already built it
            eff = self._effective_map(slug, page)
        return ListPage(items=self._clamp_rows(self._scope_rows(
            slug, [self._task_dto(r, effective=eff[r["public_id"]]) for r in page],
            client_scope), client_scope, sinces, "list_tasks_page"), total=total)

    def iter_tasks(self, slug: str):
        """Single O(n) pass over every task item in the project partition
        (``_query`` follows ``LastEvaluatedKey`` to completion — one continuation
        walk, NOT the offset re-read the offset-paged ``list_tasks`` incurs).
        Builds the DTO straight off the base item via ``_task_dto`` (scalar fields
        + ``tags``, no ``commits``/``notes``) so there is no per-task fan-out —
        matching the ``iter_tasks`` Protocol contract shared with Postgres."""
        self._project_item(slug)
        rows = self._query(
            KeyConditionExpression=Key("PK").eq(K.pk(slug))
            & Key("SK").begins_with("TASK#"),
            FilterExpression=Attr("type").eq("task"),
        )
        for r in rows:
            # Guard against sub-item SKs (TASK#<id>#...) sharing the prefix.
            if r.get("type") != "task":
                continue
            yield self._task_dto(r)

    # ----- tasks: sprint membership (SPRINT-5) -------------------------- #
    # Shared rules: app/storage/sprint_membership.py. The pointer and history
    # items live in the BASE table (keys.py "Sprint membership"), written in the
    # SAME TransactWriteItems as the version-guarded task write.
    def _join_sprint_item(self, slug: str, pid: str, ref: str) -> dict:
        """The sprint item ``ref`` names (strong read; 404 otherwise).
        ``backlog`` creates the backlog sprint on first use."""
        if SM.wants_backlog(ref):
            self.ensure_backlog_sprint(slug)
        return self._sprint_item(slug, pid, ref)

    def _sprint_join_actions(self, slug: str, pid: str, sprint_it: dict,
                             task_pubid: str, joined_at: datetime, *,
                             entity_type: str = SM.ENTITY_TASK) -> list:
        """[ConditionCheck: the sprint is still open, Put: the pointer]. The
        check is FIRST so a caller can classify its cancellation by index."""
        skey = sprint_it["key"]
        return [self._sprint_open_check(slug, pid, skey),
                self._sprint_pointer_put(slug, pid, skey, entity_type, task_pubid,
                                         joined_at)]

    def _sprint_open_check(self, slug: str, pid: str, skey: str) -> dict:
        """ConditionCheck: sprint ``skey`` of this project incarnation can still
        be joined (planned or active, or the backlog)."""
        return {"ConditionCheck": {
            "TableName": self.table_name,
            "Key": {"PK": _ser.serialize(K.pk(slug)),
                    "SK": _ser.serialize(K.sprint_sk(skey))},
            "ConditionExpression": ("attribute_exists(PK) AND #pid = :pid AND "
                                    "(#st IN (:planned, :active) OR #kind = :backlog)"),
            "ExpressionAttributeNames": {"#pid": "project_public_id", "#st": "state",
                                         "#kind": "kind"},
            "ExpressionAttributeValues": {
                ":pid": _ser.serialize(pid), ":planned": _ser.serialize(SP.PLANNED),
                ":active": _ser.serialize(SP.ACTIVE),
                ":backlog": _ser.serialize(SP.KIND_BACKLOG)}}}

    @staticmethod
    def _sprint_pointer_item(slug: str, pid: str, skey: str, entity_type: str,
                             pubid: str, joined_at: datetime) -> dict:
        """The ``SPITEM#`` membership pointer item of ``pubid`` in ``skey``."""
        return {"PK": K.pk(slug), "SK": K.sprint_item_sk(skey, entity_type, pubid),
                "type": "sprint_item", "project_public_id": pid, "sprint_key": skey,
                "entity_type": entity_type, "entity_pubid": pubid,
                "joined_at": K.interval_ts(joined_at)}

    def _sprint_pointer_put(self, slug: str, pid: str, skey: str, entity_type: str,
                            pubid: str, joined_at: datetime) -> dict:
        """Put: the ``SPITEM#`` membership pointer of ``pubid`` in ``skey``."""
        pointer = self._sprint_pointer_item(slug, pid, skey, entity_type, pubid, joined_at)
        return {"Put": {"TableName": self.table_name, "Item": _serialize_for_txn(pointer)}}

    def _sprint_leave_actions(self, slug: str, pid: str, read: dict, to_key,
                              reason: str, now: datetime) -> list:
        """[Delete: the old pointer, Put: the closed history interval] for the
        task item AS READ, or [] when it is in no sprint. The Delete is
        unconditional, so a pointer lost to drift (L7) never wedges a move."""
        old = read.get("sprint_key")
        if not old:
            return []
        pubid = read["public_id"]
        joined = _dt(read.get("sprint_entered_at")) or now
        iv = SM.interval(
            entity_type=SM.ENTITY_TASK, entity_pubid=pubid, entity_key=read.get("key"),
            sprint_key=old, sprint_pubid=read.get("sprint_pubid"), joined_at=joined,
            left_at=now, left_reason=reason, to_sprint_key=to_key,
            entity_version=int(_pyify(read["version"])), actor=SC.current_actor())
        hist = self._sprint_hist_item(slug, pid, iv)
        return [
            {"Delete": {"TableName": self.table_name,
                        "Key": {"PK": _ser.serialize(K.pk(slug)),
                                "SK": _ser.serialize(
                                    K.sprint_item_sk(old, SM.ENTITY_TASK, pubid))}}},
            {"Put": {"TableName": self.table_name, "Item": _serialize_for_txn(hist),
                     "ConditionExpression": "attribute_not_exists(PK)"}},
        ]

    @staticmethod
    def _sprint_hist_item(slug: str, pid: str, iv: dict) -> dict:
        """One closed interval (``sprint_membership.interval``) as a SPHIST# item."""
        et, pubid = iv["entity_type"], iv["entity_pubid"]
        return _strip_none({
            "PK": K.pk(slug),
            "SK": K.sprint_hist_sk(et, pubid, iv["joined_at"], uuid.uuid4().hex),
            "type": "sprint_hist", "project_public_id": pid,
            **{k: v for k, v in iv.items() if k not in ("joined_at", "left_at")},
            "joined_at": K.interval_ts(iv["joined_at"]),
            "left_at": K.interval_ts(iv["left_at"]),
            "GSI1PK": K.gsi1_sprint_hist_pk(slug, iv["sprint_key"]),
            "GSI1SK": K.gsi1_sprint_hist_sk(iv["left_at"], et, pubid)})

    def _sprint_move_plan(self, slug: str, pid: str, read: dict, target, now: datetime,
                          reason: str | None = None) -> list:
        """Apply a move of the task item ``read`` (as read; mutated in place) to
        sprint item ``target`` (``None`` = no sprint) and return the txn actions:
        the join ConditionCheck FIRST (when joining), then the pointer Put, the old
        pointer Delete and the history Put. Same sprint -> no-op, never refused."""
        old = read.get("sprint_key")
        new = target["key"] if target is not None else None
        if old == new:
            return []
        now = SM.move_time(now, _dt(read.get("sprint_entered_at")) if old else None)
        if target is not None:
            SM.require_joinable(target["key"], target.get("state"), target.get("kind"))
            SM.require_trackable_task(read["public_id"])
        actions = (self._sprint_join_actions(slug, pid, target, read["public_id"], now)
                   if target is not None else [])
        if old:
            SM.require_trackable_task(read["public_id"])
        actions += self._sprint_leave_actions(slug, pid, read, new,
                                              reason or SM.left_reason_for(new), now)
        if target is not None:
            read["sprint_key"], read["sprint_pubid"] = new, target.get("public_id")
            read["sprint_entered_at"] = now.isoformat()
        else:
            for a in ("sprint_key", "sprint_pubid", "sprint_entered_at"):
                read.pop(a, None)
        return actions

    def _failed_sprint_check(self, exc, start: int, sprint_actions) -> str | None:
        """The key of the first sprint whose join ConditionCheck failed, among
        ``sprint_actions`` placed from index ``start`` of a cancelled txn."""
        codes = self._txn_codes(exc)
        if codes[:1] == [_CCF]:  # the entity's own guard lost: it decides
            return None
        for i, a in enumerate(sprint_actions):
            if "ConditionCheck" in a and len(codes) > start + i and codes[start + i] == _CCF:
                sk = _deser.deserialize(a["ConditionCheck"]["Key"]["SK"])
                return sk.split("#", 1)[1]
        return None

    def _sprint_check_failed(self, exc, index: int, target) -> bool:
        """True when the join ConditionCheck at ``index`` failed AND the
        entity's own guard at index 0 did not. A lost version / pin /
        existence guard wins (as in ``_override_lost``): the caller re-reads,
        and the re-read decides 412 vs ``sprint_not_open``, as Postgres orders
        them (reliability P1)."""
        codes = self._txn_codes(exc)
        if codes[:1] == [_CCF]:
            return False
        return target is not None and len(codes) > index and codes[index] == _CCF

    def list_sprint_memberships(self, slug: str, entity_type: str,
                                entity_pubid: str) -> list[SprintMembershipDTO]:
        pid = self._milestone_meta_pid(slug)
        if entity_type not in SM.ENTITY_TYPES or not MS.public_id_ok(entity_pubid):
            return []
        rows = self._query(
            KeyConditionExpression=Key("PK").eq(K.pk(slug))
            & Key("SK").begins_with(K.sprint_hist_prefix(entity_type, entity_pubid)),
            ConsistentRead=True)
        return SM.sort_history([
            self._hist_dto(it) for it in rows
            if it.get("type") == "sprint_hist" and it.get("project_public_id") == pid])

    @staticmethod
    def _hist_dto(it) -> SprintMembershipDTO:
        return SprintMembershipDTO(
            entity_type=it["entity_type"], entity_pubid=it["entity_pubid"],
            entity_key=it.get("entity_key"), sprint_key=it["sprint_key"],
            sprint_pubid=it.get("sprint_pubid"), joined_at=_dt(it["joined_at"]),
            left_at=_dt(it["left_at"]), left_reason=it["left_reason"],
            to_sprint_key=it.get("to_sprint_key"), actor_sub=it.get("actor_sub"),
            actor_label=it.get("actor_label"),
            entity_version=(int(_pyify(it["entity_version"]))
                            if it.get("entity_version") is not None else None))

    # ----- sprint history reads (SPRINT-7) ------------------------------ #
    def sprint_history(self, slug: str, entity_type: str, entity_pubid: str, *,
                       entity_key: str | None = None) -> list[SprintMembershipDTO]:
        """Closed intervals (strong base-table Query) plus the OPEN one(s) from
        the current membership, re-read around the closed read so the result
        describes one moment (``sprint_membership.consistent_history``). An
        epic is read by ``entity_key`` (GetItem) and its pointers by a strong
        BatchGetItem."""
        pid = self._milestone_meta_pid(slug)
        if entity_type not in SM.ENTITY_TYPES or not MS.public_id_ok(entity_pubid):
            return []

        def read_open():
            if entity_type == SM.ENTITY_TASK:
                t = self._get(K.pk(slug), K.task_sk(entity_pubid), consistent=True)
                if not (t and t.get("sprint_key")):
                    return []
                return [SM.open_row(
                    entity_type=entity_type, entity_pubid=entity_pubid,
                    entity_key=t.get("key"), sprint_key=t["sprint_key"],
                    sprint_pubid=t.get("sprint_pubid"),
                    # Drift only (every writer sets both): never a None that
                    # would 500 the sort.
                    joined_at=_dt(t.get("sprint_entered_at")) or _dt(t.get("created_at")))]
            if not entity_key:
                return []
            e = self._get(K.pk(slug), K.epic_sk(entity_key), consistent=True)
            if not (e and e.get("type") == "epic" and e.get("public_id") == entity_pubid):
                return []
            keys = sorted(e.get(EPIC_SPRINTS_ATTR) or ())
            if not keys:
                return []
            pubs = {it["key"]: it.get("public_id") for it in self._sprint_items(slug, pid)}
            ptrs = {p["SK"]: p for p in self._batch_get_consistent(
                [{"PK": K.pk(slug), "SK": K.sprint_item_sk(k, SM.ENTITY_EPIC, entity_pubid)}
                 for k in keys])}
            out = []
            for k in keys:
                ptr = ptrs.get(K.sprint_item_sk(k, SM.ENTITY_EPIC, entity_pubid))
                if ptr is None:
                    _log.warning("sprint pointer drift: project=%s epic=%s sprint=%s",
                                 slug, entity_pubid, k)
                out.append(SM.open_row(
                    entity_type=entity_type, entity_pubid=entity_pubid,
                    entity_key=e.get("key"), sprint_key=k, sprint_pubid=pubs.get(k),
                    joined_at=self._epic_joined_at(ptr, e)))
            return out

        return SM.consistent_history(
            read_open, lambda: self.list_sprint_memberships(slug, entity_type, entity_pubid))

    @staticmethod
    def _epic_joined_at(pointer, epic):
        """An epic membership's ``joined_at``: the pointer's; under drift (L7, a
        lost pointer) the epic's ``created_at``, the SAME fallback on read and
        on the closing write (reliability P3)."""
        return _dt((pointer or {}).get("joined_at")) or _dt(epic.get("created_at")) or _now()

    _CONSISTENT_BATCH_ATTEMPTS = 6

    def _batch_get_consistent(self, keys: list) -> list:
        """ConsistentRead BatchGetItem, 100 keys per call; unprocessed keys are
        retried (bounded, jittered), then a retry-safe 503."""
        found = []
        for i in range(0, len(keys), 100):
            pending = keys[i:i + 100]
            for attempt in range(self._CONSISTENT_BATCH_ATTEMPTS):
                if attempt:
                    time.sleep(random.uniform(0, min(1.0, 0.05 * 2 ** attempt)))
                try:
                    resp = self._resource.batch_get_item(RequestItems={
                        self.table_name: {"Keys": pending, "ConsistentRead": True}})
                except (ClientError, BotoCoreError) as exc:
                    raise BackendUnavailable(str(exc)) from exc
                found.extend(resp.get("Responses", {}).get(self.table_name, []))
                pending = (resp.get("UnprocessedKeys", {})
                           .get(self.table_name, {}).get("Keys", []))
                if not pending:
                    break
            else:
                raise BackendUnavailable("Reads were throttled; retry.")
        return found

    def list_sprint_past_members(self, slug: str, sprint_ident: str, *,
                                 entity_type: str | None = None, start=None, end=None,
                                 limit: int = 200, offset: int = 0) -> ListPage:
        """GSI1 ``P#<slug>#SPHIST#<sprint>`` with the ``left_at`` range in the
        KEY condition (GSI1SK leads with ``interval_ts(left_at)``), then the
        shared total order and the page. Eventually consistent (a history
        view, never an input to a guarantee; ``keys.py``)."""
        pid = self._milestone_meta_pid(slug)
        sprint = self._sprint_item(slug, pid, sprint_ident)
        cond = Key("GSI1PK").eq(K.gsi1_sprint_hist_pk(slug, sprint["key"]))
        lo = K.interval_ts(start) if start is not None else "0"  # below every year
        hi = (K.interval_ts(end) + "#~") if end is not None else "~"
        if start is not None or end is not None:
            cond = cond & Key("GSI1SK").between(lo, hi)
        rows = self._query(IndexName=K.GSI1, KeyConditionExpression=cond)
        out = [self._hist_dto(it) for it in rows
               if it.get("type") == "sprint_hist" and it.get("project_public_id") == pid
               and (entity_type is None or it.get("entity_type") == entity_type)]
        out = SM.sort_past_members([r for r in out if SM.in_left_range(r, start, end)])
        return ListPage(items=out[offset:offset + limit], total=len(out))

    def lookup_task_create_replay(self, slug: str, idempotency_key: str,
                                  idempotency_principal: str | None = None):
        """The stored task-create replay for this key, or ``None`` (6183a460).
        STRONG read."""
        stored = self._lookup_idem(
            slug, K.task_create_idem_endpoint(idempotency_principal),
            idempotency_key, consistent=True)
        if stored is None:
            return None
        return IdempotentOutcome(replay_body=stored["response_json"],
                                 replay_status=int(stored["status_code"]))

    def create_task(self, slug: str, data: dict, *,
                    client_change_allowed: bool = True) -> TaskDTO:
        return self.create_task_idempotent(
            slug, data, client_change_allowed=client_change_allowed).result

    def create_task_idempotent(self, slug: str, data: dict, *,
                               client_change_allowed: bool = True,
                               idempotency_key: str | None = None,
                               idempotency_principal: str | None = None,
                               serialize=None) -> IdempotentOutcome:
        # 1eb7386d: STRONG, so the effective client below can be resolved from
        # what this create read, with no read after the commit.
        meta = self._project_item(slug, consistent=True)
        # 6183a460: a re-send replays BEFORE the epic/key/client/sprint checks
        # (else it would answer 409 "Task key already exists"); STRONG read.
        keyed = bool(idempotency_key) and serialize is not None
        endpoint = K.task_create_idem_endpoint(idempotency_principal)
        if keyed:
            stored = self._lookup_idem(slug, endpoint, idempotency_key,
                                       consistent=True)
            if stored is not None:
                return IdempotentOutcome(replay_body=stored["response_json"],
                                         replay_status=int(stored["status_code"]))
        data = dict(data)
        # d0aacd6f: de-duplicated and SORTED, the order Postgres reads back.
        tags = sorted(dict.fromkeys(data.pop("tags", []) or []))
        epic_key = data.pop("epic_key", None)
        epic_item = None
        if epic_key:
            # STRONG read (reliability, 6f8752fc): the billing gate below skips
            # its snapshot when this item shows no override, which is safe only
            # on a read that sees every committed epic PATCH. An eventually
            # consistent read could miss an override a billing holder just set
            # and let a caller without billing place a task under it.
            epic_item = self._get(K.pk(slug), K.epic_sk(epic_key), consistent=True)
            if epic_item is None:
                raise NotFound(f"Epic '{epic_key}' not found.")
        key = data.get("key")
        if key:
            existing = self._query(
                IndexName=K.GSI3,
                KeyConditionExpression=Key("GSI3PK").eq(K.gsi3_key_pk(slug, key)),
            )
            if existing:
                if keyed:
                    # A same-key create committed after the early lookup (its
                    # record commits in the same transaction as its task).
                    stored = self._lookup_idem(slug, endpoint, idempotency_key,
                                               consistent=True)
                    if stored is not None:
                        return IdempotentOutcome(
                            replay_body=stored["response_json"],
                            replay_status=int(stored["status_code"]))
                raise Conflict(f"Task key '{key}' already exists.")
        pubid = _uuid()
        now_dt = _now()
        now = now_dt.isoformat()
        item = {
            "PK": K.pk(slug), "SK": K.task_sk(pubid), "type": "task",
            "project_slug": slug, "public_id": pubid, "key": key,
            "epic_key": epic_key, "title": data["title"],
            "description": data.get("description"),
            "status": data.get("status", "todo"),
            "priority": data.get("priority"),
            "component": data.get("component"), "proof_cmd": data.get("proof_cmd"),
            "status_note": None, "section": data.get("section", "backlog"),
            "owner": None, "lease_expires_at": None,
            "jira_issue_key": None, "jira_sync_error": None,
            "position": data.get("position", 1000.0), "version": 1,
            "tags": tags, "created_by": data.get("created_by"),
            "created_at": now, "updated_at": now, "completed_at": None,
            CL.CHANGED_ATTR: now,  # PORTAL-2: client marker, set at create
        }
        # STATUSLOG-2: a new task opens its status clock; creation closes no
        # interval.
        item.update(self._clock_attrs(SC.opened(item["status"], now_dt)))
        # CLIENT-4: after the project, epic and key checks (their 404/409 win).
        cid = CL.parse_override_client_id(data.get("client_id"))
        checks = []
        if not client_change_allowed:
            # 6f8752fc (human decision 2026-11-20): ANY explicit override needs
            # billing, even one equal to what the task would inherit; so does a
            # placement whose effective client (epic ?? project) is not the
            # project's own, which closes delete + re-create under another
            # client's epic. A plain inherit-the-project create needs write.
            if cid:
                raise CL.change_refused()
            # An epic with no override inherits the project's client by
            # definition: no snapshot (reliability P3-2; ``epic_item`` above is a
            # strong read, as Postgres's). Otherwise META and the epic from ONE
            # snapshot (Postgres: one statement).
            if epic_item is not None and epic_item.get(CL.CLIENT_ATTR):
                snap = self._snapshot([(K.pk(slug), K.project_sk()),
                                       (K.pk(slug), K.epic_sk(epic_key))])
                if snap[0] is None:
                    raise NotFound(f"Project '{slug}' not found.")
                if (snap[1] or {}).get("type") != "epic":  # deleted since the 404
                    raise NotFound(f"Epic '{epic_key}' not found.")
                proj = snap[0].get(CL.CLIENT_ATTR)
                if CL.effective_client_id(
                        None, snap[1].get(CL.CLIENT_ATTR), proj) != proj:
                    raise CL.change_refused()
        if cid:
            item[CL.CLIENT_ATTR] = cid
            meta = self._get(K.pk(slug), K.project_sk(), consistent=True)
            if meta is None:
                raise NotFound(f"Project '{slug}' not found.")
            checks = self._override_checks(slug, cid, meta["public_id"])
        # SPRINT-5: after the project/epic/key/client checks (their errors win);
        # the ConditionCheck rides in the create's transaction, so a concurrent
        # cancel/close cannot slip between the open check and the write.
        sprint_target, sprint_actions = None, []
        ref = SM.parse_ref(data.get("sprint"))
        if ref is not None:
            sprint_target = self._join_sprint_item(slug, meta["public_id"], ref)
            sprint_actions = self._sprint_move_plan(slug, meta["public_id"], item,
                                                    sprint_target, now_dt)
        self._apply_task_gsi(item)
        # a0611675: the task's epic marker, in the same transaction, LAST.
        marks = self._eptask_actions(item)
        # 1eb7386d: the task is committed, so nothing after the write may turn
        # that into an error: no read after the commit. The effective client
        # comes from what this create read strongly before the write (its own
        # override, the epic, META), as Postgres resolves it inside its
        # transaction. Built BEFORE the write (6183a460) so the replay record
        # rides in the same transaction.
        effective = CL.effective_client_id(
            cid or None, (epic_item or {}).get(CL.CLIENT_ATTR) or None,
            meta.get(CL.CLIENT_ATTR))
        dto = self._task_dto(item, effective=effective)
        # 6183a460: the replay record, LAST (index fixed), same transaction.
        idem_index = 2 + len(checks) + len(sprint_actions) + len(marks)
        idem_actions = (self._idem_put_actions(slug, endpoint, idempotency_key,
                                               serialize(dto), 201)
                        if keyed else [])
        # Write the task and its change entry all-or-nothing (UI-DELTA). The
        # attribute_not_exists(PK) guard still trips on a (near-impossible) pubid
        # collision; duplicate human keys are already rejected above before any
        # seq is allocated. A retry below (CLIENT-4: a transient conflict on the
        # client checks) allocates a fresh seq, leaving a harmless gap.
        for attempt in range(_UNGUARDED_ATTEMPTS):
            seq = self._next_change_seq(slug)
            change = self._change_item(slug, seq, "task", pubid, "upsert", 1,
                                       task_snapshot(self._task_dto(item)))
            try:
                self._transact([
                    (item, "attribute_not_exists(PK)", None, None),
                    (change, None, None, None),
                ], raw=[*checks, *sprint_actions, *marks, *idem_actions])
                break
            except Conflict as exc:
                if keyed:
                    # A same-key create committed first: replay it, never 503.
                    replay = self._idem_replay_after_cancel(
                        slug, endpoint, idempotency_key, exc, index=idem_index)
                    if replay is not None:
                        return replay
                    reasons = getattr(exc, "cancellation_reasons", None) or []
                    if reasons and (reasons[0] or {}).get("Code") == _CCF:
                        # Defensive backstop (botocore normally sends a
                        # ClientRequestToken, so an SDK resend is idempotent):
                        # if our own committed transaction were re-sent, the
                        # pubid exists and its record is there to replay.
                        stored = self._lookup_idem(slug, endpoint,
                                                   idempotency_key, consistent=True)
                        if stored is not None:
                            return IdempotentOutcome(
                                replay_body=stored["response_json"],
                                replay_status=int(stored["status_code"]))
                # Classified in the same order as a PATCH: the client override
                # first, then the sprint (gate fix, reviewer P3).
                if checks and self._override_lost(exc, 2, 2):
                    raise CL.override_rejected() from None
                if self._sprint_check_failed(exc, 2 + len(checks), sprint_target):
                    raise SM.not_open(sprint_target["key"]) from None
                if not checks and not sprint_actions and not keyed:
                    raise
                codes = [(r or {}).get("Code") for r in
                         (getattr(exc, "cancellation_reasons", None) or [])]
                # A TransactionConflict on the attachment (a concurrent override
                # or detach mark) or on the sprint item (SPRINT-5: concurrent
                # joins all ConditionCheck one SPRINT# item; data-reviewer P1)
                # is transient: back off and retry, bounded, then 503.
                if codes and codes[0] == _CCF:
                    raise
                if not any(c == _TXN_CONFLICT or "Throttl" in (c or "")
                           or c == "ProvisionedThroughputExceeded" for c in codes):
                    raise BackendUnavailable(
                        f"Task create was rejected: {codes}") from exc
                if attempt + 1 >= _UNGUARDED_ATTEMPTS:
                    raise BackendUnavailable(
                        "Task create kept conflicting on its client or sprint; "
                        "retry.") from exc
                _txn_backoff(attempt)
        return IdempotentOutcome(result=dto)

    def get_task(self, slug: str, ident: str, *, client_scope: str | None = None,
                 consistent: bool = False) -> TaskDTO:
        meta = self._project_item(slug)
        if client_scope is None:
            return self._dto_for(slug, self._get_task_base(slug, ident, consistent=consistent),
                                 consistent=consistent)
        # ACCESS-6: decide scope BEFORE hydrating notes/commits, so an
        # out-of-scope 404 does no more work than a missing one. PORTAL-2: the
        # task is read strongly and scope + since come from one read set.
        base, effective, since = self._client_task(slug, ident, client_scope,
                                                   read="get_task")
        _, commits, notes = self._load_task_full(slug, base["public_id"],
                                                 consistent=True)
        dto = self._scope_rows(
            slug, [self._task_dto(base, commits, notes, effective=effective)],
            client_scope, meta)[0]
        # ACCESS-7: the detail's notes hydration is confined like the notes read,
        # PORTAL-2: clipped at the hand-over, and the timestamps clamped.
        return dataclasses.replace(
            CL.clamp_task_times(dto, since),
            notes=CL.clip_notes(dto.notes, since, client_scope))

    def update_task(self, slug: str, ident: str, patch: dict,
                    expected_version: str | None, *, agent: str | None = None,
                    require_owner: bool = False,
                    client_change_allowed: bool = True,
                    sprint_reason: str | None = None) -> TaskDTO:
        meta = self._project_item(slug)
        # SPRINT-5: resolve the target sprint first (404 before 412, as on
        # Postgres, which locks it before the task); whether it may be joined
        # is decided inside the attempt and pinned by a ConditionCheck.
        patch = dict(patch)
        move_sprint = "sprint" in patch
        sprint_target = None
        if move_sprint:
            ref = SM.parse_ref(patch.pop("sprint"))
            if ref is not None:
                sprint_target = self._join_sprint_item(slug, meta["public_id"], ref)
        # BOARDS-PRE-8: without If-Match a lost version guard is re-read and
        # retried (Postgres serialises on the row lock instead of 412ing).
        # 39d1ef7d: a retry re-reads by the public_id the first read resolved,
        # never the key again (a key freed and reused inside the backoff window
        # must not redirect the write), as delete_task does.
        ref = [ident]

        def _attempt():
            base = self._get_task_base(slug, ref[0], consistent=True)
            ref[0] = base["public_id"]
            cur_v = int(_pyify(base["version"]))
            pins = _owner_guard(base, agent, require_owner)
            _check_version(cur_v, expected_version)
            _check_owner(base, agent, require_owner)
            now = _now()
            # STATUSLOG-2: from the item AS READ (old status, old epic).
            upd = (self._status_change(slug, base, patch["status"], source="patch",
                                       now=now)
                   if "status" in patch else None)
            # TIME-5: from the item AS READ, before it is changed below.
            timers = (self._timer_status_actions(slug, meta, base, patch["status"],
                                                 T.now())
                      if "status" in patch else [])
            data = dict(patch)
            read_ek, read_own = base.get("epic_key"), base.get(CL.CLIENT_ATTR)
            if "epic_key" in data:
                ek = data.pop("epic_key")
                if ek:
                    self._epic_item(slug, ek)
                base["epic_key"] = ek
            if (not client_change_allowed and "client_id" in data
                    and (CL.parse_override_client_id(data["client_id"]) is not None
                         or read_own)):
                # 6f8752fc: setting ANY explicit override needs billing, even
                # one equal to the inherited client or to the stored override.
                # Parsed first: a malformed id is the 422, as on Postgres.
                # 90788b5e (2026-11-21): so does CLEARING one (null over a stored
                # override); null with no override is a no-op and passes.
                # ``read_own`` is from the item the version-guarded Put pins.
                raise CL.change_refused()
            if not client_change_allowed and ("client_id" in data or "epic_key" in patch):
                # cb325a28: task ?? epic ?? project before vs after. The task as
                # read is pinned by the version-guarded Put; META and the epics
                # come from ONE snapshot.
                new_own = (CL.parse_override_client_id(data["client_id"])
                           if "client_id" in data else read_own)
                new_ek = base.get("epic_key")
                eks = [k for k in dict.fromkeys((read_ek, new_ek)) if k]
                snap = self._snapshot([(K.pk(slug), K.project_sk())]
                                      + [(K.pk(slug), K.epic_sk(k)) for k in eks])
                if snap[0] is None:
                    raise NotFound(f"Project '{slug}' not found.")
                proj = snap[0].get(CL.CLIENT_ATTR)
                eps = {k: (e or {}).get(CL.CLIENT_ATTR) if (e or {}).get("type") == "epic"
                       else None for k, e in zip(eks, snap[1:])}
                if (CL.effective_client_id(read_own, eps.get(read_ek), proj)
                        != CL.effective_client_id(new_own, eps.get(new_ek), proj)):
                    raise CL.change_refused()
                snap_meta = snap[0]
            else:
                snap_meta = None
            # CLIENT-4: after the 412 and owner checks; the version bump below
            # covers a client_id change. The item is re-put WHOLE, so None must
            # drop the attribute (the put strips None) and a value must carry
            # the override checks.
            checks = []
            if "client_id" in data:
                cid = CL.parse_override_client_id(data.pop("client_id"))
                if cid:
                    base[CL.CLIENT_ATTR] = cid
                    fresh_meta = snap_meta or self._get(K.pk(slug), K.project_sk(),
                                                        consistent=True)
                    if fresh_meta is None:
                        raise NotFound(f"Project '{slug}' not found.")
                    checks = self._override_checks(slug, cid, fresh_meta["public_id"])
                    meta_key = {"PK": _ser.serialize(K.pk(slug)),
                                "SK": _ser.serialize(K.project_sk())}
                    if any((a.get("ConditionCheck") or {}).get("Key") == meta_key
                           for a in timers):
                        # One item once per transaction (reliability P3-2): a TIME
                        # stale-sentinel check already names this META. Dropping
                        # ours is safe HERE: the version-conditioned task Put
                        # already pins this project incarnation (a deleted and
                        # re-created project has no such task item).
                        checks = checks[1:]
                else:
                    base.pop(CL.CLIENT_ATTR, None)
            if "tags" in data:
                # d0aacd6f: REPLACE the tag set, de-duplicated and SORTED as on
                # Postgres. Tags live only on this item (``tag`` filters it in
                # memory; no GSI or index item carries them), so the
                # version-guarded Put below is the whole write.
                data["tags"] = sorted(dict.fromkeys(data["tags"] or []))
            for k, v in data.items():
                base[k] = v
            # SPRINT-5: from the item AS READ (its version is cur_v), before
            # the bump below.
            # SPRINT-13: the backfill passes ``sprint_reason`` (``backfill``).
            sprint_actions = (self._sprint_move_plan(slug, meta["public_id"], base,
                                                     sprint_target, now, sprint_reason)
                              if move_sprint else [])
            base["version"] = cur_v + 1
            base["updated_at"] = now.isoformat()
            # PORTAL-2: the marker moves in this same version-guarded Put when
            # the task's client_id or epic_key value changes.
            if ((base.get("epic_key") or None) != (read_ek or None)
                    or (base.get(CL.CLIENT_ATTR) or None) != (read_own or None)):
                base[CL.CHANGED_ATTR] = now.isoformat()
            extra = self._apply_clock(slug, meta, base, upd)
            self._apply_task_gsi(base)
            self._put_task_versioned_with_change(slug, base, cur_v, pins=pins,
                                                 extra=extra, timers=timers,
                                                 client_checks=checks,
                                                 sprint_actions=sprint_actions,
                                                 sprint_target=sprint_target)
            return self._written_dto(slug, base)
        return self._retry_unguarded(expected_version, _attempt, "task PATCH", slug, ident)

    def delete_task(self, slug: str, ident: str) -> None:
        meta = self._project_item(slug)
        # STATUSLOG-7: the Delete is conditioned on the version just read
        # (strong read), which also requires the item to still exist. A delete
        # that lost to a concurrent write re-reads and retries (bounded, as
        # BOARDS-PRE-8 does for the other no-If-Match mutations); one that lost
        # to a concurrent DELETE re-reads, finds nothing and 404s — as on
        # Postgres, where the second delete waits on the row lock and then finds
        # no row. Before this, two racing deletes both returned 204 and both
        # wrote a tombstone, and a delete could remove a task whose newer
        # version it never saw.
        target = ident
        for attempt in range(_UNGUARDED_ATTEMPTS):
            # After the first resolve, retries read by the resolved public_id,
            # never the key again: a key freed by this task and reused by a new
            # one inside the backoff window must not redirect the delete.
            base = self._get_task_base(slug, target, consistent=True)  # 404 if gone
            pubid = base["public_id"]
            target = pubid
            cur_v = int(_pyify(base["version"]))
            # Atomically remove the base task item AND write the delete
            # tombstone (UI-DELTA) so a delta client can never miss the
            # eviction. The task's child items (commits/notes/relations) are
            # cleaned up best-effort after — once the base row is gone they
            # never surface as a task.
            seq = self._next_change_seq(slug)
            change = self._change_item(slug, seq, "task", pubid, "delete")
            # STATUSLOG-2: close the open interval (no to_status) in the same
            # transaction, at the version the Delete is conditioned on (a
            # delete does not bump it).
            upd = self._status_change(slug, base, None, source="delete", now=_now())
            interval = ([self._interval_put(slug, meta.get("public_id"), upd.interval)]
                        if upd is not None and upd.interval is not None else [])
            # TIME-3: stop every running timer on the task and delete its
            # TRUN# in the SAME transaction, conditioned on the rv read here;
            # a start that lands first cancels this and the loop re-reads.
            timers = self._timer_stop_actions(slug, meta, pubid, T.now(),
                                              delete_index=True)
            # faffc225: what the task was attributed to, in the SAME
            # transaction, from the version-pinned read (models.DeletedTask).
            # A legacy non-uuid public id (pre-STATUSLOG-5 data) can carry no
            # time entry or interval (both key on a uuid), so it needs none --
            # and task_gone_sk would refuse it.
            gone = []
            if SC.is_trackable(pubid):
                rec = {"PK": K.pk(slug), "SK": K.task_gone_sk(pubid),
                       "type": "task_gone", "project_public_id": meta.get("public_id"),
                       "task_pubid": pubid, "deleted_at": _now_iso()}
                if base.get("epic_key"):
                    rec["epic_key"] = base["epic_key"]
                if base.get(CL.CLIENT_ATTR):
                    rec[GONE_CLIENT_ATTR] = str(base[CL.CLIENT_ATTR])
                gone = [{"Put": {"TableName": self.table_name,
                                 "Item": _serialize_for_txn(rec)}}]
            # SPRINT-5 (L6): the membership pointer lives OUTSIDE the TASK#
            # collection, so it is deleted explicitly here, with the open
            # interval closed as ``deleted``, in the SAME transaction.
            sprint = (self._sprint_leave_actions(slug, meta.get("public_id"), base, None,
                                                 SM.DELETED, _now())
                      if base.get("sprint_key") and SC.is_trackable(pubid) else [])
            try:
                self._transact_raw([
                    {"Delete": {
                        "TableName": self.table_name,
                        "Key": {"PK": _ser.serialize(K.pk(slug)),
                                "SK": _ser.serialize(K.task_sk(pubid))},
                        "ConditionExpression": "#v = :expected",
                        "ExpressionAttributeNames": {"#v": "version"},
                        "ExpressionAttributeValues": {
                            ":expected": _ser.serialize(_ddbify(cur_v))},
                    }},
                    {"Put": {"TableName": self.table_name,
                             "Item": _serialize_for_txn(change)}},
                    *gone,
                    *interval,
                    *timers,
                    *sprint,
                    # a0611675: its epic marker(s), unconditional, LAST.
                    *self._eptask_delete_actions(base),
                ])
                break
            except Conflict as exc:
                reasons = getattr(exc, "cancellation_reasons", None) or []
                codes = [(r or {}).get("Code") for r in reasons]
                retryable = (not reasons or any(
                    c in (_CCF, _TXN_CONFLICT) or "Throttl" in (c or "")
                    or c == "ProvisionedThroughputExceeded" for c in codes))
                if not retryable:
                    raise BackendUnavailable(
                        f"Task delete was rejected: {codes}") from exc
                if attempt + 1 < _UNGUARDED_ATTEMPTS:
                    _txn_backoff(attempt)
        else:
            # Log the server-resolved id, never the caller's path value.
            _log.warning("task delete out of attempts: project=%s task=%s attempts=%d",
                         slug, pubid, _UNGUARDED_ATTEMPTS)
            raise BackendUnavailable(
                f"Task delete did not commit after {_UNGUARDED_ATTEMPTS} attempts "
                "(concurrent updates); retry.")
        # ConsistentRead=True removes REPLICATION LAG from this read: a child
        # (e.g. a relation) that committed BEFORE this Query but had not yet
        # propagated to the replica would otherwise be missed and orphaned
        # with no error. It does NOT close the write-after-query race:
        # add_relation reads both endpoints and then commits its
        # TransactWriteItems with no condition that they still exist -- true
        # for `src` always, and for `dst` on every kind but `supersedes`
        # (that branch Puts `dst` under `#v = :expected`, which does fail
        # against a deleted item). So an add_relation that commits AFTER this
        # Query still orphans its pair --
        # no read-consistency setting can prevent that. Closing that needs an
        # existence ConditionCheck in add_relation's transaction, which is a
        # separate follow-up task.
        rows = self._query(
            KeyConditionExpression=Key("PK").eq(K.pk(slug))
            & Key("SK").begins_with(K.task_prefix(pubid)),
            ConsistentRead=True,
        )
        # Relations are filed as a PAIR (keys.py: relation_sk / relation_in_sk):
        # a forward edge under the source task's prefix and a mirror under the
        # destination task's prefix. The sweep above only ever covers rows
        # filed under THIS (deleted) task's own prefix, so the counterpart
        # filed under the NEIGHBOUR survives unless we also delete it -- by
        # its COMPUTED key (every swept relation row already carries src/dst/
        # kind, see add_relation), not by a second prefix sweep. Dedup by
        # (PK, SK) first: BatchWriteItem rejects two operations on the same
        # key in one request, and this is defence-in-depth against imported/
        # backfilled data reaching this sweep -- nothing here should depend on
        # src != dst staying enforced upstream (it currently is: 422 at
        # app/blueprints/tasks.py:373-378 and a CheckConstraint on Postgres,
        # app/models.py:332).
        to_delete = {(r["PK"], r["SK"]) for r in rows}
        for r in rows:
            # K.task_prefix(pubid) has no trailing delimiter, so a non-UUID
            # public_id can make the sweep above match rows filed
            # under a DIFFERENT task that merely shares this prefix. Only
            # compute a counterpart for rows that actually name THIS task, so
            # we never delete an edge under a task the caller never asked to
            # delete. Since STATUSLOG-5 the JSON import canonicalises public_id
            # (app/specmd.py validate_doc_task), so this guard only protects
            # data written before that.
            if r.get("src") != pubid and r.get("dst") != pubid:
                continue
            rtype = r.get("type")
            src, dst, kind = r.get("src"), r.get("dst"), r.get("kind")
            if not (src and dst and kind):
                # A relation row missing any of these would otherwise KeyError
                # -- an unhandled 500 -- AFTER the base item and tombstone are
                # already committed, and delete_task is not re-runnable (a
                # retry 404s). Skip the malformed row instead of crashing.
                continue
            if rtype == "relation":
                to_delete.add((K.pk(slug), K.relation_in_sk(dst, kind, src)))
            elif rtype == "relation_in":
                to_delete.add((K.pk(slug), K.relation_sk(src, kind, dst)))
        with self.table.batch_writer() as bw:
            for pk, sk in to_delete:
                bw.delete_item(Key={"PK": pk, "SK": sk})
        # A `supersedes` forward edge filed under the deleted task also left a
        # `superseded_by` pointer on the NEIGHBOUR's own base item (add_relation,
        # dst["superseded_by"] = src pubid) -- that item lives entirely under
        # the neighbour's own prefix, so no sweep of any width would ever reach
        # it; clear it explicitly, mirroring Postgres's `ondelete=SET NULL`.
        for r in rows:
            if (r.get("type") == "relation" and r.get("kind") == "supersedes"
                    and r.get("src") == pubid):
                dst = r.get("dst")
                # Same care as the counterpart loop above: a relation row
                # missing `dst` would otherwise KeyError -- an unhandled 500
                # -- after the base item and tombstone are already committed.
                if dst:
                    self._clear_stranded_superseded_by(slug, dst, pubid)

    def _clear_stranded_superseded_by(self, slug: str, dst_pubid: str,
                                      expected_by: str) -> None:
        """REMOVE a neighbour's ``superseded_by`` pointer once the task it
        names has been deleted (the DynamoDB twin of Postgres's
        ``ondelete=SET NULL`` FK, app/models.py:254-256). Deliberately leaves
        ``status`` alone -- it stays ``superseded``; only an explicit status
        transition (POST .../status) resurrects the task, matching Postgres
        exactly and honouring the resurrection guard in
        app/storage/base.py:164-176. No version bump, no change entry:
        ``superseded_by`` is not part of ``TaskDTO``/``task_snapshot`` on
        either backend, so Postgres's SET NULL likewise bumps no version and
        logs no change.

        Conditional on the pointer still naming THIS deleted task, so a
        neighbour that has since been re-superseded by someone else is left
        alone. A failed condition means "already cleared or re-pointed" -- a
        no-op, not an error (mirrors the release/steal handling elsewhere in
        this file)."""
        try:
            self.table.update_item(
                Key={"PK": K.pk(slug), "SK": K.task_sk(dst_pubid)},
                UpdateExpression="REMOVE #sb",
                ConditionExpression="#sb = :by",
                ExpressionAttributeNames={"#sb": "superseded_by"},
                ExpressionAttributeValues=_ddbify({":by": expected_by}),
            )
        except ClientError as exc:
            if not _is_conditional(exc):
                raise BackendUnavailable(str(exc)) from exc  # pragma: no cover
        except BotoCoreError as exc:  # pragma: no cover - infra
            raise BackendUnavailable(str(exc)) from exc

    def _retry_unguarded(self, expected_version, attempt, what, slug, ident):
        """BOARDS-PRE-8: run one read-modify-write ``attempt`` of a task mutation.

        With ``If-Match`` the caller asked for the version check: a lost guard
        is re-read, and the If-Match check on the re-read 412s if the version
        moved; if only an attribute other writers change without a version bump
        moved (39d1ef7d: a lease renewal, a Jira write-back) or the cancellation
        was transient (c5fb5e4b: TransactionConflict, throttling) it retries,
        because the caller's precondition still holds. WITHOUT it the
        caller asked for an unconditional write, as on Postgres (where the row
        lock serialises racers and every one succeeds): a lost guard means only
        that someone else wrote first, so re-read and retry, jittered, up to
        ``_UNGUARDED_ATTEMPTS`` times. Each attempt re-reads and re-applies the
        caller's change, so no concurrent version-bumping update is lost and
        every success bumps ``version`` exactly once. Only a lost guard or a
        transient cancellation (TransactionConflict, throttling) is retried; any
        other cancellation (e.g. ValidationError, an item-size limit) cannot
        succeed on retry and is a 503 at once, with or without If-Match
        (e0d057e8): it is not a version conflict, so it must not be a 412, and
        the cancelled transaction wrote nothing. A 412 therefore means only
        that the caller's If-Match is stale (decided by the re-read). Out of
        attempts -> a 503, never a 412 the caller cannot have caused."""
        for i in range(_UNGUARDED_ATTEMPTS):
            try:
                return attempt()
            except _GuardLost as exc:
                reasons = getattr(exc.__cause__, "cancellation_reasons", None) or []
                codes = [(r or {}).get("Code") for r in reasons]
                retryable = (not reasons or any(
                    c in (_CCF, _TXN_CONFLICT) or "Throttl" in (c or "")
                    or c == "ProvisionedThroughputExceeded" for c in codes))
                # With If-Match, a retried attempt re-reads and its If-Match
                # check still 412s if the version moved (39d1ef7d: a lost pin
                # on an unversioned attribute, c5fb5e4b: a transient
                # cancellation, both retried because the caller's precondition
                # may still hold). e0d057e8: any other cancellation is not a
                # version conflict and cannot succeed on retry, so it is a
                # retry-safe 503 on BOTH branches, never a 412.
                if not retryable:
                    raise BackendUnavailable(
                        f"The {what} was rejected: {codes}") from exc
                if i + 1 < _UNGUARDED_ATTEMPTS:
                    _txn_backoff(i)
        _log.warning("%s out of attempts: project=%s task=%s attempts=%d",
                     what, slug, ident, _UNGUARDED_ATTEMPTS)
        raise BackendUnavailable(
            f"The {what} did not commit after {_UNGUARDED_ATTEMPTS} attempts "
            "(concurrent updates); retry.")

    def _put_task_versioned_with_change(self, slug: str, item: dict, expected: int,
                                        *, pins: dict, extra=(), timers=(),
                                        client_checks=(), sprint_actions=(),
                                        sprint_target=None):
        """Version-guarded task Put + its change entry in ONE TransactWriteItems
        (UI-DELTA), so the mutation and the change commit all-or-nothing. ``item``
        already carries the bumped version; a lost update (someone else bumped
        first) cancels the whole transaction -> ``_GuardLost``, and NO change is
        written.

        ``pins`` (from ``_unversioned_pins`` on the item AS READ, before the
        caller changed it) extends the guard to the attributes other writers
        change without a version bump (39d1ef7d), so a concurrent lease renewal
        or Jira write-back also cancels this Put instead of being overwritten.

        ``client_checks`` (CLIENT-4, ``_override_checks``) ride right after the
        Puts and BEFORE the timer actions; failing one is ``override_rejected()``
        at once (never retried as a lost guard).

        a0611675: the epic marker move (``_eptask_actions``) rides LAST, so it
        commits with the guarded Put or not at all; it carries no condition."""
        marks = self._eptask_actions(item)
        seq = self._next_change_seq(slug)
        change = self._change_item(
            slug, seq, "task", item["public_id"], "upsert",
            int(_pyify(item["version"])), task_snapshot(self._task_dto(item)))
        cond, names, values = _pinned_condition(expected, pins)
        try:
            self._transact([
                (item, cond, names, values),
                (change, None, None, None),
                # STATUSLOG-2: the status interval, if this write changes the
                # status; committed with the version-guarded Put or not at all.
                *extra,
            ],
                # TIME-5: the timer stop/start actions (``_timer_status_actions``),
                # LAST. A start that moved TRUN# cancels this; the caller's
                # retry loop re-reads (a lost condition is retried under If-Match
                # too, and the re-read's If-Match check decides any 412).
                # SPRINT-5: the sprint move (``_sprint_move_plan``), after all
                # of the above so their indexes are unchanged; its join
                # ConditionCheck is first, so a refused join is classified here.
                raw=[*client_checks, *timers, *sprint_actions, *marks])
        except Conflict as exc:
            if client_checks and self._override_lost(
                    exc, 2 + len(extra), len(client_checks)):
                raise CL.override_rejected() from None
            if sprint_actions and self._sprint_check_failed(
                    exc, 2 + len(extra) + len(client_checks) + len(timers), sprint_target):
                raise SM.not_open(sprint_target["key"]) from None
            raise _GuardLost("Version conflict: re-read and retry.") from exc

    # ----- tasks: atomic guarantees + lifecycle ------------------------ #
    def claim_next(self, slug: str, agent: str, *, epic=None, priority_max=None,
                   component=None, lease_ttl=None, idempotency_key=None,
                   serialize=None, sprint=None) -> IdempotentOutcome:
        meta = self._project_item(slug)
        if idempotency_key:
            # Strong read (reliability P3): a fast retry inside replication lag
            # would otherwise miss the record and redo work the transaction's
            # condition then has to reject.
            stored = self._lookup_idem(slug, "claim-next", idempotency_key,
                                       consistent=True)
            if stored is not None:
                return IdempotentOutcome(replay_body=stored["response_json"],
                                         replay_status=int(stored["status_code"]))
        if epic:
            self._epic_item(slug, epic)
        # SPRINT-11: the sprint filters to try, in order (Postgres
        # ``_claim_sprint_attempts``). A key 404s here, before any write.
        attempts = self._claim_sprint_attempts(slug, meta, sprint)
        ttl = _DEFAULT_LEASE_TTL if lease_ttl is None else lease_ttl
        expires = _now() + timedelta(seconds=ttl)

        # BOARDS-PRE-2: the idempotency record rides the claim's own
        # TransactWriteItems (see ``_try_claim_partition``), so a fault after the
        # claim commits can no longer leave a claimed task with no record — the
        # retry replays instead of claiming a SECOND task.
        idem = ((idempotency_key, serialize)
                if idempotency_key and serialize is not None else None)
        won = None
        try:
            for sprint_want in attempts:
                won = self._claim_candidate(slug, agent, expires, epic=epic,
                                            component=component,
                                            priority_max=priority_max, idem=idem,
                                            project_pubid=meta.get("public_id"),
                                            sprint_want=sprint_want)
                if won is not None:
                    break
        except _IdemReplay as replay:
            return replay.outcome
        if won is None:
            if idem is not None:
                # A same-key request may have committed while this one lost every
                # candidate to it: replay it rather than report a dry backlog.
                stored = self._lookup_idem(slug, "claim-next", idempotency_key,
                                           consistent=True)
                if stored is not None:
                    return IdempotentOutcome(
                        replay_body=stored["response_json"],
                        replay_status=int(stored["status_code"]))
            return IdempotentOutcome()
        # The ``claimed`` event is written INSIDE the claim's transaction and
        # carries ``task_pubid`` (STATUSLOG-2 / deep-dive L6), as on Postgres.
        _base, dto = won
        return IdempotentOutcome(result=dto)

    def claim_task(self, slug: str, ident: str, agent: str, *,
                   lease_ttl: int | None = None,
                   expected_version: str | None = None) -> TaskDTO:
        """9e44bf07: claim ONE named task, with claim-next's atomicity.

        The decision is a strong read classified by ``claim_refusal`` (the
        predicate claim-next uses); the GUARD is claim-next's own conditional
        write — ``_try_claim_partition`` with this one task as its only
        candidate, so the ``ConditionExpression`` is the one claim-next
        writes (``todo``: ``(attribute_not_exists(owner) OR owner = :agent)
        AND status = todo``; reclaim: ``status = in_progress AND
        lease_expires_at < :now``) plus the version pin. A racer that loses is
        re-read and classified again: ``task_held`` for the winner's claim,
        412 if it sent an If-Match the winner made stale."""
        meta = self._project_item(slug)
        base = self._get_task_base(slug, ident, consistent=True)     # 404
        pubid = base["public_id"]
        ttl = L.clamp_ttl(lease_ttl, default=_DEFAULT_LEASE_TTL,
                          maximum=_MAX_LEASE_TTL)
        # Bounded outer passes (data-reviewer P1 on 8b06cb2): the partition
        # (todo vs reclaim) is chosen from a read, and the task can move
        # between them mid-attempt (todo -> claimed -> lease lapses, or
        # in_progress -> released to todo). Postgres re-reads under its row
        # lock and claims the task if it is claimable THEN, so a loser whose
        # re-read is claimable again must try again here too, not 409.
        for _pass in range(_CLAIM_BY_ID_PASSES):
            if _pass:
                base = self._get(K.pk(slug), K.task_sk(pubid), consistent=True)
                if base is None:
                    raise NotFound(f"Task '{ident}' not found.")
            cur_v = int(_pyify(base["version"]))
            _check_version(cur_v, expected_version)                  # 412
            self._raise_claim_refusal(base, agent)                   # 409
            exp_iso = (_now() + timedelta(seconds=ttl)).isoformat()
            if base.get("status") == "todo":
                # ``NOT attribute_type(#owner, :str)`` rather than claim-next's
                # ``attribute_not_exists(#owner)``: it also admits an owner
                # stored as an explicit NULL, which ``claim_refusal`` and
                # Postgres (``owner IS NULL``) treat as unowned (data-reviewer
                # P2-1; the twin ``complete_task`` already uses).
                partition = {
                    "status": "todo",
                    "condition": "(NOT attribute_type(#owner, :str) OR "
                                 "#owner = :agent) AND #status = :cur",
                    "values": {":cur": "todo", ":str": "S"},
                }
            else:   # claim_refusal admitted it: in_progress, lease expired
                partition = {
                    "status": "in_progress",
                    "condition": "#status = :cur AND lease_expires_at < :now",
                    "values": {":cur": "in_progress", ":now": _now_iso()},
                }
            transient = []
            won = self._try_claim_partition(
                slug, agent=agent, exp_iso=exp_iso, extra_filter=None,
                forward=True, transient=transient,
                project_pubid=meta.get("public_id"),
                candidates=[{"public_id": pubid}],
                pin_version=None if expected_version is None else cur_v,
                **partition)
            if won is not None:
                return won[1]
            if transient:
                # reliability-reviewer P2-1 on 8b06cb2: a TransactionConflict
                # on the last attempt can be the WINNER's transaction. Classify
                # what is there first, so a lost race answers 409/412 as on
                # Postgres; 503 only if the task still looks claimable.
                fresh = self._get(K.pk(slug), K.task_sk(pubid), consistent=True)
                if fresh is None:
                    raise NotFound(f"Task '{ident}' not found.")
                _check_version(int(_pyify(fresh["version"])), expected_version)
                self._raise_claim_refusal(fresh, agent)
                _log.warning("claim-by-id: unresolved after transient "
                             "cancellations %r", transient[-1])
                raise BackendUnavailable(
                    f"claim cancelled for a transient reason "
                    f"({transient[-1]!r})")
        # Every pass lost its write. Classify what is there now, as Postgres
        # would after its row lock (reviewer P1 / reliability P3-A on
        # a01662a): 412 for a stale If-Match, 409 with the REAL holder.
        fresh = self._get(K.pk(slug), K.task_sk(pubid), consistent=True)
        if fresh is None:
            raise NotFound(f"Task '{ident}' not found.")
        _check_version(int(_pyify(fresh["version"])), expected_version)
        self._raise_claim_refusal(fresh, agent)
        # Still claimable: the task kept moving. ``owner`` is deliberately
        # None — the stored owner here is unowned, the caller, or an expired
        # holder, never a winner, and "owner == you" would tell the caller a
        # claim landed that did not.
        _log.warning("claim-by-id: lost every pass on %r", pubid)
        display = fresh.get("key") or pubid
        raise TaskHeld(f"task:{display}", (
            f"The claim on task '{display}' changed while claiming it — "
            f"re-read the task and claim it again if it is still todo."),
            owner=None)

    @staticmethod
    def _raise_claim_refusal(base: dict, agent: str) -> None:
        refusal = claim_refusal(
            base.get("key") or base["public_id"], status=base.get("status"),
            owner=base.get("owner"),
            lease_expires_at=L.as_utc(_dt(base.get("lease_expires_at"))),
            now=_now(), agent=agent)
        if refusal is not None:
            raise refusal

    #: SPRINT-11: a ``sprint_want`` meaning "no sprint filter".
    _ANY_SPRINT = ("any", None)

    def _claim_sprint_attempts(self, slug: str, meta: dict, sprint) -> list[tuple]:
        """SPRINT-11: ``SM.claim_attempts`` (the shared decision table) as the
        ``sprint_want`` values ``_claim_candidate`` tries: ``("any", None)``,
        ``("none", None)`` or ``("key", <key>)``. The active sprint is ONE
        strong GetItem of the ``SPACTIVE`` guard, only when needed.

        The preference is read from META as ``claim_next`` read it (eventually
        consistent): a claim within about a second of a PATCH of the setting
        can still see the old value (``AGENTS_API.md``)."""
        pid = meta.get("public_id")
        out = []
        for step in SM.claim_attempts(
                sprint, bool(meta.get("claim_prefers_active_sprint")),
                lambda: self._active_sprint_key(slug, pid)):
            if step == SM.CLAIM_ANY:
                out.append(self._ANY_SPRINT)
            elif step == SM.CLAIM_NONE:
                out.append(("none", None))
            else:  # ("key", ref): 404 for an unknown sprint, before any write
                out.append(("key", self._sprint_item(slug, pid, step[1])["key"]))
        return out

    def _claim_candidate(self, slug, agent, expires, *, epic, component,
                         priority_max, idem=None, project_pubid=None,
                         sprint_want=_ANY_SPRINT):
        exp_iso = expires.isoformat()
        now_iso = _now_iso()

        # SPRINT-11: the sprint filter is a FilterExpression on the GSI1 status
        # query (like ``epic``) PLUS the same predicate as one more conjunct of
        # the claim's ConditionExpression. A conjunct can only make a claim
        # fail, never add a winner, and it makes a stale GSI candidate (moved
        # out of the sprint since the index read) lose instead of being claimed.
        mode, want_key = sprint_want
        sprint_filter, sprint_cond = None, ""
        sprint_names, sprint_values = {}, {}
        if mode == "key":
            sprint_filter = Attr("sprint_key").eq(want_key)
            sprint_cond = " AND #sprk = :sprk"
            sprint_names = {"#sprk": "sprint_key"}
            sprint_values = {":sprk": want_key}
        elif mode == "none":
            sprint_filter = Attr("sprint_key").not_exists()
            sprint_cond = " AND attribute_not_exists(#sprk)"
            sprint_names = {"#sprk": "sprint_key"}

        # --- 1) fresh todo tasks (priority/position order via GSI1) ---
        todo_filter = None
        if epic:
            todo_filter = Attr("epic_key").eq(epic)
        if component:
            f = Attr("component").eq(component)
            todo_filter = f if todo_filter is None else todo_filter & f
        if priority_max:
            cutoff = K.PRIORITY_RANK[priority_max]
            f = Attr("priority_rank").lte(cutoff)
            todo_filter = f if todo_filter is None else todo_filter & f
        if sprint_filter is not None:
            todo_filter = (sprint_filter if todo_filter is None
                           else todo_filter & sprint_filter)

        # Candidates left UNRESOLVED by transient cancellations, across both
        # partitions; decided only after both have run (reliability re-review:
        # a throttled todo partition must not skip a reclaimable lease).
        transient = []
        won = self._try_claim_partition(
            slug, status="todo", agent=agent, exp_iso=exp_iso,
            extra_filter=todo_filter,
            condition="(attribute_not_exists(#owner) OR #owner = :agent) "
                      "AND #status = :cur" + sprint_cond,
            values={":cur": "todo", **sprint_values},
            forward=True, idem=idem, transient=transient,
            project_pubid=project_pubid, extra_names=sprint_names,
            sprint_want=sprint_want,
        )
        if won is not None:
            return won

        # --- 2) reclaim expired in_progress leases ---
        reclaim_filter = Attr("lease_expires_at").lt(now_iso)
        if epic:
            reclaim_filter = reclaim_filter & Attr("epic_key").eq(epic)
        if component:
            reclaim_filter = reclaim_filter & Attr("component").eq(component)
        if priority_max:
            reclaim_filter = reclaim_filter & Attr("priority_rank").lte(
                K.PRIORITY_RANK[priority_max])
        if sprint_filter is not None:
            reclaim_filter = reclaim_filter & sprint_filter
        won = self._try_claim_partition(
            slug, status="in_progress", agent=agent, exp_iso=exp_iso,
            extra_filter=reclaim_filter,
            condition="#status = :cur AND lease_expires_at < :now" + sprint_cond,
            values={":cur": "in_progress", ":now": now_iso, **sprint_values},
            forward=True, idem=idem, transient=transient,
            project_pubid=project_pubid, extra_names=sprint_names,
            sprint_want=sprint_want,
        )
        if won is None and transient:
            # Reliability P2: at least one candidate was left unresolved by
            # throttling/transaction conflicts, not lost to other claimers. A
            # 204 would tell the agent the backlog is dry when it may not be; a
            # 503 tells it to retry.
            _log.warning("claim-next: candidates unresolved after transient "
                         "cancellations %r", transient[-1])
            raise BackendUnavailable(
                f"claim-next cancelled for a transient reason ({transient[-1]!r})")
        return won

    @staticmethod
    def _sprint_matches(item: dict, sprint_want) -> bool:
        """SPRINT-11: ``item`` (a strong read) satisfies ``sprint_want``. ``none``
        means NO ``sprint_key`` attribute: every writer removes it rather than
        storing an empty value (``_sprint_move_plan``), so absence is the only
        "no sprint" form (the list read's falsy test agrees on every stored
        item)."""
        mode, key = sprint_want
        if mode == "key":
            return item.get("sprint_key") == key
        if mode == "none":
            return "sprint_key" not in item
        return True

    def _try_claim_partition(self, slug, *, status, agent, exp_iso, extra_filter,
                             condition, values, forward, idem=None,
                             transient=None, project_pubid=None,
                             extra_names=None, sprint_want=_ANY_SPRINT,
                             candidates=None, pin_version=None):
        """Claim the first winnable candidate of one GSI1 status partition.

        9e44bf07 (claim-by-id): ``candidates`` replaces the GSI1 query with a
        caller-supplied list (``[{"public_id": ...}]``) — every candidate still
        gets the same strong re-read, ``ConditionExpression`` and transaction.
        ``pin_version`` (the caller's If-Match) stops the attempts as soon as a
        strong read shows any other version, instead of re-pinning to it: the
        caller then re-reads and answers 412.

        Returns ``(won_base, dto)`` or ``None``; raises ``_IdemReplay`` when
        ``idem`` (``(key, serialize)``) is given and a concurrent request with the
        same key committed first. Appends to ``transient`` the last cancellation
        reasons of every candidate whose attempts ran out on a TRANSIENT
        cancellation (never one resolved by a ``break``).

        BOARDS-PRE-2: the response the idempotency record stores must describe
        what this claim committed, and it must be built BEFORE the write so it can
        ride the same ``TransactWriteItems``. So each candidate is re-read
        strongly (keyed: base + notes + commits; keyless: the base item only, with
        children loaded once for the winner as before) and the conditional Update
        is pinned to that read's ``version``. A GSI candidate is eventually
        consistent and may be stale; the pin guarantees the stored body, the change
        entry and the returned DTO all describe the committed task ROW. (Notes and
        commits do not bump ``version``, so one appended in the milliseconds
        between the read and the write is absent from that one response.)
        Pinning the version cannot
        produce a second winner: it only ADDS a conjunct to the exactly-one-winner
        condition."""
        kwargs = {
            "IndexName": K.GSI1,
            "KeyConditionExpression": Key("GSI1PK").eq(
                K.gsi1_status_pk(slug, status)),
            "ScanIndexForward": forward,
        }
        if extra_filter is not None:
            kwargs["FilterExpression"] = extra_filter
        if candidates is None:
            candidates = self._query(**kwargs)
        names = {"#owner": "owner", "#status": "status", "#v": "version",
                 **(extra_names or {})}
        base_values = {":agent": agent, ":inprog": "in_progress",
                       ":exp": exp_iso, ":now2": _now_iso(), ":one": 1}
        base_values.update(values)
        pinned_condition = f"({condition}) AND #v = :expv"
        upd = ("SET #status = :inprog, #owner = :agent, "
               "lease_expires_at = :exp, updated_at = :now2, "
               "GSI1PK = :g1pk, GSI2PK = :g2pk, GSI2SK = :g2sk ADD #v :one")
        if transient is None:
            transient = []
        for cand in candidates:
            pubid = cand["public_id"]
            failed_at_version = None
            last_transient = None
            # TIME-5 (reliability P2-2): a cancellation caused ONLY by a timer
            # action (a concurrent timer write moved TRUN#/a sentinel/an entry)
            # says nothing about this candidate, so it retries on its own
            # bounded budget (``timers.START_ATTEMPTS``) instead of spending the
            # candidate's attempts and silently handing a human the NEXT task.
            _attempt = -1
            timer_losses = 0
            while (_attempt + 1) - timer_losses < _CLAIM_CANDIDATE_ATTEMPTS:
                _attempt += 1
                if idem is not None:
                    # Keyed: the stored body needs notes + commits BEFORE the
                    # write, so read the whole task partition strongly.
                    try:
                        fresh, commits, notes = self._load_task_full(
                            slug, pubid, consistent=True)
                    except NotFound:
                        break  # deleted since the GSI read
                else:
                    # Keyless (data-reviewer P2-1): only the base item is needed
                    # to pin the version; children load once, for the winner.
                    fresh = self._get(K.pk(slug), K.task_sk(pubid), consistent=True)
                    if fresh is None:
                        break  # deleted since the GSI read
                    commits = notes = None
                cur_v = int(_pyify(fresh["version"]))
                if pin_version is not None and cur_v != pin_version:
                    break  # If-Match is stale now: the caller 412s
                if not self._sprint_matches(fresh, sprint_want):
                    # SPRINT-11: left the wanted sprint since the index read. The
                    # ConditionExpression conjunct stays the authority; this
                    # only spares a doomed transaction (and a change seq).
                    break
                if fresh.get("status") != values[":cur"] or cur_v == failed_at_version:
                    # Left this partition, or its condition already failed at
                    # this very version: genuinely not winnable -> next candidate.
                    break
                vals = dict(base_values)
                # STATUSLOG-2: one clock per attempt, for updated_at, the
                # interval and the new status clock. todo -> in_progress closes
                # the todo interval; a reclaim (in_progress already) closes none
                # and keeps its clock. Pinned to ``cur_v`` like the claim.
                now = _now()
                vals[":now2"] = now.isoformat()
                clock = self._status_change(slug, fresh, TaskStatus.in_progress,
                                            source="claim", now=now,
                                            label_hint=agent)
                clock_attrs = self._clock_attrs(clock) if clock is not None else {}
                attempt_upd = upd
                if clock_attrs:
                    # Fail loudly if the base expression is ever reworded, rather
                    # than silently dropping the clock while writing the interval.
                    assert upd.count(" ADD #v :one") == 1, upd
                    attempt_upd = upd.replace(
                        " ADD #v :one",
                        ", status_entered_at = :sea, status_entered_status = :ses"
                        + (", status_seconds = :sss"
                           if "status_seconds" in clock_attrs else "")
                        + " ADD #v :one")
                    vals[":sea"] = clock_attrs["status_entered_at"]
                    vals[":ses"] = clock_attrs["status_entered_status"]
                    if "status_seconds" in clock_attrs:
                        vals[":sss"] = clock_attrs["status_seconds"]
                vals[":g1pk"] = K.gsi1_status_pk(slug, "in_progress")
                vals[":g2pk"] = K.gsi2_owner_pk(slug, agent)
                vals[":g2sk"] = K.gsi2_sk(pubid)
                vals[":expv"] = cur_v
                # Claim the candidate AND write its change entry all-or-nothing
                # (UI-DELTA): the conditional Update (exactly-one-winner) rides a
                # TransactWriteItems with the change Put, so a claim that loses
                # the race cancels the transaction and writes NO change (the
                # just-allocated seq is skipped — a rare, harmless gap, never a
                # duplicate). The winner's change carries the post-claim state
                # (in_progress, owner, bumped version) reconstructed from the
                # strong read + the SET values.
                seq = self._next_change_seq(slug)
                won_base = dict(fresh)
                won_base["status"] = "in_progress"
                won_base["owner"] = agent
                won_base["lease_expires_at"] = exp_iso
                won_base["updated_at"] = vals[":now2"]
                won_base["version"] = cur_v + 1
                won_base.update(clock_attrs)
                dto = (self._task_dto(won_base, commits, notes,
                                      effective=self._effective_for(slug, won_base))
                       if idem is not None else None)
                change = self._change_item(
                    slug, seq, "task", pubid, "upsert", won_base["version"],
                    task_snapshot(self._task_dto(won_base)))
                actions = [
                    {"Update": {
                        "TableName": self.table_name,
                        "Key": {"PK": _ser.serialize(K.pk(slug)),
                                "SK": _ser.serialize(K.task_sk(pubid))},
                        "UpdateExpression": attempt_upd,
                        "ConditionExpression": pinned_condition,
                        "ExpressionAttributeNames": names,
                        "ExpressionAttributeValues": {
                            k: _ser.serialize(_ddbify(v)) for k, v in vals.items()},
                    }},
                    {"Put": {"TableName": self.table_name,
                             "Item": _serialize_for_txn(change)}},
                ]
                if idem is not None:
                    key, serialize = idem
                    actions.extend(self._idem_put_actions(
                        slug, "claim-next", key, serialize(dto), 200))
                # AFTER the idempotency actions, whose main record must stay at
                # index 2: the claimed event (deep-dive L6: inside the claim's
                # transaction, with task_pubid) and the closed interval.
                display = fresh.get("key") or pubid
                actions.append({"Put": {
                    "TableName": self.table_name,
                    "Item": _serialize_for_txn(self._event_item(
                        slug, "claimed", now.isoformat(), _uuid(), agent=agent,
                        message=f"{agent} claimed {display}",
                        task_pubid=pubid, task_key=fresh.get("key")))}})
                if clock is not None and clock.interval is not None:
                    actions.append(self._interval_put(slug, project_pubid,
                                                      clock.interval))
                # TIME-5: a person claiming a todo task starts their timer
                # (a reclaim stays in_progress and starts nothing). LAST, after
                # the idempotency main record at index 2. A cancellation at
                # one of these indexes alone retries on its own budget below.
                timer_from = len(actions)
                actions.extend(self._timer_status_actions(
                    slug, {"public_id": project_pubid}, fresh,
                    TaskStatus.in_progress, T.now()))
                try:
                    self._transact_raw(actions)
                except Conflict as exc:
                    if idem is not None:
                        replay = self._idem_replay_after_cancel(
                            slug, "claim-next", idem[0], exc, index=2)
                        if replay is not None:
                            raise _IdemReplay(replay) from exc
                    reasons = getattr(exc, "cancellation_reasons", None) or []
                    code = reasons[0].get("Code") if reasons else _CCF
                    codes = [(r or {}).get("Code") for r in reasons]
                    if (code != _CCF and _CCF in codes[timer_from:]
                            and _CCF not in codes[:timer_from]
                            and timer_losses < T.START_ATTEMPTS):
                        timer_losses += 1
                        failed_at_version = None
                        last_transient = None
                        _txn_backoff(min(timer_losses, 4))
                        continue
                    # A failed condition at this version: re-read once — a
                    # concurrent edit (version moved) is retried, a lost race
                    # (status moved) or a still-live lease breaks out above.
                    # A transient cancellation (TransactionConflict/throttle)
                    # leaves failed_at_version unset and simply retries.
                    failed_at_version = cur_v if code == _CCF else None
                    last_transient = reasons if code != _CCF else None
                    if last_transient is not None:
                        _txn_backoff(_attempt)  # reliability P3
                    continue
                if dto is None:
                    # Keyless winner: the same strong post-write reload as before.
                    dto = self._dto_for(slug, won_base, consistent=True)
                return won_base, dto
            else:
                # Attempts EXHAUSTED (no ``break``) and the last one was a
                # transient cancellation: this candidate was never resolved. A
                # ``break`` means it was — lost to another claimer, deleted, or
                # genuinely not winnable — and must NOT count (reviewer P1: a
                # TransactionConflict with a racing claimer that then wins is
                # an ordinary loss, and Postgres answers 204 for it).
                if last_transient is not None:
                    transient.append(last_transient)
        return None

    def complete_task(self, slug: str, ident: str, data: dict,
                      expected_version: str | None, *,
                      agent: str | None = None) -> TaskDTO:
        """Complete a task (see the guard contract on ``StorageBackend.complete_task``).

        Identical observable behaviour to the Postgres adapter: the base
        item's ``Put`` carries an extended ``ConditionExpression`` that
        combines the existing version check with the ownership guard, so this
        stays ONE conditional write — never read-then-write — inside the same
        ``TransactWriteItems`` that already covers the commit/event/change
        items all-or-nothing.

        adde6a5b: a cancelled write that is not the caller's fault — the version
        moved and the caller sent NO If-Match, an attribute other writers change
        without a version bump moved (39d1ef7d), or a transient cancellation
        (TransactionConflict, throttling) — is re-read and retried, bounded by
        ``_UNGUARDED_ATTEMPTS`` with jittered backoff, and ends in a retry-safe
        503 with nothing written. Postgres has none of these failures (it
        serialises on the row lock), so its caller gets 200. A stale If-Match
        is still 412, and a finished task or another owner still 409, both
        decided from the fresh re-read each time."""
        meta = self._project_item(slug)
        terminal = tuple(s.value for s in TERMINAL_STATUSES)
        target = ident
        for attempt in range(_UNGUARDED_ATTEMPTS):
            done, target = self._complete_attempt(
                slug, target, data, expected_version, agent=agent,
                terminal=terminal, meta=meta)
            if done is not None:
                return done
            if attempt + 1 < _UNGUARDED_ATTEMPTS:
                _txn_backoff(attempt)
        _log.warning("task complete out of attempts: project=%s task=%s attempts=%d",
                     slug, target, _UNGUARDED_ATTEMPTS)
        raise BackendUnavailable(
            f"The task complete did not commit after {_UNGUARDED_ATTEMPTS} "
            "attempts (concurrent updates); retry.")

    def _complete_attempt(self, slug, target, data, expected_version, *, agent,
                          terminal, meta):
        """ONE read + guarded TransactWriteItems of ``complete_task``.

        Returns ``(dto, pubid)`` on success, ``(None, pubid)`` when the write
        lost for a reason the caller did not cause (re-read and retry), and
        raises 412 / 409 / 503 for everything else. ``pubid`` is what the next
        attempt resolves by: never the key again, so a key freed and reused
        inside the backoff window cannot redirect the completion (as
        delete_task does)."""
        base = self._get_task_base(slug, target, consistent=True)
        cur_v = int(_pyify(base["version"]))
        _check_version(cur_v, expected_version)
        pubid = base["public_id"]
        # 39d1ef7d: the full-item Put below must not put back an attribute that
        # another writer changed without a version bump (a Jira write-back, a
        # cleared ``superseded_by``); pin them as read.
        pins = _unversioned_pins(base)
        # STATUSLOG-2: computed HERE, from THIS attempt's read, so a retried
        # completion records the status and version it actually committed
        # from (the interval rides this attempt's guarded transaction:
        # ``#v = :expected`` below is the version it records). One clock for
        # completed_at and the interval. A terminal task fails the guard, so
        # this always closes the interval of a non-done status when it commits.
        now = _now()
        # The label is the agent that says it IS the completer, never
        # ``on_behalf_of`` (which names the owner, not the caller).
        upd = self._status_change(slug, base, TaskStatus.done, source="complete",
                                  now=now, label_hint=data.get("agent") or None)
        # TIME-5: completing stops every running timer on the task, in this
        # transaction (from the item AS READ; re-read on every attempt).
        # 03b83b3d: when the read already fails THE guard below (finished, or
        # owned by someone else), build no timer actions: the transaction is
        # refused at the task Put either way, and the stopper's overflow
        # pre-pass must not close anything for a completion that will not
        # commit (Postgres rolls back and closes nothing).
        owner = base.get("owner")
        doomed = (base.get("status") in terminal
                  or (isinstance(owner, str) and not (agent and owner == agent)))
        timers = ([] if doomed else
                  self._timer_status_actions(slug, meta, base, TaskStatus.done,
                                             T.now()))

        base["status"] = TaskStatus.done.value
        base["completed_at"] = now.isoformat()
        base["updated_at"] = now.isoformat()
        base["lease_expires_at"] = None
        base["owner"] = None
        if data.get("proof_cmd"):
            base["proof_cmd"] = data["proof_cmd"]
        base["version"] = cur_v + 1
        interval_puts = self._apply_clock(slug, meta, base, upd)
        self._apply_task_gsi(base)
        # a0611675: open -> closed epic marker, in this transaction, LAST.
        marks = self._eptask_actions(base)

        # THE guard, folded into the same conditional Put as the version
        # check (never a separate read-then-write): ``#status NOT IN
        # (<TERMINAL_STATUSES>)`` rejects completing a task that is already
        # done, superseded, or cancelled (-> AlreadyComplete) — re-completing
        # it would silently attribute it to whoever calls complete last, or
        # resurrect work a ``supersedes`` relation already replaced.
        #
        # The ownership term: nobody owns the task, or the asserted ``agent``
        # matches the current owner. There is deliberately NO lease-liveness
        # term — that would let a stranger complete a task the moment its
        # lease lapses, one lease-expiry after the exact defect this guard
        # fixes (A claims -> lease expires -> B re-claims -> B's lease ALSO
        # expires with nothing auto-heartbeating -> A's late complete arrives
        # and wins, erasing B's ownership). An owner completing their OWN
        # expired-lease task already passes via ``#owner = :agent``, so the
        # lease term buys nothing legitimate; it is only load-bearing for a
        # NON-owner, which is exactly the dangerous case. This is STRICTER
        # than a lease-liveness check and time-independent. A genuinely dead
        # owner is recovered by ``claim-next`` (which reclaims the expired
        # lease) or ``POST /release``.
        #
        # ``NOT attribute_type(#owner, :str)`` is the twin of Postgres'
        # ``owner IS NULL`` — it is true whether ``owner`` is absent (stripped
        # by ``_apply_task_gsi``/``_strip_none``) or NULL-typed, so both
        # representations are covered the same way. All values bind via
        # ExpressionAttributeValues, never formatted into the expression
        # string.
        terminal_values = {f":term{i}": v for i, v in enumerate(terminal)}
        terminal_clause = ", ".join(terminal_values)   # placeholders only
        cond = (f"#v = :expected AND NOT #status IN ({terminal_clause}) AND "
               "(NOT attribute_type(#owner, :str)")
        names = {"#v": "version", "#status": "status", "#owner": "owner"}
        values = {":expected": cur_v, ":str": "S", **terminal_values}
        if agent:
            cond += " OR #owner = :agent"
            values[":agent"] = agent
        cond += ")"
        pin_parts, pin_names, pin_values = _pin_terms(pins)
        cond = " AND ".join([cond, *pin_parts])
        names.update(pin_names)
        values.update(pin_values)

        puts = [(base, cond, names, values)]
        if data.get("commit_sha"):
            puts.append((
                {"PK": K.pk(slug), "SK": K.commit_sk(pubid, data["commit_sha"]),
                 "type": "commit", "sha": data["commit_sha"],
                 "repo": data.get("repo"), "test_summary": data.get("test_summary"),
                 "created_at": _now_iso()},
                None, None, None,
            ))
        ts = now.isoformat()
        uid = _uuid()
        payload = {k: v for k, v in data.items() if v}
        puts.append((
            self._event_item(slug, "completed", ts, uid,
                             message=f"completed {base.get('key') or pubid}",
                             payload=payload, task_pubid=pubid,
                             task_key=base.get("key")),
            None, None, None,
        ))
        # Allocates the change sequence OUTSIDE this transaction — a rejected
        # completion below still burns a seq and leaves a gap in the change
        # feed. Harmless (``list_changes`` is ``seq > cursor``, no contiguity
        # assumption), but the gap rate widens now that rejections are
        # routine (the guard is stricter than before).
        seq = self._next_change_seq(slug)
        puts.append((
            self._change_item(slug, seq, "task", pubid, "upsert",
                              int(_pyify(base["version"])),
                              task_snapshot(self._task_dto(base))),
            None, None, None,
        ))
        puts.extend(interval_puts)
        try:
            # TIME-5: the timer actions go LAST; a cancellation at one of them
            # (a start moved TRUN#) is classified below like any other lost
            # condition the caller did not cause: re-read and retry.
            self._transact(puts, raw=[*timers, *marks])
        except Conflict as exc:
            # Classify from a FRESH re-read, in the same order the Postgres
            # adapter does, so both backends agree on the double-submit path:
            # the guarded Put above bundles version + terminal-status +
            # ownership into one ConditionExpression, and DynamoDB's
            # cancellation reason does not usefully disambiguate them.
            fresh = self._get_task_base(slug, pubid, consistent=True)
            display = fresh.get("key") or fresh["public_id"]
            # BOARDS-PRE-7: If-Match FIRST, as on Postgres (which checks it
            # under the row lock before the guards). A caller whose If-Match
            # was current at our read but lost to a concurrent write gets 412,
            # not 409 already_complete from the winner's ``done``.
            try:
                _check_version(int(_pyify(fresh["version"])), expected_version)
            except VersionConflict as vc:
                raise vc from exc
            if fresh.get("status") in terminal:
                raise AlreadyComplete.for_task(
                    display, status=fresh["status"]) from exc
            fresh_owner = fresh.get("owner")
            if fresh_owner and fresh_owner != agent:
                raise LeaseNotHeld.for_completion(
                    display, agent=agent, owner=fresh_owner) from exc
            # Remaining causes, none of them the caller's: the version moved and
            # the caller sent NO If-Match, a pinned unversioned attribute moved
            # (39d1ef7d), or the cancellation was transient (TransactionConflict,
            # throttling). adde6a5b: re-read and retry (Postgres serialises on
            # the row lock and returns 200). Any other cancellation (a
            # ValidationError, an item-size limit) cannot succeed on retry and
            # is a 503 at once. The commit/event/change items above carry no
            # condition, so the cancelled transaction wrote nothing at all; a
            # retry only burns the change seq allocated above (a gap, which the
            # change feed already tolerates).
            reasons = getattr(exc, "cancellation_reasons", None) or []
            codes = [(r or {}).get("Code") for r in reasons]
            retryable = (not reasons or any(
                c in (_CCF, _TXN_CONFLICT) or "Throttl" in (c or "")
                or c == "ProvisionedThroughputExceeded" for c in codes))
            if not retryable:
                raise BackendUnavailable(
                    f"The task complete was rejected: {codes}") from exc
            return None, pubid
        return self._dto_for(slug, base, consistent=True), pubid

    def release_task(self, slug: str, ident: str, reset_to: str,
                     expected_version: str | None = None, *,
                     agent: str | None = None,
                     require_owner: bool = False) -> TaskDTO:
        meta = self._project_item(slug)
        terminal = tuple(t.value for t in TERMINAL_STATUSES)
        # BOARDS-PRE-8: without If-Match a lost version guard is re-read and
        # retried (Postgres serialises on the row lock instead of 412ing).
        # 39d1ef7d: a retry re-reads by the public_id the first read resolved,
        # never the key again (a key freed and reused inside the backoff window
        # must not redirect the write), as delete_task does.
        ref = [ident]

        def _attempt():
            base = self._get_task_base(slug, ref[0], consistent=True)
            ref[0] = base["public_id"]
            cur_v = int(_pyify(base["version"]))
            pins = _owner_guard(base, agent, require_owner)
            # BOARDS-PRE-6: the If-Match check, then the write stays guarded on the
            # version just read, so a concurrent change in between also 412s.
            _check_version(cur_v, expected_version)
            # 3961c535: a finished task is never released back to an open
            # status (Postgres parity: checked after If-Match, before any write).
            if base.get("status") in terminal:
                raise AlreadyComplete.for_release(
                    base.get("key") or base["public_id"], status=base["status"])
            # 1db68968: ownership, after the finished check (Postgres order).
            _check_owner(base, agent, require_owner, release=True)
            # STATUSLOG-2: a release that changes the status closes the old
            # interval (a board take-over with reset_to=in_progress is a human
            # move INTO in_progress, BOARDUI-6); reset_to == status writes none.
            now = _now()
            upd = self._status_change(slug, base, reset_to, source="release", now=now)
            # TIME-5: a take-over into in_progress is a human move (BOARDUI-6);
            # releasing out of in_progress stops every timer on the task.
            timers = self._timer_status_actions(slug, meta, base, reset_to, T.now())
            base["status"] = TaskStatus(reset_to).value
            base["owner"] = None
            base["lease_expires_at"] = None
            base["version"] = cur_v + 1
            base["updated_at"] = now.isoformat()
            extra = self._apply_clock(slug, meta, base, upd)
            self._apply_task_gsi(base)
            self._put_task_versioned_with_change(slug, base, cur_v, pins=pins,
                                                 extra=extra, timers=timers)
            return self._written_dto(slug, base)
        return self._retry_unguarded(expected_version, _attempt, "task release", slug, ident)

    def renew_task_lease(self, slug: str, ident: str, *, agent: str,
                         lease_ttl: int | None = None) -> TaskDTO:
        """Heartbeat: extend a claimed task's lease (LOCK-10).

        Twin of ``renew_lock`` above, but for the per-task lease ``claim_next``
        takes, not an advisory resource lease. Pre-existing asymmetry this
        adapter does NOT try to fix here: it reads ``_DEFAULT_LEASE_TTL`` (a
        module-level env read) while Postgres reads
        ``current_app.config["LEASE_DEFAULT_TTL"]`` — exactly what ``claim_next``
        already does in each adapter, so this stays consistent with it."""
        self._project_item(slug)
        base = self._get_task_base(slug, ident, consistent=True)      # 404
        # CLAMPED, exactly like ``renew_lock``'s TTL and identically to the
        # Postgres adapter: uncapped, one caller could park a task's lease years
        # out and permanently disable the expired-lease reclaim, and a big enough
        # value would raise OverflowError inside ``timedelta`` (an unhandled 500).
        ttl = L.clamp_ttl(lease_ttl, default=_DEFAULT_LEASE_TTL,
                          maximum=_MAX_LEASE_TTL)
        now = _now()
        exp_iso = (now + timedelta(seconds=ttl)).isoformat()
        display = base.get("key") or base["public_id"]
        terminal = tuple(s.value for s in TERMINAL_STATUSES)
        # ``NOT #status IN (...)`` is the twin of Postgres'
        # ``status::text NOT IN :terminal``: ``complete`` clears owner+lease but
        # ``POST /status {"status": "done"}`` does not, so without this a finished
        # task would keep a live, indefinitely extendable lease.
        # ``blocked``/``deferred`` stay renewable on purpose.
        terminal_values = {f":term{i}": v for i, v in enumerate(terminal)}
        terminal_clause = ", ".join(terminal_values)   # placeholders only
        try:
            resp = self.table.update_item(
                Key={"PK": K.pk(slug), "SK": K.task_sk(base["public_id"])},
                UpdateExpression="SET #lease = :exp",
                # ``attribute_type(#lease, :str)`` is the explicit twin of
                # Postgres' ``IS NOT NULL``: an unclaimed/completed task stores
                # ``lease_expires_at`` as absent-or-NULL, and the ``>`` compare
                # alone must not be relied on to reject that case (DynamoDB
                # comparison operators against a missing/NULL attribute simply
                # evaluate false, but being explicit here matches the Postgres
                # guard term-for-term and documents the intent).
                #
                # ``#lease > :now`` is a lexicographic compare over ISO-8601 UTC
                # strings written by ``.isoformat()`` — the SAME representation
                # ``_claim_candidate``'s reclaim filter already compares
                # (``Attr("lease_expires_at").lt(now_iso)``), which is exactly
                # why renew and reclaim can never disagree about whether a lease
                # is live.
                ConditionExpression=("#owner = :agent AND "
                                     "attribute_type(#lease, :str) AND "
                                     "#lease > :now AND "
                                     f"NOT #status IN ({terminal_clause})"),
                ExpressionAttributeNames={"#owner": "owner",
                                          "#lease": "lease_expires_at",
                                          "#status": "status"},
                # Values bind via ExpressionAttributeValues, never formatted
                # into the expression string. ``terminal_clause`` above
                # interpolates only the generated ``:termN`` PLACEHOLDER names —
                # the status values themselves are bound here, like everything
                # else.
                ExpressionAttributeValues=_ddbify({
                    ":exp": exp_iso, ":agent": agent, ":str": "S",
                    ":now": now.isoformat(), **terminal_values,
                }),
                ReturnValues="ALL_NEW",
            )
        except ClientError as exc:
            if _is_conditional(exc):
                # ``as_utc``: items written by this adapter carry an offset, but a
                # doc imported from Postgres can carry a naive ISO string — and
                # for_task compares it against ``now``, which is aware.
                raise LeaseNotHeld.for_task(
                    display, agent=agent, owner=base.get("owner"),
                    lease_expires_at=L.as_utc(_dt(base.get("lease_expires_at"))),
                    now=now, status=base.get("status"),
                    terminal_statuses=terminal,
                ) from exc
            raise BackendUnavailable(str(exc)) from exc      # pragma: no cover
        except BotoCoreError as exc:                          # pragma: no cover - infra
            raise BackendUnavailable(str(exc)) from exc
        # NO version bump, NO ``_next_change_seq``/change entry, NO ``updated_at``
        # write, and NO GSI reapply (``lease_expires_at`` is not part of any key)
        # — all deliberate, same D2-style carve-out as ``record_jira_sync``.
        return self._dto_for(slug, _pyify(resp["Attributes"]), consistent=True)

    def set_status(self, slug: str, ident: str, status: str, note, has_note: bool,
                   expected_version: str | None, *, agent: str | None = None,
                   require_owner: bool = False, reopen: bool = False) -> TaskDTO:
        meta = self._project_item(slug)
        # BOARDS-PRE-8: without If-Match a lost version guard is re-read and
        # retried (Postgres serialises on the row lock instead of 412ing).
        # 39d1ef7d: a retry re-reads by the public_id the first read resolved,
        # never the key again (a key freed and reused inside the backoff window
        # must not redirect the write), as delete_task does.
        ref = [ident]
        # BOARDUI-5: the status the WINNING attempt committed from (a retried
        # attempt re-reads, so only the last assignment is the real pre-image).
        committed_from = [None]

        def _attempt():
            base = self._get_task_base(slug, ref[0], consistent=True)
            ref[0] = base["public_id"]
            cur_v = int(_pyify(base["version"]))
            pins = _owner_guard(base, agent, require_owner)
            _check_version(cur_v, expected_version)
            _check_owner(base, agent, require_owner)
            now = _now()
            committed_from[0] = base.get("status")
            upd = self._status_change(slug, base, status, source="set_status", now=now)
            timers = self._timer_status_actions(slug, meta, base, status, T.now())
            base["status"] = TaskStatus(status).value
            if has_note:
                base["status_note"] = note
            if base["status"] == TaskStatus.done.value:
                base["completed_at"] = now.isoformat()
            base["version"] = cur_v + 1
            base["updated_at"] = now.isoformat()
            extra = self._apply_clock(slug, meta, base, upd)
            self._apply_task_gsi(base)
            self._put_task_versioned_with_change(slug, base, cur_v, pins=pins,
                                                 extra=extra, timers=timers)
            return self._written_dto(slug, base)
        dto = self._retry_unguarded(expected_version, _attempt, "task status", slug, ident)
        RO.warn_if_unflagged(project=slug, task_pubid=dto.public_id,
                             from_status=committed_from[0], to_status=status,
                             reopen=reopen, agent=agent)
        return dto

    def add_commit(self, slug: str, ident: str, data: dict) -> TaskDTO:
        self._project_item(slug)
        base = self._get_task_base(slug, ident, consistent=True)
        pubid = base["public_id"]
        item = {
            "PK": K.pk(slug), "SK": K.commit_sk(pubid, data["sha"]),
            "type": "commit", "sha": data["sha"], "repo": data.get("repo"),
            "test_summary": data.get("test_summary"), "created_at": _now_iso(),
        }
        # A duplicate (task, sha) is a genuine no-op (dedupe) — pre-check so a
        # duplicate allocates no seq (gap-free, parity with Postgres). A new commit
        # writes the commit row + a task upsert change all-or-nothing.
        if self._get(K.pk(slug), K.commit_sk(pubid, data["sha"])) is None:
            seq = self._next_change_seq(slug)
            change = self._change_item(
                slug, seq, "task", pubid, "upsert",
                int(_pyify(base["version"])), task_snapshot(self._task_dto(base)))
            try:
                self._transact([
                    (item, "attribute_not_exists(SK)", None, None),
                    (change, None, None, None),
                ])
            except Conflict:
                # A concurrent identical commit won the SK race -> dedupe silently
                # (a rare, harmless seq gap — never a duplicate value).
                pass
        return self._dto_for(slug, base, consistent=True)

    def list_task_notes(self, slug: str, ident: str, *,
                        client_scope: str | None = None) -> list[NoteDTO]:
        self._project_item(slug)
        since = None
        if client_scope is None:
            base = self._get_task_base(slug, ident)
        else:
            base, _, since = self._client_task(slug, ident, client_scope,
                                               read="list_task_notes")
        rows = self._query(
            KeyConditionExpression=Key("PK").eq(K.pk(slug))
            & Key("SK").begins_with(f"TASK#{base['public_id']}#NOTE#"),
            ConsistentRead=client_scope is not None,
        )
        # ACCESS-7: a scoped (client) read gets client-visible notes only,
        # PORTAL-2: clipped at the hand-over (unknown: none).
        notes = [self._note_dto(r) for r in rows]
        return notes if client_scope is None else CL.clip_notes(notes, since, client_scope)

    def append_task_note(self, slug: str, ident: str, data: dict, *,
                         author_label=AUTH.DERIVE) -> NoteDTO:
        self._project_item(slug)
        base = self._get_task_base(slug, ident)
        display = base.get("key") or base["public_id"]
        note_item = self._build_note_item(slug, kind="task",
                                          ref_key=base["public_id"], data=data,
                                          task_display=display,
                                          author_label=author_label)
        seq = self._next_change_seq(slug)
        change = self._change_item(slug, seq, "task", base["public_id"], "upsert",
                                   int(_pyify(base["version"])),
                                   task_snapshot(self._task_dto(base)))
        # ACCESS-7 (reliability F1): note + change + event in ONE transaction.
        event = self._event_item(
            slug, "note", note_item["created_at"], _uuid(), agent=data.get("author"),
            message=f"note on {display}: {data['body'][:120]}",
            payload={"visibility": note_item[CL.NOTE_VISIBILITY_ATTR]},
            task_pubid=base["public_id"], task_key=base.get("key"))
        self._transact([(note_item, None, None, None), (change, None, None, None),
                        (event, None, None, None)])
        return self._note_dto(note_item)

    # ----- PORTAL-2: client-scoped writes ------------------------------ #
    def _check_action(self, pk: str, sk: str, cond: str, names=None, values=None):
        """A ``ConditionCheck`` transaction action."""
        cc = {"TableName": self.table_name,
              "Key": {"PK": _ser.serialize(pk), "SK": _ser.serialize(sk)},
              "ConditionExpression": cond}
        if names:
            cc["ExpressionAttributeNames"] = names
        if values:
            cc["ExpressionAttributeValues"] = {
                k: _ser.serialize(_ddbify(v)) for k, v in values.items()}
        return {"ConditionCheck": cc}

    def _client_scope_checks(self, slug: str, base: dict, ep, meta_pid: str,
                             meta_cid) -> list:
        """The ConditionChecks that make a client write's scope decision
        atomic with the write: the task item by ``version`` (every change of its
        own ``client_id`` / ``epic_key`` bumps it); when the task inherits, the
        epic item (exists with the very ``client_id`` read, or still absent);
        when the epic does not decide either, META's ``client_id`` as read. META
        is always pinned to THIS project (``public_id``), so nothing is written
        under a deleted or re-created slug. A failed check is re-read by the
        caller, never reported as an answer."""
        pk = K.pk(slug)
        checks = [self._check_action(
            pk, K.task_sk(base["public_id"]), "#v = :v", {"#v": "version"},
            {":v": int(_pyify(base["version"]))})]
        decided_by_meta = False
        if not base.get(CL.CLIENT_ATTR):
            decided_by_meta = True
            if base.get("epic_key"):
                esk = K.epic_sk(base["epic_key"])
                if ep is None:
                    checks.append(self._check_action(pk, esk, "attribute_not_exists(PK)"))
                elif ep.get(CL.CLIENT_ATTR):
                    decided_by_meta = False
                    checks.append(self._check_action(
                        pk, esk, "attribute_exists(PK) AND #c = :c",
                        {"#c": CL.CLIENT_ATTR}, {":c": ep[CL.CLIENT_ATTR]}))
                else:
                    checks.append(self._check_action(
                        pk, esk, "attribute_exists(PK) AND attribute_not_exists(#c)",
                        {"#c": CL.CLIENT_ATTR}))
        cond, names, vals = "attribute_exists(PK) AND #pid = :pid", {"#pid": "public_id"}, {
            ":pid": meta_pid}
        if decided_by_meta:
            names["#c"] = CL.CLIENT_ATTR
            if meta_cid:
                cond += " AND #c = :c"
                vals[":c"] = meta_cid
            else:
                cond += " AND attribute_not_exists(#c)"
        checks.append(self._check_action(pk, K.project_sk(), cond, names, vals))
        return checks

    def _client_write(self, slug: str, ident: str, scope: str, build, what: str,
                      *, write: str = "", token_of=None, own_get=None):
        """Run a client-only write whose scope is decided AT the write: read the
        task, its epic and META strongly (one read set), refuse a task outside
        ``scope`` with the missing task's NotFound, then commit ``build(base,
        meta)``'s actions together with ``_client_scope_checks`` in ONE
        ``TransactWriteItems``. A cancelled transaction (a concurrent hand-over,
        or any task write) is re-read and retried (bounded); only the FRESH read
        can answer NotFound, so a task that stayed in scope is never refused by
        an unrelated version bump. Out of attempts: a retry-safe 503.

        Idempotent resend (``token_of`` / ``own_get``): ``token_of(result)`` is a
        stable ``ClientRequestToken`` for THIS attempt, so an SDK resend of a
        commit whose response was lost carries the identical payload. If the
        cancellation's ONLY failed condition is action 0's own
        ``attribute_not_exists`` (the write's guard item), ``own_get(actions, result)``
        re-reads that item: found means this logical write already committed and
        its result is returned, never retried under a new id."""
        target = ident
        for attempt in range(_UNGUARDED_ATTEMPTS):
            meta = self._get(K.pk(slug), K.project_sk(), consistent=True)
            if meta is None:
                raise NotFound(f"Project '{slug}' not found.")
            try:
                base = self._get_task_base(slug, target, consistent=True)
            except NotFound:
                raise NotFound(f"Task '{ident}' not found.") from None
            effective, _, ep, meta2 = self._client_view(slug, base)
            if not CL.in_scope(effective, scope):
                raise NotFound(f"Task '{ident}' not found.")
            if not SC.is_trackable(base["public_id"]):  # no uuid key (legacy id)
                raise NotFound(f"Task '{ident}' not found.")
            target = base["public_id"]
            meta_cid = (meta2 if meta2 is not None else meta).get(CL.CLIENT_ATTR)
            actions, result = build(base, meta)
            try:
                self._transact_raw(
                    [*actions, *self._client_scope_checks(
                        slug, base, ep, meta["public_id"], meta_cid)],
                    client_request_token=token_of(result) if token_of else None)
                return result
            except Conflict as exc:
                reasons = getattr(exc, "cancellation_reasons", None) or []
                codes = [(r or {}).get("Code") for r in reasons]
                failed = [i for i, c in enumerate(codes) if c not in (None, "None")]
                if own_get is not None and failed == [0] and codes[0] == _CCF:
                    committed = own_get(actions, result)
                    if committed is not None:
                        return committed
                retryable = (not reasons or any(
                    c in (_CCF, _TXN_CONFLICT) or "Throttl" in (c or "")
                    or c == "ProvisionedThroughputExceeded" for c in codes))
                if not retryable:
                    raise BackendUnavailable(f"The {what} was rejected: {codes}") from exc
                if attempt + 1 < _UNGUARDED_ATTEMPTS:
                    _txn_backoff(attempt)
        CL.log_write_exhausted(write or what)
        raise BackendUnavailable(
            f"The {what} did not commit after {_UNGUARDED_ATTEMPTS} attempts "
            "(concurrent updates); retry.")

    @staticmethod
    def _approval_dto(it) -> ClientApprovalDTO:
        return ClientApprovalDTO(
            public_id=it["public_id"], task_pubid=it["task_pubid"],
            client_id=it[CL.CLIENT_ATTR], decision=it["decision"],
            comment=it.get("comment"), agent_sub=it.get("agent_sub"),
            created_at=_dt(it["created_at"]))

    def record_client_approval(self, slug: str, ident: str, data: dict, *,
                               client_scope: str | None = None) -> ClientApprovalDTO:
        scope = CL.require_client_scope(client_scope)
        decision, comment = CL.validate_approval(data)

        def build(base, meta):
            created = _now()
            apid = _uuid()
            pubid = base["public_id"]
            item = {
                "PK": K.pk(slug),
                "SK": K.approval_sk(pubid, scope, created, apid),
                "type": "client_approval",
                "project_public_id": meta.get("public_id"),
                "public_id": apid, "task_pubid": pubid, CL.CLIENT_ATTR: scope,
                "decision": decision, "comment": comment,
                "agent_sub": AUTH.verified_sub(),
                "created_at": K.interval_ts(created),
            }
            # The staff event feed still shows it (H11), in the SAME transaction.
            event = self._event_item(
                slug, CL.APPROVAL_EVENT, created.isoformat(), _uuid(), agent=None,
                message=f"client {decision}",
                payload={"decision": decision, "comment": comment,
                         "client_id": scope},
                task_pubid=pubid, task_key=base.get("key"))
            puts = [{"Put": {"TableName": self.table_name,
                             "Item": _serialize_for_txn(item),
                             "ConditionExpression": "attribute_not_exists(PK)"}},
                    {"Put": {"TableName": self.table_name,
                             "Item": _serialize_for_txn(event)}}]
            return puts, self._approval_dto(item)

        def own_get(actions, result):
            # The approval item's own key (action 0): an existing item with
            # this public_id means a lost-response resend already committed it.
            key = actions[0]["Put"]["Item"]
            it = self._get(key["PK"]["S"], key["SK"]["S"], consistent=True)
            return (self._approval_dto(it)
                    if it is not None and it.get("public_id") == result.public_id
                    else None)

        return self._client_write(
            slug, ident, scope, build, "client approval",
            write="record_client_approval",
            token_of=lambda r: r.public_id, own_get=own_get)

    def list_client_approvals(self, slug: str, ident: str, *,
                              client_scope: str | None = None, limit: int = 50,
                              offset: int = 0) -> list[ClientApprovalDTO]:
        scope = CL.require_client_scope(client_scope)
        self._project_item(slug)
        base, _, _ = self._client_task(slug, ident, scope)
        if not SC.is_trackable(base["public_id"]):
            return []
        offset, limit = max(int(offset), 0), max(int(limit), 0)
        # Newest first straight off the base-table SK (fixed-width timestamp,
        # then public_id), strongly consistent, Limit pushed down: the client
        # filter is the key prefix itself, so offset/limit apply AFTER it.
        rows = self._query_first(
            offset + limit,
            KeyConditionExpression=Key("PK").eq(K.pk(slug))
            & Key("SK").begins_with(K.approval_prefix(base["public_id"], scope)),
            ScanIndexForward=False, ConsistentRead=True)
        return [self._approval_dto(r) for r in rows[offset:offset + limit]
                if r.get("type") == "client_approval"]

    def append_client_note(self, slug: str, ident: str, body: str, *,
                           client_scope: str | None = None) -> NoteDTO:
        scope = CL.require_client_scope(client_scope)
        body = CL.validate_client_note_body(body)

        def build(base, meta):
            display = base.get("key") or base["public_id"]
            note_item = self._build_note_item(
                slug, kind="task", ref_key=base["public_id"], data={"body": body},
                task_display=display, author_label=None, client_id=scope)
            # ``visibility`` and ``author``: always the client's, never asserted.
            note_item[CL.NOTE_VISIBILITY_ATTR] = CL.NOTE_CLIENT
            note_item["author"] = AUTH.verified_caller()
            note_item["author_label"] = None
            seq = self._next_change_seq(slug)
            change = self._change_item(slug, seq, "task", base["public_id"], "upsert",
                                       int(_pyify(base["version"])),
                                       task_snapshot(self._task_dto(base)))
            event = self._event_item(
                slug, "note", note_item["created_at"], _uuid(), agent=None,
                message=f"note on {display}: {body[:120]}",
                payload={"visibility": CL.NOTE_CLIENT},
                task_pubid=base["public_id"], task_key=base.get("key"))
            return ([{"Put": {"TableName": self.table_name,
                              "Item": _serialize_for_txn(i)}}
                     for i in (note_item, change, event)], self._note_dto(note_item))

        return self._client_write(slug, ident, scope, build, "client comment",
                                  write="append_client_note")

    def add_relation(self, slug: str, ident: str, target: str, kind: str) -> str:
        meta = self._project_item(slug)
        kind_enum = RelationKind(kind)
        # BOARDS-PRE-4: a ``supersedes`` flip is version-guarded on the
        # destination, and the request carries no If-Match, so losing that guard
        # to a concurrent write is not the caller's conflict: re-read and retry,
        # the twin of Postgres blocking on the destination's row lock and then
        # proceeding against the committed row. Bounded so a pathological
        # hot-spot surfaces as a retry-safe 503 rather than spinning (the same
        # shape as ``update_epic``); re-adding an edge that now exists is a
        # destination no-op, so a client retry is safe.
        for attempt in range(_RELATION_FLIP_ATTEMPTS):
            try:
                return self._add_relation_once(slug, ident, target, kind_enum,
                                               project_pubid=meta.get("public_id"))
            except _DstFlipLost:
                if attempt + 1 < _RELATION_FLIP_ATTEMPTS:
                    _txn_backoff(attempt)  # jittered, so racers de-synchronise
        _log.warning("supersede out of attempts: project=%s dst=%s attempts=%d",
                     slug, target, _RELATION_FLIP_ATTEMPTS)
        raise BackendUnavailable(
            f"Relation to '{target}' did not commit after "
            f"{_RELATION_FLIP_ATTEMPTS} attempts (concurrent updates); retry.")

    def _add_relation_once(self, slug: str, ident: str, target: str,
                           kind_enum: RelationKind, *, project_pubid=None) -> str:
        src = self._get_task_base(slug, ident, consistent=True)
        dst = self._get_task_base(slug, target, consistent=True)
        created = _now_iso()
        rel_sk = K.relation_sk(src["public_id"], kind_enum.value, dst["public_id"])
        rel = {
            "PK": K.pk(slug),
            "SK": rel_sk,
            "type": "relation", "kind": kind_enum.value,
            "src": src["public_id"], "dst": dst["public_id"],
            "created_at": created,
        }
        # D1 (SLS-J2): a MIRROR item under the destination task's child collection,
        # written in the SAME TransactWriteItems as the forward edge, so an
        # incoming-edge query is a begins_with range read (no new GSI). It carries
        # the same fields so list_relations can render the edge from either end.
        rel_in = {
            "PK": K.pk(slug),
            "SK": K.relation_in_sk(dst["public_id"], kind_enum.value, src["public_id"]),
            "type": "relation_in", "kind": kind_enum.value,
            "src": src["public_id"], "dst": dst["public_id"],
            "created_at": created,
        }
        src_disp = src.get("key") or src["public_id"]
        dst_disp = dst.get("key") or dst["public_id"]
        # Parity with Postgres, which writes only when the edge is NEW: re-adding
        # an existing edge keeps its original ``created_at`` (any kind), and an
        # existing supersedes edge leaves the destination untouched (no second
        # version bump, no destination change entry). The edge items are still
        # re-written when the RELIN mirror is missing, so a re-POST keeps
        # healing a half-written (ghost) edge as it did before.
        rel_exists = self._get(K.pk(slug), rel_sk, consistent=True) is not None
        edge_complete = rel_exists and self._get(
            K.pk(slug), rel_in["SK"], consistent=True) is not None
        flip = kind_enum == RelationKind.supersedes and not rel_exists
        # One change for the relation's subject (source) task, written in the same
        # TransactWriteItems as the relation (plus one for the destination when
        # it is flipped, matching Postgres' two record_change calls in order).
        seq = self._next_change_seq(slug)
        change = self._change_item(
            slug, seq, "task", src["public_id"], "upsert",
            int(_pyify(src["version"])), task_snapshot(self._task_dto(src)))
        if not flip:
            edge = [] if edge_complete else [(rel, None, None, None),
                                             (rel_in, None, None, None)]
            self._transact(edge + [(change, None, None, None)])
            return f"{src_disp} {kind_enum.value} {dst_disp}"
        cur_v = int(_pyify(dst["version"]))
        # STATUSLOG-2: the destination's interval, from its item as read and
        # pinned to ``cur_v`` by the guarded Put below; a destination already
        # superseded (by another source) changes no status and writes none.
        # PORTAL-2 (reliability round 4): pin the unversioned attributes as
        # READ (the lease, Jira fields, superseded_by, client_changed_at), as
        # every other full-item task Put does, so this re-put cannot put back
        # a value written in place meanwhile (the hand-over marker the backfill
        # stamps). A lost pin cancels at ``dst_idx`` and is retried as
        # ``_DstFlipLost`` like a lost version.
        dst_pins = _unversioned_pins(dst)
        now = _now()
        clock = self._status_change(slug, dst, TaskStatus.superseded,
                                    source="supersede", now=now)
        # TIME-5: a superseded task is finished: stop every timer on it in this
        # transaction (from the destination AS READ).
        timers = self._timer_status_actions(slug, {"public_id": project_pubid},
                                            dst, TaskStatus.superseded, T.now())
        dst["status"] = TaskStatus.superseded.value
        dst["superseded_by"] = src["public_id"]
        dst["version"] = cur_v + 1
        dst["updated_at"] = now.isoformat()
        dst["owner"] = None
        dst["lease_expires_at"] = None
        dst_interval = self._apply_clock(slug, {"public_id": project_pubid}, dst, clock)
        self._apply_task_gsi(dst)
        # a0611675: the destination's epic marker moves to closed, LAST.
        marks = self._eptask_actions(dst)
        dst_seq = self._next_change_seq(slug)
        dst_change = self._change_item(
            slug, dst_seq, "task", dst["public_id"], "upsert",
            cur_v + 1, task_snapshot(self._task_dto(dst)))
        puts = [
            (rel, None, None, None),
            (rel_in, None, None, None),
            (dst, *_pinned_condition(cur_v, dst_pins)),
            (change, None, None, None),
            (dst_change, None, None, None),
            *dst_interval,
        ]
        dst_idx = next(i for i, p in enumerate(puts) if p[0] is dst)
        timer_from = len(puts)   # TIME-5: the timer actions start here
        try:
            self._transact(puts, raw=[*timers, *marks])
        except Conflict as exc:
            # Retry a lost version guard on the destination, or a transient
            # cancellation (TransactionConflict, throttling); anything else
            # (validation, an item-size limit) is a 503 at once. An empty
            # ``reasons`` (a bare ConditionalCheckFailedException) can only be
            # the one condition in this transaction, so it retries too. The
            # destination's index is looked up, not hard-coded, so adding an
            # action above it cannot silently retarget the classifier.
            reasons = getattr(exc, "cancellation_reasons", None) or []
            codes = [(r or {}).get("Code") for r in reasons]
            dst_lost = not reasons or (len(codes) > dst_idx and codes[dst_idx] == _CCF)
            # TIME-5: a lost TRUN#/entry/sentinel condition (a start or stop
            # committed first) is not the caller's either: re-read and retry.
            timer_lost = any(c == _CCF for c in codes[timer_from:])
            transient = any(c == _TXN_CONFLICT or "Throttl" in (c or "")
                            or c == "ProvisionedThroughputExceeded" for c in codes)
            if not (dst_lost or timer_lost or transient):
                raise BackendUnavailable(
                    f"Relation to '{target}' was rejected: {codes}") from exc
            raise _DstFlipLost() from exc
        return f"{src_disp} {kind_enum.value} {dst_disp}"

    def delete_relation(self, slug: str, ident: str, target: str, kind: str, *,
                        actor: str | None = None) -> bool:
        """Remove the single edge ``(src, dst, kind)`` -- the forward REL item and
        its RELIN mirror, in ONE ``TransactWriteItems`` (the delete twin of
        ``add_relation``'s write path; both items' keys are computed directly via
        ``K.relation_sk``/``K.relation_in_sk``, never a prefix sweep). Deleting
        only one direction would recreate the ghost-edge class fixed by P0
        ``a476c215`` / reconciler ``2a2875ad``.

        Idempotent: a retried delete of an already-gone edge returns ``False``
        rather than raising -- the Delete actions carry NO ``attribute_exists``
        condition, and an unconditional ``DeleteItem`` on a missing key is a
        success in DynamoDB, so a double-delete never surfaces a spurious
        ``ConditionalCheckFailed``. Raises ``NotFound`` if either ``ident`` or
        ``target`` does not resolve to a task -- a typo in ``target`` is still
        caught here, before any write is attempted.

        Gap-free (parity with Postgres, which writes nothing for a no-op
        delete): presence is checked as forward REL item OR mirror RELIN item
        OR (for ``supersedes``) the pointer still naming THIS source, and when
        ALL THREE are absent this returns ``False`` having allocated no change
        seq and written nothing at all. When ANY is present, both Delete
        actions are issued unconditionally (so a half-pair ghost -- one item
        surviving without its mirror -- is swept even though it means the
        pair was already inconsistent) plus the change entry.

        ``supersedes``: clears the destination's ``superseded_by`` pointer with
        an attribute-level ``REMOVE #sb``, conditioned only on ``#sb = :by`` --
        deliberately NOT under a ``#v = :expected`` version guard the way
        ``add_relation`` guards its SET. ``add_relation`` re-``Put``s the WHOLE
        ``dst`` item, so an unguarded write there could blindly clobber a
        concurrent change to any other field -- that needs the version guard.
        This is a targeted attribute REMOVE that touches only
        ``superseded_by``; it cannot clobber a concurrent write to a different
        attribute, and a concurrent write to the SAME attribute is exactly what
        ``#sb = :by`` already catches, so a version guard on top would be
        redundant. No version bump, no extra change entry for ``dst`` --
        ``superseded_by`` is not part of ``TaskDTO``/``task_snapshot`` on either
        backend (mirrors ``_clear_stranded_superseded_by``). Only attempted
        when the pointer still names THIS source, so a retry after the pointer
        is already cleared just skips the Update. If the ``#sb = :by``
        condition itself trips (someone else re-superseded or already cleared
        the pointer between our read and the transaction), the pointer work is
        moot -- retry ONCE with the pointer Update omitted so the two Deletes
        and the change entry still land and the caller gets 204, not a
        spurious 409. Deliberately does NOT revert ``dst``'s ``status`` off
        ``superseded`` -- see ``_clear_stranded_superseded_by`` and
        DECISIONS.md's REL-MIRROR-DELETE entry; the documented way back is an
        explicit ``POST /tasks/<id>/status``.

        The pointer Update is the ONLY conditioned action in the transaction
        (the two Deletes carry no condition; the change/event Puts carry
        none either), so a ``TransactionCanceledException`` whose
        ``CancellationReasons`` do NOT include ``ConditionalCheckFailed`` is
        NOT the pointer being re-pointed -- it is a genuine
        ``TransactionConflict``/``ThrottlingError``/etc (RES-1 P1-3, see
        ``_transact_raw``'s docstring and ``reserve_number``'s identical
        discrimination at ~line 1747). Blindly retrying with the pointer
        omitted on one of THOSE would silently drop the pointer clear and
        leave ``superseded_by`` naming a live task with no surviving edge --
        undetectable by any read path, since ``superseded_by`` is in neither
        ``TaskDTO`` nor ``task_snapshot``, and by the bulk reconciler, which
        only finds a pointer naming a GONE pubid.
        """
        self._project_item(slug)
        src = self._get_task_base(slug, ident, consistent=True)
        dst = self._get_task_base(slug, target, consistent=True)
        kind_enum = RelationKind(kind)
        rel_sk = K.relation_sk(src["public_id"], kind_enum.value, dst["public_id"])
        rel_in_sk = K.relation_in_sk(dst["public_id"], kind_enum.value, src["public_id"])
        existing = self._get(K.pk(slug), rel_sk, consistent=True)
        existing_in = self._get(K.pk(slug), rel_in_sk, consistent=True)
        removed = existing is not None
        mirror_present = existing_in is not None
        pointer_present = (kind_enum == RelationKind.supersedes
                           and dst.get("superseded_by") == src["public_id"])
        if not removed and not mirror_present and not pointer_present:
            return False

        src_disp = src.get("key") or src["public_id"]
        dst_disp = dst.get("key") or dst["public_id"]
        event_message = f"{src_disp} -{kind_enum.value}-> {dst_disp} removed"

        def _build_actions(*, include_pointer: bool):
            seq = self._next_change_seq(slug)
            change = self._change_item(
                slug, seq, "task", src["public_id"], "upsert",
                int(_pyify(src["version"])), task_snapshot(self._task_dto(src)))
            event = self._event_item(
                slug, "relation_deleted", _now().isoformat(), _uuid(), agent=actor,
                task_pubid=src["public_id"], task_key=src.get("key"),
                message=event_message)
            acts = [
                {"Delete": {"TableName": self.table_name,
                            "Key": {"PK": _ser.serialize(K.pk(slug)),
                                    "SK": _ser.serialize(rel_sk)}}},
                {"Delete": {"TableName": self.table_name,
                            "Key": {"PK": _ser.serialize(K.pk(slug)),
                                    "SK": _ser.serialize(rel_in_sk)}}},
            ]
            if include_pointer and pointer_present:
                acts.append({"Update": {
                    "TableName": self.table_name,
                    "Key": {"PK": _ser.serialize(K.pk(slug)),
                            "SK": _ser.serialize(K.task_sk(dst["public_id"]))},
                    "UpdateExpression": "REMOVE #sb",
                    "ConditionExpression": "#sb = :by",
                    "ExpressionAttributeNames": {"#sb": "superseded_by"},
                    "ExpressionAttributeValues": {
                        ":by": _ser.serialize(_ddbify(src["public_id"])),
                    },
                }})
            acts.append({"Put": {"TableName": self.table_name,
                                 "Item": _serialize_for_txn(change)}})
            acts.append({"Put": {"TableName": self.table_name,
                                 "Item": _serialize_for_txn(event)}})
            return acts

        try:
            self._transact_raw(_build_actions(include_pointer=True))
        except Conflict as exc:
            reasons = getattr(exc, "cancellation_reasons", None) or []
            codes = {(r or {}).get("Code") for r in reasons}
            # An EMPTY `reasons` here is NOT "DynamoDB Local doesn't populate
            # CancellationReasons" -- verified live, DynamoDB Local 2.5.2
            # populates it in full, one entry per TransactItems element. This
            # branch is unreachable defence: the only shape that would leave
            # `reasons` empty is a bare top-level ConditionalCheckFailedException
            # with no per-item breakdown at all, which neither backend emits
            # for a TransactWriteItems cancellation. Treating an empty
            # `reasons` as a pointer failure (falling through to the retry
            # below) is therefore defensive-only, matching reserve_number's
            # identical fallback.
            if not pointer_present or (reasons and "ConditionalCheckFailed" not in codes):
                raise
            # ONLY past the guard above -- i.e. the cancellation is provably the
            # pointer's own `#sb = :by` tripping, not a throttle/TransactionConflict.
            # Ordering here is load-bearing and was a real defect once: with this
            # short-circuit ABOVE the guard, a genuine TransactionConflict in the
            # stranded-pointer-repair case (removed=False, mirror_present=False,
            # pointer_present=True) returned False -> HTTP 204 with the pointer
            # still stranded, silently recreating the corruption the guard exists
            # to prevent -- and invisibly, since `superseded_by` is in no DTO and
            # reconcile_ghost_relations.py only finds pointers to DELETED tasks.
            if not removed and not mirror_present:
                # The pointer Update was the ONLY real work in this transaction
                # (both Deletes are no-ops on already-absent items) and it lost a
                # genuine race. Retrying with the pointer omitted would write a
                # change entry + event for a delete that removed and cleared
                # NOTHING, which Postgres never does in the same race
                # (data-reviewer P2-1 / reliability N3). Return the same
                # "nothing happened" result Postgres would.
                return False
            _log.warning(
                "delete_relation: slug=%s src=%s dst=%s kind=%s pointer Update "
                "cancelled by #sb = :by; retrying with the pointer omitted",
                slug, src["public_id"], dst["public_id"], kind_enum.value,
            )
            # The pointer was already re-pointed/cleared concurrently -- our
            # pointer work is moot. Retry ONCE, bounded, with it omitted; the
            # two Deletes + change entry + event still apply and the caller
            # gets 204.
            self._transact_raw(_build_actions(include_pointer=False))

        return removed

    def list_relations(self, slug: str, ident: str, *,
                       client_scope: str | None = None) -> list[dict]:
        self._project_item(slug)
        since = None
        if client_scope is None:
            task = self._get_task_base(slug, ident, consistent=True)
        else:
            task, _, since = self._client_task(slug, ident, client_scope,
                                               read="list_relations")
        pubid = task["public_id"]

        def hidden(other_pubid: str) -> bool:
            # ACCESS-6: an edge is listed only when its OTHER end is in scope.
            # A dangling end (no task item) cannot be shown to be in scope.
            if client_scope is None:
                return False
            other = self._get(K.pk(slug), K.task_sk(other_pubid))
            return (other is None or other.get("type") != "task"
                    or not CL.in_scope(self._effective_for(slug, other), client_scope))
        out: list[dict] = []
        # Outgoing edges: forward REL items under this task; the OTHER end is dst.
        outgoing = self._query(
            KeyConditionExpression=Key("PK").eq(K.pk(slug))
            & Key("SK").begins_with(K.relation_out_prefix(pubid)),
        )
        for r in outgoing:
            if hidden(r["dst"]):
                continue
            out.append({
                "direction": "outgoing",
                "kind": r["kind"],
                "task": self._display_for(slug, r["dst"]),
                "task_id": r["dst"],  # 21c38083: the client ident
                "created_at": _dt(r.get("created_at")),
            })
        # Incoming edges: mirror RELIN items under this task; the OTHER end is src.
        incoming = self._query(
            KeyConditionExpression=Key("PK").eq(K.pk(slug))
            & Key("SK").begins_with(K.relation_in_prefix(pubid)),
        )
        for r in incoming:
            if hidden(r["src"]):
                continue
            out.append({
                "direction": "incoming",
                "kind": r["kind"],
                "task": self._display_for(slug, r["src"]),
                "task_id": r["src"],  # 21c38083
                "created_at": _dt(r.get("created_at")),
            })
        out.sort(key=lambda e: (e["created_at"] is not None, e["created_at"]))
        if client_scope is not None:  # PORTAL-2: nothing from before the hand-over
            for e in out:
                e["created_at"] = CL.clamp_relation_time(e["created_at"], since)
        return out

    def _display_for(self, slug: str, pubid: str) -> str:
        """Display id (human key, else public_id) of a task by public_id."""
        base = self._get(K.pk(slug), K.task_sk(pubid))
        if base is None:
            return pubid
        return base.get("key") or pubid

    # ----- reservations / counters ------------------------------------- #
    def _auto_seed(self, slug: str, namespace: str, initial_value: int) -> int:
        """RES-SEED (2b): the DynamoDB twin of the Postgres ``_auto_seed`` —
        see its docstring for the full rationale. When the caller passed NO
        explicit seed and ``namespace``'s counter item does not yet exist AND
        at least one ``-``-boundary suffix of ``namespace`` (a) passes the
        free ``shaped_prefix_candidates`` shape gate (zero storage reads) and
        (b) has a matching ``<prefix>-<n>`` task key somewhere in the
        project, derive a seed from the highest such ``n``. The match is
        prefix-based and PROJECT-WIDE, never epic-scoped — there is no epic
        read here at all (an earlier revision queried epics first; dropped —
        see ``storage/base.py``'s module docstring for why).

        A no-op (returns ``initial_value`` unchanged, no reads at all) when:
        the caller supplied a non-zero ``initial_value`` (suppresses auto-seed
        entirely, taken as-is rather than ``max()``-combined); no candidate
        prefix survives the FREE shape gate (checked FIRST, before any
        storage read — a shape-rejected namespace such as ``lock:<path>`` or
        plain ``migration`` costs zero reads, not even the counter probe);
        or the counter item already exists. Purely advisory INPUT to the
        caller's single atomic ``UpdateItem``; never allocates or writes
        anything itself.

        Both DynamoDB reads here use ``ConsistentRead=True``: the counter
        probe and the task-table scan must observe THIS call's own prior
        writes (e.g. a task just created in the same request chain), and
        DynamoDB's default eventually-consistent read can lag a replica by
        enough to hand back a seed that misses a just-written task key,
        undermining the exact collision this feature exists to prevent.
        DynamoDB Local is always strongly consistent, so no test run against
        it can catch a missing ``ConsistentRead=True`` here — the same class
        of gap called out at ``dynamo.py:640-641``, ``:913``, ``:1781``.

        The task-table query's ``FilterExpression`` narrows to items whose
        ``key`` begins with one of ``candidates`` (bound via ``Attr`` —
        never a formatted expression string) — the DynamoDB twin of the
        Postgres ``LIKE '<prefix>-%'`` predicate, so both backends count the
        SAME matched population against the cap below rather than DynamoDB
        counting every task in the project regardless of prefix.

        Cost note (measured, do not overstate the short-circuits): a
        namespace that PASSES the shape gate pays this method's
        strongly-consistent counter ``GetItem`` on EVERY reservation, for the
        life of the namespace — the early returns make the RESULT
        unobservable for an established namespace, not the cost. Only a
        shape-REJECTED namespace is genuinely zero-read. Removing that
        per-call probe is the maintained-``KEYMAX#<PFX>`` follow-up.

        Raises ``Conflict`` (fail CLOSED, never a silent low seed) if the
        task-table scan exceeds ``RESERVE_AUTOSEED_MAX_ITEMS`` MATCHING
        items — the remedy it names, an explicit ``initial_value``, also
        skips the scan entirely per the paragraph above."""
        if initial_value:
            return initial_value
        candidates = shaped_prefix_candidates(namespace)
        if not candidates:
            return initial_value
        if self._get(K.pk(slug), K.counter_sk(namespace), consistent=True) is not None:
            return initial_value
        key_match = reduce(
            or_, (Attr("key").begins_with(prefix + "-") for prefix in candidates)
        )
        task_rows = self._query(
            KeyConditionExpression=Key("PK").eq(K.pk(slug))
            & Key("SK").begins_with("TASK#"),
            FilterExpression=Attr("type").eq("task") & key_match,
            ProjectionExpression="#k",
            ExpressionAttributeNames={"#k": "key"},
            ConsistentRead=True,
            max_items=RESERVE_AUTOSEED_MAX_ITEMS,
        )
        if len(task_rows) > RESERVE_AUTOSEED_MAX_ITEMS:
            raise Conflict(reserve_autoseed_scan_exceeded_message(
                namespace, RESERVE_AUTOSEED_MAX_ITEMS,
            ))
        auto_seed = max_task_key_number(
            (r.get("key") for r in task_rows), set(candidates)
        )
        if auto_seed:
            _log.info(
                "reserve_number: namespace=%s auto-seeded from matched "
                "prefix(es) %s, seed=%d", namespace, sorted(candidates), auto_seed,
            )
        return auto_seed

    def reserve_number(self, slug: str, namespace: str, *, reserved_by=None,
                       task_key=None, note=None, initial_value: int = 0,
                       idempotency_key=None,
                       serialize=None) -> IdempotentOutcome:
        self._project_item(slug)
        if idempotency_key:
            stored = self._lookup_idem(slug, "reserve", idempotency_key,
                                       consistent=True)
            if stored is not None:
                return IdempotentOutcome(replay_body=stored["response_json"],
                                         replay_status=int(stored["status_code"]))
        task_pubid = None
        if task_key:
            task_pubid = self._get_task_base(slug, task_key)["public_id"]
        initial_value = self._auto_seed(slug, namespace, initial_value)

        # Atomic, per-item serialised increment -> distinct increasing value.
        #
        # RES-SEED: the twin of the Postgres upsert's ``:seed + 1`` INSERT arm.
        # ``if_not_exists(current_value, :seed) + :one`` is still ONE atomic
        # UpdateItem (DynamoDB serialises writes per item, exactly as the plain
        # ``ADD current_value :one`` it replaces — with :seed = 0 it IS that
        # statement). ``if_not_exists`` is resolved server-side during the write,
        # so the seed is structurally unreachable once the counter item exists:
        # the expression collapses to ``current_value + 1`` and the counter
        # cannot be clobbered or rewound by a caller passing a stale seed. Two
        # racing first-callers with different seeds are serialised by the item
        # lock; the first materialises the item from its seed, the second sees a
        # live current_value and simply increments it.
        #
        # Safe-window note (SLS-13): the split "ADD counter" then
        # "TransactWriteItems(reservation + event)" cannot lose the UNIQUENESS or
        # MONOTONICITY guarantee (invariant #2): the counter ADD is serialised by
        # DynamoDB per item, so every caller reads back a distinct, strictly
        # increasing value, and the audit row is written under
        # attribute_not_exists(SK) (the UNIQUE(namespace,value) backstop). The
        # ADD cannot be folded into the TransactWriteItems because a transaction
        # returns no attribute values, so the just-allocated value could not be
        # read back to build the RES#<value> SK. The ONLY failure mode of the
        # split is a CONTIGUITY gap: if the process dies between the ADD and the
        # transact, value N is consumed without an audit row (a skipped number,
        # never a duplicate). Reservations are an append-only allocator where a
        # gap is harmless, so this window is accepted rather than closed.
        # RES-1 P1-A: the audit-row Put below is guarded by
        # attribute_not_exists(SK) (the UNIQUE(namespace,value) backstop), so it
        # can lose to a pre-existing (orphaned) reservation row that already
        # occupies the value the ADD just allocated. The ADD is already
        # committed independently of the transact (it always was — see the
        # "Safe-window note (SLS-13)" below), so simply retrying, IN-REQUEST, a
        # bounded number of times lets the FIRST call clear a shallow occupied
        # range instead of relying on the counter to self-heal only ONE step
        # per external call — matching the Postgres bounded retry.
        #
        # RES-1 P1-3: only retry on a GENUINE value collision — the audit-row
        # Put (index 0 of the transact below) failing its own
        # ``attribute_not_exists(SK)`` condition, i.e. reason code
        # ``ConditionalCheckFailed``. A cancellation for any OTHER reason
        # (``TransactionConflict``/``ThrottlingError``/
        # ``ProvisionedThroughputExceeded``/``ItemCollectionSizeLimitExceeded``/
        # ``ValidationError``) has nothing to do with the value being occupied;
        # retrying it would burn the already-committed counter ADD for
        # RESERVE_OCCUPIED_MAX_ATTEMPTS attempts and then report a 409 lying
        # about "at least N occupied values" when there may be none. An ABSENT
        # ``CancellationReasons`` (a bare ``ConditionalCheckFailedException``
        # with no per-item breakdown, which some environments can still
        # produce) is treated as a genuine collision so the local retry keeps
        # working when the detailed shape isn't available.
        for attempt in range(RESERVE_OCCUPIED_MAX_ATTEMPTS):
            # f59957e9: the same seeded increment, but a new counter is created
            # only while the project exists and is not being deleted.
            value = self._counter_bump(slug, namespace, seed=initial_value)
            now = _now_iso()

            reservation = {
                "PK": K.pk(slug), "SK": K.reservation_sk(namespace, value),
                "type": "reservation", "namespace": namespace, "value": value,
                "reserved_by": reserved_by, "task": task_pubid, "note": note,
                "created_at": now,
            }
            # Rebuilt fresh each attempt (new ts/uuid) — a retried attempt must
            # not replay a stale event id.
            ts = _now().isoformat()
            uid = _uuid()
            event = self._event_item(
                slug, "reserved", ts, uid, agent=reserved_by,
                message=f"reserved {namespace} #{value}",
                payload={"namespace": namespace, "value": value},
                task_pubid=task_pubid,
            )
            dto = ReservationDTO(namespace=namespace, value=value,
                                 reserved_by=reserved_by, note=note,
                                 created_at=_dt(now))
            # audit row + event atomically; UNIQUE(namespace,value) backstop.
            # BOARDS-PRE-2: the idempotency record is the THIRD item of the same
            # transaction (index 2), never a separate put after it, so a fault
            # after the commit cannot strand a reservation with no record.
            puts = [
                (reservation, "attribute_not_exists(SK)", None, None),
                (event, None, None, None),
            ]
            if idempotency_key and serialize is not None:
                for i, it in enumerate(self._idem_items(
                        slug, "reserve", idempotency_key, serialize(dto), 201)):
                    puts.append((it, "attribute_not_exists(SK)" if i == 0 else None,
                                 None, None))
            try:
                self._transact(puts)
            except Conflict as exc:
                if idempotency_key and serialize is not None:
                    # Checked FIRST: a same-key request that committed first
                    # cancels ours at index 2 with index 0 reporting "None",
                    # which the non-collision branch below would misreport as
                    # a 503. This attempt's counter value becomes a gap.
                    replay = self._idem_replay_after_cancel(
                        slug, "reserve", idempotency_key, exc, index=2)
                    if replay is not None:
                        return replay
                reasons = getattr(exc, "cancellation_reasons", None) or []
                reservation_reason = reasons[0].get("Code") if reasons else None
                if reasons and reservation_reason != "ConditionalCheckFailed":
                    # Not a value collision — a throttle/conflict/validation
                    # cancellation. Retrying would misdiagnose it as an
                    # occupied range and burn the counter for nothing.
                    raise BackendUnavailable(
                        f"reserve_number transact cancelled for a non-collision "
                        f"reason (namespace={namespace!r}, "
                        f"reasons={reasons!r})"
                    ) from exc
                _log.warning(
                    "reserve_number: namespace=%s attempt=%d value=%d collided "
                    "with an existing reservation; retrying",
                    namespace, attempt, value,
                )
                continue  # value already occupied by an orphaned row — retry
            return IdempotentOutcome(result=dto)

        _log.warning(
            "reserve_number: namespace=%s exhausted %d attempts (last "
            "value=%d); returning 409",
            namespace, RESERVE_OCCUPIED_MAX_ATTEMPTS, value,
        )
        raise Conflict(reserve_occupied_message(namespace, RESERVE_OCCUPIED_MAX_ATTEMPTS))

    def list_reservations(self, slug: str, namespace) -> list[ReservationDTO]:
        self._project_item(slug)
        rows = self._query(
            KeyConditionExpression=Key("PK").eq(K.pk(slug))
            & Key("SK").begins_with(K.reservation_prefix(namespace))
        )
        rows.sort(key=lambda r: (r["namespace"], int(_pyify(r["value"]))))
        return [ReservationDTO(namespace=r["namespace"],
                               value=int(_pyify(r["value"])),
                               reserved_by=r.get("reserved_by"), note=r.get("note"),
                               created_at=_dt(r["created_at"])) for r in rows]

    def list_counters(self, slug: str) -> list[CounterDTO]:
        self._project_item(slug)
        rows = self._query(
            KeyConditionExpression=Key("PK").eq(K.pk(slug))
            & Key("SK").begins_with("COUNTER#")
        )
        # The counter item is created by the atomic ADD upsert, which sets only
        # current_value; its namespace is carried in the SK (COUNTER#<ns>).
        out = [CounterDTO(namespace=r["SK"].split("#", 1)[1],
                          current_value=int(_pyify(r["current_value"])))
               for r in rows]
        out.sort(key=lambda c: c.namespace)
        return out

    # ----- resource leases (LOCK-3) ------------------------------------- #
    #
    # The exact twin of the Postgres ``resource_locks`` row: ONE item per
    # (project, resource) at PK=P#<slug>, SK=LOCK#<resource>, mutated in place by
    # conditional writes. One row <-> one item, one conditional statement <-> one
    # conditional API call — which is what makes parity nearly free here.
    #
    # No expression string is ever built from user input: ``resource`` reaches
    # DynamoDB only as a key VALUE, every attribute name goes through a #alias and
    # every value through ExpressionAttributeValues.
    #
    # `state` and `ttl` are DynamoDB reserved words, so every attribute name in
    # every lock expression goes through a #alias.

    def _next_lock_fence(self, slug: str) -> int:
        """Allocate the next monotonic fence via the SAME atomic per-item ``ADD``
        that backs collision-proof reservation, under namespace ``lock-fence``.

        The ADD is serialised by DynamoDB per item, so every caller reads back a
        distinct, strictly increasing integer. Deliberately NOT ``reserve_number``:
        that writes an audit row + an event per call (polluting GET /reservations
        and costing 2 extra WCU on every acquire) and inherits its contiguity gap.
        Never read-max-plus-one."""
        return self._counter_bump(slug, LOCK_FENCE_NAMESPACE)  # f59957e9

    def _lock_item(self, slug: str, resource: str):
        # ConsistentRead: an acquire that just lost a race must read the WINNER,
        # not a stale replica, or the 409 would name the wrong holder.
        return self._get(K.pk(slug), K.lock_sk(resource), consistent=True)

    def _lock_dto(self, it, *, now=None, is_new: bool = True) -> LockDTO:
        expires_at = _dt(it["expires_at"])
        return LockDTO(
            resource=it["resource"],
            holder=it["holder"],
            fence=int(_pyify(it["fence"])),
            state=L.effective_state(it["state"], expires_at, now),
            acquired_at=_dt(it["acquired_at"]),
            expires_at=expires_at,
            ttl_seconds=int(_pyify(it["ttl_seconds"])),
            released_at=_dt(it.get("released_at")),
            note=it.get("note"),
            is_new=is_new,
        )

    def acquire_lock(self, slug: str, resource: str, *, holder: str,
                     ttl_seconds=None, note=None, idempotency_key=None,
                     serialize=None) -> IdempotentOutcome:
        self._project_item(slug)
        # Same shared derivation as the Postgres adapter — the endpoint is scoped
        # to (holder, resource) here, not by the caller, and is a fixed 77 chars
        # so ``IDEM#<endpoint>#<key>`` stays inside the 1024-byte sort-key cap.
        idem_endpoint = L.acquire_idem_endpoint(holder, resource)
        if idempotency_key:
            stored = self._lookup_idem(slug, idem_endpoint, idempotency_key,
                                       consistent=True)
            if stored is not None:
                return IdempotentOutcome(replay_body=stored["response_json"],
                                         replay_status=int(stored["status_code"]))
        ttl = L.clamp_ttl(ttl_seconds, default=_LOCK_DEFAULT_TTL,
                          maximum=_LOCK_MAX_TTL)
        now = _now()
        now_iso = now.isoformat()
        expires = now + timedelta(seconds=ttl)
        exp_iso = expires.isoformat()

        # §4.3: a re-acquire by the SAME holder while the lease is still live must
        # return the SAME fence with an extended expiry — so read first, and only
        # burn a new fence when this will be a fresh acquire or a steal. The read
        # is an OPTIMISATION, never the safety mechanism: the conditional write
        # below is authoritative, so a racing change between the read and the
        # write can only turn this into a lost acquire (409), never a double win.
        prior = self._lock_item(slug, resource)
        reacquire = bool(
            prior is not None
            and prior.get("holder") == holder
            and L.is_live(prior.get("state", ""), _dt(prior.get("expires_at")), now)
        )
        if reacquire:
            fence = int(_pyify(prior["fence"]))
            acquired_at = prior["acquired_at"]
        else:
            fence = self._next_lock_fence(slug)
            acquired_at = now_iso

        item = {
            "PK": K.pk(slug), "SK": K.lock_sk(resource), "type": "lock",
            "resource": resource, "holder": holder, "fence": fence,
            "state": L.LOCK_ACTIVE, "acquired_at": acquired_at,
            "expires_at": exp_iso, "released_at": None,
            "ttl_seconds": ttl, "note": note if note is not None
            else (prior.get("note") if prior else None),
            # GC ONLY (dynamodb.tf:196-203). Reclaim is done INLINE by the
            # condition below; TTL deletion lags up to ~48 h and must never be
            # depended on for correctness.
            "ttl": L.expiry_epoch(expires),
        }
        # THE atomic acquire, exactly mirroring the Postgres ON CONFLICT WHERE:
        # win only if the item is absent, or not active, or expired, or already
        # ours. Of N racing callers exactly one PutItem satisfies it.
        condition = ("attribute_not_exists(PK) OR #state <> :active "
                     "OR #exp <= :now OR #holder = :holder")
        cond_names = {"#state": "state", "#exp": "expires_at", "#holder": "holder"}
        cond_values = {":active": L.LOCK_ACTIVE, ":now": now_iso, ":holder": holder}
        dto = self._lock_dto(item, now=now, is_new=not reacquire)

        def _held(exc):
            cur = self._lock_item(slug, resource)
            return LockHeld(
                resource,
                holder=cur.get("holder") if cur else None,
                expires_at=_dt(cur.get("expires_at")) if cur else None,
                fence=int(_pyify(cur["fence"])) if cur else None,
            )

        keyed = bool(idempotency_key and serialize is not None)
        # BOARDS-PRE-2: with an Idempotency-Key the SAME conditional Put rides
        # a TransactWriteItems with the idempotency record (index 1), so a
        # fault after the acquire commits can never leave a held lease with
        # no record — the retry replays the original 201 and fence instead of
        # re-acquiring as a 200 with a pushed-out expiry. f59957e9 (data-
        # reviewer F1): the keyless acquire is the same transaction without
        # the record, so it carries the META guard too and a lock can never
        # be written on a project being deleted (a reacquire bumps no fence,
        # so nothing else would stop it landing after the final sweep).
        actions = [
            {"Put": {
                "TableName": self.table_name,
                "Item": _serialize_for_txn(item),
                "ConditionExpression": condition,
                "ExpressionAttributeNames": cond_names,
                "ExpressionAttributeValues": {
                    k: _ser.serialize(_ddbify(v)) for k, v in cond_values.items()},
            }},
            *(self._idem_put_actions(slug, idem_endpoint, idempotency_key,
                                     serialize(dto), 201 if dto.is_new else 200)
              if keyed else []),
        ]
        for attempt in range(_LOCK_TXN_ATTEMPTS):
            try:
                self._transact_raw(actions)
                break
            except Conflict as exc:
                replay = (self._idem_replay_after_cancel(
                    slug, idem_endpoint, idempotency_key, exc, index=1)
                    if keyed else None)
                if replay is not None:
                    return replay
                reasons = getattr(exc, "cancellation_reasons", None) or []
                codes = [r.get("Code") for r in reasons]
                if not reasons or codes[0] == _CCF:
                    # The acquire condition itself failed: held and live by
                    # another holder — the same 409 the PutItem path raises.
                    raise _held(exc) from exc
                if _TXN_CONFLICT in codes:
                    if attempt + 1 < _LOCK_TXN_ATTEMPTS:
                        # Another transaction was in flight on one of these
                        # items (a racing acquirer). A plain PutItem would
                        # simply have been serialised; back off and retry so
                        # the outcome is decided by the condition (201 or
                        # 409), not by the collision.
                        _txn_backoff(attempt)
                        continue
                    # Out of attempts: whoever beat us almost always
                    # committed. If someone else now holds it live, that is
                    # the 409 Postgres would give; only otherwise is it 503.
                    cur = self._get(K.pk(slug), K.lock_sk(resource),
                                    consistent=True)
                    if (cur is not None and cur.get("holder") != holder
                            and L.is_live(cur.get("state", ""),
                                          _dt(cur.get("expires_at")), _now())):
                        raise _held(exc) from exc
                _log.warning("acquire_lock: transact cancelled resource=%r "
                             "reasons=%r", resource, reasons)
                raise BackendUnavailable(
                    f"acquire_lock transact cancelled (resource={resource!r}, "
                    f"reasons={reasons!r})") from exc
        # After the authoritative write: the lease is held whatever logging does.
        # ``prior`` is the SAME advisory read the reacquire test above used — the
        # conditional write, not this, decided the outcome (LOCK-7).
        # Raw item values: the helper coerces them inside its containment guard, so
        # a malformed stored fence/timestamp costs a log line, never this lease.
        L.log_acquire(
            slug, dto,
            prior_holder=(prior.get("holder") if prior else None),
            prior_fence=(prior.get("fence") if prior else None),
            prior_state=(prior.get("state") if prior else None),
            prior_expires_at=(prior.get("expires_at") if prior else None),
            now=now,
        )
        return IdempotentOutcome(result=dto)

    def renew_lock(self, slug: str, resource: str, *, holder: str, fence: int,
                   ttl_seconds=None) -> LockDTO:
        self._project_item(slug)
        ttl = L.clamp_ttl(ttl_seconds, default=_LOCK_DEFAULT_TTL,
                          maximum=_LOCK_MAX_TTL)
        now = _now()
        expires = now + timedelta(seconds=ttl)
        exp_iso = expires.isoformat()
        # ``#exp > :now`` is what stops a renew RESURRECTING an expired lease.
        try:
            resp = _retry_txn_conflict(
                self.table.update_item,
                Key={"PK": K.pk(slug), "SK": K.lock_sk(resource)},
                UpdateExpression="SET #exp = :exp, #ttl = :ttl, #gc = :gc",
                ConditionExpression=("#holder = :holder AND #fence = :fence "
                                     "AND #state = :active AND #exp > :now"),
                ExpressionAttributeNames={"#exp": "expires_at", "#ttl": "ttl_seconds",
                                          "#holder": "holder", "#fence": "fence",
                                          "#state": "state", "#gc": "ttl"},
                ExpressionAttributeValues=_ddbify({
                    ":exp": exp_iso, ":ttl": ttl, ":holder": holder,
                    ":fence": int(fence), ":active": L.LOCK_ACTIVE,
                    ":now": now.isoformat(), ":gc": L.expiry_epoch(expires),
                }),
                ReturnValues="ALL_NEW",
            )
        except ClientError as exc:
            if _is_conditional(exc):
                raise LockNotHeld(resource) from exc
            raise BackendUnavailable(str(exc)) from exc  # pragma: no cover
        except BotoCoreError as exc:  # pragma: no cover - infra
            raise BackendUnavailable(str(exc)) from exc
        dto = self._lock_dto(_pyify(resp["Attributes"]), now=now)
        L.log_renew(slug, dto)
        return dto

    def release_lock(self, slug: str, resource: str, *, holder: str,
                     fence: int) -> None:
        self._project_item(slug)
        now = _now()
        # A stored `expired` state alone proves no live lease exists: acquire_lock
        # only ever writes `active` on success, and reap_locks is the only writer
        # of `expired`, always over `active` — so admitting it here can never drop
        # a live lease, whatever holder/fence say.
        #
        # Holder AND fence must still both match, to stop a stale acquisition
        # dropping the lease its successor now owns: a steal always changes the
        # holder, and a takeover by a DIFFERENT holder always burns a strictly
        # greater fence from the atomic `lock-fence` counter. A same-holder
        # re-acquire while still live instead PRESERVES the fence (§4.3
        # heartbeat) — on this backend that decision comes from an advisory
        # GetItem before the conditional PutItem (acquire_lock, above), so it
        # can preserve the fence where Postgres's single-statement CASE would
        # burn a new one; same-holder-only, pre-existing, filed separately.
        # Either way, a preserved fence makes that generation and the one
        # before it indistinguishable to release: a duplicated or retried
        # release from an earlier work unit can drop a lease the same holder
        # has since extended. Callers must not retry a release after a timeout
        # without re-reading the lease first.
        #
        # `expired` is allowed alongside `active` so a holder whose work outran
        # its TTL still records a real `released` + `released_at` + exactly one
        # `lock_released` line, whether or not reap_locks swept it first — that
        # timing dependence was the bug (DECISIONS.md, LOCK-release-expired).
        # `released`/`broken` stay excluded: the former keeps a double release a
        # silent single-shot, the latter stops a late release erasing an admin
        # force-break's audit record.
        try:
            _retry_txn_conflict(
                self.table.update_item,
                Key={"PK": K.pk(slug), "SK": K.lock_sk(resource)},
                UpdateExpression="SET #state = :released, #rel = :now",
                ConditionExpression=("#holder = :holder AND #fence = :fence "
                                     "AND #state IN (:active, :expired)"),
                ExpressionAttributeNames={"#state": "state", "#rel": "released_at",
                                          "#holder": "holder", "#fence": "fence"},
                ExpressionAttributeValues=_ddbify({
                    ":released": L.LOCK_RELEASED, ":now": now.isoformat(),
                    ":holder": holder, ":fence": int(fence),
                    ":active": L.LOCK_ACTIVE, ":expired": L.LOCK_EXPIRED,
                }),
            )
            L.log_release(slug, resource, holder=holder, fence=fence)
            return
        except ClientError as exc:
            if not _is_conditional(exc):
                raise BackendUnavailable(str(exc)) from exc  # pragma: no cover
        except BotoCoreError as exc:  # pragma: no cover - infra
            raise BackendUnavailable(str(exc)) from exc
        # Condition failed: idempotent success UNLESS the resource is currently
        # held live by somebody else (or by a later acquisition of ours).
        cur = self._lock_item(slug, resource)
        if cur is not None and L.is_live(cur.get("state", ""),
                                         _dt(cur.get("expires_at")), now):
            raise LockNotHeld(resource)
        return

    def break_lock(self, slug: str, resource: str, *, broken_by: str,
                   reason=None) -> None:
        self._project_item(slug)
        now = _now()
        values = {":broken": L.LOCK_BROKEN, ":now": now.isoformat()}
        upd = "SET #state = :broken, #rel = :now"
        names = {"#state": "state", "#rel": "released_at"}
        if reason is not None:
            upd += ", #note = :reason"
            names["#note"] = "note"
            values[":reason"] = reason
        # Unconditional apart from existence — the admin escape hatch.
        #
        # ALL_OLD (LOCK-7) yields the VICTIM's holder/fence/expires_at for free — no
        # extra GetItem — which is the same information the Postgres RETURNING gives,
        # so both backends log the identical force-break line. It is NOT a substitute
        # for persisting ``broken_by`` on the item (task 47cf218b).
        try:
            resp = _retry_txn_conflict(
                self.table.update_item,
                Key={"PK": K.pk(slug), "SK": K.lock_sk(resource)},
                UpdateExpression=upd,
                ConditionExpression="attribute_exists(PK)",
                ExpressionAttributeNames=names,
                ExpressionAttributeValues=_ddbify(values),
                ReturnValues="ALL_OLD",
            )
        except ClientError as exc:
            if _is_conditional(exc):
                raise NotFound(f"No resource lease for '{resource}'.") from exc
            raise BackendUnavailable(str(exc)) from exc  # pragma: no cover
        except BotoCoreError as exc:  # pragma: no cover - infra
            raise BackendUnavailable(str(exc)) from exc
        victim = _pyify(resp.get("Attributes") or {})
        L.log_break(slug, resource, broken_by=broken_by,
                    previous_holder=victim.get("holder"),
                    previous_fence=victim.get("fence"),
                    previous_state=victim.get("state"),
                    previous_expires_at=victim.get("expires_at"),
                    reason=reason, now=now)

    def get_lock(self, slug: str, resource: str) -> LockDTO | None:
        self._project_item(slug)
        it = self._lock_item(slug, resource)
        return None if it is None else self._lock_dto(_pyify(it))

    def list_locks(self, slug: str, *, holder=None,
                   include_expired: bool = False) -> list[LockDTO]:
        self._project_item(slug)
        now = _now()
        # NO GSI: a project's leases are a low-cardinality begins_with range read
        # on the base partition. Holder/liveness filtering is client-side, using
        # the SAME predicate the Postgres WHERE clause pushes into SQL.
        rows = self._query(
            KeyConditionExpression=Key("PK").eq(K.pk(slug))
            & Key("SK").begins_with(K.lock_prefix())
        )
        out = []
        for r in rows:
            it = _pyify(r)
            if holder is not None and it.get("holder") != holder:
                continue
            if not include_expired and not L.is_live(
                    it["state"], _dt(it["expires_at"]), now):
                continue
            out.append(self._lock_dto(it, now=now))
        out.sort(key=lambda d: d.resource)
        return out

    def reap_locks(self, slug: str, *, now=None) -> int:
        self._project_item(slug)
        now = L.as_utc(now) or _now()
        now_iso = now.isoformat()
        rows = self._query(
            KeyConditionExpression=Key("PK").eq(K.pk(slug))
            & Key("SK").begins_with(K.lock_prefix())
        )
        reaped = 0
        # ``finally``: unlike the Postgres sweep (one all-or-nothing UPDATE), this is
        # N independent conditional writes, so a backend fault mid-loop leaves the
        # project half-swept. Reporting the partial count is what keeps the two
        # backends' observable output comparable — and the sweep is idempotent, so a
        # re-run simply finishes the job.
        try:
            # ``.get`` in the key: the sort now touches every LOCK# item before the
            # state/expiry filters below can skip it, and a hygiene sweep must not
            # KeyError on a partial/legacy item.
            for it in sorted((_pyify(r) for r in rows),
                             key=lambda i: i.get("resource", "")):
                if it.get("state") != L.LOCK_ACTIVE:
                    continue
                if _dt(it["expires_at"]) > now:
                    continue
                # Conditional so a lease re-acquired between the Query and this write
                # is never clobbered back to `expired`.
                try:
                    _retry_txn_conflict(
                        self.table.update_item,
                        Key={"PK": K.pk(slug), "SK": K.lock_sk(it["resource"])},
                        UpdateExpression="SET #state = :expired",
                        ConditionExpression="#state = :active AND #exp <= :now",
                        ExpressionAttributeNames={"#state": "state",
                                                  "#exp": "expires_at"},
                        ExpressionAttributeValues=_ddbify({
                            ":expired": L.LOCK_EXPIRED, ":active": L.LOCK_ACTIVE,
                            ":now": now_iso}),
                    )
                    reaped += 1
                except ClientError as exc:
                    if _is_conditional(exc):
                        continue
                    raise BackendUnavailable(str(exc)) from exc  # pragma: no cover
                except BotoCoreError as exc:  # pragma: no cover - infra
                    raise BackendUnavailable(str(exc)) from exc
                # Logged only for a lease this sweep actually flipped (LOCK-7), so a
                # lease re-acquired mid-sweep is never reported as stale.
                L.log_expired(slug, it["resource"], holder=it["holder"],
                              fence=it["fence"],
                              expires_at=it["expires_at"], now=now)
        finally:
            L.log_reaped(slug, reaped=reaped)
        return reaped

    # ----- audit log (ACCESS-2) ---------------------------------------- #
    # Shared rules: app/storage/audit.py; contract: the "audit log" block in
    # base.py. Item: PK=P#<slug> (or CLIENT#<id>),
    # SK=AUDIT#<entity_type>#<entity_id>#<at>#<public_id>, no GSI attribute.
    # Snapshots are stored as their canonical JSON TEXT (not a DynamoDB map):
    # a map would turn integers into Decimals and drop empty values, and the
    # text is exactly what was size-checked.
    def _audit_put(self, entry: AU.AuditEntry, *, slug: str | None = None,
                   project_public_id: str | None = None,
                   client_id: str | None = None) -> dict:
        """ONE ``Put`` action for the caller's own ``TransactWriteItems``, so
        the change and its entry commit or cancel together. Project scope needs
        ``slug`` AND the META ``project_public_id`` the caller read (readers drop
        an entry whose id no longer matches META); client scope needs only
        ``client_id``. Conditioned on ``attribute_not_exists(PK)``: an entry is
        never overwritten."""
        if (slug is None) == (client_id is None):
            raise InvalidInput("an audit entry belongs to exactly one of a "
                               "project or a client.")
        if slug is not None:
            if not project_public_id:
                raise InvalidInput("a project audit entry needs the project's public_id.")
            pk = K.pk(slug)
            scope = {"scope": AU.SCOPE_PROJECT, "project_public_id": project_public_id}
        else:
            pk = K.client_pk(CL.parse_client_id(client_id))
            scope = {"scope": AU.SCOPE_CLIENT, "client_id": CL.parse_client_id(client_id)}
        item = {
            "PK": pk,
            "SK": K.audit_sk(entry.entity_type, entry.entity_id, entry.at,
                             entry.public_id),
            "type": "audit", "public_id": entry.public_id,
            "entity_type": entry.entity_type, "entity_id": entry.entity_id,
            "action": entry.action, "actor_sub": entry.actor_sub,
            "before": entry.before_json, "after": entry.after_json,
            "at": K.interval_ts(entry.at), **scope,
        }
        return {"Put": {"TableName": self.table_name,
                        "Item": _serialize_for_txn(item),
                        "ConditionExpression": "attribute_not_exists(PK)"}}

    def list_audit_entries(self, *, project=None, client_id=None, entity_type,
                           entity_id) -> list[AuditEntryDTO]:
        kind, ident = AU.parse_scope(project, client_id)
        AU.require_entity_type(entity_type)
        if kind == AU.SCOPE_PROJECT:
            meta = self._get(K.pk(ident), K.project_sk(), consistent=True)
            if meta is None:
                raise NotFound(f"Project '{ident}' not found.")
            pk, pid = K.pk(ident), meta.get("public_id")
        else:
            cid = CL.parse_client_id(ident)
            if self._get(K.client_pk(cid), K.client_sk(), consistent=True) is None:
                raise NotFound(CL.CLIENT_NOT_FOUND)
            pk, pid = K.client_pk(cid), None
        if not AU.entity_id_ok(entity_id):
            return []
        rows = self._query(
            KeyConditionExpression=Key("PK").eq(pk) & Key("SK").begins_with(
                K.audit_entity_prefix(entity_type, entity_id)),
            ConsistentRead=True)
        out = []
        for it in rows:
            if it.get("type") != "audit" or it.get("scope") != kind:
                continue
            if kind == AU.SCOPE_PROJECT and it.get("project_public_id") != pid:
                continue  # stranded by an interrupted delete_project
            out.append(AuditEntryDTO(
                public_id=it["public_id"],
                project=ident if kind == AU.SCOPE_PROJECT else None,
                client_id=ident if kind == AU.SCOPE_CLIENT else None,
                entity_type=it["entity_type"], entity_id=it["entity_id"],
                action=it["action"], actor_sub=it["actor_sub"],
                before=json.loads(it["before"]) if it.get("before") is not None else None,
                after=json.loads(it["after"]) if it.get("after") is not None else None,
                at=_dt(it["at"])))
        return out

    # ----- milestones (SPRINT-2) ---------------------------------------- #
    # Contract: the "milestones (SPRINT-2)" block in base.py; shared rules:
    # app/storage/milestones.py; key: ``keys.milestone_sk``. Item:
    # PK=P#<slug>, SK=MILESTONE#<key>, no GSI attribute, carrying
    # ``project_public_id`` (readers drop an item whose id does not match META:
    # a leftover of an interrupted delete_project). Create is one
    # TransactWriteItems [META ConditionCheck pinning public_id, conditional
    # Put]; update is one conditional UpdateItem on the version it read.
    _MILESTONE_ATTEMPTS = 5

    @staticmethod
    def _milestone_dto(it) -> MilestoneDTO:
        due = it.get("due_date")
        return MilestoneDTO(
            public_id=it["public_id"], key=it["key"], title=it["title"],
            description=it.get("description"),
            due_date=date.fromisoformat(due) if due else None,
            state=it["state"], version=int(_pyify(it["version"])),
            created_at=_dt(it["created_at"]), updated_at=_dt(it["updated_at"]),
            created_by_sub=it.get("created_by_sub"),
            created_by_label=it.get("created_by_label"))

    def _plan_change_put(self, slug: str, entity_type: str, dto) -> dict:
        """SPRINT-15: the txn Put of a milestone's or sprint's change-feed
        upsert, appended LAST to the write's transaction (so every index a
        caller classifies a cancellation by is unchanged). A seq burnt by a
        cancelled attempt is a gap, as on every other txn writer."""
        snap = (milestone_snapshot(dto) if entity_type == "milestone"
                else sprint_snapshot(dto))
        item = self._change_item(slug, self._next_change_seq(slug), entity_type,
                                 dto.public_id, "upsert", dto.version, snap)
        return {"Put": {"TableName": self.table_name, "Item": _serialize_for_txn(item)}}

    def _milestone_meta_pid(self, slug: str) -> str:
        """The live project's ``public_id`` (consistent read), else 404."""
        T.require_slug(slug)
        meta = self._get(K.pk(slug), K.project_sk(), consistent=True)
        if meta is None:
            raise NotFound(f"Project '{slug}' not found.")
        return meta["public_id"]

    @staticmethod
    def _milestone_ok(it, pid) -> bool:
        return (it is not None and it.get("type") == "milestone"
                and it.get("project_public_id") == pid)

    def _milestone_item(self, slug: str, pid: str, ident):
        """By key first, then (canonical uuid only) by public_id; else 404."""
        if MS.key_ok(ident):
            it = self._get(K.pk(slug), K.milestone_sk(ident), consistent=True)
            if self._milestone_ok(it, pid):
                return it
        if MS.public_id_ok(ident):
            rows = self._query(
                KeyConditionExpression=Key("PK").eq(K.pk(slug))
                & Key("SK").begins_with(K.milestone_prefix()),
                FilterExpression=Attr("public_id").eq(ident),
                ConsistentRead=True)
            for it in rows:
                if self._milestone_ok(it, pid):
                    return it
        raise MS.not_found()

    def create_milestone(self, slug: str, data: dict, *, actor_sub: str | None = None,
                         actor_label: str | None = None) -> MilestoneDTO:
        clean = MS.validate_new(data)
        for attempt in range(self._MILESTONE_ATTEMPTS):
            pid = self._milestone_meta_pid(slug)
            now = _now()
            item = _strip_none({
                "PK": K.pk(slug), "SK": K.milestone_sk(clean["key"]),
                "type": "milestone", "public_id": _uuid(), "key": clean["key"],
                "title": clean["title"], "description": clean["description"],
                "due_date": (clean["due_date"].isoformat()
                             if clean["due_date"] is not None else None),
                "state": clean["state"], "version": 1,
                "created_at": now.isoformat(), "updated_at": now.isoformat(),
                "created_by_sub": MS.actor(actor_sub),
                "created_by_label": MS.actor(actor_label),
                "project_public_id": pid,
            })
            actions = [
                {"ConditionCheck": {
                    "TableName": self.table_name,
                    "Key": {"PK": _ser.serialize(K.pk(slug)),
                            "SK": _ser.serialize(K.project_sk())},
                    "ConditionExpression": "attribute_exists(PK) AND public_id = :pid",
                    "ExpressionAttributeValues": {":pid": _ser.serialize(pid)}}},
                # A leftover of a deleted project under the same slug (another
                # project_public_id) does not make the key taken.
                {"Put": {"TableName": self.table_name,
                         "Item": _serialize_for_txn(item),
                         "ConditionExpression":
                             "attribute_not_exists(PK) OR project_public_id <> :pid",
                         "ExpressionAttributeValues": {":pid": _ser.serialize(pid)}}},
            ]
            actions.append(self._plan_change_put(slug, "milestone", self._milestone_dto(item)))
            try:
                self._transact_raw(actions)
                return self._milestone_dto(item)
            except Conflict as exc:
                codes = [(r or {}).get("Code") for r in
                         (getattr(exc, "cancellation_reasons", None) or [])]
                if codes[:1] == [_CCF]:
                    raise NotFound(f"Project '{slug}' not found.") from None
                if len(codes) > 1 and codes[1] == _CCF:
                    raise MS.duplicate(clean["key"]) from None
                transient = (not codes) or any(
                    c == _TXN_CONFLICT or "Throttl" in (c or "")
                    or c == "ProvisionedThroughputExceeded" for c in codes)
                if transient and attempt + 1 < self._MILESTONE_ATTEMPTS:
                    _txn_backoff(attempt)
                    continue
                raise BackendUnavailable("Milestone was not saved; retry.") from None
        raise BackendUnavailable("Milestone was not saved; retry.")  # pragma: no cover

    def get_milestone(self, slug: str, ident: str) -> MilestoneDTO:
        pid = self._milestone_meta_pid(slug)
        return self._milestone_dto(self._milestone_item(slug, pid, ident))

    def list_milestones(self, slug: str, *, state: str | None = None) -> list[MilestoneDTO]:
        MS.require_state_filter(state)
        pid = self._milestone_meta_pid(slug)
        rows = self._query(
            KeyConditionExpression=Key("PK").eq(K.pk(slug))
            & Key("SK").begins_with(K.milestone_prefix()),
            ConsistentRead=True)
        return MS.sort_rows([self._milestone_dto(it) for it in rows
                             if self._milestone_ok(it, pid)
                             and (state is None or it.get("state") == state)])

    def update_milestone(self, slug: str, ident: str, patch: dict,
                         expected_version: str | None = None) -> MilestoneDTO:
        clean = MS.validate_patch(patch)
        for attempt in range(self._MILESTONE_ATTEMPTS):
            pid = self._milestone_meta_pid(slug)
            it = self._milestone_item(slug, pid, ident)
            read_version = int(_pyify(it["version"]))
            MS.check_version(read_version, expected_version)
            closing = (clean.get("state") == MS.STATE_CLOSED
                       and it.get("state") != MS.STATE_CLOSED)
            if closing and self._milestone_has_open_sprints(slug, pid, it["key"]):
                raise SP.milestone_has_open_sprints()
            now = _now()
            new = dict(it)
            sets, removes = ["#ver = :nv", "#upd = :upd"], []
            names = {"#ver": "version", "#upd": "updated_at", "#pid": "project_public_id"}
            vals = {":nv": read_version + 1, ":upd": now.isoformat(),
                    ":v": read_version, ":pid": pid}
            cond = "#ver = :v AND #pid = :pid"
            if closing:
                # SPRINT-3: a sprint create/retarget bumps ``sprint_epoch`` on
                # this item in its transaction, so a sprint that landed after
                # the read above fails this condition and the close re-reads.
                names["#ep"] = "sprint_epoch"
                if "sprint_epoch" in it:
                    cond += " AND #ep = :ep"
                    vals[":ep"] = it["sprint_epoch"]
                else:
                    cond += " AND attribute_not_exists(#ep)"
            for i, (k, v) in enumerate(sorted(clean.items())):
                names[f"#f{i}"] = k
                if k == "due_date" and v is not None:
                    v = v.isoformat()
                if v is None:
                    removes.append(f"#f{i}")
                    new.pop(k, None)
                else:
                    sets.append(f"#f{i} = :f{i}")
                    vals[f":f{i}"] = v
                    new[k] = v
            new["version"], new["updated_at"] = read_version + 1, now.isoformat()
            expr = "SET " + ", ".join(sets)
            if removes:
                expr += " REMOVE " + ", ".join(removes)
            dto = self._milestone_dto(new)
            # SPRINT-15: the update and its change-feed entry are one
            # transaction (index 0 is the milestone's own Update).
            upd = {"Update": {
                "TableName": self.table_name,
                "Key": {"PK": _ser.serialize(it["PK"]), "SK": _ser.serialize(it["SK"])},
                "UpdateExpression": expr, "ConditionExpression": cond,
                "ExpressionAttributeNames": names,
                "ExpressionAttributeValues": {k: _ser.serialize(_ddbify(v))
                                              for k, v in vals.items()}}}
            try:
                self._transact_raw([upd, self._plan_change_put(slug, "milestone", dto)])
                return dto
            except Conflict as exc:
                codes = self._txn_codes(exc)
                if not (codes[:1] == [_CCF] or self._transient(codes)):
                    raise BackendUnavailable("Milestone update was rejected; retry.") from None
                # Lost a race: re-read. A stale If-Match then 412s, a vanished
                # milestone 404s; an unconditional update tries again.
                if attempt + 1 < self._MILESTONE_ATTEMPTS:
                    _txn_backoff(attempt)
        # Out of attempts: a stale If-Match (or a vanished milestone) must still
        # answer 412 (404), exactly as Postgres does, never 503.
        it = self._milestone_item(slug, self._milestone_meta_pid(slug), ident)
        MS.check_version(int(_pyify(it["version"])), expected_version)
        _log.warning("milestone update out of attempts: project=%s attempts=%d",
                     slug, self._MILESTONE_ATTEMPTS)
        raise BackendUnavailable(
            f"Milestone update did not commit after {self._MILESTONE_ATTEMPTS} "
            "attempts (concurrent updates); retry.")

    # ----- sprints (SPRINT-3) ------------------------------------------- #
    # Contract: the "sprints (SPRINT-3)" block in base.py; shared rules:
    # app/storage/sprints.py; keys: ``keys.sprint_sk``/``sprint_active_sk``.
    # Item: PK=P#<slug>, SK=SPRINT#<key>, no GSI attribute, carrying
    # ``project_public_id``. Every write is one TransactWriteItems or one
    # conditional UpdateItem; a lost race re-reads (stale If-Match -> 412).
    _SPRINT_ATTEMPTS = 5

    @staticmethod
    def _sprint_dto(it) -> SprintDTO:
        def d(name):
            v = it.get(name)
            return date.fromisoformat(v) if v else None
        return SprintDTO(
            public_id=it["public_id"], key=it["key"], name=it["name"],
            goal=it.get("goal"), start_date=d("start_date"), end_date=d("end_date"),
            state=it["state"], kind=it["kind"], milestone_key=it.get("milestone_key"),
            carry_over_to=it.get("carry_over_to"), closed_at=_dt(it.get("closed_at")),
            version=int(_pyify(it["version"])), created_at=_dt(it["created_at"]),
            updated_at=_dt(it["updated_at"]), created_by_sub=it.get("created_by_sub"),
            created_by_label=it.get("created_by_label"))

    @staticmethod
    def _sprint_ok(it, pid) -> bool:
        return (it is not None and it.get("type") == "sprint"
                and it.get("project_public_id") == pid)

    def _sprint_items(self, slug: str, pid: str) -> list:
        rows = self._query(
            KeyConditionExpression=Key("PK").eq(K.pk(slug))
            & Key("SK").begins_with(K.sprint_prefix()),
            ConsistentRead=True)
        return [it for it in rows if self._sprint_ok(it, pid)]

    def _sprint_item(self, slug: str, pid: str, ident):
        if MS.key_ok(ident):
            it = self._get(K.pk(slug), K.sprint_sk(ident), consistent=True)
            if self._sprint_ok(it, pid):
                return it
        if MS.public_id_ok(ident):
            for it in self._sprint_items(slug, pid):
                if it.get("public_id") == ident:
                    return it
        raise SP.not_found()

    def _milestone_has_open_sprints(self, slug: str, pid: str, mkey: str) -> bool:
        return any(it.get("milestone_key") == mkey and it.get("kind") == SP.KIND_ITERATION
                   and it.get("state") in SP.MILESTONE_BLOCKING_STATES
                   for it in self._sprint_items(slug, pid))

    def _open_milestone_action(self, slug: str, pid: str, mkey: str) -> dict:
        """Read the milestone (404 / ``milestone_closed``) and return the txn
        Update that pins it open and bumps ``sprint_epoch`` (the close guard)."""
        m = self._get(K.pk(slug), K.milestone_sk(mkey), consistent=True)
        if not self._milestone_ok(m, pid):
            raise SP.milestone_not_found()
        if m.get("state") != MS.STATE_OPEN:
            raise SP.milestone_closed()
        return {"Update": {
            "TableName": self.table_name,
            "Key": {"PK": _ser.serialize(K.pk(slug)),
                    "SK": _ser.serialize(K.milestone_sk(mkey))},
            "UpdateExpression": "ADD #ep :one",
            "ConditionExpression": "#st = :open AND #pid = :pid",
            "ExpressionAttributeNames": {"#ep": "sprint_epoch", "#st": "state",
                                         "#pid": "project_public_id"},
            "ExpressionAttributeValues": {":one": _ser.serialize(1),
                                          ":open": _ser.serialize(MS.STATE_OPEN),
                                          ":pid": _ser.serialize(pid)}}}

    def _meta_check(self, slug: str, pid: str) -> dict:
        return {"ConditionCheck": {
            "TableName": self.table_name,
            "Key": {"PK": _ser.serialize(K.pk(slug)), "SK": _ser.serialize(K.project_sk())},
            "ConditionExpression": "attribute_exists(PK) AND public_id = :pid",
            "ExpressionAttributeValues": {":pid": _ser.serialize(pid)}}}

    @staticmethod
    def _txn_codes(exc) -> list:
        return [(r or {}).get("Code") for r in
                (getattr(exc, "cancellation_reasons", None) or [])]

    @staticmethod
    def _transient(codes) -> bool:
        return (not codes) or any(c == _TXN_CONFLICT or "Throttl" in (c or "")
                                  or c == "ProvisionedThroughputExceeded" for c in codes)

    def _new_sprint_item(self, slug, pid, now, **f) -> dict:
        return _strip_none({
            "PK": K.pk(slug), "SK": K.sprint_sk(f["key"]), "type": "sprint",
            "public_id": _uuid(), "version": 1, "created_at": now.isoformat(),
            "updated_at": now.isoformat(), "project_public_id": pid, **f})

    def create_sprint(self, slug: str, data: dict, *, actor_sub: str | None = None,
                      actor_label: str | None = None) -> SprintDTO:
        clean = SP.validate_new(data)
        for attempt in range(self._SPRINT_ATTEMPTS):
            pid = self._milestone_meta_pid(slug)
            m_action = self._open_milestone_action(slug, pid, clean["milestone"])
            now = _now()
            item = self._new_sprint_item(
                slug, pid, now, key=clean["key"], name=clean["name"], goal=clean["goal"],
                start_date=clean["start_date"].isoformat(),
                end_date=clean["end_date"].isoformat(), state=SP.PLANNED,
                kind=SP.KIND_ITERATION, milestone_key=clean["milestone"],
                created_by_sub=MS.actor(actor_sub), created_by_label=MS.actor(actor_label))
            put = {"Put": {"TableName": self.table_name, "Item": _serialize_for_txn(item),
                           "ConditionExpression":
                               "attribute_not_exists(PK) OR project_public_id <> :pid",
                           "ExpressionAttributeValues": {":pid": _ser.serialize(pid)}}}
            try:
                self._transact_raw([self._meta_check(slug, pid), m_action, put,
                                    self._plan_change_put(slug, "sprint",
                                                          self._sprint_dto(item))])
                return self._sprint_dto(item)
            except Conflict as exc:
                codes = self._txn_codes(exc)
                if codes[:1] == [_CCF]:
                    raise NotFound(f"Project '{slug}' not found.") from None
                # Milestone first, as Postgres checks it before the insert.
                if len(codes) > 1 and codes[1] == _CCF:
                    continue  # the milestone moved: re-read gives 404 / closed
                if len(codes) > 2 and codes[2] == _CCF:
                    raise SP.duplicate(clean["key"]) from None
                if self._transient(codes) and attempt + 1 < self._SPRINT_ATTEMPTS:
                    _txn_backoff(attempt)
                    continue
                raise BackendUnavailable("Sprint was not saved; retry.") from None
        raise BackendUnavailable("Sprint was not saved; retry.")

    def ensure_backlog_sprint(self, slug: str, *, actor_sub: str | None = None,
                              actor_label: str | None = None) -> SprintDTO:
        for attempt in range(self._SPRINT_ATTEMPTS):
            pid = self._milestone_meta_pid(slug)
            it = self._get(K.pk(slug), K.sprint_sk(SP.BACKLOG_KEY), consistent=True)
            if self._sprint_ok(it, pid):
                return self._sprint_dto(it)
            item = self._new_sprint_item(
                slug, pid, _now(), key=SP.BACKLOG_KEY, name=SP.BACKLOG_NAME,
                state=SP.ACTIVE, kind=SP.KIND_BACKLOG,
                created_by_sub=MS.actor(actor_sub), created_by_label=MS.actor(actor_label))
            put = {"Put": {"TableName": self.table_name, "Item": _serialize_for_txn(item),
                           "ConditionExpression":
                               "attribute_not_exists(PK) OR project_public_id <> :pid",
                           "ExpressionAttributeValues": {":pid": _ser.serialize(pid)}}}
            try:
                self._transact_raw([self._meta_check(slug, pid), put,
                                    self._plan_change_put(slug, "sprint",
                                                          self._sprint_dto(item))])
                return self._sprint_dto(item)
            except Conflict as exc:
                codes = self._txn_codes(exc)
                if codes[:1] == [_CCF]:
                    raise NotFound(f"Project '{slug}' not found.") from None
                if len(codes) > 1 and codes[1] == _CCF:
                    continue  # a concurrent first call won: read it back
                if self._transient(codes) and attempt + 1 < self._SPRINT_ATTEMPTS:
                    _txn_backoff(attempt)
                    continue
                raise BackendUnavailable("Backlog sprint was not saved; retry.") from None
        raise BackendUnavailable("Backlog sprint was not saved; retry.")

    def _import_sprint(self, slug: str, clean: dict) -> SprintDTO:
        """SPRINT-15: create an imported sprint in its document state: ONE
        transaction [META check, the milestone (open + ``sprint_epoch`` bump
        for a planned/active/closing sprint, else it exists), the sprint Put,
        the ``SPACTIVE`` guard Put for an active/closing one, the change entry].
        Index 2 failing is a duplicate key, index 3 the held active slot."""
        for attempt in range(self._SPRINT_ATTEMPTS):
            pid = self._milestone_meta_pid(slug)
            mkey = clean["milestone"]
            if clean["state"] in SP.MILESTONE_BLOCKING_STATES:
                m_action = self._open_milestone_action(slug, pid, mkey)
            else:
                m = self._get(K.pk(slug), K.milestone_sk(mkey), consistent=True)
                if not self._milestone_ok(m, pid):
                    raise SP.milestone_not_found()
                m_action = {"ConditionCheck": {
                    "TableName": self.table_name,
                    "Key": {"PK": _ser.serialize(K.pk(slug)),
                            "SK": _ser.serialize(K.milestone_sk(mkey))},
                    "ConditionExpression": "attribute_exists(PK) AND #pid = :pid",
                    "ExpressionAttributeNames": {"#pid": "project_public_id"},
                    "ExpressionAttributeValues": {":pid": _ser.serialize(pid)}}}
            now = _now()
            closed_at = clean["closed_at"] or (now if clean["state"] == SP.CLOSED else None)
            item = self._new_sprint_item(
                slug, pid, now, key=clean["key"], name=clean["name"], goal=clean["goal"],
                start_date=clean["start_date"].isoformat(),
                end_date=clean["end_date"].isoformat(), state=clean["state"],
                kind=SP.KIND_ITERATION, milestone_key=mkey,
                carry_over_to=clean["carry_over_to"],
                closed_at=closed_at.isoformat() if closed_at is not None else None)
            acts = [self._meta_check(slug, pid), m_action,
                    {"Put": {"TableName": self.table_name, "Item": _serialize_for_txn(item),
                             "ConditionExpression":
                                 "attribute_not_exists(PK) OR project_public_id <> :pid",
                             "ExpressionAttributeValues": {":pid": _ser.serialize(pid)}}}]
            slot = clean["state"] in SP.ACTIVE_SLOT_STATES
            if slot:
                acts.append({"Put": {
                    "TableName": self.table_name,
                    "Item": _serialize_for_txn({
                        "PK": K.pk(slug), "SK": K.sprint_active_sk(),
                        "type": "sprint_active", "sprint_key": clean["key"],
                        "project_public_id": pid}),
                    "ConditionExpression":
                        "attribute_not_exists(PK) OR project_public_id <> :pid",
                    "ExpressionAttributeValues": {":pid": _ser.serialize(pid)}}})
            dto = self._sprint_dto(item)
            acts.append(self._plan_change_put(slug, "sprint", dto))
            try:
                self._transact_raw(acts)
                return dto
            except Conflict as exc:
                codes = self._txn_codes(exc)
                if codes[:1] == [_CCF]:
                    raise NotFound(f"Project '{slug}' not found.") from None
                if len(codes) > 1 and codes[1] == _CCF:
                    continue   # the milestone moved: the re-read decides
                if len(codes) > 2 and codes[2] == _CCF:
                    raise SP.duplicate(clean["key"]) from None
                if slot and len(codes) > 3 and codes[3] == _CCF:
                    g = self._get(K.pk(slug), K.sprint_active_sk(), consistent=True)
                    raise SP.active_exists((g or {}).get("sprint_key")) from None
                if self._transient(codes) and attempt + 1 < self._SPRINT_ATTEMPTS:
                    _txn_backoff(attempt)
                    continue
                raise BackendUnavailable("Sprint was not saved; retry.") from None
        raise BackendUnavailable("Sprint was not saved; retry.")

    def get_sprint(self, slug: str, ident: str) -> SprintDTO:
        pid = self._milestone_meta_pid(slug)
        return self._sprint_dto(self._sprint_item(slug, pid, ident))

    def list_sprints(self, slug: str, *, state: str | None = None,
                     milestone: str | None = None) -> list[SprintDTO]:
        states = SP.require_state_filter(state)
        pid = self._milestone_meta_pid(slug)
        return SP.sort_rows([
            self._sprint_dto(it) for it in self._sprint_items(slug, pid)
            if (states is None or it.get("state") in states)
            and (milestone is None or it.get("milestone_key") == milestone)])

    def _sprint_mutate(self, slug: str, ident: str, expected_version, plan) -> SprintDTO:
        """Read, check If-Match, ``plan(dto, pid)`` -> ``(changes, extra_actions,
        extra_cond, on_fail)``, then ONE transaction [sprint Update (index 0),
        *extra]. ``on_fail(codes)`` may raise a domain error for a failed extra
        action; otherwise a lost race re-reads."""
        for attempt in range(self._SPRINT_ATTEMPTS):
            pid = self._milestone_meta_pid(slug)
            it = self._sprint_item(slug, pid, ident)
            cur = self._sprint_dto(it)
            SP.check_version(cur.version, expected_version)
            changes, extra, extra_cond, on_fail = plan(cur, pid)
            now = _now()
            changes = {**changes, "version": cur.version + 1, "updated_at": now.isoformat()}
            sets, removes = [], []
            names = {"#ver": "version", "#pid": "project_public_id"}
            vals = {":v": cur.version, ":pid": pid}
            new = dict(it)
            for i, (k, v) in enumerate(sorted(changes.items())):
                names[f"#f{i}"] = k
                if isinstance(v, date):
                    v = v.isoformat()
                if v is None:
                    removes.append(f"#f{i}")
                    new.pop(k, None)
                else:
                    sets.append(f"#f{i} = :f{i}")
                    vals[f":f{i}"] = v
                    new[k] = v
            expr = "SET " + ", ".join(sets) + (" REMOVE " + ", ".join(removes) if removes else "")
            cond = "#ver = :v AND #pid = :pid" + (f" AND ({extra_cond[0]})" if extra_cond else "")
            if extra_cond:
                names.update(extra_cond[1])
                vals.update(extra_cond[2])
            upd = {"Update": {
                "TableName": self.table_name,
                "Key": {"PK": _ser.serialize(it["PK"]), "SK": _ser.serialize(it["SK"])},
                "UpdateExpression": expr, "ConditionExpression": cond,
                "ExpressionAttributeNames": names,
                "ExpressionAttributeValues": {k: _ser.serialize(_ddbify(v))
                                              for k, v in vals.items()}}}
            try:
                self._transact_raw([upd, *extra, self._plan_change_put(
                    slug, "sprint", self._sprint_dto(new))])
                return self._sprint_dto(new)
            except Conflict as exc:
                codes = self._txn_codes(exc)
                if on_fail is not None:
                    on_fail(codes)
                if not (codes[:1] == [_CCF] or self._transient(codes)
                        or (len(codes) > 1 and _CCF in codes[1:])):
                    raise BackendUnavailable("Sprint update was rejected; retry.") from None
                if attempt + 1 < self._SPRINT_ATTEMPTS:
                    _txn_backoff(attempt)
        # Out of attempts: surface the domain answer Postgres would give (412,
        # then the state rules in ``plan``) before falling back to 503.
        pid = self._milestone_meta_pid(slug)
        last = self._sprint_dto(self._sprint_item(slug, pid, ident))
        SP.check_version(last.version, expected_version)
        plan(last, pid)
        _log.warning("sprint update out of attempts: project=%s attempts=%d",
                     slug, self._SPRINT_ATTEMPTS)
        raise BackendUnavailable(
            f"Sprint update did not commit after {self._SPRINT_ATTEMPTS} attempts "
            "(concurrent updates); retry.")

    def update_sprint(self, slug: str, ident: str, patch: dict,
                      expected_version: str | None = None) -> SprintDTO:
        clean = SP.validate_patch(patch)

        def plan(cur, pid):
            SP.check_patch_allowed(cur, clean)
            changes, extra = {}, []
            for k, v in clean.items():
                if k == "milestone":
                    extra.append(self._open_milestone_action(slug, pid, v))
                    changes["milestone_key"] = v
                else:
                    changes[k] = v
            return changes, extra, None, None
        return self._sprint_mutate(slug, ident, expected_version, plan)

    def start_sprint(self, slug: str, ident: str,
                     expected_version: str | None = None) -> SprintDTO:
        def plan(cur, pid):
            if cur.kind == SP.KIND_BACKLOG:
                raise SP.backlog_immutable()
            if cur.state != SP.PLANNED:
                raise SP.not_planned("started")
            guard = {"Put": {
                "TableName": self.table_name,
                "Item": _serialize_for_txn({
                    "PK": K.pk(slug), "SK": K.sprint_active_sk(), "type": "sprint_active",
                    "sprint_key": cur.key, "project_public_id": pid}),
                "ConditionExpression": "attribute_not_exists(PK) OR project_public_id <> :pid",
                "ExpressionAttributeValues": {":pid": _ser.serialize(pid)}}}

            def on_fail(codes):
                # Only when the sprint's OWN condition held: if it failed too,
                # this sprint moved (likely started by a racer), so re-read and
                # answer 412 / sprint_not_planned exactly as Postgres does.
                if len(codes) > 1 and codes[1] == _CCF and codes[0] != _CCF:
                    g = self._get(K.pk(slug), K.sprint_active_sk(), consistent=True)
                    raise SP.active_exists((g or {}).get("sprint_key"))
            return ({"state": SP.ACTIVE}, [guard],
                    ("#st = :planned", {"#st": "state"}, {":planned": SP.PLANNED}), on_fail)
        return self._sprint_mutate(slug, ident, expected_version, plan)

    # ----- progress (SPRINT-10) ----------------------------------------- #
    # Shared rules: app/storage/sprint_progress.py. Strong reads only: the
    # milestone's sprints (``SPRINT#`` Query), each sprint's ``SPITEM#``
    # pointers, then ConsistentRead BatchGetItem of the unique task ids,
    # projected to the status and sprint. A task is attributed by the sprint
    # its ITEM names, so a stale pointer cannot count it twice. The pointer
    # sets are read one sprint at a time, so a task moved into an EARLIER-read
    # sprint during the read would be missed: they are re-read after the
    # BatchGet and any new id is fetched, up to ``POINTER_PASSES`` passes
    # (a move is one transaction, so a task that stays in the milestone always
    # has a pointer in one of its sprints; data P1). Bounded by
    # ``READ_DEADLINE_S``, then a retry-safe 503. Read cost: about one read unit
    # per task (af20e062 would copy status onto the pointers).
    def _milestone_progress(self, slug: str, pid: str, m_item: dict):
        mkey = m_item["key"]
        sprints = [self._sprint_dto(it) for it in self._sprint_items(slug, pid)
                   if it.get("milestone_key") == mkey]
        keys = {s.key for s in sprints}
        deadline = time.monotonic() + SPG.READ_DEADLINE_S

        def pointer_ids():
            out = {}
            for s in sprints:
                if time.monotonic() > deadline:
                    raise BackendUnavailable("Progress read ran out of time; retry.")
                out.update(dict.fromkeys(self._sprint_task_pubids(slug, pid, s.key)))
            return out
        seen: dict = {}
        items = []
        for _ in range(SPG.POINTER_PASSES):
            new = [p for p in pointer_ids() if p not in seen]
            if not new:
                break
            seen.update(dict.fromkeys(new))
            items += self._batch_get_tasks(
                slug, new, projection="#ty, #st, #sk",
                names={"#ty": "type", "#st": "status", "#sk": "sprint_key"},
                deadline=deadline)
        else:
            if any(p not in seen for p in pointer_ids()):
                raise BackendUnavailable("Progress kept changing while it was read; retry.")
        tally = {}
        for it in items:
            if it.get("type") == "task" and it.get("sprint_key") in keys:
                k = (it["sprint_key"], it.get("status"))
                tally[k] = tally.get(k, 0) + 1
        return SPG.build_milestone(self._milestone_dto(m_item), sprints,
                                   [(sk, st, n) for (sk, st), n in tally.items()])

    def milestone_progress(self, slug: str, ident: str):
        pid = self._milestone_meta_pid(slug)
        return self._milestone_progress(slug, pid, self._milestone_item(slug, pid, ident))

    def sprint_progress(self, slug: str, ident: str):
        pid = self._milestone_meta_pid(slug)
        sp = self._sprint_item(slug, pid, ident)
        mkey = sp.get("milestone_key")

        def own():
            items = self._batch_get_tasks(
                slug, self._sprint_task_pubids(slug, pid, sp["key"]),
                projection="#ty, #st, #sk",
                names={"#ty": "type", "#st": "status", "#sk": "sprint_key"},
                deadline=time.monotonic() + SPG.READ_DEADLINE_S)
            return [(it.get("status"), 1) for it in items
                    if it.get("type") == "task" and it.get("sprint_key") == sp["key"]]
        if mkey:
            m = self._get(K.pk(slug), K.milestone_sk(mkey), consistent=True)
            if self._milestone_ok(m, pid):
                return SPG.build_sprint(self._sprint_dto(sp), own,
                                        self._milestone_progress(slug, pid, m))
            _log.warning("sprint progress: milestone %r of sprint %r is missing "
                         "(project=%s); milestone_progress null", mkey, sp["key"], slug)
        return SPG.build_sprint(self._sprint_dto(sp), own, None)

    # ----- sprint close / cancel with carry-over (SPRINT-9) ------------- #
    # Shared rules: app/storage/sprint_close.py (``run`` decides; ``_DynSweep``
    # does the writes). Each chunk is ONE TransactWriteItems: [ConditionCheck
    # the swept sprint is still being swept into this target, ConditionCheck
    # the target is open, then per task: the version- and sprint-guarded task
    # Update, the new pointer Put, the old pointer Delete, the history Put, and
    # per epic joining the target: its pinned Update + pointer Put; the change
    # entries last]. ``SPACTIVE`` is kept through ``closing`` and deleted in the
    # same transaction that sets ``closed``, so ``?sprint=active`` (which reads
    # the guard) matches Postgres's partial unique index at every step.
    def close_sprint(self, slug: str, ident: str, carry_over_to=None,
                     expected_version: str | None = None, *,
                     max_chunks: int | None = None,
                     confirm_cross_milestone: bool = False) -> SC_.CloseResult:
        return SC_.run(_DynSweep(self, slug, ident, SC_.CLOSE), action=SC_.CLOSE,
                       ref=SC_.parse_target(carry_over_to),
                       expected_version=expected_version,
                       budget=SC_.Budget(max_chunks=max_chunks),
                       confirm_cross_milestone=confirm_cross_milestone)

    def cancel_sprint(self, slug: str, ident: str,
                      expected_version: str | None = None, *, carry_over_to=None,
                      max_chunks: int | None = None) -> SC_.CloseResult:
        return SC_.run(_DynSweep(self, slug, ident, SC_.CANCEL), action=SC_.CANCEL,
                       ref=SC_.parse_target(carry_over_to),
                       expected_version=expected_version,
                       budget=SC_.Budget(max_chunks=max_chunks))

    # ----- rates (BILLING-2) -------------------------------------------- #
    # Contract: the "rates (BILLING-2)" block in base.py; shared rules:
    # app/storage/rates.py; keys: ``keys.rate_sk``. Item: PK=P#<slug> (or
    # CLIENT#<id>), SK=RATE#<scope_type>#<scope_id>#<kind>#<eff>#<created>#<id>,
    # no GSI attribute. Insert-only: written with its audit Put in ONE
    # TransactWriteItems [owner ConditionCheck, rate Put, audit Put (last)].
    _RATE_TXN_ATTEMPTS = 3

    @staticmethod
    def _rate_dto(it) -> RateDTO:
        return RateDTO(
            public_id=it["public_id"], scope_type=it["scope_type"],
            scope_id=it["scope_id"], rate_kind=it["rate_kind"],
            amount_minor_per_hour=int(_pyify(it["amount_minor_per_hour"])),
            currency=it["currency"], effective_from=_dt(it["effective_from"]),
            created_by_sub=it["created_by_sub"], created_at=_dt(it["created_at"]))

    @staticmethod
    def _rate_item_ok(it, pid) -> bool:
        """A rate item of the expected owner: a client rate (``pid`` None) or a
        project rate whose ``project_public_id`` matches META (one stranded by
        an interrupted ``delete_project`` is dropped, as audit readers do)."""
        if it.get("type") != "rate":
            return False
        if pid is None:
            return it.get("rate_owner") == RT.SCOPE_CLIENT
        return it.get("rate_owner") == RT.SCOPE_PROJECT and it.get("project_public_id") == pid

    def _rate_scope_client(self, slug: str, scope_type: str, scope_id: str):
        """``(meta, effective client public id or None)`` for a project/epic/task
        scope, from strongly consistent reads (CLIENT-4's rule)."""
        T.require_slug(slug)
        meta = self._get(K.pk(slug), K.project_sk(), consistent=True)
        if meta is None:
            raise NotFound(RT.not_found_message(RT.SCOPE_PROJECT, slug))
        project_cid = meta.get(CL.CLIENT_ATTR)
        if scope_type == RT.SCOPE_PROJECT:
            if meta.get("public_id") != scope_id:
                raise NotFound(RT.not_found_message(scope_type, slug))
            return meta, project_cid
        if scope_type == RT.SCOPE_EPIC:
            epics = self._query(
                KeyConditionExpression=Key("PK").eq(K.pk(slug))
                & Key("SK").begins_with("EPIC#"),
                FilterExpression=Attr("type").eq("epic") & Attr("public_id").eq(scope_id),
                ConsistentRead=True)
            if not epics:
                raise NotFound(RT.EPIC_NOT_FOUND)
            return meta, CL.effective_client_id(epics[0].get(CL.CLIENT_ATTR), None,
                                                project_cid)
        task = self._get(K.pk(slug), K.task_sk(scope_id), consistent=True)
        if task is None or task.get("type") != "task":
            raise NotFound(RT.TASK_NOT_FOUND)
        return meta, self._effective_for(slug, task)

    def create_rate(self, data: dict, *, actor_sub: str,
                    slug: str | None = None, idempotency_key=None,
                    idempotency_slug: str | None = None,
                    serialize=None) -> IdempotentOutcome:
        clean = RT.validate_new(data)
        AU.require_actor(actor_sub)
        scope_type, scope_id = clean["scope_type"], clean["scope_id"]
        idem_slug = endpoint = None
        if idempotency_key:
            # BILLING-3: replay before any scope or currency read, as Postgres.
            idem_slug = RT.idem_slug(scope_type, slug, idempotency_slug)
            T.require_slug(idem_slug)
            if self._get(K.pk(idem_slug), K.project_sk(), consistent=True) is None:
                raise NotFound(RT.not_found_message(RT.SCOPE_PROJECT, idem_slug))
            endpoint = RT.create_idem_endpoint(actor_sub, scope_type, scope_id)
            stored = self._lookup_idem(idem_slug, endpoint, idempotency_key,
                                       consistent=True)
            if stored is not None:
                return IdempotentOutcome(replay_body=stored["response_json"],
                                         replay_status=int(stored["status_code"]))
        keyed = idem_slug is not None and serialize is not None
        for attempt in range(self._RATE_TXN_ATTEMPTS):
            # Re-read and rebuild everything per attempt (ACCESS-2 rule 1).
            if scope_type == RT.SCOPE_CLIENT:
                if slug is not None:
                    raise InvalidInput("A client rate belongs to no project; "
                                       "send no project slug.")
                owner_pk = K.client_pk(scope_id)
                client = self._get(owner_pk, K.client_sk(), consistent=True)
                if client is None:
                    raise NotFound(CL.CLIENT_NOT_FOUND)
                currency, pid = client.get("currency"), None
                owner_check = {"ConditionCheck": {
                    "TableName": self.table_name,
                    "Key": {"PK": _ser.serialize(owner_pk),
                            "SK": _ser.serialize(K.client_sk())},
                    "ConditionExpression": "attribute_exists(PK)"}}
                owner_attrs = {"rate_owner": RT.SCOPE_CLIENT}
                audit_scope = {"client_id": scope_id}
            else:
                if slug is None:
                    raise InvalidInput("A project, epic or task rate needs its "
                                       "project slug.")
                meta, cid = self._rate_scope_client(slug, scope_type, scope_id)
                owner_pk, pid = K.pk(slug), meta["public_id"]
                currency = None
                if cid is not None:
                    cl = self._get(K.client_pk(cid), K.client_sk(), consistent=True)
                    currency = cl.get("currency") if cl is not None else None
                # The audit Put cannot check its scope: pin META's public_id to
                # the SAME pid given to _audit_put (ACCESS-2 rule 3).
                owner_check = {"ConditionCheck": {
                    "TableName": self.table_name,
                    "Key": {"PK": _ser.serialize(owner_pk),
                            "SK": _ser.serialize(K.project_sk())},
                    "ConditionExpression": "attribute_exists(PK) AND public_id = :pid",
                    "ExpressionAttributeValues": {":pid": _ser.serialize(pid)}}}
                owner_attrs = {"rate_owner": RT.SCOPE_PROJECT, "project_public_id": pid}
                audit_scope = {"slug": slug, "project_public_id": pid}
            RT.check_currency(clean, currency)
            now = AU.now()
            rate_id = _uuid()
            dto = RateDTO(public_id=rate_id, scope_type=scope_type, scope_id=scope_id,
                          rate_kind=clean["rate_kind"],
                          amount_minor_per_hour=clean["amount_minor_per_hour"],
                          currency=clean["currency"],
                          effective_from=clean["effective_from"] or now,
                          created_by_sub=actor_sub, created_at=now)
            item = {
                "PK": owner_pk,
                "SK": K.rate_sk(scope_type, scope_id, dto.rate_kind,
                                dto.effective_from, now, rate_id),
                "type": "rate", "public_id": rate_id, "scope_type": scope_type,
                "scope_id": scope_id, "rate_kind": dto.rate_kind,
                "amount_minor_per_hour": dto.amount_minor_per_hour,
                "currency": dto.currency,
                "effective_from": K.interval_ts(dto.effective_from),
                "created_by_sub": actor_sub, "created_at": K.interval_ts(now),
                **owner_attrs,
            }
            entry = AU.new_entry(actor_sub=actor_sub, entity_type="rate",
                                 entity_id=rate_id, action="create",
                                 after=RT.snapshot(dto), at=now)
            actions = [
                owner_check,
                {"Put": {"TableName": self.table_name,
                         "Item": _serialize_for_txn(item),
                         "ConditionExpression": "attribute_not_exists(PK)"}},
            ]
            idem_pid_index = None
            if keyed and scope_type == RT.SCOPE_CLIENT:
                # The record goes under the URL project's partition: pin that
                # project's META (as Postgres's FK does), so a record is never
                # written under a deleted or re-created slug.
                meta = self._get(K.pk(idem_slug), K.project_sk(), consistent=True)
                if meta is None:
                    raise NotFound(RT.not_found_message(RT.SCOPE_PROJECT, idem_slug))
                idem_pid_index = len(actions)
                actions.append({"ConditionCheck": {
                    "TableName": self.table_name,
                    "Key": {"PK": _ser.serialize(K.pk(idem_slug)),
                            "SK": _ser.serialize(K.project_sk())},
                    "ConditionExpression": "attribute_exists(PK) AND public_id = :pid",
                    "ExpressionAttributeValues": {
                        ":pid": _ser.serialize(meta.get("public_id"))}}})
            idem_index = len(actions)
            if keyed:
                # In the SAME transaction, BEFORE the audit Put (BILLING-2's
                # obligation); the main record's index is fixed.
                actions += self._idem_put_actions(idem_slug, endpoint,
                                                  idempotency_key, serialize(dto), 201)
            actions.append(self._audit_put(entry, **audit_scope))  # LAST (ACCESS-2)
            try:
                self._transact_raw(actions)
                return IdempotentOutcome(result=dto)
            except Conflict as exc:
                if keyed:
                    # A same-key create committed first: replay it, never 503.
                    replay = self._idem_replay_after_cancel(
                        idem_slug, endpoint, idempotency_key, exc, index=idem_index)
                    if replay is not None:
                        return replay
                codes = [(r or {}).get("Code") for r in
                         (getattr(exc, "cancellation_reasons", None) or [])]
                if (idem_pid_index is not None and len(codes) > idem_pid_index
                        and codes[idem_pid_index] == "ConditionalCheckFailed"):
                    raise NotFound(RT.not_found_message(
                        RT.SCOPE_PROJECT, idem_slug)) from None
                if codes[:1] == ["ConditionalCheckFailed"]:
                    # The OWNER (project META / client META) went away between
                    # the read and the write: the same message Postgres gives
                    # for its FK failure on the same race.
                    raise NotFound(RT.not_found_message(
                        RT.SCOPE_CLIENT if slug is None else RT.SCOPE_PROJECT,
                        slug)) from None
                # The audit Put is always the LAST action (ACCESS-2 rule 3), so
                # classify it by position, not by a fixed index.
                audit_idx = len(actions) - 1
                if len(codes) > audit_idx and codes[audit_idx] == "ConditionalCheckFailed":
                    _log.error("rate audit Put refused (entry %s): never retried",
                               entry.public_id)
                    raise BackendUnavailable(
                        "Rate was not saved (audit entry refused); retry.") from None
                transient = any(c == _TXN_CONFLICT or "Throttl" in (c or "")
                                or c == "ProvisionedThroughputExceeded" for c in codes)
                if transient and attempt + 1 < self._RATE_TXN_ATTEMPTS:
                    _txn_backoff(attempt)
                    continue
                raise BackendUnavailable("Rate was not saved; retry.") from None
        raise BackendUnavailable("Rate was not saved; retry.")  # pragma: no cover

    def _rate_owner(self, project, client_id):
        """``(pk, pid)`` of a rate owner that exists, else ``NotFound``."""
        kind, ident = AU.parse_scope(project, client_id)
        if kind == AU.SCOPE_PROJECT:
            T.require_slug(ident)
            meta = self._get(K.pk(ident), K.project_sk(), consistent=True)
            if meta is None:
                raise NotFound(RT.not_found_message(RT.SCOPE_PROJECT, ident))
            return K.pk(ident), meta.get("public_id")
        cid = CL.parse_client_id(ident)
        if self._get(K.client_pk(cid), K.client_sk(), consistent=True) is None:
            raise NotFound(CL.CLIENT_NOT_FOUND)
        return K.client_pk(cid), None

    def list_rates(self, *, project=None, client_id=None, scope_type=None,
                   scope_id=None, rate_kind=None) -> list[RateDTO]:
        pk, pid = self._rate_owner(project, client_id)
        if scope_type is not None:
            RT.require_scope_type(scope_type)
        if scope_id is not None:
            if scope_type is None:
                raise InvalidInput("scope_id needs scope_type.")
            if not RT.scope_id_ok(scope_id):
                return []
        if rate_kind is not None:
            RT.require_kind(rate_kind)
        rows = self._query(
            KeyConditionExpression=Key("PK").eq(pk) & Key("SK").begins_with(
                K.rate_scope_prefix(scope_type, scope_id)),
            ConsistentRead=True)
        return RT.sort_rows([self._rate_dto(it) for it in rows
                             if self._rate_item_ok(it, pid)
                             and (rate_kind is None or it.get("rate_kind") == rate_kind)])

    def _latest_rate(self, pk: str, pid, scope_type: str, scope_id: str,
                     rate_kind: str, at) -> RateDTO | None:
        """Newest item of one series with ``effective_from <= at``: a reverse
        ``SK BETWEEN`` range read, paged until the first item that belongs to
        the live owner (stranded items are skipped, never returned)."""
        kwargs = {
            "KeyConditionExpression": Key("PK").eq(pk) & Key("SK").between(
                K.rate_series_prefix(scope_type, scope_id, rate_kind),
                K.rate_series_upto(scope_type, scope_id, rate_kind, at)),
            "ScanIndexForward": False, "ConsistentRead": True, "Limit": 10,
        }
        while True:
            try:
                resp = self.table.query(**kwargs)
            except (ClientError, BotoCoreError) as exc:  # pragma: no cover - infra
                raise BackendUnavailable(str(exc)) from exc
            for it in resp.get("Items", []):
                if self._rate_item_ok(it, pid):
                    return self._rate_dto(it)
            lek = resp.get("LastEvaluatedKey")
            if not lek:
                return None
            kwargs["ExclusiveStartKey"] = lek

    def resolve_rate(self, slug: str, *, rate_kind: str, at, task_id=None,
                     epic_id=None, client_id=None) -> RateDTO | None:
        RT.require_kind(rate_kind)
        at = RT.require_at(at)
        task_id = RT.require_optional_id(task_id, "task_id")
        epic_id = RT.require_optional_id(epic_id, "epic_id")
        client_id = RT.require_optional_id(client_id, "client_id")
        T.require_slug(slug)
        meta = self._get(K.pk(slug), K.project_sk(), consistent=True)
        if meta is None:
            raise NotFound(RT.not_found_message(RT.SCOPE_PROJECT, slug))
        pid = meta["public_id"]
        if client_id is not None and self._attachment(slug, client_id, pid) is None:
            raise InvalidInput(RT.RATE_CLIENT_NOT_ATTACHED)
        for scope_type, scope_id in RT.chain(task_id=task_id, epic_id=epic_id,
                                            project_id=pid, client_id=client_id):
            if scope_type == RT.SCOPE_CLIENT:
                hit = self._latest_rate(K.client_pk(scope_id), None, scope_type,
                                        scope_id, rate_kind, at)
            else:
                hit = self._latest_rate(K.pk(slug), pid, scope_type, scope_id,
                                        rate_kind, at)
            if hit is not None:
                return hit
        return None

    # ----- change-log (UI-DELTA) --------------------------------------- #
    def _next_change_seq(self, slug: str) -> int:
        """Allocate the next per-project change ``seq`` via the SAME atomic counter
        ``ADD`` that backs collision-proof reservation (namespace ``changelog``).
        The per-item ADD is serialised by DynamoDB, so every caller reads back a
        distinct, strictly increasing integer — never read-max-plus-one, and the
        same cursor semantics as the Postgres counter."""
        return self._counter_bump(slug, CHANGELOG_NAMESPACE)

    def _next_change_seqs(self, slug: str, n: int) -> list[int]:
        """SPRINT-9: ``n`` consecutive change seqs from ONE atomic ``ADD :n``
        (the same counter as ``_next_change_seq``), for a transaction that
        writes several change entries."""
        last = self._counter_bump(slug, CHANGELOG_NAMESPACE, n=n)
        return list(range(last - n + 1, last + 1))

    def _counter_bump(self, slug: str, namespace: str, *, seed: int | None = None,
                      n: int = 1) -> int:
        """Atomically increment the ``COUNTER#<namespace>`` item and return the
        new value: one UpdateItem, serialised by DynamoDB per item, so every
        caller gets a distinct, strictly increasing integer.

        f59957e9 (9b93739f, 6c656fed): the UpdateItem requires the counter to
        EXIST. An unconditional ADD would recreate a counter that a running
        delete_project has already swept, and a project re-created on the slug
        would start from the old count. An absent counter is created by a Put
        (``attribute_not_exists(PK)``) in a transaction, which ``_transact_raw``
        guards on META, so it is never created on a deleting or deleted project
        (``NotFound``). Losing the create to a racing caller just ADDs again.

        ``seed`` (RES-SEED, reservations only) is the value a NEW counter starts
        from, as ``if_not_exists(current_value, :seed) + 1`` did: the first value
        is ``seed + 1``, and an existing counter ignores it."""
        assert n == 1 or seed is None, "a seeded counter bumps by one"
        key = {"PK": K.pk(slug), "SK": K.counter_sk(namespace)}
        if seed is None:
            expr, values, first = "ADD current_value :one", {":one": n}, n
        else:
            expr = "SET current_value = if_not_exists(current_value, :seed) + :one"
            values, first = {":one": 1, ":seed": seed}, seed + 1
        for _attempt in range(_COUNTER_CREATE_ATTEMPTS):
            try:
                # reviewer P2-3: the counter is now also written by a
                # transaction (its create), so a plain write can meet
                # TransactionConflictException; retried, never a 503.
                resp = _retry_txn_conflict(
                    self.table.update_item,
                    Key=key, UpdateExpression=expr,
                    ConditionExpression="attribute_exists(PK)",
                    ExpressionAttributeValues=_ddbify(values),
                    ReturnValues="UPDATED_NEW",
                )
                return int(_pyify(resp["Attributes"]["current_value"]))
            except ClientError as exc:
                if not _is_conditional(exc):
                    raise BackendUnavailable(str(exc)) from exc
            except BotoCoreError as exc:  # pragma: no cover - infra
                raise BackendUnavailable(str(exc)) from exc
            try:
                self._send_txn([{"Put": {
                    "TableName": self.table_name,
                    "Item": _serialize_for_txn({**key, "current_value": first}),
                    "ConditionExpression": "attribute_not_exists(PK)",
                }}])
                return first
            except Conflict:
                continue  # created meanwhile: increment it
        raise BackendUnavailable(
            f"Counter '{namespace}' kept changing while being created; retry.")

    def _change_item(self, slug, seq, entity_type, entity_pubid, op,
                     version=None, snapshot=None):
        """Build a change item: base SK CHANGE#<padded seq> (numeric range read) +
        GSI7 keys (ascending seq feed). ``snapshot`` is the lean upsert DTO or None
        for a delete tombstone."""
        return {
            "PK": K.pk(slug), "SK": K.change_sk(seq), "type": "change",
            "seq": seq, "entity_type": entity_type, "entity_pubid": entity_pubid,
            "op": op, "version": version, "occurred_at": _now_iso(),
            "snapshot": snapshot,
            "GSI7PK": K.gsi7_changes_pk(slug), "GSI7SK": K.gsi7_sk(seq),
        }

    def _change_dto(self, it) -> ChangeDTO:
        v = it.get("version")
        snap = it.get("snapshot")
        return ChangeDTO(
            seq=int(_pyify(it["seq"])), entity_type=it["entity_type"],
            entity_pubid=it["entity_pubid"], op=it["op"],
            version=int(_pyify(v)) if v is not None else None,
            occurred_at=_dt(it["occurred_at"]),
            snapshot=_pyify(snap) if snap is not None else None,
        )

    def changes_head(self, slug: str) -> int:
        """Highest change ``seq`` for the project (0 when none). One descending
        base-table range read (CHANGE# is already in numeric seq order)."""
        self._project_item(slug)
        rows = self._query_first(
            1,
            KeyConditionExpression=Key("PK").eq(K.pk(slug))
            & Key("SK").begins_with(K.change_prefix()),
            ScanIndexForward=False,
        )
        return int(_pyify(rows[0]["seq"])) if rows else 0

    def list_changes(self, slug: str, since: int, limit: int) -> list[ChangeDTO]:
        """Change entries with ``seq > since`` ascending, via GSI7 (its HTTP
        endpoint lands in UI-DELTA-5). Zero-padded GSI7SK == numeric seq order."""
        self._project_item(slug)
        rows = self._query_first(
            limit,
            IndexName=K.GSI7,
            KeyConditionExpression=Key("GSI7PK").eq(K.gsi7_changes_pk(slug))
            & Key("GSI7SK").gt(K.gsi7_sk(since)),
            ScanIndexForward=True,
        )
        return [self._change_dto(r) for r in rows]

    def changes_heads_for(self, slugs: list[str]) -> dict[str, dict]:
        """Batched head map (UI-DELTA-10): ``{slug: {cursor, min_retained_seq}}`` for
        each EXISTING project in ``slugs`` (unknown slugs omitted). Per slug it reuses
        the exact single-project reads — ``changes_head`` (the cheap descending base-
        table read, 0 when empty) and the lowest retained ``seq`` for the watermark —
        so a slug's value is byte-identical to the single ``/changes/head`` endpoint's.
        Bounded by the caller's already isolation-scoped visible-project list, so the
        fan-out over existing indexes needs no new GSI (reuses GSI7/base reads)."""
        result: dict[str, dict] = {}
        for slug in slugs:
            try:
                cursor = self.changes_head(slug)
                first = self.list_changes(slug, 0, 1)
            except NotFound:
                continue
            result[slug] = {
                "cursor": cursor,
                "min_retained_seq": (first[0].seq - 1) if first else 0,
            }
        return result

    # ----- events / notes-feed / decisions ----------------------------- #
    def _event_item(self, slug, event_type, ts, uid, *, agent=None, message=None,
                    payload=None, task_pubid=None, task_key=None,
                    agent_sub=AUTH.DERIVE):
        # L8 (ACCESS-7): ``agent`` is stored as asserted (unchanged) and the
        # verified caller's sub is ``agent_sub`` (storage.authorship): the one
        # chokepoint for every DynamoDB event, as log_event is on Postgres.
        return {
            "PK": K.pk(slug), "SK": K.event_sk(ts, uid), "type": "event",
            "event_type": event_type, "agent": agent,
            "agent_sub": AUTH.event_agent_sub(agent_sub),
            "message": message,
            "payload": payload or {}, "task_pubid": task_pubid,
            "task_key": task_key, "created_at": ts,
            "GSI4PK": K.gsi4_feed_pk(slug, K.FEED_EVENT), "GSI4SK": K.gsi4_sk(ts, uid),
        }

    def _emit_event(self, slug, event_type, *, agent=None, message=None,
                    payload=None, task_pubid=None, task_key=None):
        ts = _now().isoformat()
        uid = _uuid()
        try:
            self._put(self._event_item(slug, event_type, ts, uid, agent=agent,
                                       message=message, payload=payload,
                                       task_pubid=task_pubid, task_key=task_key))
        except (NotFound, BackendUnavailable) as exc:
            # f59957e9 (data-reviewer P3, reliability R2): every caller emits
            # AFTER its own write committed. Failing the request now (a delete
            # marked the project in between, or META stayed contended past the
            # guard's resends) would answer 404/503 for a write that happened,
            # and a retried note would be posted twice. So the event is best
            # effort here; the drop is logged.
            _log.warning("%s", json.dumps({"guard_event": "event_dropped",
                                           "project": slug, "event_type": event_type,
                                           "reason": type(exc).__name__}))

    def _event_dto(self, it) -> EventDTO:
        return EventDTO(event_type=it["event_type"], agent=it.get("agent"),
                        task_pubid=it.get("task_pubid"), message=it.get("message"),
                        payload=_pyify(it.get("payload", {})),
                        created_at=_dt(it["created_at"]),
                        agent_sub=it.get("agent_sub"))

    def create_event(self, slug: str, data: dict, *, agent_sub=AUTH.DERIVE) -> EventDTO:
        self._project_item(slug)
        task_pubid = task_key = None
        if data.get("task_key"):
            base = self._get_task_base(slug, data["task_key"])
            task_pubid, task_key = base["public_id"], base.get("key")
        ts = _now().isoformat()
        uid = _uuid()
        item = self._event_item(slug, data["event_type"], ts, uid,
                                agent=data.get("agent"), message=data.get("message"),
                                payload=data.get("payload") or {},
                                task_pubid=task_pubid, task_key=task_key,
                                agent_sub=agent_sub)
        self._put(item)
        return self._event_dto(item)

    def list_events(self, slug: str, flt: dict) -> list[EventDTO]:
        self._project_item(slug)
        task_pubid = None
        if "task" in flt:
            task_pubid = self._get_task_base(slug, flt["task"])["public_id"]
        offset, limit = flt["offset"], flt["limit"]
        has_filter = (
            "event_type" in flt or "agent" in flt or task_pubid is not None
        )
        query = dict(
            IndexName=K.GSI4,
            KeyConditionExpression=Key("GSI4PK").eq(
                K.gsi4_feed_pk(slug, K.FEED_EVENT)),
            ScanIndexForward=False,
        )
        # GSI4 is already newest-first; with no post-filter we only need the top
        # (offset+limit) items, so push Limit into DynamoDB instead of reading the
        # whole feed partition. A filtered query must read it all (Limit applies
        # before FilterExpression).
        rows = (self._query(**query) if has_filter
                else self._query_first(offset + limit, **query))

        def keep(r):
            if "event_type" in flt and r.get("event_type") != flt["event_type"]:
                return False
            if "agent" in flt and r.get("agent") != flt["agent"]:
                return False
            if task_pubid is not None and r.get("task_pubid") != task_pubid:
                return False
            return True

        rows = [r for r in rows if keep(r)]
        rows = rows[offset:offset + limit]
        return [self._event_dto(r) for r in rows]

    def list_project_notes(self, slug: str, flt: dict) -> list[ProjectNoteDTO]:
        self._project_item(slug)
        scope = flt["scope"]
        want_task = scope in ("task", "all") and "epic" not in flt
        want_epic = scope in ("epic", "all") and "task" not in flt
        task_display = None
        if "task" in flt:
            base = self._get_task_base(slug, flt["task"])
            task_display = base.get("key") or base["public_id"]

        offset, limit = flt["offset"], flt["limit"]
        cap = offset + limit
        has_filter = (
            "author" in flt or "epic" in flt or "since" in flt
            or task_display is not None
        )

        def _feed(kind):
            # Each GSI4 feed partition is newest-first; unfiltered, the global top
            # `cap` after merge must come from each partition's own top `cap`, so
            # push Limit and skip reading the whole partition on large projects.
            q = dict(
                IndexName=K.GSI4,
                KeyConditionExpression=Key("GSI4PK").eq(
                    K.gsi4_feed_pk(slug, kind)),
                ScanIndexForward=False,
            )
            return self._query(**q) if has_filter else self._query_first(cap, **q)

        rows = []
        if want_task:
            rows += _feed(K.FEED_TASK_NOTE)
        if want_epic:
            rows += _feed(K.FEED_EPIC_NOTE)

        def keep(r):
            if "author" in flt and not AUTH.matches(flt["author"], r.get("author"),
                                                    r.get("author_label")):
                return False
            if task_display is not None and r.get("task") != task_display:
                return False
            if "epic" in flt and r.get("epic") != flt["epic"]:
                return False
            if "since" in flt and _dt(r["created_at"]) < flt["since"]:
                return False
            return True

        rows = [r for r in rows if keep(r)]
        rows.sort(key=lambda r: r["created_at"], reverse=True)
        rows = rows[offset:offset + limit]
        return [ProjectNoteDTO(scope=r["scope"], task=r.get("task"),
                               epic=r.get("epic"), author=r.get("author"),
                               body=r["body"], created_at=_dt(r["created_at"]),
                               visibility=CL.stored_note_visibility(
                                   r.get(CL.NOTE_VISIBILITY_ATTR)),
                               author_label=r.get("author_label"))
                for r in rows]

    def iter_project_notes(self, slug: str, scope: str):
        """Single O(n) pass over the merged note feed for ``scope``. Each GSI4 feed
        partition is read with ONE ``_query`` continuation walk (no ``cap``/offset
        re-read), so the whole pass is O(n) — unlike offset-paging
        ``list_project_notes`` to completion, which grows the pushed ``Limit`` each
        page (O(n^2))."""
        self._project_item(slug)
        kinds = []
        if scope in ("task", "all"):
            kinds.append(K.FEED_TASK_NOTE)
        if scope in ("epic", "all"):
            kinds.append(K.FEED_EPIC_NOTE)
        for kind in kinds:
            rows = self._query(
                IndexName=K.GSI4,
                KeyConditionExpression=Key("GSI4PK").eq(K.gsi4_feed_pk(slug, kind)),
                ScanIndexForward=False,
            )
            for r in rows:
                yield ProjectNoteDTO(
                    scope=r["scope"], task=r.get("task"), epic=r.get("epic"),
                    author=r.get("author"), body=r["body"],
                    created_at=_dt(r["created_at"]),
                    visibility=CL.stored_note_visibility(
                        r.get(CL.NOTE_VISIBILITY_ATTR)),
                    author_label=r.get("author_label"),
                )

    def list_decisions(self, slug: str) -> list[DecisionDTO]:
        self._project_item(slug)
        rows = self._query(
            KeyConditionExpression=Key("PK").eq(K.pk(slug))
            & Key("SK").begins_with("DEC#")
        )
        rows.sort(key=lambda r: r["created_at"], reverse=True)
        return [self._decision_dto(r) for r in rows]

    def _decision_dto(self, it) -> DecisionDTO:
        return DecisionDTO(public_id=it["public_id"], key=it.get("key"),
                           title=it["title"], decision=it["decision"],
                           context=it.get("context"),
                           consequences=it.get("consequences"),
                           agent=it.get("agent"), created_at=_dt(it["created_at"]))

    def create_decision(self, slug: str, data: dict) -> DecisionDTO:
        self._project_item(slug)
        data = dict(data)
        task_key = data.pop("task_key", None)
        task_pubid = None
        if task_key:
            base = self._get_task_base(slug, task_key)
            task_pubid = base["public_id"]
        ts = _now().isoformat()
        uid = _uuid()
        item = {
            "PK": K.pk(slug), "SK": K.decision_sk(ts, uid), "type": "decision",
            "public_id": _uuid(), "key": data.get("key"), "title": data["title"],
            "decision": data["decision"], "context": data.get("context"),
            "consequences": data.get("consequences"), "agent": data.get("agent"),
            "task": task_pubid, "created_at": ts,
        }
        self._put(item)
        self._emit_event(slug, "decision", agent=data.get("agent"),
                         task_pubid=task_pubid,
                         message=f"decision: {data['title']}")
        return self._decision_dto(item)

    # ----- chains ------------------------------------------------------ #
    def _chain_run_item(self, slug, run_pubid):
        item = self._get(K.pk(slug), K.chain_run_sk(run_pubid))
        if item is None:
            raise NotFound(f"Chain run '{run_pubid}' not found.")
        return item

    def _chain_run_dto(self, slug, run) -> ChainRunDTO:
        steps = self._query(
            KeyConditionExpression=Key("PK").eq(K.pk(slug))
            & Key("SK").begins_with(K.chain_step_prefix(run["public_id"]))
        )
        steps.sort(key=lambda s: int(_pyify(s.get("step_order", 0))))
        return ChainRunDTO(
            public_id=run["public_id"], status=run["status"],
            started_by=run.get("started_by"), started_at=_dt(run["started_at"]),
            finished_at=_dt(run.get("finished_at")),
            steps=[self._chain_step_dto(s) for s in steps],
        )

    def _chain_step_dto(self, s) -> ChainStepDTO:
        return ChainStepDTO(step_name=s["step_name"],
                            step_order=int(_pyify(s.get("step_order", 0))),
                            agent=s.get("agent"), status=s["status"],
                            skip_justification=s.get("skip_justification"),
                            output_ref=s.get("output_ref"))

    def create_chain_run(self, slug: str, ident: str, started_by) -> ChainRunDTO:
        self._project_item(slug)
        base = self._get_task_base(slug, ident, consistent=True)
        run_pubid = _uuid()
        item = {
            "PK": K.pk(slug), "SK": K.chain_run_sk(run_pubid), "type": "chain_run",
            "public_id": run_pubid, "task": base["public_id"],
            "started_by": started_by, "status": "running",
            "started_at": _now_iso(), "finished_at": None,
        }
        self._put(item)
        self._emit_event(
            slug, "chain_run", agent=started_by, task_pubid=base["public_id"],
            task_key=base.get("key"),
            message=f"chain run started for {base.get('key') or base['public_id']}",
            payload={"run": run_pubid})
        return self._chain_run_dto(slug, item)

    def list_chain_runs(self, slug: str, task_ident=None, *, limit=200,
                        offset=0) -> list[ChainRunDTO]:
        self._project_item(slug)
        task_pubid = None
        if task_ident is not None:
            task_pubid = self._get_task_base(slug, task_ident)["public_id"]
        # The CRUN# collection holds runs + their step children; the type filter
        # forces a full-partition read, so we sort/paginate client-side and only
        # materialise steps (a per-run query in _chain_run_dto) for the page.
        rows = self._query(
            KeyConditionExpression=Key("PK").eq(K.pk(slug))
            & Key("SK").begins_with(K.chain_run_prefix()),
            FilterExpression=Attr("type").eq("chain_run"),
        )
        if task_pubid is not None:
            rows = [r for r in rows if r.get("task") == task_pubid]
        # started_at desc, public_id as a stable tie-break for same-instant runs.
        rows.sort(key=lambda r: (r["started_at"], r["public_id"]), reverse=True)
        rows = rows[offset:offset + limit]
        return [self._chain_run_dto(slug, r) for r in rows]

    def get_chain_run(self, slug: str, run_pubid: str) -> ChainRunDTO:
        self._project_item(slug)
        return self._chain_run_dto(slug, self._chain_run_item(slug, run_pubid))

    def update_chain_run(self, slug: str, run_pubid: str, status) -> ChainRunDTO:
        self._project_item(slug)
        run = self._chain_run_item(slug, run_pubid)
        if status is not None:
            run["status"] = status
            if status in ("passed", "failed", "aborted"):
                run["finished_at"] = _now_iso()
        self._put(run)
        return self._chain_run_dto(slug, run)

    def upsert_chain_step(self, slug: str, run_pubid: str, step_name: str,
                          data: dict) -> ChainStepDTO:
        self._project_item(slug)
        run = self._chain_run_item(slug, run_pubid)
        item = {
            "PK": K.pk(slug), "SK": K.chain_step_sk(run_pubid, step_name),
            "type": "chain_step", "run": run_pubid, "step_name": step_name,
            "step_order": data["step_order"], "agent": data.get("agent"),
            "status": data["status"],
            "skip_justification": data.get("skip_justification"),
            "output_ref": data.get("output_ref"),
        }
        self._put(item)
        self._emit_event(
            slug, "chain_step", agent=data.get("agent"),
            task_pubid=run.get("task"),
            message=f"chain step {step_name} -> {data['status']}",
            payload={"run": run_pubid, "step": step_name, "status": data["status"]})
        return self._chain_step_dto(item)

    # ----- idempotency ------------------------------------------------- #
    # BOARDS-PRE-2: there is deliberately NO standalone "store" helper any more.
    # The record used to be a separate PutItem after the main write committed, so
    # a timeout between the two left the effect with no record and a retry
    # repeated it (a SECOND claimed task, a second burned number). Every guarded
    # write now appends ``_idem_put_action`` to its OWN TransactWriteItems, the
    # same all-or-nothing the Postgres adapter gets from one DB transaction.
    def _lookup_idem(self, slug, endpoint, key, *, consistent=False):
        item = self._get(K.pk(slug), K.idempotency_sk(endpoint, key),
                         consistent=consistent)
        if item is None:
            return None
        if "response_z" in item:
            blob = bytes(_bin(item["response_z"]))
            for n in range(1, int(_pyify(item.get("parts", 1)))):
                part = self._get(K.pk(slug), _idem_part_sk(endpoint, key, n),
                                 consistent=consistent)
                if part is None:  # pragma: no cover - parts commit atomically
                    raise BackendUnavailable(
                        f"idempotency record part {n} missing ({endpoint!r})")
                blob += bytes(_bin(part["data"]))
            item["response_json"] = json.loads(zlib.decompress(blob).decode("utf-8"))
        else:
            # Records written before BOARDS-PRE-2 stored the body as a plain map.
            item["response_json"] = _pyify(item.get("response_json", {}))
        return item

    def _idem_items(self, slug, endpoint, key, response_json, status_code):
        """The idempotency record as one main item plus zero or more parts.

        The body is stored compressed (``response_z``) and split into
        ``_IDEM_PART_BYTES`` chunks; the main item (index 0 of the returned
        list) carries the first chunk, ``status_code`` and the part count, and is
        the ONLY one guarded by ``attribute_not_exists(SK)`` — its callers keep it
        at a fixed transaction index so a cancellation can be attributed to it."""
        blob = zlib.compress(json.dumps(
            response_json, separators=(",", ":"), ensure_ascii=False,
            default=str).encode("utf-8"), 6)
        chunks = [blob[i:i + _IDEM_PART_BYTES]
                  for i in range(0, len(blob), _IDEM_PART_BYTES)] or [b""]
        if len(chunks) > _IDEM_MAX_PARTS:
            raise BackendUnavailable(
                f"idempotency response too large to record ({len(blob)} bytes "
                f"compressed, endpoint={endpoint!r})")
        main = {
            "PK": K.pk(slug), "SK": K.idempotency_sk(endpoint, key),
            "type": "idempotency", "endpoint": endpoint, "key": key,
            "response_z": Binary(chunks[0]), "parts": len(chunks),
            "status_code": status_code, "created_at": _now_iso(),
        }
        parts = [{"PK": K.pk(slug), "SK": _idem_part_sk(endpoint, key, n),
                  "type": "idempotency_part", "data": Binary(chunks[n])}
                 for n in range(1, len(chunks))]
        return [main] + parts

    def _idem_put_actions(self, slug, endpoint, key, response_json, status_code):
        """The idempotency record as ``TransactWriteItems`` Put actions.

        The FIRST action is the main record, guarded by
        ``attribute_not_exists(SK)`` — the twin of Postgres's ``uq_idempotency`` —
        so of two concurrent requests with the same key only one transaction
        commits; the other is cancelled at that action's index and replays the
        winner's record (``_idem_replay_after_cancel``). Callers must append these
        AFTER their own actions so the main record's index is fixed."""
        actions = []
        for i, it in enumerate(self._idem_items(slug, endpoint, key,
                                                response_json, status_code)):
            put = {"TableName": self.table_name, "Item": _serialize_for_txn(it)}
            if i == 0:
                put["ConditionExpression"] = "attribute_not_exists(SK)"
            actions.append({"Put": put})
        return actions

    def _idem_replay_after_cancel(self, slug, endpoint, key, exc, *, index):
        """The stored outcome to replay if a cancelled transaction lost on its
        idempotency action (at ``index``), else ``None``.

        With ``CancellationReasons`` present, a ``ConditionalCheckFailed`` at
        ``index`` (the record already exists) or a ``TransactionConflict`` there
        (a same-key request is committing it right now — reliability P2; after a
        short pause) sends us to a strongly-consistent lookup. With them absent
        (a bare cancellation with no per-item breakdown) the lookup decides
        directly: a record that exists now was committed by someone else, since
        this transaction wrote nothing."""
        reasons = getattr(exc, "cancellation_reasons", None) or []
        if reasons:
            code = reasons[index].get("Code") if index < len(reasons) else None
            if code == _TXN_CONFLICT:
                # Give the in-flight same-key transaction time to commit
                # (reliability P3: a ~0 ms jitter could re-read too early).
                time.sleep(0.025 + random.uniform(0, 0.025))
            elif code != _CCF:
                return None
        stored = self._lookup_idem(slug, endpoint, key, consistent=True)
        if stored is None:
            return None
        return IdempotentOutcome(replay_body=stored["response_json"],
                                 replay_status=int(stored["status_code"]))

    # ----- ports ------------------------------------------------------- #
    def import_spec(self, slug: str, parsed) -> dict:
        """Idempotently upsert a parsed SPEC.md tree. Batched for full-sized
        backlogs (PORT-6): existing epics/tasks are loaded with two partition
        queries (not a per-task GSI query + GetItem), and new items go as guarded
        TransactWriteItems chunks of 99 (``_import_put_new``, f59957e9) so a
        ~1,500-task import is a couple of dozen requests instead of ~4,500
        round-trips. Per-task validation errors are collected in
        ``failed`` (that row is skipped), never 500ing the whole request. Parity
        with the Postgres adapter: same counts, same idempotency, same skip-on-
        unchanged (no write, no version bump), and existing owner/lease/status/
        created_at are preserved across an update."""
        from ..specmd import resolve_import_positions, validate_parsed_task

        self._project_item(slug)
        prepared = SPP.prepare_spec(self, slug)   # SPRINT-15 placement
        plan = prepared.plan
        pid = self._milestone_meta_pid(slug)
        created_epics = updated_epics = 0
        created_tasks = updated_tasks = unchanged_tasks = 0
        failed: list[dict] = []
        now_dt = _now()
        now = now_dt.isoformat()

        # --- epics: bulk-load existing partition, upsert, batch-write ------
        existing_epics = {
            it["key"]: it for it in self._query(
                KeyConditionExpression=Key("PK").eq(K.pk(slug))
                & Key("SK").begins_with("EPIC#"),
                FilterExpression=Attr("type").eq("epic"),
                # SPRINT-6 (reliability P3): strong, so an epic created a moment
                # ago is updated SET-only, never re-put whole (which would drop
                # its sprint_keys and orphan its SPITEM# pointers).
                ConsistentRead=True,
            ) if it.get("key")
        }
        epic_writes = []
        for ekey, pe in parsed.epics.items():
            existing = existing_epics.get(ekey)
            item = existing or {
                "PK": K.pk(slug), "SK": K.epic_sk(ekey), "type": "epic",
                "public_id": _uuid(), "key": ekey, "created_at": now,
                CL.CHANGED_ATTR: now,  # PORTAL-2: client marker, set at create
            }
            item.update({"title": pe.title, "section": pe.section,
                         "position": pe.position, "updated_at": now})
            epic_writes.append(item)
            if existing:
                updated_epics += 1
            else:
                created_epics += 1

        # --- tasks: bulk-load existing partition, classify, batch-write ----
        existing_tasks = {
            it["key"]: it for it in self._query(
                KeyConditionExpression=Key("PK").eq(K.pk(slug))
                & Key("SK").begins_with("TASK#"),
                FilterExpression=Attr("type").eq("task"),
                # Strong (reliability-reviewer): a re-sent import after a 503
                # must see the tasks the first attempt created, or it re-creates
                # them at version 1 and a later interval reuses a version.
                ConsistentRead=True,
            ) if it.get("key")
        }
        # De-duplicate within this import by key (last wins), mirroring the old
        # read-then-write path where a later duplicate updated the earlier row.
        deduped: dict = {}
        for pt in parsed.tasks:
            try:
                validate_parsed_task(pt)
            except ValueError as exc:
                failed.append({"task_key_or_line": pt.key or pt.title or "<unknown>",
                               "error": str(exc)})
                continue
            deduped[pt.key] = pt
        # 850e6222: a SPEC.md carries order, not positions -- keep each stored
        # position the document's order agrees with (shared with Postgres).
        deduped = resolve_import_positions(deduped, {
            k: (it.get("section", "backlog"), it.get("epic_key"),
                _pyify(it.get("position")))
            for k, it in existing_tasks.items()})

        task_writes = []
        task_updates = []
        for key, pt in deduped.items():
            # De-duplicate parsed tags (order-preserving) to match the Postgres
            # many-to-many, which holds each (task, tag) association only once.
            desired_tags = sorted(dict.fromkeys(pt.tags or []))  # d0aacd6f: sorted
            existing = existing_tasks.get(key)
            if existing is None:
                pubid = _uuid()
                item = {
                    "PK": K.pk(slug), "SK": K.task_sk(pubid), "type": "task",
                    "project_slug": slug, "public_id": pubid, "key": pt.key,
                    "epic_key": pt.epic_key, "title": pt.title,
                    "description": pt.description, "status": pt.status,
                    "priority": pt.priority, "component": pt.component,
                    "proof_cmd": pt.proof_cmd, "status_note": None,
                    "section": pt.section, "owner": None, "lease_expires_at": None,
                    "position": pt.position, "version": 1, "tags": desired_tags,
                    "created_at": now, "updated_at": now, "completed_at": None,
                    CL.CHANGED_ATTR: now,  # PORTAL-2: client marker, set at create
                    **self._clock_attrs(SC.opened(pt.status, now_dt)),
                }
                created_tasks += 1
                skey = self._import_sprint_key(plan, None, {"public_id": pubid}, pt.status)
            elif (self._task_item_unchanged(existing, pt)
                  and self._import_sprint_key(plan, existing, None, pt.status)
                  == existing.get("sprint_key")):
                unchanged_tasks += 1  # no write, no version bump
                continue
            else:
                def _build(read, pt=pt, desired_tags=desired_tags,
                           pub=existing["public_id"]):
                    if read is None:   # deleted meanwhile
                        plan.forget(pub)
                        return None
                    skey = self._import_sprint_key(plan, read, None, pt.status)
                    if (self._task_item_unchanged(read, pt)
                            and skey == read.get("sprint_key")):
                        plan.forget(read["public_id"])
                        return None
                    return self._import_move_existing(slug, pid, plan, read,
                                                      self._import_updated_item(read, {
                        "epic_key": pt.epic_key, "title": pt.title,
                        "description": pt.description, "status": pt.status,
                        "priority": pt.priority, "component": pt.component,
                        "proof_cmd": pt.proof_cmd, "section": pt.section,
                        "position": pt.position, "tags": desired_tags,
                        "updated_at": now,
                    }, now_dt), skey, now_dt)
                task_updates.append((existing, _build))
                updated_tasks += 1
                continue
            self._apply_task_gsi(item)
            task_writes.append(self._import_join_new(slug, pid, plan, item, skey, now_dt))

        self._require_not_deleting(slug)  # f59957e9: before any write
        epic_writes = self._import_epic_updates(  # CLIENT-4
            slug, epic_writes, set(existing_epics), ("title", "section", "position"))
        self._import_put_new([*epic_writes, *task_writes], plan=plan)
        moved, _ = self._import_put_updates(task_updates, slug=slug)
        updated_tasks -= moved
        unchanged_tasks += moved
        return SPP.finish({
            "epics_created": created_epics, "epics_updated": updated_epics,
            "tasks_created": created_tasks, "tasks_updated": updated_tasks,
            "tasks_unchanged": unchanged_tasks, "failed": failed,
        }, prepared, self, slug)

    def _import_epic_updates(self, slug: str, epic_writes: list, existing: set,
                             fields: tuple) -> list:
        """CLIENT-4 (da0b7c48): an import writes every EXISTING epic as a SET of
        the import's own ``fields`` only (as ``update_epic`` writes), never a
        whole-item re-put from its eventually consistent read. A whole re-put
        could resurrect a ``client_id`` cleared since the read, naming a detached
        client with no attachment check, or drop one set since the read (a lost
        billing attribution). The stored ``client_id`` is left alone, as the
        Postgres import's column-level update leaves it, and a concurrent edit of
        a field the import does not own (``description`` for a SPEC.md import)
        survives. Returns the epics to batch-put: the NEW ones. An existing epic
        deleted meanwhile is skipped (its project is being deleted)."""
        rest = []
        for item in epic_writes:
            if item.get("key") not in existing:
                rest.append(item)
                continue
            upd, names, vals = _patch_update_expr(
                {k: item.get(k) for k in fields}, item["updated_at"])
            try:
                _retry_txn_conflict(
                    self.table.update_item,
                    Key={"PK": item["PK"], "SK": item["SK"]},
                    UpdateExpression=upd, ConditionExpression="attribute_exists(PK)",
                    ExpressionAttributeNames=names,
                    ExpressionAttributeValues=_ddbify(vals))
            except ClientError as exc:
                if not _is_conditional(exc):
                    raise BackendUnavailable(str(exc)) from exc
            except BotoCoreError as exc:  # pragma: no cover - infra
                raise BackendUnavailable(str(exc)) from exc
        return rest

    def _import_updated_item(self, read: dict, fields: dict, now: datetime) -> dict:
        """An existing task item as an import rewrites it: ``fields`` applied,
        ``version`` bumped from the item AS READ (the write below is conditioned
        on it), and the status clock restarted when the status changes (an
        import writes no interval; DECISIONS.md STATUSLOG-7)."""
        item = dict(read)
        item.update(fields)
        item["version"] = int(_pyify(read.get("version", 1))) + 1
        # PORTAL-2 (as the task PATCH): the marker moves in this same
        # version-pinned write when the epic OR the task's own client_id changes
        # (CLIENT-6: a JSON import may change the override). Absent == null.
        # Stamped with a FRESH clock at each build, never the import's start
        # ``now``: a status change committed since then would otherwise end
        # before the marker and show to the new client. A change after this
        # build breaks the version pin, so the rebuild stamps later still (as
        # update_task's per-attempt ``now``; Postgres stamps at flush).
        if ((read.get("epic_key") or None) != (item.get("epic_key") or None)
                or (read.get(CL.CLIENT_ATTR) or None)
                != (item.get(CL.CLIENT_ATTR) or None)):
            item[CL.CHANGED_ATTR] = _now().isoformat()
        if read.get("status") != item.get("status"):
            item.update(self._clock_attrs(SC.reset(item["status"], now)))
        self._apply_task_gsi(item)
        return item

    def _import_put_new(self, items: list, plan=None) -> None:
        """f59957e9 (data-reviewer F3): write an import's new epics and tasks as
        TransactWriteItems chunks (at most 99 Puts, about 3.5 MB), not
        BatchWriteItem, so each chunk carries the META guard and an import
        racing a project delete gets 404 instead of leaving tasks behind. Fewer
        requests than batches of 25, at twice the write units; a chunk is all or
        nothing, so a 404 or 503 part-way leaves whole chunks, which a repeated
        import reads back as unchanged."""
        # One action per item per transaction: a key repeated in the input
        # (e.g. an epic listed twice) keeps its last write, as a batch did.
        # SPRINT-15: an element may be a GROUP (a list: an item and its
        # ``SPITEM#`` pointers), which always lands in ONE chunk, so an import
        # never leaves a task with a sprint key but no pointer (L7).
        groups = [g if isinstance(g, list) else [g] for g in items]
        groups = list({(g[0]["PK"], g[0]["SK"]): g for g in groups}.values())
        # Reliability P1-2: a chunk that puts tasks INTO sprints also checks
        # each such sprint still has the state the import decided on (one
        # ConditionCheck per sprint per chunk, counted in the chunk's size).
        chunk: list = []
        joined: dict = {}
        size = 0

        def flush():
            checks = [self._import_sprint_check(it["PK"], it["project_public_id"],
                                                plan.sprint(key))
                      for key, it in sorted(joined.items())] if plan is not None else []
            self._send_import_chunk(chunk + checks, checked=len(checks))

        for group in groups:
            puts = [{"Put": {"TableName": self.table_name,
                             "Item": _serialize_for_txn(item)}} for item in group]
            n = sum(len(json.dumps(p["Put"]["Item"], default=str)) for p in puts)
            new_joins = {it["sprint_key"]: it for it in group
                         if it.get("type") == "sprint_item" and it.get("entity_type") == "task"
                         and it["sprint_key"] not in joined}
            if chunk and (len(chunk) + len(joined) + len(puts) + len(new_joins)
                          > _IMPORT_TXN_ITEMS or size + n > _IMPORT_TXN_BYTES):
                flush()
                chunk, joined, size = [], {}, 0
                new_joins = {it["sprint_key"]: it for it in group
                             if it.get("type") == "sprint_item"
                             and it.get("entity_type") == "task"}
            chunk.extend(puts)
            joined.update(new_joins)
            size += n
        if chunk:
            flush()

    def _import_sprint_check(self, pk: str, pid: str, sprint) -> dict:
        """ConditionCheck: the sprint an import puts a task in still has the
        state (and incarnation) the import decided on."""
        return {"ConditionCheck": {
            "TableName": self.table_name,
            "Key": {"PK": _ser.serialize(pk), "SK": _ser.serialize(K.sprint_sk(sprint.key))},
            "ConditionExpression": "#st = :st AND #pub = :pub AND #pid = :pid",
            "ExpressionAttributeNames": {"#st": "state", "#pub": "public_id",
                                         "#pid": "project_public_id"},
            "ExpressionAttributeValues": {":st": _ser.serialize(sprint.state),
                                          ":pub": _ser.serialize(sprint.public_id),
                                          ":pid": _ser.serialize(pid)}}}

    def _send_import_chunk(self, chunk: list, checked: int = 0) -> None:
        """One import chunk. Its Puts are unconditional, so a cancellation is
        never a lost condition: throttling or a conflict on an item in another
        transaction. Resent with backoff (bounded), then the retry-safe 503,
        never the generic 409 (reliability re-verify; a re-import converges:
        what committed reads back unchanged). A failed META guard is the 404."""
        for attempt in range(_IMPORT_CHUNK_ATTEMPTS):
            try:
                self._send_txn(chunk)
                return
            except Conflict as exc:
                codes = self._txn_codes(exc)
                if checked and _CCF in codes[len(chunk) - checked:len(chunk)]:
                    # A sprint changed state under the import: its decision is
                    # stale, so stop; a re-send decides again (what committed
                    # reads back unchanged).
                    raise BackendUnavailable(
                        "A sprint changed while this import ran; repeat it "
                        "(what was written is kept).") from exc
                if attempt + 1 >= _IMPORT_CHUNK_ATTEMPTS:
                    raise BackendUnavailable(
                        "Import was interrupted by backend contention; repeat it "
                        "(what was written is kept).") from exc
                _txn_backoff(attempt + 2)

    def _import_put_updates(self, updates, *, slug: str | None = None,
                            project_public_id: str | None = None) -> tuple[int, list]:
        """Write import UPDATES of existing tasks, each a Put conditioned on the
        version it was built from (STATUSLOG-7 rider): an unconditioned
        read-then-+1 could move a task's version BACKWARDS past a transition
        committed since the import's read, so the next transition would record
        an interval at a version already used. A lost condition re-reads the
        item and rebuilds it (bounded, like BOARDS-PRE-8); a task deleted in the
        meantime stays deleted (``build(None)`` lets the builder forget its
        sprint plan). Created tasks stay batched. Returns how many updates
        turned out unnecessary or impossible on a re-read (counted unchanged, as
        Postgres counts them), and the ``failed`` rows (CLIENT-6: ``build``
        refused an override change without billing, or the write naming a new
        client lost its attachment check). Each update is ``(read, build)`` or
        ``(read, build, label)``.

        A write that also moves the task's sprint (SPRINT-15), its epic marker
        (a0611675) or names a client it did not already name (CLIENT-6) is ONE
        transaction: [the guarded task Put, the client attachment checks, the
        marker and sprint actions, the target sprint's state check LAST]
        (``_import_put_moved``). Every other update is a plain guarded Put."""
        became_unchanged = 0
        refused: list[dict] = []
        for read, build, *rest in updates:
            label = rest[0] if rest else read.get("key") or read.get("public_id")
            for attempt in range(_UNGUARDED_ATTEMPTS):
                item = build(read)
                if item is None:
                    became_unchanged += 1
                    break
                if item is _IMPORT_REFUSED:
                    refused.append({"task_key_or_line": label,
                                    "error": CL.CLIENT_CHANGE_NEEDS_BILLING})
                    break
                if isinstance(item, tuple):
                    item, extra, refresh = item
                else:
                    extra, refresh = [], None
                # a0611675: an epic marker move rides the task's own write, so
                # it takes the transactional path below; inserted before a
                # trailing sprint check, which must stay the LAST action.
                marks = self._eptask_actions(item)
                if marks:
                    extra = ([*extra[:-1], *marks, extra[-1]]
                             if extra and "ConditionCheck" in extra[-1]
                             else [*extra, *marks])
                checks = []
                new_cid = item.get(CL.CLIENT_ATTR)
                if new_cid and new_cid != read.get(CL.CLIENT_ATTR):
                    assert slug and project_public_id, "client write needs scope"
                    # CLIENT-6: the write names a client it did not already
                    # name: the attachment rides its transaction.
                    checks = self._override_checks(slug, new_cid, project_public_id)
                if extra or checks:
                    outcome = self._import_put_moved(read, item, extra,
                                                     client_checks=checks)
                    if outcome is True:
                        break
                    if outcome == "client_lost":
                        refused.append({"task_key_or_line": label,
                                        "error": CL.CLIENT_NOT_FOUND})
                        break
                    if refresh is not None:
                        refresh()
                else:
                    try:
                        if "version" in read:
                            # 39d1ef7d: also pin the attributes other writers
                            # change without a version bump (a lease renewal, a
                            # Jira write-back), so this full-item Put cannot
                            # undo them.
                            cond, names, values = _pinned_condition(
                                int(_pyify(read["version"])), _unversioned_pins(read))
                            self.table.put_item(
                                Item=_strip_none(_ddbify(item)),
                                ConditionExpression=cond,
                                ExpressionAttributeNames=names,
                                ExpressionAttributeValues=_ddbify(values))
                        else:
                            self._put(item, Attr("version").not_exists())
                        break
                    except ClientError as exc:
                        code = exc.response.get("Error", {}).get("Code", "")
                        # A lost condition, or a transaction (claim, complete,
                        # PATCH) in flight on this item: both re-read and retry.
                        if not (_is_conditional(exc)
                                or code == "TransactionConflictException"):
                            raise BackendUnavailable(str(exc)) from exc
                    except BotoCoreError as exc:  # pragma: no cover - infra
                        raise BackendUnavailable(str(exc)) from exc
                read = self._get(read["PK"], read["SK"], consistent=True)
                if read is None:
                    # Deleted since the import's read: it stays deleted and,
                    # as on Postgres, is counted unchanged (nothing written).
                    became_unchanged += 1
                    build(None)   # SPRINT-15: lets the builder forget its plan
                    break
                if attempt + 1 < _UNGUARDED_ATTEMPTS:
                    _txn_backoff(attempt)
            else:
                raise BackendUnavailable(
                    f"Import of task {item.get('public_id')!r} did not commit after "
                    f"{_UNGUARDED_ATTEMPTS} attempts (concurrent updates); retry.")
        return became_unchanged, refused

    def _import_put_moved(self, read: dict, item: dict, extra: list, *,
                          client_checks=()):
        """SPRINT-15: the task Put of an import update that also moves its
        sprint (or, a0611675, its epic marker), with those actions, in ONE
        transaction: [the guarded Put, ``client_checks`` (CLIENT-6: the
        attachment of a client the write newly names), ``extra`` (the target
        sprint's state check LAST)]. Returns True when written, ``"client_lost"``
        when an attachment check failed (detached meanwhile: a ``failed`` row),
        and False when the task's guard, the sprint check or a transient
        conflict lost: the caller re-reads and rebuilds."""
        if "version" in read:
            cond, names, values = _pinned_condition(
                int(_pyify(read["version"])), _unversioned_pins(read))
        else:
            # Reliability P3 (a0611675): a legacy version-less item pins its
            # unversioned attributes too (``eptask_sk`` among them).
            parts, names, values = _pin_terms(_unversioned_pins(read))
            cond = " AND ".join(["attribute_not_exists(#v)", *parts])
            names = {"#v": "version", **names}
        put = {"Put": {"TableName": self.table_name, "Item": _serialize_for_txn(item),
                       "ConditionExpression": cond, "ExpressionAttributeNames": names}}
        if values:
            put["Put"]["ExpressionAttributeValues"] = {
                k: _ser.serialize(_ddbify(v)) for k, v in values.items()}
        checks = list(client_checks)
        try:
            self._transact_raw([put, *checks, *extra])
            return True
        except Conflict as exc:
            codes = self._txn_codes(exc)
            if checks and self._override_lost(exc, 1, len(checks)):
                return "client_lost"
            # Index 0 = the task's guard; the LAST caller action = the target
            # sprint's state check (data-reviewer r2 P2): both re-read and
            # rebuild, the latter after refreshing the sprint.
            last = len(checks) + len(extra)
            check_lost = bool(extra) and "ConditionCheck" in extra[-1] \
                and len(codes) > last and codes[last] == _CCF
            if codes[:1] == [_CCF] or check_lost or self._transient(codes):
                return False
            raise BackendUnavailable(
                f"Import of task {item.get('public_id')!r} was rejected: {codes}") from exc

    def _import_sprint_key(self, plan, read: dict | None, row, status) -> str | None:
        """SPRINT-15: the sprint key the imported task ends in (``plan``
        decides, ``sprint_port`` steps 4-5). A legacy id that cannot be
        tracked keeps its sprint."""
        pubid = (read or {}).get("public_id") or (row or {}).get("public_id")
        current = (read or {}).get("sprint_key")
        if not SC.is_trackable(pubid):
            plan.forget(pubid)
            return current
        has = isinstance(row, dict) and "sprint" in row
        key = plan.task_target(pubid, has_field=has,
                               wanted=row.get("sprint") if has else None,
                               current=current, status=status)
        if key is not None and plan.sprint(key) is None:   # pragma: no cover - defensive
            plan.forget(pubid)
            return current
        return key

    def _import_join_new(self, slug: str, pid: str, plan, item: dict, key, now: datetime):
        """A NEW imported task item joins sprint ``key``: attributes set in
        place; returns the group to put (the item, its pointer and, a0611675,
        its epic marker: one group always lands in ONE chunk)."""
        _, new = EM.plan(item)
        marks = [EM.marker_item(item["PK"], new, item)] if new else []
        if key is None:
            return [item, *marks] if marks else item
        target = plan.sprint(key)
        item.update({"sprint_key": key, "sprint_pubid": target.public_id,
                     "sprint_entered_at": now.isoformat()})
        return [item, self._sprint_pointer_item(slug, pid, key, SM.ENTITY_TASK,
                                                item["public_id"], now), *marks]

    def _import_move_existing(self, slug: str, pid: str, plan, read: dict, item: dict,
                              key, now: datetime):
        """An EXISTING task (``read`` as read, ``item`` as rebuilt) moves to
        sprint ``key``: attributes set on ``item``; returns ``(item, actions)``
        (the pointer Put, the old pointer Delete, the closed interval Put), or
        ``item`` unchanged when the sprint stays."""
        old = read.get("sprint_key")
        if key == old:
            return item
        at = SM.move_time(now, _dt(read.get("sprint_entered_at")) if old else None)
        acts = []
        target = None
        if key is not None:
            target = plan.sprint(key)
            acts.append(self._sprint_pointer_put(slug, pid, key, SM.ENTITY_TASK,
                                                 read["public_id"], at))
            item.update({"sprint_key": key, "sprint_pubid": target.public_id,
                         "sprint_entered_at": at.isoformat()})
        else:
            for a in ("sprint_key", "sprint_pubid", "sprint_entered_at"):
                item.pop(a, None)
        acts += self._sprint_leave_actions(slug, pid, read, key, SM.left_reason_for(key), at)
        if target is None:
            return item, acts, None

        def refresh():
            # Reliability P1-2: the sprint's state is re-read, so the rebuild
            # decides placement on it.
            try:
                plan.sprints[key] = self._sprint_dto(self._sprint_item(slug, pid, key))
            except NotFound:   # pragma: no cover - sprints are never deleted
                plan.sprints.pop(key, None)
        # LAST, so the task's guard stays index 0.
        return item, [*acts, self._import_sprint_check(K.pk(slug), pid, target)], refresh

    def _import_epic_sprints(self, slug: str, pid: str, plan, rows: dict,
                             new_items: list, now: datetime):
        """SPRINT-15: epic memberships from the document's epic rows (unknown
        sprints -> backlog), added, never removed. Returns ``(groups, targets)``:
        a NEW epic's item carries at most ``_EPIC_POINTERS_PER_TXN`` of them,
        its pointers in its own group (one transaction, so never drift); every
        remaining membership, and every EXISTING epic's, is then added by
        ``_import_add_epic_sprints`` after the puts (security P2-1, reliability
        P1-1, data F1: no transaction over the 100-action cap)."""
        targets = {k: plan.epic_targets(k, r["sprints"]) for k, r in rows.items()
                   if r.get("sprints")}
        out = []
        n = _EPIC_POINTERS_PER_TXN
        for item in new_items:
            keys = targets.get(item.get("key")) if item.get("type") == "epic" else None
            if not keys:
                out.append(item)
                continue
            first = keys[:n]
            item[EPIC_SPRINTS_ATTR] = set(first)
            if SP.BACKLOG_KEY in first:
                plan.epic_backlog_added(item["key"])
            out.append([item, *[self._sprint_pointer_item(
                slug, pid, k, SM.ENTITY_EPIC, item["public_id"], now) for k in first]])
        return out, targets

    def _import_add_epic_sprints(self, slug: str, pid: str, plan, targets: dict,
                                 now: datetime) -> None:
        """The epic memberships still missing: per epic, transactions of
        [ADD at most ``_EPIC_POINTERS_PER_TXN`` keys to ``sprint_keys``,
        guarded on the epic's public_id, their pointer Puts], until none is
        missing. Bounded on lost races; idempotent on a re-run."""
        for ekey, keys in sorted(targets.items()):
            fails = 0   # lost races only: a committed chunk resets nothing
            # Reliability r2 P3-3: the committed chunks are bounded too.
            rounds = -(-len(keys) // _EPIC_POINTERS_PER_TXN) + self._SPRINT_ATTEMPTS
            while True:
                rounds -= 1
                if rounds < 0:
                    raise BackendUnavailable("Import of epic sprints kept meeting "
                                             "concurrent writes; repeat the import.")
                epic = self._get(K.pk(slug), K.epic_sk(ekey), consistent=True)
                if not epic or epic.get("type") != "epic" \
                        or not SC.is_trackable(epic.get("public_id")):
                    break
                missing = sorted(set(keys) - set(epic.get(EPIC_SPRINTS_ATTR) or ()))
                if not missing:
                    break
                # Security P2-1: at most _EPIC_POINTERS_PER_TXN per transaction
                # (the loop re-reads and sends the rest).
                missing = missing[:_EPIC_POINTERS_PER_TXN]
                acts = [{"Update": {
                    "TableName": self.table_name,
                    "Key": {"PK": _ser.serialize(K.pk(slug)),
                            "SK": _ser.serialize(K.epic_sk(ekey))},
                    "UpdateExpression": "ADD #sp :s SET #upd = :now",
                    "ConditionExpression": "attribute_exists(PK) AND #pub = :pub",
                    "ExpressionAttributeNames": {"#sp": EPIC_SPRINTS_ATTR,
                                                 "#upd": "updated_at", "#pub": "public_id"},
                    "ExpressionAttributeValues": {
                        ":s": _ser.serialize(set(missing)),
                        ":now": _ser.serialize(now.isoformat()),
                        ":pub": _ser.serialize(epic["public_id"])}}},
                    *[self._sprint_pointer_put(slug, pid, k, SM.ENTITY_EPIC,
                                               epic["public_id"], now) for k in missing]]
                try:
                    self._transact_raw(acts)
                    if SP.BACKLOG_KEY in missing:
                        plan.epic_backlog_added(ekey)
                    continue   # re-read: the rest, if any, goes next
                except Conflict as exc:
                    codes = self._txn_codes(exc)
                    if not (codes[:1] == [_CCF] or self._transient(codes)):
                        raise BackendUnavailable("Import of epic sprints was rejected; "
                                                 "repeat the import.") from exc
                    fails += 1
                    if fails >= self._SPRINT_ATTEMPTS:
                        raise BackendUnavailable("Import of epic sprints kept meeting "
                                                 "concurrent writes; repeat the import.") from exc
                    _txn_backoff(fails - 1)

    @staticmethod
    def _task_item_unchanged(existing: dict, pt) -> bool:
        """True when every import-controlled field of the stored task already
        matches the parsed task — mirrors the Postgres ``_task_unchanged`` so a
        re-import is a genuine no-op on both backends. Tags are compared as a set
        (association order is not meaningful) so a tag-only change IS detected and
        rewrites the task, identically to the Postgres adapter."""
        return (
            existing.get("epic_key") == pt.epic_key
            and existing.get("title") == pt.title
            and existing.get("description") == pt.description
            and existing.get("status") == pt.status
            and existing.get("priority") == pt.priority
            and existing.get("component") == pt.component
            and existing.get("proof_cmd") == pt.proof_cmd
            and existing.get("section") == pt.section
            and _pyify(existing.get("position")) == pt.position
            and set(existing.get("tags") or []) == set(pt.tags or [])
        )

    def render_spec_text(self, slug: str) -> str:
        from ..specmd import render_spec
        project = self._project_item(slug)
        epics = self._query(
            KeyConditionExpression=Key("PK").eq(K.pk(slug))
            & Key("SK").begins_with("EPIC#"),
            FilterExpression=Attr("type").eq("epic"),
        )
        tasks = self._query(
            KeyConditionExpression=Key("PK").eq(K.pk(slug))
            & Key("SK").begins_with("TASK#"),
            FilterExpression=Attr("type").eq("task"),
        )
        epic_views = [_View(key=e["key"], title=e["title"],
                            section=e.get("section", "backlog"),
                            position=_pyify(e.get("position", 1000.0)),
                            description=e.get("description")) for e in epics]
        task_views = [_View(
            key=t.get("key"), title=t["title"], description=t.get("description"),
            status=t["status"], priority=t.get("priority"),
            component=t.get("component"), proof_cmd=t.get("proof_cmd"),
            section=t.get("section", "backlog"),
            position=_pyify(t.get("position", 1000.0)),
            epic_key=t.get("epic_key"), tag_keys=sorted(t.get("tags") or []),
        ) for t in tasks]
        return render_spec(project.get("name") or slug, epic_views, task_views,
                           milestones=self.list_milestones(slug),
                           sprints=self.list_sprints(slug))

    # ----- agent runs (TELEM-2) ------------------------------------------- #
    # Contract "agent-run v1" (DECISIONS.md, TELEM-1). Update-first, never a
    # read-then-write: the shape of the first write follows the POSTED status.
    #   * open post    -> plain UpdateItem (steady state: 1 round trip, ~3 WCU)
    #   * terminal post-> TransactWriteItems: run Update + pointer REMOVE GSI2
    #   * a reaped run reopened by an open post -> TransactWriteItems: run Update
    #     (pinned to the seq it read) + pointer SET GSI2
    #   * absent or stale run -> create TransactWriteItems (run Put + pointer Put
    #     + a META ConditionCheck pinned to the scope's public_id, 45429d8a)
    # A pointer reader (today only the reaper, via GSI2) must filter pointers by
    # the CURRENT META public_id and tolerate a pointer whose RUN# is missing: a
    # part-finished delete can leave either half (data-reviewer, 45429d8a).
    # Only a ConditionalCheckFailed on the RUN item classifies (404/200/409);
    # every other cancellation reason is a retryable 503. Invariant: the
    # pointer's GSI2 marker is present exactly when the run is open.
    def agent_run_scope(self, slug: str):
        """45429d8a: ONE consistent read of META, ``NotFound`` when it is gone
        or carries the f59957e9 ``deleting`` marker, so no run write starts on
        a project being deleted (as on Postgres once its delete has committed).
        The transactional run writes (create, terminal, reopen) are also
        META-guarded by ``_send_txn``. The steady-state open post is a plain
        UpdateItem conditioned on ``attribute_exists(PK)`` and this project's
        ``public_id``, so one that slips past this read can only rewrite a run
        the sweep has not removed yet, never recreate one. A create also checks
        META's ``public_id`` (``_run_create``). Runs never gate a delete: no
        priced value is stored on one (cost is computed at read time)."""
        meta = self._get(K.pk(slug), K.project_sk(), consistent=True)
        if meta is None or _DELETING_ATTR in meta:
            raise NotFound(f"Project '{slug}' not found.")
        return (slug, meta["public_id"])

    @staticmethod
    def _run_value(field, v):
        if v is None:
            return None
        if field in AR.JSON_FIELDS:
            return AR.canonical_json(v)
        if isinstance(v, datetime):
            return v.astimezone(timezone.utc).isoformat()
        return v

    def _run_update_parts(self, record, *, slug, ppid, agent_sub, now_seq, mode,
                          old_seq=None):
        """(UpdateExpression, ConditionExpression, names, values) for the run's
        replaceable-fields update. ``mode``: ``open`` / ``terminal`` /
        ``reopen``. Every value is bound; field names are aliased."""
        names, values, sets, removes = {}, {}, [], []
        for i, f in enumerate(AR.MUTABLE):
            names[f"#m{i}"] = f
            v = self._run_value(f, record.get(f))
            if v is None:
                removes.append(f"#m{i}")
            else:
                values[f":m{i}"] = v
                sets.append(f"#m{i} = :m{i}")
        expr = "SET " + ", ".join(sets) + (" REMOVE " + ", ".join(removes) if removes else "")
        names.update({"#ppid": "project_public_id", "#sub": "agent_sub",
                      "#seq": "seq", "#status": "status", "#source": "source"})
        values.update({":ppid": ppid, ":sub": agent_sub, ":newseq": now_seq,
                       ":running": AR.STATUS_RUNNING, ":blocked": AR.STATUS_BLOCKED,
                       ":reaped": AR.SOURCE_REAPED})
        cond = "attribute_exists(PK) AND #ppid = :ppid AND #sub = :sub AND #seq < :newseq"
        if mode == "open":
            cond += " AND #status IN (:running, :blocked) AND #source <> :reaped"
        elif mode == "terminal":
            cond += " AND (#status IN (:running, :blocked) OR #source = :reaped)"
        else:  # reopen
            # A reaped run is terminal; stating it keeps every alias used.
            cond += (" AND #source = :reaped AND #seq = :oldseq"
                     " AND NOT (#status IN (:running, :blocked))")
            values[":oldseq"] = old_seq
        return expr, cond, names, values

    def _txn_update(self, key, expr, cond, names, values):
        return {"Update": {
            "TableName": self.table_name,
            "Key": {k: _ser.serialize(v) for k, v in key.items()},
            "UpdateExpression": expr, "ConditionExpression": cond,
            "ExpressionAttributeNames": names,
            "ExpressionAttributeValues": {k: _ser.serialize(_ddbify(v))
                                          for k, v in values.items()},
            "ReturnValuesOnConditionCheckFailure": "ALL_OLD",
        }}

    def _pointer_gsi2(self, slug, ppid, run_id, *, set_open: bool):
        key = {"PK": K.pk(slug), "SK": K.run_index_sk(run_id)}
        if set_open:
            return self._txn_update(
                key, "SET GSI2PK = :g2pk, GSI2SK = :g2sk", "#ppid = :ppid",
                {"#ppid": "project_public_id"},
                {":g2pk": K.gsi2_open_runs_pk(slug), ":g2sk": run_id, ":ppid": ppid})
        return self._txn_update(key, "REMOVE GSI2PK, GSI2SK", "#ppid = :ppid",
                                {"#ppid": "project_public_id"}, {":ppid": ppid})

    def _run_txn(self, actions, *, meta_check=None):
        """Run a run-write transaction, checking the batch deadline before each
        attempt (``AR.check_deadline``). Returns ``(True, None)`` when applied,
        ``(False, old_item_or_None)`` when the RUN item's condition failed.
        Any other cancellation (TransactionConflict after the bounded retry, a
        throttle, a failure on the pointer alone) or a network-level boto error
        is BackendUnavailable (retryable), never a classification.

        ``meta_check=(index, slug)``: the action at ``index`` is a META
        ConditionCheck pinned to the scope's ``public_id`` (45429d8a). Its
        failure means the project this scope named is gone (deleted, or the
        slug re-created under another ``public_id``): the project's 404, before
        any classification. (A marked or absent META is already a NotFound from
        ``_send_txn``'s guard.)"""
        for attempt in range(_LOCK_TXN_ATTEMPTS):
            AR.check_deadline()
            try:
                self._transact_raw(actions)
                return True, None
            except BotoCoreError as exc:
                raise BackendUnavailable(type(exc).__name__) from None
            except Conflict as exc:
                reasons = getattr(exc, "cancellation_reasons", None) or []
                codes = [r.get("Code") for r in reasons]
                if meta_check is not None and len(codes) > meta_check[0] \
                        and codes[meta_check[0]] == _CCF:
                    raise NotFound(f"Project '{meta_check[1]}' not found.") from None
                if codes and codes[0] == _CCF:
                    item = reasons[0].get("Item")
                    return False, ({k: _deser.deserialize(v) for k, v in item.items()}
                                   if item else _MISSING_OLD)
                if _TXN_CONFLICT in codes and attempt + 1 < _LOCK_TXN_ATTEMPTS:
                    _txn_backoff(attempt)
                    continue
                raise BackendUnavailable(
                    f"agent run transaction cancelled: {codes}") from None
        raise BackendUnavailable("agent run transaction kept conflicting")

    def _run_plain_update(self, slug, run_id, expr, cond, names, values):
        """The open-post UpdateItem. A TransactionConflict is retried a bounded
        number of times, checking the batch deadline before EVERY attempt."""
        for attempt in range(_LOCK_TXN_ATTEMPTS):
            AR.check_deadline()
            try:
                self.table.update_item(
                    Key={"PK": K.pk(slug), "SK": K.run_sk(run_id)},
                    UpdateExpression=expr, ConditionExpression=cond,
                    ExpressionAttributeNames=names,
                    ExpressionAttributeValues=_ddbify(values),
                    ReturnValuesOnConditionCheckFailure="ALL_OLD",
                )
                return True, None
            except ClientError as exc:
                if _is_conditional(exc):
                    item = exc.response.get("Item")
                    return False, ({k: _deser.deserialize(v) for k, v in item.items()}
                                   if item else _MISSING_OLD)
                code = exc.response.get("Error", {}).get("Code", "")
                if code == "TransactionConflictException" and attempt + 1 < _LOCK_TXN_ATTEMPTS:
                    _txn_backoff(attempt)
                    continue
                raise BackendUnavailable(type(exc).__name__) from None
            except BotoCoreError as exc:  # pragma: no cover - infra
                raise BackendUnavailable(type(exc).__name__) from None
        raise BackendUnavailable("agent run update kept conflicting")

    def _run_create(self, slug, ppid, record, *, agent_sub):
        """The create transaction (run Put + pointer Put). The task and parent
        lookups happen here only, inside this project. Returns True when
        created, False when the run appeared meanwhile."""
        run_id = record["run_id"]
        task, parent = record.get("task_id"), record.get("parent_run_id")
        AR.check_deadline()
        task_missing = (task is not None
                        and self._get(K.pk(slug), K.task_sk(task), consistent=True) is None)
        parent_missing = False
        if parent is not None:
            AR.check_deadline()
            pit = self._get(K.pk(slug), K.run_sk(parent), consistent=True)
            parent_missing = not (pit is not None and pit.get("project_public_id") == ppid
                                  and pit.get("agent_sub") == agent_sub)
        item = {"PK": K.pk(slug), "SK": K.run_sk(run_id), "type": "agent_run",
                "run_id": run_id, "agent_sub": agent_sub, "project_public_id": ppid,
                "task_missing": task_missing, "parent_missing": parent_missing}
        for f in AR.IMMUTABLE + AR.MUTABLE:
            if f in ("agent_sub", "task_missing", "parent_missing"):
                continue
            item[f] = self._run_value(f, record.get(f))
        started = record["started_at"]
        ptr = {"PK": K.pk(slug), "SK": K.run_index_sk(run_id), "type": "agent_run_index",
               "run_id": run_id, "task_id": task, "started_at": item["started_at"],
               "agent_sub": agent_sub, "project_public_id": ppid,
               "GSI1PK": K.gsi1_run_task_pk(slug, task),
               "GSI1SK": K.run_gsi_sk(started, run_id),
               "GSI4PK": K.gsi4_feed_pk(slug, K.FEED_RUN),
               "GSI4SK": K.run_gsi_sk(started, run_id)}
        if not AR.is_terminal(record["status"]):
            ptr["GSI2PK"] = K.gsi2_open_runs_pk(slug)
            ptr["GSI2SK"] = run_id
        # Only the RUN item is conditioned: it alone guarantees one run per id.
        # A pointer left by a part-finished project delete is simply replaced;
        # conditioning it too would turn that leftover into a 503 forever
        # (reliability-reviewer). 45429d8a: META is checked to still be the
        # project this scope read (``public_id``), so a scope read before a
        # delete can never create a run in a project re-created on the slug
        # (reviewer P1); ``_send_txn`` ANDs its deleting guard into this check.
        # The update paths need no such check: their RUN# condition already
        # pins ``project_public_id``, and a miss there routes back here.
        actions = [
            {"Put": {"TableName": self.table_name, "Item": _serialize_for_txn(item),
                     "ConditionExpression": "attribute_not_exists(PK) OR #ppid <> :ppid",
                     "ExpressionAttributeNames": {"#ppid": "project_public_id"},
                     "ExpressionAttributeValues": {":ppid": _ser.serialize(ppid)}}},
            {"Put": {"TableName": self.table_name, "Item": _serialize_for_txn(ptr)}},
            {"ConditionCheck": {
                "TableName": self.table_name,
                "Key": {"PK": _ser.serialize(K.pk(slug)), "SK": _ser.serialize(K.project_sk())},
                "ConditionExpression": "attribute_exists(PK) AND #mpid = :mpid",
                "ExpressionAttributeNames": {"#mpid": "public_id"},
                "ExpressionAttributeValues": {":mpid": _ser.serialize(ppid)}}},
        ]
        ok, _old = self._run_txn(actions, meta_check=(2, slug))
        return ok

    def upsert_agent_run(self, scope, record: dict, *, agent_sub: str, now):
        slug, ppid = scope
        run_id, seq, status = record["run_id"], int(record["seq"]), record["status"]
        terminal = AR.is_terminal(status)
        applied = AR.WriteResult(run_id=run_id, seq=seq, status=status,
                                 applied=True, created=False)
        created_tried = False
        for _ in range(AR.WRITE_ATTEMPTS):
            mode = "terminal" if terminal else "open"
            expr, cond, names, values = self._run_update_parts(
                record, slug=slug, ppid=ppid, agent_sub=agent_sub, now_seq=seq, mode=mode)
            if terminal:
                ok, old = self._run_txn([
                    self._txn_update({"PK": K.pk(slug), "SK": K.run_sk(run_id)},
                                     expr, cond, names, values),
                    self._pointer_gsi2(slug, ppid, run_id, set_open=False)])
            else:
                ok, old = self._run_plain_update(slug, run_id, expr, cond, names, values)
            if ok:
                return applied
            if old is _MISSING_OLD and not created_tried:
                # No item came back: on real DynamoDB that means the run is
                # absent, so try the create straight away (it is itself
                # guarded). Only a failed create pays the read below -- which
                # also covers a DynamoDB Local build without ALL_OLD.
                created_tried = True
                if self._run_create(slug, ppid, record, agent_sub=agent_sub):
                    return AR.WriteResult(run_id=run_id, seq=seq, status=status,
                                          applied=True, created=True)
            if old is _MISSING_OLD:
                AR.check_deadline()
                old = self._get(K.pk(slug), K.run_sk(run_id), consistent=True)
            old = _pyify(old) if old is not None else None
            if old is None or old.get("project_public_id") != ppid:
                if created_tried:
                    raise BackendUnavailable("agent run create kept racing; retry")
                created_tried = True
                if self._run_create(slug, ppid, record, agent_sub=agent_sub):
                    return AR.WriteResult(run_id=run_id, seq=seq, status=status,
                                          applied=True, created=True)
                continue
            res = AR.classify(run_id, old, agent_sub=agent_sub, seq=seq)
            if res is not None:
                return res
            if (not terminal and old.get("source") == AR.SOURCE_REAPED
                    and AR.is_terminal(old.get("status", ""))):
                expr, cond, names, values = self._run_update_parts(
                    record, slug=slug, ppid=ppid, agent_sub=agent_sub, now_seq=seq,
                    mode="reopen", old_seq=int(old["seq"]))
                ok, _old = self._run_txn([
                    self._txn_update({"PK": K.pk(slug), "SK": K.run_sk(run_id)},
                                     expr, cond, names, values),
                    self._pointer_gsi2(slug, ppid, run_id, set_open=True)])
                if ok:
                    return applied
        raise BackendUnavailable("agent run write kept racing; retry")

    def get_agent_run(self, slug: str, run_id: str) -> dict | None:
        meta = self._project_item(slug)
        it = self._get(K.pk(slug), K.run_sk(run_id), consistent=True)
        if it is None or it.get("project_public_id") != meta["public_id"]:
            return None
        return self._run_item_view(it)

    # ----- agent-run reads (CCPLUGIN-12/13) ------------------------------ #
    @staticmethod
    def _run_item_view(it, *, native: bool = False) -> dict:
        """A ``get_agent_run`` dict off a RUN# item (JSON fields parsed); an
        attribute left out by a projection reads as None. ``native``: the item
        is already plain Python (``_wire_item``), so ``_pyify`` is skipped."""
        if not native:
            it = _pyify(it)
        out = {f: it.get(f) for f in AR.READ_FIELDS}
        for f in AR.JSON_FIELDS:
            if out.get(f) is not None:
                out[f] = json.loads(out[f])
        for f in ("started_at", "first_received_at", "last_received_at", "ended_at",
                  "last_activity_at"):
            out[f] = _dt(out[f])
        return AR.read_view(out)

    def _batch_get_run_items(self, slug: str, run_ids, *, projection=None) -> dict:
        """ConsistentRead BatchGetItem of RUN# items by id, chunks of 100, a
        bounded jittered retry of UnprocessedKeys then a retryable 503.
        ``projection``: attribute names to read (aliased). -> {run_id: item},
        items as PLAIN Python (``_wire_item``): the low-level client, so the
        resource layer's per-attribute TypeDeserializer pass is skipped
        (performance gate: deserialisation dominated the summary)."""
        spec = {"ConsistentRead": True}
        if projection:
            names = {f"#p{i}": a for i, a in enumerate(projection)}
            spec["ProjectionExpression"] = ", ".join(names)
            spec["ExpressionAttributeNames"] = names
        out = {}
        ids = list(dict.fromkeys(run_ids))
        slept = 0.0
        client = self._client  # the plain client: the resource's own injects (de)serialisers
        pk = {"S": K.pk(slug)}
        for i in range(0, len(ids), 100):
            pending = [{"PK": pk, "SK": {"S": K.run_sk(r)}} for r in ids[i:i + 100]]
            for attempt in range(5):
                if attempt:
                    pause = random.uniform(0, min(1.0, 0.05 * 2 ** attempt))
                    if slept + pause > AR.READ_SLEEP_BUDGET_S:
                        raise BackendUnavailable("agent-run reads were throttled; retry.")
                    time.sleep(pause)
                    slept += pause
                AR.check_deadline()
                try:
                    resp = client.batch_get_item(RequestItems={
                        self.table_name: {"Keys": pending, **spec}})
                except (ClientError, BotoCoreError) as exc:  # pragma: no cover
                    raise BackendUnavailable(type(exc).__name__) from None
                for raw in resp.get("Responses", {}).get(self.table_name, []):
                    it = _wire_item(raw)
                    out[it["run_id"]] = it
                pending = (resp.get("UnprocessedKeys", {})
                           .get(self.table_name, {}).get("Keys", []))
                if not pending:
                    break
            else:
                raise BackendUnavailable("agent-run reads were throttled; retry.")
        return out

    def iter_agent_runs(self, slug: str, *, task_id=None, start=None, end=None,
                        chunk: int = 100, omit=(), max_rows=None, skip: int = 0,
                        precount: bool = False):
        """``RUNIDX#`` pointers newest first (GSI1 by task, else GSI4 by date;
        sort key ``<started_at>#<run_id>``, so ``BETWEEN interval_ts(start) AND
        interval_ts(end)`` is exactly ``start <= started_at < end``), read in
        pages of up to 1,000 (small items, one Query each), then the RUN# items
        by key, at most ``chunk`` (<= 100) per BatchGetItem and per yield, so a
        consumer that stops early never pays for the rest. A pointer or a run
        of another incarnation of the slug (a part-finished delete) is dropped,
        as is a pointer whose run is missing. ``skip`` pointers of this project
        are passed over without reading their runs; ``precount`` reads every
        pointer first and refuses past ``max_rows`` before any run is read."""
        meta = self._project_item(slug)
        ppid = meta["public_id"]
        per_get = max(1, min(int(chunk), 100))
        if task_id is not None:
            index, pk_name, sk_name = K.GSI1, "GSI1PK", "GSI1SK"
            pk_val = K.gsi1_run_task_pk(slug, task_id)
        else:
            index, pk_name, sk_name = K.GSI4, "GSI4PK", "GSI4SK"
            pk_val = K.gsi4_feed_pk(slug, K.FEED_RUN)
        cond = Key(pk_name).eq(pk_val)
        if start is not None and end is not None:
            cond = cond & Key(sk_name).between(K.interval_ts(start), K.interval_ts(end))
        elif start is not None:
            cond = cond & Key(sk_name).gte(K.interval_ts(start))
        elif end is not None:
            cond = cond & Key(sk_name).lt(K.interval_ts(end))
        projection = None
        omit = set(omit or ()) - {"run_id", "started_at"}  # the order is never left out
        if omit:
            projection = ["run_id", "project_public_id"] + [
                f for f in AR.READ_FIELDS if f not in omit and f != "run_id"]

        def pointer_pages():
            """(pointers of this project, over) per Query page. Every pointer
            counts toward ``max_rows``, a stranded one of another incarnation
            too, so a partition full of them is still a bounded read."""
            kwargs = {"IndexName": index, "KeyConditionExpression": cond,
                      "ScanIndexForward": False,
                      "ProjectionExpression": "run_id, project_public_id"}
            read = 0
            while True:
                AR.check_deadline()
                lim = 1000 if max_rows is None else min(1000, max_rows + 1 - read)
                kwargs["Limit"] = lim
                try:
                    resp = self.table.query(**kwargs)
                except (ClientError, BotoCoreError) as exc:  # pragma: no cover
                    raise BackendUnavailable(type(exc).__name__) from None
                page = resp.get("Items", [])
                read += len(page)
                over = max_rows is not None and read > max_rows
                if over:
                    page = page[:len(page) - (read - max_rows)]
                yield ([p for p in page if p.get("project_public_id") == ppid and p.get("run_id")],
                       over)
                lek = resp.get("LastEvaluatedKey")
                if over or not lek:
                    return
                kwargs["ExclusiveStartKey"] = lek

        def runs_of(ptrs):
            items = self._batch_get_run_items(slug, [p["run_id"] for p in ptrs],
                                              projection=projection)
            rows = []
            for p in ptrs:
                it = items.get(p["run_id"])
                if it is None or it.get("project_public_id") != ppid:
                    continue
                v = self._run_item_view(it, native=True)
                # Belt and braces: the shared order and range, exactly.
                if start is not None and v["started_at"] < start:
                    continue
                if end is not None and v["started_at"] >= end:
                    continue
                rows.append(v)
            rows.sort(key=lambda r: (r["started_at"], r["run_id"]), reverse=True)
            return rows

        def gen():
            pages = pointer_pages()
            if precount and max_rows is not None:  # no bound: nothing to count (as on Postgres)
                pages = list(pages)
                if any(over for _p, over in pages):
                    raise AR.too_many_runs(max_rows)
            to_skip = max(0, int(skip))
            for ptrs, over in pages:
                if to_skip:
                    n = min(to_skip, len(ptrs))
                    ptrs, to_skip = ptrs[n:], to_skip - n
                for i in range(0, len(ptrs), per_get):
                    rows = runs_of(ptrs[i:i + per_get])
                    if rows:
                        yield rows
                if over:
                    raise AR.too_many_runs(max_rows)
        return gen()

    def agent_run_task_epics(self, slug: str, task_ids, *, check_project: bool = True) -> dict:
        """Task items carry no ``project_public_id``, so (as the report reads,
        ``_rpt_tasks_by_key``) a task item stranded by a part-finished delete of
        an earlier incarnation of the slug is taken as live: META is deleted
        last and a re-created project checks META, so that window is the
        delete itself (data-reviewer P2-3)."""
        if check_project:
            self._project_item(slug)
        ids = sorted({str(i) for i in task_ids if i})
        if not ids:
            return {}
        AR.check_deadline()
        rows = self._batch_get_tasks(slug, ids, projection="#t, public_id, epic_key",
                                     names={"#t": "type"}, deadline=AR.current_deadline())
        return {r["public_id"]: (r.get("epic_key") or None)
                for r in rows if r.get("type") == "task"}

    # ----- agent-run reaper (TELEM-3) ------------------------------------ #
    def _batch_get_runs(self, slug: str, run_ids) -> dict:
        """ConsistentRead BatchGetItem of the RUN# items, chunks of 100, with a
        bounded retry of UnprocessedKeys. -> {run_id: item}."""
        out = {}
        ids = sorted(set(run_ids))
        for i in range(0, len(ids), 100):
            pending = [{"PK": K.pk(slug), "SK": K.run_sk(r)} for r in ids[i:i + 100]]
            for attempt in range(5):
                if attempt:
                    time.sleep(random.uniform(0, min(1.0, 0.05 * 2 ** attempt)))
                try:
                    resp = self._resource.batch_get_item(RequestItems={
                        self.table_name: {"Keys": pending, "ConsistentRead": True}})
                except (ClientError, BotoCoreError) as exc:  # pragma: no cover
                    raise BackendUnavailable(type(exc).__name__) from None
                for it in resp.get("Responses", {}).get(self.table_name, []):
                    out[it["run_id"]] = _pyify(it)
                pending = (resp.get("UnprocessedKeys", {})
                           .get(self.table_name, {}).get("Keys", []))
                if not pending:
                    break
            else:
                raise BackendUnavailable("reaper: run reads were throttled; retry.")
        return out

    def reap_agent_runs(self, slug: str, *, cutoff, limit: int = 500) -> int:
        """Query the sparse RUNOPEN partition (pointers), read the runs
        consistently, then for each pointer, in run-id order:

        * run missing or of another project (stale): delete the pointer,
          conditioned on the pointer's OWN project id;
        * run terminal but still marked: ConditionCheck (still terminal, same
          seq) + REMOVE the marker -- reconciliation, defense in depth;
        * run open and its last_received_at before ``cutoff``: close it --
          ``aborted``, ``source=reaped`` (a reaped run is always terminal),
          conditioned on still open + the seq read + the project -- and REMOVE
          the marker in the same transaction.

        Every failed condition is a no-op (a racing post won). At most
        ``limit`` closes; re-running finishes the job. 45429d8a: a project
        that is gone or being deleted is ``NotFound`` before any read or write
        (``agent_run_scope``); its runs go with the delete."""
        _slug, ppid = self.agent_run_scope(slug)
        ptrs = [_pyify(p) for p in self._query(
            IndexName=K.GSI2,
            KeyConditionExpression=Key("GSI2PK").eq(K.gsi2_open_runs_pk(slug)))]
        runs = self._batch_get_runs(slug, [p["run_id"] for p in ptrs])
        reaped = 0
        pk = K.pk(slug)

        def _order(p):
            # Close candidates in (last_received_at, run_id) order -- the SAME
            # order the Postgres reaper takes, so --limit picks the same runs.
            run = runs.get(p["run_id"]) or {}
            return (run.get("last_received_at") or "", p["run_id"])

        for p in sorted(ptrs, key=_order):
            rid, pptr = p["run_id"], p.get("project_public_id")
            run = runs.get(rid)
            ptr_key = {"PK": pk, "SK": K.run_index_sk(rid)}
            try:
                if run is None or run.get("project_public_id") != pptr or pptr != ppid:
                    if pptr is None:
                        cond = "attribute_not_exists(#ppid)"
                        vals = None
                    else:
                        cond, vals = "#ppid = :pp", {":pp": pptr}
                    kw = {"ExpressionAttributeValues": vals} if vals else {}
                    self.table.delete_item(
                        Key=ptr_key, ConditionExpression=cond,
                        ExpressionAttributeNames={"#ppid": "project_public_id"}, **kw)
                    continue
                status, seq = run.get("status"), int(run["seq"])
                remove_marker = self._pointer_gsi2(slug, ppid, rid, set_open=False)
                if AR.is_terminal(status):
                    self._transact_raw([
                        {"ConditionCheck": {
                            "TableName": self.table_name,
                            "Key": {"PK": _ser.serialize(pk), "SK": _ser.serialize(K.run_sk(rid))},
                            "ConditionExpression": "NOT (#status IN (:r, :b)) AND #seq = :seq",
                            "ExpressionAttributeNames": {"#status": "status", "#seq": "seq"},
                            "ExpressionAttributeValues": {
                                ":r": _ser.serialize(AR.STATUS_RUNNING),
                                ":b": _ser.serialize(AR.STATUS_BLOCKED),
                                ":seq": _ser.serialize(seq)}}},
                        remove_marker])
                    continue
                if reaped >= limit or _dt(run["last_received_at"]) >= cutoff:
                    continue
                ended = AR.reap_end(_dt(run["started_at"]), _dt(run.get("last_activity_at")),
                                    _dt(run["last_received_at"]))
                self._transact_raw([
                    self._txn_update(
                        {"PK": pk, "SK": K.run_sk(rid)},
                        "SET #status = :aborted, #source = :reaped, #ended = :ended",
                        "#status IN (:r, :b) AND #seq = :seq AND #ppid = :ppid",
                        {"#status": "status", "#source": "source", "#ended": "ended_at",
                         "#seq": "seq", "#ppid": "project_public_id"},
                        {":aborted": AR.REAP_STATUS, ":reaped": AR.SOURCE_REAPED,
                         ":ended": ended.isoformat(), ":r": AR.STATUS_RUNNING,
                         ":b": AR.STATUS_BLOCKED, ":seq": seq, ":ppid": ppid}),
                    remove_marker])
                reaped += 1
            except Conflict as exc:
                # Only a failed CONDITION (or a transaction conflict: a post is
                # writing that run right now) means "a racer won". A throttle or
                # any other cancellation is a failed sweep, never a silent skip.
                codes = [r.get("Code") for r in (getattr(exc, "cancellation_reasons", None) or [])]
                if codes and all(c in (None, "None", _CCF, _TXN_CONFLICT) for c in codes):
                    continue
                raise BackendUnavailable(
                    f"agent-run reaper transaction cancelled: {codes}") from None
            except ClientError as exc:
                if _is_conditional(exc):
                    continue
                raise BackendUnavailable(type(exc).__name__) from None
            except BotoCoreError as exc:
                raise BackendUnavailable(type(exc).__name__) from None
        return reaped

    # ----- model prices (TELEM-3) ---------------------------------------- #
    @staticmethod
    def _price_dto(it) -> ModelPriceDTO:
        it = _pyify(it)
        return ModelPriceDTO(
            public_id=it["public_id"], price_class=it["price_class"], currency=it["currency"],
            effective_from=_dt(it["effective_from"]),
            per_mtok_minor=json.loads(it["per_mtok_minor"]),
            per_request_minor=json.loads(it["per_request_minor"]),
            created_by=it["created_by"], created_at=_dt(it["created_at"]))

    def create_model_price(self, data: dict, *, created_by: str) -> ModelPriceDTO:
        now = _now()
        row = MP.validate_new(data, now=now)
        by = MP.require_created_by(created_by)
        item = {
            "PK": K.PRICES_PK,
            "SK": K.model_price_sk(row["price_class"], row["effective_from"], now,
                                   row["public_id"]),
            "type": "model_price", "public_id": row["public_id"],
            "price_class": row["price_class"], "currency": row["currency"],
            "effective_from": row["effective_from"].isoformat(),
            "per_mtok_minor": AR.canonical_json(row["per_mtok_minor"]),
            "per_request_minor": AR.canonical_json(row["per_request_minor"]),
            "created_by": by, "created_at": now.isoformat(),
        }
        try:
            self._put(item, condition="attribute_not_exists(PK)")
        except ClientError as exc:
            raise BackendUnavailable(type(exc).__name__) from None
        return self._price_dto(item)

    _PRICE_TXN_ATTEMPTS = 3

    def create_model_prices(self, rows: list, *, actor_sub: str, slug: str,
                            idempotency_key=None, serialize=None) -> IdempotentOutcome:
        # 7e71f6fa: the audited batch, as Postgres. One TransactWriteItems:
        # [META check] + n price Puts + idempotency Puts + n audit Puts (LAST).
        clean = MP.validate_batch(rows, now=_now())
        AU.require_actor(actor_sub)
        T.require_slug(slug)
        if self._get(K.pk(slug), K.project_sk(), consistent=True) is None:
            raise NotFound(f"Project '{slug}' not found.")
        endpoint = MP.create_idem_endpoint(actor_sub) if idempotency_key else None
        if endpoint is not None:
            stored = self._lookup_idem(slug, endpoint, idempotency_key, consistent=True)
            if stored is not None:
                return IdempotentOutcome(replay_body=stored["response_json"],
                                         replay_status=int(stored["status_code"]))
        keyed = endpoint is not None and serialize is not None
        for attempt in range(self._PRICE_TXN_ATTEMPTS):
            # Re-read and rebuild everything per attempt (ACCESS-2 rule 1).
            meta = self._get(K.pk(slug), K.project_sk(), consistent=True)
            if meta is None:
                raise NotFound(f"Project '{slug}' not found.")
            pid = meta["public_id"]
            now = AU.now()
            items, dtos = [], []
            for row in clean:
                pub = _uuid()
                item = {
                    "PK": K.PRICES_PK,
                    "SK": K.model_price_sk(row["price_class"], row["effective_from"], now, pub),
                    "type": "model_price", "public_id": pub,
                    "price_class": row["price_class"], "currency": row["currency"],
                    "effective_from": row["effective_from"].isoformat(),
                    "per_mtok_minor": AR.canonical_json(row["per_mtok_minor"]),
                    "per_request_minor": AR.canonical_json(row["per_request_minor"]),
                    "created_by": actor_sub, "created_at": now.isoformat(),
                }
                items.append(item)
                dtos.append(self._price_dto(item))
            actions = [{"ConditionCheck": {
                "TableName": self.table_name,
                "Key": {"PK": _ser.serialize(K.pk(slug)),
                        "SK": _ser.serialize(K.project_sk())},
                "ConditionExpression": "attribute_exists(PK) AND public_id = :pid",
                "ExpressionAttributeValues": {":pid": _ser.serialize(pid)}}}]
            actions += [{"Put": {"TableName": self.table_name,
                                 "Item": _serialize_for_txn(it),
                                 "ConditionExpression": "attribute_not_exists(PK)"}}
                        for it in items]
            idem_index = len(actions)
            if keyed:
                actions += self._idem_put_actions(slug, endpoint, idempotency_key,
                                                  serialize(dtos), 201)
            audit_from = len(actions)
            for dto in dtos:  # LAST (ACCESS-2)
                actions.append(self._audit_put(AU.new_entry(
                    actor_sub=actor_sub, entity_type=MP.AUDIT_ENTITY,
                    entity_id=dto.public_id, action="create",
                    after=MP.snapshot(dto), at=now), slug=slug, project_public_id=pid))
            try:
                self._transact_raw(actions)
                return IdempotentOutcome(result=dtos)
            except Conflict as exc:
                if keyed:
                    replay = self._idem_replay_after_cancel(
                        slug, endpoint, idempotency_key, exc, index=idem_index)
                    if replay is not None:
                        return replay
                codes = [(r or {}).get("Code") for r in
                         (getattr(exc, "cancellation_reasons", None) or [])]
                if codes[:1] == ["ConditionalCheckFailed"]:
                    # META went away (or was re-created) between the read and the write.
                    raise NotFound(f"Project '{slug}' not found.") from None
                if any(c == "ConditionalCheckFailed" for c in codes[audit_from:]):
                    _log.error("model price audit Put refused: never retried")
                    raise BackendUnavailable(
                        "Model prices were not saved (audit entry refused); retry.") from None
                transient = any(c == _TXN_CONFLICT or "Throttl" in (c or "")
                                or c == "ProvisionedThroughputExceeded" for c in codes)
                if transient and attempt + 1 < self._PRICE_TXN_ATTEMPTS:
                    _txn_backoff(attempt)
                    continue
                raise BackendUnavailable("Model prices were not saved; retry.") from None
        raise BackendUnavailable("Model prices were not saved; retry.")  # pragma: no cover

    def list_model_prices(self, *, price_class: str | None = None) -> list:
        rows = self._query(
            KeyConditionExpression=Key("PK").eq(K.PRICES_PK)
            & Key("SK").begins_with(K.model_price_prefix(price_class)),
            ConsistentRead=True)
        return sorted((self._price_dto(r) for r in rows), key=MP.sort_key)

    def model_price_at(self, price_class: str, at):
        rows = self._query_first(
            1, KeyConditionExpression=Key("PK").eq(K.PRICES_PK)
            & Key("SK").between(K.model_price_prefix(price_class),
                                K.model_price_upto(price_class, at)),
            ScanIndexForward=False, ConsistentRead=True)
        return self._price_dto(rows[0]) if rows else None

    def export_doc(self, slug: str) -> dict:
        """Full-fidelity JSON export (PORT-8): EVERY task (keyed AND keyless) with
        all core fields + tags, plus the epics. Runtime state (owner/lease/version)
        is intentionally excluded — see ``ExportDocOut``. Timestamps are returned
        as datetimes so ``ExportDocOut`` serialises them identically to Postgres."""
        project = self._project_item(slug)
        epics = self._query(
            KeyConditionExpression=Key("PK").eq(K.pk(slug))
            & Key("SK").begins_with("EPIC#"),
            FilterExpression=Attr("type").eq("epic"),
        )
        tasks = self._query(
            KeyConditionExpression=Key("PK").eq(K.pk(slug))
            & Key("SK").begins_with("TASK#"),
            FilterExpression=Attr("type").eq("task"),
        )
        epics.sort(key=lambda e: (_pyify(e.get("position", 1000.0)), e.get("key") or ""))
        tasks.sort(key=lambda t: (_pyify(t.get("position", 1000.0)),
                                  t.get("created_at", ""), t["public_id"]))
        # SPRINT-15: milestones, sprints, settings and current assignments.
        plan = SPP.export_plan(self, slug)
        settings = SPP.project_settings(self.get_project(slug))
        return {
            "format": _EXPORT_FORMAT,
            "project": {
                "slug": project["slug"], "name": project.get("name"),
                "description": project.get("description"),
                "default_branch": project.get("default_branch", "main"),
                **settings,
                "client_id": project.get(CL.CLIENT_ATTR),  # CLIENT-6: override only
            },
            **plan,
            "clients": [{"public_id": c.public_id, "name": c.name,
                         "currency": c.currency}
                        for c in self.list_project_clients(slug)],
            "epics": [{
                "public_id": e.get("public_id"), "key": e["key"],
                "title": e["title"], "description": e.get("description"),
                "section": e.get("section", "backlog"),
                "position": _pyify(e.get("position", 1000.0)),
                "sprints": sorted(e.get(EPIC_SPRINTS_ATTR) or ()),
                "client_id": e.get(CL.CLIENT_ATTR),
            } for e in epics],
            "tasks": [{
                "public_id": t["public_id"], "key": t.get("key"),
                "epic_key": t.get("epic_key"), "title": t["title"],
                "description": t.get("description"), "status": t["status"],
                "priority": t.get("priority"), "component": t.get("component"),
                "proof_cmd": t.get("proof_cmd"), "status_note": t.get("status_note"),
                "section": t.get("section", "backlog"),
                "position": _pyify(t.get("position", 1000.0)),
                "tags": sorted(t.get("tags") or []),  # d0aacd6f: sorted on read
                "created_at": _dt(t.get("created_at")),
                "updated_at": _dt(t.get("updated_at")),
                "completed_at": _dt(t.get("completed_at")),
                "sprint": t.get("sprint_key"),
                "client_id": t.get(CL.CLIENT_ATTR),
            } for t in tasks],
        }

    def import_doc(self, slug: str, doc: dict, *, allowed_settings=None,
                   client_change_allowed: bool = True,
                   project_fields_allowed: bool = True) -> dict:
        """Idempotent full-fidelity JSON import (PORT-8): upsert each task by its
        stable ``public_id`` (create-with-public_id or update-existing) so KEYLESS
        tasks round-trip losslessly and re-import is a genuine no-op.

        Parity with the Postgres adapter: same dedup key (public_id), same counts,
        same skip-on-unchanged (no write, no version bump), same tag/epic handling,
        new items in guarded 99-item transactions (``_import_put_new``). Runtime state (owner/lease/
        version) is NOT taken from the payload — a fresh import starts each task
        unowned at version 1.

        SPRINT-15: settings, milestones and sprints first (``sprint_port`` steps
        1-3); each task's sprint and each epic's memberships ride the writes
        below (a new task and its pointer in ONE chunk, an update's move in its
        own transaction).

        CLIENT-6 (parity with ``services.import_doc``): the ``project`` header
        goes through ``update_project`` (its own transaction + change entry);
        an epic override is a separate field-level write after the epic's own
        (``_import_epic_client``); a task write that names a client it did not
        already name carries ``_override_checks`` in a TransactWriteItems
        (``_import_task_txn`` for a create, ``_import_put_moved`` for an
        update), so a concurrent detach makes it a ``failed`` row.
        Without ``client_change_allowed`` no override is ever written: a row
        whose override would change is reported in ``failed`` instead, judged
        for a task on the version-pinned read its write would use."""
        from ..specmd import canonical_public_id, validate_doc_task

        self._project_item(slug)
        # SPRINT-15: settings, milestones, sprints (``sprint_port`` steps 1-3).
        prepared = SPP.prepare(self, slug, doc, allowed_settings)
        plan = prepared.plan
        pid = self._milestone_meta_pid(slug)
        # CLIENT-6: the header is judged on a strong META read taken AFTER the
        # sprint settings were applied, so its pins see that write.
        meta = self._get(K.pk(slug), K.project_sk(), consistent=True)
        if meta is None:
            raise NotFound(f"Project '{slug}' not found.")
        failed_head = self._import_project_head(
            slug, meta, doc.get("project") or {},
            fields_allowed=project_fields_allowed, client_allowed=client_change_allowed)
        attached: dict = {}
        failed_other = len(failed_head)  # non-task failed rows (see _import_result)

        def _doc_client(row):
            """(want, error) for a row's client_id; ``_KEEP`` when absent."""
            if "client_id" not in row:
                return _KEEP, None
            try:
                cid = CL.parse_override_client_id(row["client_id"])
            except InvalidInput:
                return _KEEP, CL.CLIENT_NOT_FOUND
            if cid is not None:
                if cid not in attached:
                    attached[cid] = self.client_attached(slug, cid)
                if not attached[cid]:
                    return _KEEP, CL.CLIENT_NOT_FOUND
            return cid, None

        epic_rows: dict = {}
        created_epics = updated_epics = 0
        created_tasks = updated_tasks = unchanged_tasks = 0
        failed: list[dict] = []
        now_dt = _now()
        now = now_dt.isoformat()

        # --- epics: bulk-load existing partition, upsert by key ------------
        existing_epics = {
            it["key"]: it for it in self._query(
                KeyConditionExpression=Key("PK").eq(K.pk(slug))
                & Key("SK").begins_with("EPIC#"),
                FilterExpression=Attr("type").eq("epic"),
                # SPRINT-6 (reliability P3): strong, so an epic created a moment
                # ago is updated SET-only, never re-put whole (which would drop
                # its sprint_keys and orphan its SPITEM# pointers). CLIENT-6:
                # strong, as Postgres reads the epics it judges the override
                # change on (security P2 on 90788b5e).
                ConsistentRead=True,
            ) if it.get("key")
        }
        epic_writes = []
        created_here: dict = {}
        epic_clients: dict = {}
        epic_read: dict = {}  # epic key -> the override as read (None: new)

        def _epic_client(ekey, pe, stored):
            """Judge an epic row's override against ``stored`` (the override the
            epic will have before this row: an earlier row's, else the read)."""
            nonlocal failed_other
            want, err = _doc_client(pe)
            epic_read.setdefault(ekey, stored)
            stored = epic_clients.get(ekey, stored)
            if err is None and want is not _KEEP and want != stored:
                if client_change_allowed:
                    epic_clients[ekey] = want
                else:
                    err = CL.CLIENT_CHANGE_NEEDS_BILLING
            if err is not None:
                failed.append({"task_key_or_line": f"epic {ekey}", "error": err})
                failed_other += 1

        for pe in doc.get("epics", []) or []:
            ekey = pe.get("key")
            if not ekey:
                continue
            epic_rows[ekey] = pe   # SPRINT-15: last row wins, as for fields
            existing = existing_epics.get(ekey)
            again = created_here.get(ekey)
            if again is not None:
                # f59957e9 (data-reviewer, parity): a key repeated in the
                # document updates the epic this import is creating (last
                # write wins, counted as an update), as Postgres does.
                again.update({
                    "title": pe.get("title") or again["title"],
                    "description": pe.get("description"),
                    "section": pe.get("section") or "backlog",
                    **({"position": pe["position"]}
                       if pe.get("position") is not None else {}),
                })
                updated_epics += 1
                _epic_client(ekey, pe, None)
                continue
            # Epics dedup on key (not public_id), so a fresh public_id is minted
            # for parity with the Postgres adapter (see the note there).
            item = existing or {
                "PK": K.pk(slug), "SK": K.epic_sk(ekey), "type": "epic",
                "public_id": _uuid(), "key": ekey,
                "created_at": _iso(pe.get("created_at")) or now,
                CL.CHANGED_ATTR: now,  # PORTAL-2: client marker, set at create
            }
            item.update({
                "title": pe.get("title") or ekey,
                "description": pe.get("description"),
                "section": pe.get("section") or "backlog",
                "position": pe.get("position", 1000.0) if pe.get("position") is not None else 1000.0,
                "updated_at": now,
            })
            epic_writes.append(item)
            if existing:
                updated_epics += 1
            else:
                created_epics += 1
                created_here[ekey] = item
            _epic_client(ekey, pe, (existing or {}).get(CL.CLIENT_ATTR))

        # --- tasks: bulk-load existing partition, dedup by public_id -------
        # STATUSLOG-5: keyed by the CANONICAL id, since the incoming ids are
        # canonicalised by validate_doc_task. A legacy item stored verbatim
        # (upper-case/unhyphenated, before STATUSLOG-5) is then still matched
        # and updated in place at its own SK, never duplicated.
        existing_tasks = {
            canonical_public_id(it["public_id"]): it for it in self._query(
                KeyConditionExpression=Key("PK").eq(K.pk(slug))
                & Key("SK").begins_with("TASK#"),
                FilterExpression=Attr("type").eq("task"),
                ConsistentRead=True,      # see import_spec
            )
        }
        # De-duplicate within this import by public_id (last wins), parity with
        # the Postgres adapter — otherwise two payload rows with the same
        # public_id would both write to the same SK (silent last-wins) where
        # Postgres would raise. Keyless-of-public_id rows (hand-authored) always
        # create under a minted id and are processed as-is.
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
            want, err = _doc_client(t)
            if err is not None:
                failed.append({"task_key_or_line": _doc_task_label(t), "error": err})
                continue
            t = {**t, "_client": want}
            if t.get("public_id"):
                deduped[t["public_id"]] = t
            else:
                keyless_rows.append(t)

        task_writes = []
        client_creates = []
        task_updates = []

        def make_build(t, pubid, section, position, desired_tags, want, status):
            """The update of an EXISTING task from doc row ``t``, rebuilt from
            each (version-pinned) read by ``_import_put_updates``. STATUSLOG-5:
            deliberately keeps a legacy item's own public_id spelling (its SK
            and child rows are keyed on it). SPRINT-15: the sprint move rides
            the write (``_import_move_existing``); ``read`` None = deleted
            meanwhile, so the plan forgets the task."""
            def _build(read):
                if read is None:
                    plan.forget(canonical_public_id(pubid))
                    return None
                key = self._import_sprint_key(plan, read, t, status)
                if (self._doc_item_unchanged(read, t, section, position,
                                             desired_tags, want)
                        and key == read.get("sprint_key")):
                    plan.forget(read["public_id"])
                    return None
                if (want is not _KEEP and not client_change_allowed
                        and want != read.get(CL.CLIENT_ATTR)):
                    plan.forget(read["public_id"])
                    return _IMPORT_REFUSED
                fields = {
                    "key": t.get("key"), "epic_key": t.get("epic_key"),
                    "title": t["title"], "description": t.get("description"),
                    "status": t.get("status") or "todo",
                    "priority": t.get("priority"),
                    "component": t.get("component"),
                    "proof_cmd": t.get("proof_cmd"),
                    "status_note": t.get("status_note"), "section": section,
                    "position": position, "tags": desired_tags,
                    "updated_at": now,
                }
                if t.get("completed_at") is not None:
                    fields["completed_at"] = _iso(t.get("completed_at"))
                if want is not _KEEP:
                    fields[CL.CLIENT_ATTR] = want
                return self._import_move_existing(
                    slug, pid, plan, read,
                    self._import_updated_item(read, fields, now_dt), key, now_dt)
            return _build

        for t in list(deduped.values()) + keyless_rows:
            pubid = t.get("public_id") or _uuid()
            section = t.get("section") or "backlog"
            position = t.get("position", 1000.0) if t.get("position") is not None else 1000.0
            desired_tags = sorted(dict.fromkeys(t.get("tags") or []))  # d0aacd6f: sorted
            want = t["_client"]
            existing = existing_tasks.get(pubid)
            status = t.get("status") or "todo"
            if (existing is None and want not in (_KEEP, None)
                    and not client_change_allowed):
                failed.append({"task_key_or_line": _doc_task_label(t),
                               "error": CL.CLIENT_CHANGE_NEEDS_BILLING})
                continue
            build = make_build(t, pubid, section, position, desired_tags, want, status)
            if existing is None:
                item = {
                    "PK": K.pk(slug), "SK": K.task_sk(pubid), "type": "task",
                    "project_slug": slug, "public_id": pubid, "key": t.get("key"),
                    "epic_key": t.get("epic_key"), "title": t["title"],
                    "description": t.get("description"),
                    "status": status,
                    "priority": t.get("priority"), "component": t.get("component"),
                    "proof_cmd": t.get("proof_cmd"),
                    "status_note": t.get("status_note"), "section": section,
                    "owner": None, "lease_expires_at": None, "position": position,
                    "version": 1, "tags": desired_tags,
                    "created_at": _iso(t.get("created_at")) or now,
                    "updated_at": _iso(t.get("updated_at")) or now,
                    "completed_at": _iso(t.get("completed_at")),
                    CL.CLIENT_ATTR: None if want is _KEEP else want,
                    CL.CHANGED_ATTR: now,  # PORTAL-2: client marker, set at create
                    **self._clock_attrs(SC.opened(status, now_dt)),
                }
                created_tasks += 1
                key = self._import_sprint_key(plan, None, {**t, "public_id": pubid}, status)
            elif (self._doc_item_unchanged(existing, t, section, position, desired_tags,
                                           want)
                  and self._import_sprint_key(plan, existing, t, status)
                  == existing.get("sprint_key")):
                unchanged_tasks += 1  # no write, no version bump
                continue
            else:
                task_updates.append((existing, build, _doc_task_label(t)))
                updated_tasks += 1
                continue
            self._apply_task_gsi(item)
            # SPRINT-15 + a0611675: the task, its sprint pointer and its epic
            # marker, as one group.
            group = self._import_join_new(slug, pid, plan, item, key, now_dt)
            if item.get(CL.CLIENT_ATTR):
                client_creates.append((group, _doc_task_label(t), build, key))
            else:
                task_writes.append(group)

        self._require_not_deleting(slug)  # f59957e9: before any write
        epic_writes = self._import_epic_updates(  # CLIENT-4
            slug, epic_writes, set(existing_epics),
            ("title", "description", "section", "position"))
        epic_targets = {}
        if not plan.noop:
            epic_writes, epic_targets = self._import_epic_sprints(
                slug, pid, plan, epic_rows, epic_writes, now_dt)
        # Order matters (security P2 on dcbb99b): new epics, THEN their client
        # overrides, THEN the new tasks, so a new task is never visible, even
        # briefly, to the client its epic had before this import (Postgres
        # writes all of it in one transaction).
        self._import_put_new(epic_writes, plan=plan)
        for ekey, want in epic_clients.items():  # CLIENT-6: after the epic exists
            if want == epic_read.get(ekey):
                # Set and set back within the document: no change, so no write
                # and no marker move (Postgres: no attribute history).
                continue
            if not self._import_epic_client(slug, ekey, want, meta["public_id"]):
                failed.append({"task_key_or_line": f"epic {ekey}",
                               "error": CL.CLIENT_NOT_FOUND})
                failed_other += 1
        self._import_put_new(task_writes, plan=plan)
        for group, label, build, key in client_creates:
            group = group if isinstance(group, list) else [group]
            item = group[0]
            # SPRINT-15 + a0611675: the pointer and the epic marker ride the
            # create, and the target sprint's state check comes LAST (a lost one is the
            # import's retry-safe 503, as for a chunk of new tasks).
            extra = [{"Put": {"TableName": self.table_name,
                              "Item": _serialize_for_txn(it)}} for it in group[1:]]
            if key is not None and plan.sprint(key) is not None:
                extra.append(self._import_sprint_check(K.pk(slug), pid, plan.sprint(key)))
            created = None
            for again in range(2):
                try:
                    # Conditional (reliability P2): never overwrite a task
                    # created (and perhaps claimed) since the bulk read, e.g.
                    # by an overlapping retry of this same import.
                    created = self._import_task_txn(
                        slug, item, ("attribute_not_exists(PK)", {}, {}),
                        meta["public_id"], create=True, extra=extra)
                    break
                except Conflict:
                    # It exists now: update it like any existing task,
                    # version-pinned.
                    read = self._get(item["PK"], item["SK"], consistent=True)
                    if read is not None:
                        created_tasks -= 1
                        updated_tasks += 1
                        task_updates.append((read, build, label))
                        break
                    if again:
                        # Created and deleted meanwhile, twice: a retry-safe
                        # 503 (nothing of this row written).
                        raise BackendUnavailable(
                            f"Import of task {item.get('public_id')!r} kept "
                            "conflicting with concurrent writes; retry.") from None
                    # Created and deleted meanwhile: create it once more, as
                    # Postgres would have (reliability P3).
            if created is False:
                created_tasks -= 1
                plan.forget(item["public_id"])
                failed.append({"task_key_or_line": label,
                               "error": CL.CLIENT_NOT_FOUND})
        if epic_targets:
            self._import_add_epic_sprints(slug, pid, plan, epic_targets, now_dt)
        moved, refused = self._import_put_updates(
            task_updates, slug=slug, project_public_id=meta["public_id"])
        updated_tasks -= moved + len(refused)
        unchanged_tasks += moved
        failed.extend(refused)
        return SPP.finish({
            "epics_created": created_epics, "epics_updated": updated_epics,
            "tasks_created": created_tasks, "tasks_updated": updated_tasks,
            "tasks_unchanged": unchanged_tasks, "failed": failed_head + failed,
            "failed_other": failed_other,
        }, prepared, self, slug)

    def _import_project_head(self, slug: str, meta: dict, head: dict, *,
                             fields_allowed: bool, client_allowed: bool) -> list:
        """CLIENT-6 / L9: the import's ``project`` header through
        ``update_project`` (SET of the changed fields, ``public_id`` pinned, the
        attachment checked when a client is named, one ``project`` change
        entry). Judged on the strong META read; returns the header's ``failed``
        rows. Same plan as Postgres (``CL.project_import_plan``)."""
        if not any(k in head for k in (*CL.IMPORT_PROJECT_FIELDS, "client_id")):
            return []
        stored = {k: meta.get(k) for k in CL.IMPORT_PROJECT_FIELDS}
        stored["default_branch"] = meta.get("default_branch", "main")
        stored["client_id"] = meta.get(CL.CLIENT_ATTR)
        patch, failed = CL.project_import_plan(
            head, stored, fields_allowed=fields_allowed, client_allowed=client_allowed)
        if patch.get("client_id") and not self.client_attached(slug, patch["client_id"]):
            del patch["client_id"]
            failed.append({"task_key_or_line": CL.IMPORT_PROJECT_ROW,
                           "error": CL.CLIENT_NOT_FOUND})
        if patch:
            try:
                self.update_project(slug, patch)
            except InvalidInput as exc:  # detached meanwhile: the rest still applies
                if "client_id" not in patch or exc.args[:1] != (CL.CLIENT_NOT_FOUND,):
                    raise
                patch.pop("client_id", None)
                failed.append({"task_key_or_line": CL.IMPORT_PROJECT_ROW,
                               "error": CL.CLIENT_NOT_FOUND})
                if patch:
                    self.update_project(slug, patch)
        return failed

    def _import_epic_client(self, slug: str, ekey: str, cid, project_public_id: str) -> bool:
        """CLIENT-6: SET (or REMOVE, for None) an epic's override as its own
        field-level write; a SET carries ``_override_checks``. False when the
        attachment check failed (detached meanwhile). An epic deleted
        meanwhile is skipped (True: nothing to report, as Postgres would 404 the
        project instead). Bounded retry on a TransactionConflict."""
        key = {"PK": _ser.serialize(K.pk(slug)), "SK": _ser.serialize(K.epic_sk(ekey))}
        # PORTAL-2: the client marker moves in the same Update as the override
        # (as an epic PATCH's _with_client_marker); the caller only sends an
        # override that differs from the value it read.
        names = {"#c": CL.CLIENT_ATTR, "#upd": "updated_at", "#m": CL.CHANGED_ATTR}
        for attempt in range(_UNGUARDED_ATTEMPTS):
            if attempt:
                _txn_backoff(attempt)
            vals = {":upd": _ser.serialize(_now_iso())}
            if cid is None:
                expr = "SET #upd = :upd, #m = :upd REMOVE #c"
                checks = []
            else:
                expr = "SET #c = :c, #upd = :upd, #m = :upd"
                vals[":c"] = _ser.serialize(cid)
                checks = self._override_checks(slug, cid, project_public_id)
            try:
                self._transact_raw([{"Update": {
                    "TableName": self.table_name, "Key": key,
                    "UpdateExpression": expr,
                    "ConditionExpression": "attribute_exists(PK)",
                    "ExpressionAttributeNames": names,
                    "ExpressionAttributeValues": vals}}, *checks])
                return True
            except Conflict as exc:
                if checks and self._override_lost(exc, 1, 2):
                    return False
                codes = [(r or {}).get("Code") for r in
                         getattr(exc, "cancellation_reasons", None) or []]
                if codes and codes[0] == _CCF:
                    return True  # the epic is gone
                if codes and _TXN_CONFLICT not in codes:
                    raise BackendUnavailable(
                        f"Import of epic {ekey!r} client was rejected: {codes}") from exc
        raise BackendUnavailable(
            f"Import of epic {ekey!r} client did not commit after "
            f"{_UNGUARDED_ATTEMPTS} attempts (concurrent updates); retry.")

    def _import_task_txn(self, slug: str, item: dict, cond, project_public_id: str,
                         *, create: bool = False, extra=()):
        """CLIENT-6: write ONE import task item that names a client it did not
        already name, in a TransactWriteItems with ``_override_checks``.
        ``cond`` is ``(expr, names, values)`` for the Put: an update's version
        pin, or ``attribute_not_exists(PK)`` for a ``create``. Returns True when
        written, False when an override check failed (detached meanwhile), and
        raises ``Conflict`` when the Put's own condition failed (the task exists
        now / moved on: the caller re-reads), or, for an update, on a
        TransactionConflict. A create retries a TransactionConflict here.

        ``extra`` (SPRINT-15 / a0611675, creates): the new task's sprint pointer,
        its epic marker and the target sprint's state check, AFTER the override
        checks (so their indexes are unchanged). A lost sprint check is the
        import's documented retry-safe 503, as for a chunk of new tasks."""
        put = {"TableName": self.table_name,
               "Item": _serialize_for_txn(item)}
        if cond is not None:
            expr, names, values = cond
            put["ConditionExpression"] = expr
            if names:
                put["ExpressionAttributeNames"] = names
            if values:
                put["ExpressionAttributeValues"] = {
                    k: _ser.serialize(v) for k, v in _ddbify(values).items()}
        for attempt in range(_UNGUARDED_ATTEMPTS):
            if attempt:
                _txn_backoff(attempt)
            try:
                self._transact_raw([{"Put": put}, *self._override_checks(
                    slug, item[CL.CLIENT_ATTR], project_public_id), *extra])
                return True
            except Conflict as exc:
                if self._override_lost(exc, 1, 2):
                    return False
                codes = [(r or {}).get("Code") for r in
                         getattr(exc, "cancellation_reasons", None) or []]
                if cond is not None and (not codes or codes[0] == _CCF
                                         or (_TXN_CONFLICT in codes and not create)):
                    raise  # the caller re-reads and rebuilds
                if codes and _TXN_CONFLICT not in codes:
                    raise BackendUnavailable(
                        f"Import of task {item.get('public_id')!r} was rejected: "
                        f"{codes}") from exc
        raise BackendUnavailable(
            f"Import of task {item.get('public_id')!r} did not commit after "
            f"{_UNGUARDED_ATTEMPTS} attempts (concurrent updates); retry.")

    @staticmethod
    def _doc_item_unchanged(existing: dict, t: dict, section: str, position,
                            desired_tags: list, want=_KEEP) -> bool:
        """True when every import-controlled field of the stored task already
        matches the JSON payload — mirrors the Postgres ``_doc_task_unchanged`` so
        a re-import is a genuine no-op on both backends. Timestamps/runtime state
        are not part of change detection (parity)."""
        return (
            existing.get("key") == t.get("key")
            and existing.get("epic_key") == t.get("epic_key")
            and existing.get("title") == t.get("title")
            and existing.get("description") == t.get("description")
            and existing.get("status") == (t.get("status") or "todo")
            and existing.get("priority") == t.get("priority")
            and existing.get("component") == t.get("component")
            and existing.get("proof_cmd") == t.get("proof_cmd")
            and existing.get("status_note") == t.get("status_note")
            and existing.get("section", "backlog") == section
            and _pyify(existing.get("position", 1000.0)) == position
            and set(existing.get("tags") or []) == set(desired_tags)
            # CLIENT-6: ``_KEEP`` (absent in the doc) is never a change.
            and (want is _KEEP or existing.get(CL.CLIENT_ATTR) == want)
        )

    # ----- jira integration config (SLS-J3) ---------------------------- #
    def _jira_config_dto(self, it) -> JiraConfigDTO:
        ct = it.get("cached_transitions")
        return JiraConfigDTO(
            base_url=it["base_url"], email=it["email"],
            api_token_encrypted=it.get("api_token_encrypted"),
            jira_project_key=it["jira_project_key"],
            enabled=bool(it.get("enabled", False)),
            cached_transitions=_pyify(ct) if ct is not None else None,
            updated_at=_dt(it.get("updated_at")),
        )

    def get_jira_config(self, slug: str) -> JiraConfigDTO | None:
        self._project_item(slug)  # NotFound (project)
        it = self._get(K.pk(slug), K.jira_config_sk())
        return None if it is None else self._jira_config_dto(it)

    def create_jira_config(self, slug: str, data: dict) -> JiraConfigDTO:
        self._project_item(slug)
        item = {
            "PK": K.pk(slug), "SK": K.jira_config_sk(), "type": "jira_config",
            "base_url": data["base_url"], "email": data["email"],
            # Only the ciphertext is ever stored; plaintext never reaches here.
            "api_token_encrypted": data.get("api_token_encrypted"),
            "jira_project_key": data["jira_project_key"],
            "enabled": data.get("enabled", False),
            "cached_transitions": None,
            "updated_at": _now_iso(),
        }
        # Singleton create-once: attribute_not_exists(PK) on this (PK, JIRACFG)
        # key fails when a config already exists -> Conflict, matching Postgres'
        # UNIQUE(project_id) backstop. Values bind via the item, never a
        # string-formatted expression.
        try:
            self._put(item, condition=Attr("PK").not_exists())
        except ClientError as exc:
            if _is_conditional(exc):
                raise Conflict(
                    "Jira config already exists for this project."
                ) from exc
            raise BackendUnavailable(str(exc)) from exc  # pragma: no cover
        return self._jira_config_dto(item)

    def update_jira_config(self, slug: str, data: dict) -> JiraConfigDTO:
        self._project_item(slug)
        it = self._get(K.pk(slug), K.jira_config_sk())
        if it is None:
            raise NotFound("Jira config not found for this project.")
        for fld in ("base_url", "email", "api_token_encrypted",
                    "jira_project_key", "enabled"):
            if fld in data:
                it[fld] = data[fld]
        it["updated_at"] = _now_iso()
        self._put(it)
        return self._jira_config_dto(it)

    def set_jira_transitions(self, slug: str, transitions: dict) -> None:
        self._project_item(slug)
        it = self._get(K.pk(slug), K.jira_config_sk())
        if it is None:
            raise NotFound("Jira config not found for this project.")
        it["cached_transitions"] = transitions
        it["updated_at"] = _now_iso()
        self._put(it)

    def record_jira_sync(self, slug: str, task_ident: str, *,
                         issue_key: str | None = None,
                         error: str | None = None) -> None:
        """Best-effort write-back of a Jira sync result (SLS-J4).

        D2 (twin of the Postgres reference): updates ONLY ``jira_issue_key`` /
        ``jira_sync_error`` on the task base item and does NOT bump ``version``
        nor allocate a change-log ``seq`` / write a change item — so
        optimistic-locking and the UI delta feed are unperturbed. On error the
        existing ``jira_sync_error`` audit event is emitted (the /events path,
        NOT the change-log).

        A SCOPED ``UpdateItem`` (SET the two attrs, REMOVE the error on success)
        mirrors Postgres' column-scoped UPDATE: it touches only these two
        attributes, so a concurrent ``version`` bump is never clobbered (no
        lost-update — full-item PutItem would). Values bind via
        ``ExpressionAttributeValues``, never a string-formatted expression."""
        self._project_item(slug)
        base = self._get_task_base(slug, task_ident, consistent=True)
        names: dict = {}
        set_parts: list[str] = []
        remove_parts: list[str] = []
        values: dict = {}
        if issue_key is not None:
            names["#jik"] = "jira_issue_key"
            set_parts.append("#jik = :jik")
            values[":jik"] = issue_key
        # ``error`` is the new value: a message on failure, or None to CLEAR the
        # attribute on success (REMOVE -> reads back as None, matching Postgres).
        names["#jse"] = "jira_sync_error"
        if error is not None:
            set_parts.append("#jse = :jse")
            values[":jse"] = error
        else:
            remove_parts.append("#jse")
        expr = ""
        if set_parts:
            expr += "SET " + ", ".join(set_parts)
        if remove_parts:
            expr += (" " if expr else "") + "REMOVE " + ", ".join(remove_parts)
        kwargs = dict(
            Key={"PK": base["PK"], "SK": base["SK"]},
            UpdateExpression=expr,
            # f59957e9 (data-reviewer F2, reviewer P1-2): an UpdateItem with no
            # condition upserts, so a write-back racing a task or project
            # delete left a typeless TASK# stub that outlived the delete. The
            # task must still exist; gone is a no-op (a background hook: nothing
            # to report).
            ConditionExpression="attribute_exists(PK)",
            ExpressionAttributeNames=names,
        )
        if values:
            # Resource-level Table.update_item takes PLAIN python values (the
            # SDK marshals them) — mirror the counter ADD at reserve_number.
            kwargs["ExpressionAttributeValues"] = _ddbify(values)
        try:
            self.table.update_item(**kwargs)
        except ClientError as exc:
            if _is_conditional(exc):
                return  # the task was deleted meanwhile
            raise BackendUnavailable(str(exc)) from exc  # pragma: no cover - infra
        except BotoCoreError as exc:  # pragma: no cover - infra
            raise BackendUnavailable(str(exc)) from exc
        if error is not None:
            self._emit_event(slug, "jira_sync_error",
                             task_pubid=base["public_id"],
                             task_key=base.get("key"), message=error)


# --------------------------------------------------------------------------- #
# module helpers
# --------------------------------------------------------------------------- #
def _idem_part_sk(endpoint: str, key: str, n: int) -> str:
    """SK of part ``n`` (>= 1) of an idempotency record. A distinct ``IDEMPART#``
    prefix so no caller-chosen key can ever collide with another record's main
    ``IDEM#`` item; the trailing integer is always the last ``#`` segment."""
    return f"IDEMPART#{endpoint}#{key}#{n}"


def _bin(v):
    """Raw bytes of a read Binary attribute (boto3 returns ``Binary``)."""
    return v.value if isinstance(v, Binary) else v


def _member_txn_retryable(reasons) -> bool:
    """ACCESS-5: retry a cancelled client-member transaction only for a failed
    condition or a transaction conflict. Throttling, validation or item-size
    reasons are a backend problem (503), not contention (409 BUSY). No reasons
    at all (a bare ConditionalCheckFailedException) counts as a condition."""
    codes = {(r or {}).get("Code") for r in reasons} - {None, "None"}
    return codes <= {_CCF, "TransactionConflict"}


def _cannot_create(op: str, body: dict) -> bool:
    """f59957e9 (reliability R4): an Update whose condition requires its item
    to exist cannot recreate anything a delete swept, so it needs no META guard.
    Only the two actions a timer close builds are recognised, by their exact
    condition and key: a time entry's ``_TE_CLOSE_COND`` and TRUN#'s ``rv = :rv``.
    Without this, a timer switch or an automatic start in project B that closes
    the person's entry in part-deleted project A was a 404 naming A."""
    if op != "Update":
        return False
    # Exact matches, never a prefix (reviewer/security re-verify: a prefix also
    # exempted the audited time-entry PATCH, which must stay a 404).
    cond = body.get("ConditionExpression") or ""
    sk = (body.get("Key") or {}).get("SK", {}).get("S", "")
    return ((cond == _TE_CLOSE_COND and sk.startswith(K.time_entry_prefix()))
            or (cond == "rv = :rv" and sk.startswith(K.task_running_prefix())))


def _running_entries(items) -> list[tuple[str, str]]:
    """delete_project (TIME-3): ``(sub, entry_id)`` of every RUNNING time entry
    among ``items`` (a page read with ``public_id, principal_sub, ended_at,
    type``). Other item types and malformed principals are skipped."""
    out = []
    for r in items:
        if r.get("type") != "time_entry" or r.get("ended_at"):
            continue
        try:
            K.require_principal_sub(r.get("principal_sub"))
        except ValueError:
            continue
        if T.require_entry_id(r.get("public_id")):
            out.append((r["principal_sub"], r["public_id"]))
    return out


def _txn_backoff(attempt: int) -> None:
    """Jittered exponential pause before retrying a transaction collision:
    ~25 ms, 50 ms, 100 ms ... (full jitter), capped at 400 ms."""
    time.sleep(random.uniform(0, min(0.4, 0.025 * (2 ** attempt))))


def _retry_txn_conflict(call, **kwargs):
    """Run a single-item write, retrying ``TransactionConflictException``.

    BOARDS-PRE-2 (reliability P1): a keyed lock acquire now writes the LOCK item
    inside a TransactWriteItems, and a plain PutItem/UpdateItem on an item that
    a transaction is mid-flight on is rejected with this code — which botocore
    does NOT retry. Without this, a holder's renew/release (or a keyless acquire)
    racing a keyed acquire of the same resource would 503 where Postgres simply
    blocks and succeeds. Every other error, including a failed condition, is
    raised to the caller unchanged."""
    for attempt in range(_LOCK_TXN_ATTEMPTS):
        try:
            return call(**kwargs)
        except ClientError as exc:
            code = exc.response.get("Error", {}).get("Code", "")
            if (code != "TransactionConflictException"
                    or attempt + 1 >= _LOCK_TXN_ATTEMPTS):
                raise
            _txn_backoff(attempt)


# BOARDS-PRE-3: bounded optimistic retries for an epic PATCH (see update_epic).
# Jittered backoff between attempts keeps a burst of same-epic PATCHes from
# retrying in lockstep (measured: 12 racers, all committed within the budget).
_EPIC_PATCH_ATTEMPTS = 8
_PROJECT_PATCH_ATTEMPTS = 8  # BOARDS-PRE-5: same retry shape as epic PATCH
# BOARDS-PRE-8: no-If-Match task PATCH/status/release retries on a lost version
# guard. 10, not 8: N racers need up to N rounds, and the race tests run 8.
_UNGUARDED_ATTEMPTS = 10

# TIME-3: bounded re-read-and-retry of a time-entry transaction cancelled by a
# race the caller did not cause (another runner, a stopper, a TransactionConflict).
# Generous enough for TIMER_MAX_RUNNERS_PER_TASK + 1 people starting on one task
# at once: each round, at least one of them commits.
_TIMER_TXN_ATTEMPTS = T.START_ATTEMPTS
_TERMINAL = frozenset(s.value for s in TERMINAL_STATUSES)


# Keys, index keys and identity attributes a PATCH may never name. The Marshmallow
# ``*Patch`` schemas already reject unknown keys (422); this is defence in depth
# should a future schema field ever collide with an internal attribute.
_UNPATCHABLE = frozenset({"PK", "SK", "type", "public_id", "slug", "key",
                          "created_at", "updated_at"})


def _with_client_marker(patch: dict, item: dict, now_iso: str) -> dict:
    """PORTAL-2: ``patch`` plus the ``client_changed_at`` marker when the patch
    changes the stored ``client_id`` of ``item`` (the item as read; the Update is
    pinned to it). Absent and null are the same stored value, so a same-value
    PATCH does not move the marker. Only for the Update expression."""
    if ("client_id" in patch
            and (patch["client_id"] or None) != (item.get(CL.CLIENT_ATTR) or None)):
        return {**patch, CL.CHANGED_ATTR: now_iso}
    return patch


def _iso_date_or_none(value, slug=None):
    """SPRINT-12: a stored ISO date, or ``None``. A malformed value (only a hand
    edit can write one; Postgres's ``date`` column refuses it) reads as ``None``
    and is logged, so it can never make every read of the project a 500."""
    if not value:
        return None
    try:
        return date.fromisoformat(str(value))
    except ValueError:
        _log.warning("project %s: malformed sprint_enforce_after ignored", slug)
        return None


def _patch_update_expr(patch: dict, now_iso: str):
    """Build ``(UpdateExpression, names, values)`` that SETs only the patched
    attributes plus ``updated_at``; a ``None`` value REMOVEs the attribute (the
    put path strips ``None``, so absence is the stored form of null). Every
    attribute name goes through a ``#f<i>`` alias (``name``/``section``/
    ``position`` are DynamoDB reserved words) and every value binds via
    ``:v<i>`` — patch keys come from the Marshmallow ``*Patch`` schema and values
    are never formatted into the expression string."""
    names = {"#upd": "updated_at"}
    vals = {":upd": now_iso}
    sets = ["#upd = :upd"]
    removes = []
    for i, (k, v) in enumerate(patch.items()):
        if k in _UNPATCHABLE or k.startswith("GSI"):
            raise ValueError(f"refusing to patch reserved attribute {k!r}")
        alias = f"#f{i}"
        names[alias] = k
        if v is None:
            removes.append(alias)
        else:
            vals[f":v{i}"] = v
            sets.append(f"{alias} = :v{i}")
    expr = "SET " + ", ".join(sets)
    if removes:
        expr += " REMOVE " + ", ".join(removes)
    return expr, names, vals


def _unversioned_pins(item: dict) -> dict:
    """The ``_UNVERSIONED_TASK_ATTRS`` of a task item as just read (None when
    absent). Take it BEFORE changing the item, so the pins name what was READ."""
    return {a: item.get(a) for a in _UNVERSIONED_TASK_ATTRS}


def _owner_guard(item: dict, agent, require_owner: bool) -> dict:
    """``_unversioned_pins`` plus, when the 1db68968 ownership guard applies, a
    pin on ``owner`` as read. Every owner change already bumps ``version`` (claim,
    release, PATCH, complete), so this is belt-and-braces: the write can only
    commit against the owner ``_check_owner`` approved, whatever writes a future
    path adds. A lost pin re-reads and re-checks via ``_retry_unguarded``."""
    pins = _unversioned_pins(item)
    if require_owner:
        pins["owner"] = item.get("owner")
    return pins


def _check_owner(item: dict, agent, require_owner: bool, *,
                 release: bool = False) -> None:
    """1db68968 / 5d0a60ff: twin of ``PostgresBackend._check_owner``, on the
    item as read by this attempt (its write is conditioned on that read)."""
    if require_owner and task_held_by_other(
            item.get("owner"), item.get("status"), agent,
            (t.value for t in TERMINAL_STATUSES)):
        raise LeaseNotHeld.for_change(item.get("key") or item["public_id"],
                                      agent=agent, owner=item["owner"],
                                      release=release)


def _pinned_condition(expected: int, pins: dict):
    """``(ConditionExpression, names, values)`` for a full-item task Put: the
    version guard plus each pinned attribute still equal to its read value, or
    still absent/NULL if it was read as absent (an import can store NULL; the
    put path strips None, so either form means "no value"). Attribute names go
    through ``#u<i>`` aliases and every value binds via ``:u<i>`` — nothing is
    formatted into the expression but generated placeholder names."""
    parts, names, values = _pin_terms(pins)
    return (" AND ".join(["#v = :expected", *parts]),
            {"#v": "version", **names}, {":expected": expected, **values})


def _pin_terms(pins: dict):
    """The per-attribute half of ``_pinned_condition``: ``([term], names,
    values)`` with no version term, for a caller (``complete_task``) that
    already builds its own version + guard condition."""
    parts: list[str] = []
    names: dict = {}
    values: dict = {}
    for i, (attr, val) in enumerate(pins.items()):
        alias = f"#u{i}"
        names[alias] = attr
        if val is None:
            parts.append(f"(attribute_not_exists({alias}) OR "
                         f"attribute_type({alias}, :nulltype))")
            values[":nulltype"] = "NULL"
        else:
            parts.append(f"{alias} = :u{i}")
            values[f":u{i}"] = val
    return parts, names, values


def _is_conditional(exc: ClientError) -> bool:
    return exc.response.get("Error", {}).get("Code") == \
        "ConditionalCheckFailedException"


def _check_version(current: int, expected: str | None) -> None:
    """Mirror of Postgres ``_check_version``: numeric compare via
    ``version_token_matches`` (``"03"`` == 3)."""
    if expected is None:
        return
    if not version_token_matches(current, expected):
        raise VersionConflict(
            f"Version conflict: task is at v{current}, you sent If-Match "
            f"{expected!r}. Re-read and retry."
        )


class _View:
    """Lightweight attribute bag for the SPEC.md renderer."""

    def __init__(self, **kw):
        self.__dict__.update(kw)


class _DynSweep:
    """SPRINT-9: the DynamoDB operations ``sprint_close.run`` drives (see the
    note above ``DynamoBackend.close_sprint``). The sprint is pinned by key AND
    public_id, so a sprint re-created on the key is never touched."""

    def __init__(self, be: "DynamoBackend", slug: str, ident: str, action: str):
        self.be, self.slug, self.action = be, slug, action
        self.pid = be._milestone_meta_pid(slug)
        it = be._sprint_item(slug, self.pid, ident)
        self.key, self.pubid = it["key"], it["public_id"]
        self._last: list | None = None   # the latest strong read of members

    # --- reads ------------------------------------------------------------
    def _item(self) -> dict:
        it = self.be._get(K.pk(self.slug), K.sprint_sk(self.key), consistent=True)
        if not self.be._sprint_ok(it, self.pid) or it.get("public_id") != self.pubid:
            raise SP.not_found()
        return it

    def read(self) -> SprintDTO:
        return self.be._sprint_dto(self._item())

    def resolve(self, ref) -> SprintDTO:
        if SM.wants_backlog(ref):
            self.be.ensure_backlog_sprint(self.slug)
        try:
            return self.be._sprint_dto(self.be._sprint_item(self.slug, self.pid, ref))
        except NotFound:
            raise SC_.unknown_target() from None

    def sprints(self) -> list[SprintDTO]:
        return self.be.list_sprints(self.slug)

    def _members(self) -> list:
        """The task items in this sprint now: its pointers + strong BatchGet,
        keeping only items that still name it (a stale pointer is ignored)."""
        rows = self.be._sprint_task_items(self.slug, self.pid, self.key)
        self._last = [r for r in rows if r.get("type") == "task"
                      and r.get("sprint_key") == self.key]
        return self._last

    def has_unfinished(self, cur) -> bool:
        return any(m.get("status") not in _TERMINAL for m in self._members())

    def stayed(self, cur) -> tuple[int, int]:
        rows = self._last if self._last is not None else self._members()
        counts: dict = {}
        for m in rows:
            counts[m.get("status")] = counts.get(m.get("status"), 0) + 1
        return SC_.tally(counts.items())

    # --- sprint transitions -----------------------------------------------
    def _transition(self, cur, from_state: str, changes: dict, extra=()) -> SprintDTO:
        """ONE transaction: [the sprint Update, guarded on ``from_state`` and
        the version read, *extra]. A failed condition anywhere is ``Restart``
        (the fresh read decides 412 / state / target); a transient
        cancellation is retried, bounded, then 503."""
        be = self.be
        now = _now()
        changes = {**changes, "version": cur.version + 1, "updated_at": now.isoformat()}
        names = {"#ver": "version", "#pid": "project_public_id", "#st": "state",
                 "#pub": "public_id"}
        vals = {":v": cur.version, ":pid": self.pid, ":from": from_state,
                ":pub": self.pubid}
        sets, removes = [], []
        for i, (k, v) in enumerate(sorted(changes.items())):
            names[f"#f{i}"] = k
            if v is None:
                removes.append(f"#f{i}")
            else:
                sets.append(f"#f{i} = :f{i}")
                vals[f":f{i}"] = v
        expr = "SET " + ", ".join(sets) + (" REMOVE " + ", ".join(removes) if removes else "")
        upd = {"Update": {
            "TableName": be.table_name,
            "Key": {"PK": _ser.serialize(K.pk(self.slug)),
                    "SK": _ser.serialize(K.sprint_sk(self.key))},
            "UpdateExpression": expr,
            "ConditionExpression": "#ver = :v AND #pid = :pid AND #st = :from AND #pub = :pub",
            "ExpressionAttributeNames": names,
            "ExpressionAttributeValues": {k: _ser.serialize(_ddbify(v))
                                          for k, v in vals.items()}}}
        fields = {k: v for k, v in changes.items() if k != "updated_at"}
        if "closed_at" in fields:
            fields["closed_at"] = _dt(fields["closed_at"])
        after = dataclasses.replace(cur, **fields, updated_at=now)
        for attempt in range(be._SPRINT_ATTEMPTS):
            try:
                # SPRINT-15: the transition's change-feed entry, LAST.
                be._transact_raw([upd, *extra, be._plan_change_put(self.slug, "sprint", after)])
            except Conflict as exc:
                codes = be._txn_codes(exc)
                if _CCF in codes:
                    raise SC_.Restart() from None
                if not be._transient(codes):  # cannot succeed on a retry
                    raise BackendUnavailable(
                        f"The sprint update was rejected: {codes}") from exc
                if attempt + 1 < be._SPRINT_ATTEMPTS:
                    _txn_backoff(attempt)
                continue
            return after
        raise BackendUnavailable("Sprint update did not commit (concurrent writes); retry.")

    def begin(self, cur, expected_version, target) -> SprintDTO:
        start = SP.ACTIVE if self.action == SC_.CLOSE else SP.PLANNED
        extra = ([self.be._sprint_open_check(self.slug, self.pid, target.key)]
                 if target is not None else [])
        return self._transition(cur, start, {
            "state": SC_.sweeping_state(self.action),
            "carry_over_to": target.key if target is not None else None}, extra)

    def retarget(self, cur, target) -> SprintDTO:
        return self._transition(
            cur, SC_.sweeping_state(self.action), {"carry_over_to": target.key},
            [self.be._sprint_open_check(self.slug, self.pid, target.key)])

    def finish(self, cur) -> SprintDTO:
        be = self.be
        guard = be._get(K.pk(self.slug), K.sprint_active_sk(), consistent=True)
        extra = []
        if guard and guard.get("project_public_id") == self.pid:
            if guard.get("sprint_key") == self.key:
                extra = [{"Delete": {
                    "TableName": be.table_name,
                    "Key": {"PK": _ser.serialize(K.pk(self.slug)),
                            "SK": _ser.serialize(K.sprint_active_sk())},
                    "ConditionExpression": "#sk = :s AND #pid = :pid",
                    "ExpressionAttributeNames": {"#sk": "sprint_key",
                                                 "#pid": "project_public_id"},
                    "ExpressionAttributeValues": {":s": _ser.serialize(self.key),
                                                  ":pid": _ser.serialize(self.pid)}}}]
            else:  # pragma: no cover - the slot names another sprint: drift
                _log.warning("sprint close: SPACTIVE names %r, not the closing %r "
                             "(project=%s); left in place", guard.get("sprint_key"),
                             self.key, self.slug)
        return self._transition(cur, SP.CLOSING, {"state": SP.CLOSED,
                                                  "closed_at": _now_iso()}, extra)

    # --- the sweep ----------------------------------------------------------
    def sweep(self, cur, target, budget) -> "SC_.SweepOutcome":
        out = SC_.SweepOutcome()
        fails = 0
        while True:
            todo = sorted((m for m in self._members() if m.get("status") not in _TERMINAL),
                          key=lambda m: m["public_id"])
            if not todo:
                return out
            if target is None:
                out.needs_target = True
                return out
            i = 0
            while i < len(todo):
                if not budget.take():
                    out.out_of_budget = True
                    return out
                chunk = self._next_chunk(todo, i)
                moved = self._move_chunk(target, chunk)
                if moved is None:
                    fails += 1
                    if fails >= SC_.CHUNK_ATTEMPTS:
                        _log.warning("sprint close: chunk kept failing (project=%s "
                                     "sprint=%s)", self.slug, self.key)
                        raise BackendUnavailable(
                            "The sprint close kept meeting concurrent writes; what was "
                            "carried so far is kept. Re-send the same request.")
                    _txn_backoff(fails)
                    fresh = [self.be._get(K.pk(self.slug), K.task_sk(m["public_id"]),
                                          consistent=True) for m in chunk]
                    keep = [f for f in fresh if f and f.get("type") == "task"
                            and f.get("sprint_key") == self.key
                            and f.get("status") not in _TERMINAL]
                    if len(keep) < len(chunk):
                        fails = 0   # someone else moved some: progress, not a loss
                    todo[i:i + len(chunk)] = keep
                    continue
                fails = 0
                out.moved += moved
                i += len(chunk)

    @staticmethod
    def _next_chunk(todo: list, i: int) -> list:
        """Up to ``CHUNK`` tasks from ``todo[i]``, also bounded by the bytes of
        their change snapshots (``CHUNK_BYTES``, under the 4 MB transaction
        cap); always at least one task."""
        chunk, size = [], 0
        for m in todo[i:i + SC_.CHUNK]:
            n = len(json.dumps(m, default=str))
            if chunk and size + n > SC_.CHUNK_BYTES:
                break
            chunk.append(m)
            size += n
        return chunk

    def _swept_check(self, target_key: str) -> dict:
        return {"ConditionCheck": {
            "TableName": self.be.table_name,
            "Key": {"PK": _ser.serialize(K.pk(self.slug)),
                    "SK": _ser.serialize(K.sprint_sk(self.key))},
            "ConditionExpression": "#st = :st AND #co = :co AND #pid = :pid AND #pub = :pub",
            "ExpressionAttributeNames": {"#st": "state", "#co": "carry_over_to",
                                         "#pid": "project_public_id", "#pub": "public_id"},
            "ExpressionAttributeValues": {
                ":st": _ser.serialize(SC_.sweeping_state(self.action)),
                ":co": _ser.serialize(target_key), ":pid": _ser.serialize(self.pid),
                ":pub": _ser.serialize(self.pubid)}}}

    def _move_chunk(self, target, chunk) -> int | None:
        """Move ``chunk`` (task items as read) into ``target`` in ONE
        transaction. Returns the count moved, None when a task/epic guard or a
        transient cancellation lost (re-read and retry), and raises ``Restart``
        when the swept sprint or the target moved."""
        be, slug, pid = self.be, self.slug, self.pid
        now = _now()
        reason = SC_.reason(self.action)
        acts = [self._swept_check(target.key),
                be._sprint_open_check(slug, pid, target.key)]
        changes = []
        for read in chunk:
            pubid = read["public_id"]
            cur_v = int(_pyify(read["version"]))
            at = SM.move_time(now, _dt(read.get("sprint_entered_at")))
            leave = be._sprint_leave_actions(slug, pid, read, target.key, reason, at)
            cond, names, values = _pinned_condition(cur_v, _unversioned_pins(read))
            names.update({"#sk": "sprint_key", "#sp": "sprint_pubid",
                          "#se": "sprint_entered_at", "#upd": "updated_at"})
            values.update({":oldsk": self.key, ":sk": target.key, ":sp": target.public_id,
                           ":se": at.isoformat(), ":nv": cur_v + 1,
                           ":now": now.isoformat()})
            acts += [{"Update": {
                "TableName": be.table_name,
                "Key": {"PK": _ser.serialize(K.pk(slug)),
                        "SK": _ser.serialize(K.task_sk(pubid))},
                "UpdateExpression": ("SET #sk = :sk, #sp = :sp, #se = :se, #v = :nv, "
                                     "#upd = :now"),
                "ConditionExpression": f"{cond} AND #sk = :oldsk",
                "ExpressionAttributeNames": names,
                "ExpressionAttributeValues": {k: _ser.serialize(_ddbify(v))
                                              for k, v in values.items()}}},
                be._sprint_pointer_put(slug, pid, target.key, SM.ENTITY_TASK, pubid, at),
                *leave]
            new = dict(read, sprint_key=target.key, sprint_pubid=target.public_id,
                       sprint_entered_at=at.isoformat(), version=cur_v + 1,
                       updated_at=now.isoformat())
            changes.append(("task", pubid, cur_v + 1,
                            task_snapshot(be._task_dto(new))))
        for ek in sorted({r["epic_key"] for r in chunk if r.get("epic_key")}):
            epic = be._get(K.pk(slug), K.epic_sk(ek), consistent=True)
            if (not epic or epic.get("type") != "epic"
                    or target.key in (epic.get(EPIC_SPRINTS_ATTR) or ())
                    or not SC.is_trackable(epic.get("public_id"))):
                continue
            vals = {":s": {target.key}, ":now": now.isoformat()}
            cond = "attribute_exists(PK)"
            if "updated_at" in epic:
                cond += " AND #upd = :prev_upd"
                vals[":prev_upd"] = epic["updated_at"]
            else:
                cond += " AND attribute_not_exists(#upd)"
            acts += [{"Update": {
                "TableName": be.table_name,
                "Key": {"PK": _ser.serialize(K.pk(slug)),
                        "SK": _ser.serialize(K.epic_sk(ek))},
                "UpdateExpression": "ADD #sp :s SET #upd = :now",
                "ConditionExpression": cond,
                "ExpressionAttributeNames": {"#sp": EPIC_SPRINTS_ATTR, "#upd": "updated_at"},
                "ExpressionAttributeValues": {k: _ser.serialize(_ddbify(v))
                                              for k, v in vals.items()}}},
                be._sprint_pointer_put(slug, pid, target.key, SM.ENTITY_EPIC,
                                       epic["public_id"], now)]
            new_e = dict(epic, updated_at=now.isoformat())
            new_e[EPIC_SPRINTS_ATTR] = set(epic.get(EPIC_SPRINTS_ATTR) or ()) | {target.key}
            changes.append(("epic", epic["public_id"], None,
                            epic_snapshot(be._epic_dto(new_e))))
        seqs = be._next_change_seqs(slug, len(changes))
        for (etype, pubid, version, snap), seq in zip(changes, seqs):
            acts.append({"Put": {"TableName": be.table_name, "Item": _serialize_for_txn(
                be._change_item(slug, seq, etype, pubid, "upsert", version, snap))}})
        try:
            be._transact_raw(acts)
        except Conflict as exc:
            codes = be._txn_codes(exc)
            if codes[:2] and _CCF in codes[:2]:
                raise SC_.Restart() from None
            if not (_CCF in codes or be._transient(codes)):
                raise BackendUnavailable(
                    f"The sprint close was rejected: {codes}") from exc
            return None
        return len(chunk)

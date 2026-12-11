"""The backend-neutral storage port (SLS-2).

``StorageBackend`` is the full method set the blueprints call via
``current_app.storage.<method>()``. It is defined as a ``typing.Protocol`` so an
adapter need only provide matching methods (structural typing) — the reference
``PostgresBackend`` and the ``DynamoBackend`` (SLS-3..SLS-6) both satisfy it.

Every method takes/returns backend-neutral values: primitives, ``dict`` payloads
already validated by Marshmallow, and the frozen DTOs from ``dto.py``. Methods
raise the backend-neutral errors from ``errors.py`` (never SQLAlchemy exceptions
or ``flask_smorest.abort``); the app maps those to HTTP status codes.

The method list is derived from the exhaustive access-pattern audit of every
blueprint (see ``STORAGE_ABSTRACTION_DEEPDIVE.md`` §1.2).
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime
from typing import Iterable, Iterator, Protocol, runtime_checkable

from .dto import (
    AgentDTO,
    AuditEntryDTO,
    ChainRunDTO,
    ChainStepDTO,
    ChangeDTO,
    ClientBillingInputsDTO,
    ClientDTO,
    ClientMemberDTO,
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
    ReportTupleDTO,
    ReservationDTO,
    StatusIntervalDTO,
    TaskDTO,
    TimeEntryDTO,
)

# --------------------------------------------------------------------------- #
# RES-1 P1-A: seeding (or any allocation) into a namespace whose counter row is
# absent but whose value range is already occupied by pre-existing (orphaned)
# reservation audit rows. Both adapters retry the allocation, IN-REQUEST, a
# bounded number of times before giving up with a 409 — never a 500, and never
# an unbounded retry. The message is produced by this ONE shared helper so the
# 409 body is byte-identical on both backends — the same reasoning as
# ``LeaseNotHeld.for_task``/``acquire_idem_endpoint`` avoiding a per-adapter
# re-derivation of a client-visible string.
# --------------------------------------------------------------------------- #
RESERVE_OCCUPIED_MAX_ATTEMPTS = 8

#: TIME-2: at most this many people may have a running timer on ONE task. Both
#: backends refuse the next start with ``Conflict``, so a status change that
#: stops every timer on the task stays well inside DynamoDB's 100-item
#: ``TransactWriteItems`` limit (BOARDS_DEEPDIVE.md §7.4).
TIMER_MAX_RUNNERS_PER_TASK = 10

#: 2484f2cf: the default ``expected`` for ``add_member`` / ``remove_member`` --
#: write unconditionally (agent enrollment, the membership backfill). Pass
#: ``expected=None`` ("must still be absent") or the ``MemberDTO`` you read
#: ("must still have this role, billing and name") to make the write a
#: compare-and-set that raises ``MemberChanged`` (409) instead of overwriting a
#: concurrent change.
ANY_MEMBERSHIP = object()


def task_held_by_other(owner: str | None, status: str | None, agent: str | None,
                       terminal: Iterable[str]) -> bool:
    """1db68968 / 5d0a60ff: the ownership guard on release, ``/status`` and PATCH.

    True when the task as READ is held by someone other than the asserted
    ``agent``: it has an ``owner``, that owner is not ``agent``, and it is not
    finished. ONE definition shared by both adapters (backend parity), each
    evaluating it on its own locked (Postgres) or version-conditioned
    (DynamoDB) read.

    * No owner -> not held: anyone with ``write`` may change it.
    * ``agent`` ``None`` (the caller asserted nobody) never equals an owner, so
      it is refused on any held task — the strictest reading, as ``complete``.
    * Lease liveness is NOT consulted, exactly as ``complete``: a lapsed lease
      is reclaimed by ``claim-next`` or taken over deliberately, never by a
      stranger's blind write one expiry later.
    * A finished task (``terminal``) is not held: ``POST /status done`` leaves
      ``owner`` behind, and that leftover must not lock a reopen.

    Callers that may bypass it (a project admin/manager, or a release that
    sent ``If-Match`` — the Boards take-over, decision H5) simply do not ask."""
    return bool(owner) and owner != agent and status not in tuple(terminal)


def reserve_occupied_message(namespace: str, attempts: int) -> str:
    """The 409 body when ``attempts`` consecutive allocations in ``namespace``
    all collided with a value already occupied by a pre-existing reservation.

    Actionable AND TRUTHFUL: names the namespace and how many consecutive
    values this call already cleared, then tells the operator the one thing
    that actually works — repeat this exact request. ``initial_value`` is
    NOT a remedy here: the counter row already exists from this call's own
    (committed) retries, so from the very first failed attempt onward the
    seed is structurally ignored (it lives only in the create arm of the
    upsert — see ``reserve_number``'s docstring). The stable substring
    ``"repeat this request"`` is part of the contract both backends and the
    test suite rely on."""
    return (
        f"Reservation namespace {namespace!r} has at least {attempts} "
        f"consecutive values already occupied; this call's {attempts} "
        f"retries have already advanced the counter past that many of them. "
        f"Passing a higher 'initial_value' will NOT help — the namespace's "
        f"counter now exists, so the seed is ignored. Simply repeat this "
        f"request unchanged: each call clears up to {attempts} more "
        f"occupied values, so a further identical call is likely to succeed."
    )


# --------------------------------------------------------------------------- #
# RES-SEED (2b): auto-seed a brand-new reservation namespace from the max
# existing task key matching its prefix, for callers that don't know they need
# to pass ``initial_value`` themselves (the explicit seed above, RES-SEED 2a,
# already covers callers that do — and, per the second-round fix below, an
# explicit non-zero ``initial_value`` now SUPPRESSES auto-seed entirely rather
# than being ``max()``-combined with it: the caller has stated the high-water
# mark, so their word is taken outright). Both adapters compute the seed with
# these SAME pure helpers so a namespace like ``task-key-AUTH`` derives
# IDENTICAL auto-seed behaviour regardless of backend — same rationale as
# ``reserve_occupied_message`` above. Purely advisory INPUT to the existing
# atomic upsert (``:seed + 1`` INSERT arm / ``if_not_exists(..., :seed)``); it
# never itself allocates, locks, or writes anything, and — because each
# adapter only calls it when the namespace's counter does not yet exist — it
# is a no-op for every already-established namespace.
#
# The match is PREFIX-based and PROJECT-WIDE, never epic-scoped: a candidate
# prefix only has to look like a task-key prefix (the shape gate below) and
# have at least one matching ``<prefix>-<n>`` task key somewhere in the
# project — there is deliberately no dependency on an epic row existing with
# that key. (An earlier revision gated on the project's epic keys instead;
# measured on real data 94/130 distinct task-key prefixes in use have no
# epic row at all, which made that gate a near-total no-op — see
# ``AGENT_LOG.md`` for the reservation-auto-seed entries.)
# --------------------------------------------------------------------------- #

#: Upper bound on a reservation seed — both the caller-supplied
#: ``initial_value`` (``ReservationIn.initial_value`` in ``schemas.py``, which
#: imports this same constant so the two paths cannot drift) and the
#: task-key-derived auto-seed below. Keeps ``seed + 1`` inside the
#: ``counters.current_value`` INTEGER column with ~1.1e9 of headroom, and well
#: under the 20-digit zero-pad ``reservation_sk`` (``storage/keys.py``) relies
#: on for its ``?namespace=`` prefix query.
RESERVE_SEED_MAX = 1_000_000_000

#: Cap on how many task-key rows the auto-seed scan will read before giving up
#: rather than reading a project's task table to completion. Exceeding it
#: fails CLOSED (``Conflict``/409) rather than silently seeding low — a low
#: silent seed would reintroduce the exact collision this feature exists to
#: prevent, just invisibly. The remedy the 409 names is an explicit
#: ``initial_value``, which also skips the scan entirely (see below).
RESERVE_AUTOSEED_MAX_ITEMS = 20_000

# A task key's digit run is bounded (``{1,18}``, ASCII ``[0-9]`` only) so:
#  - a pathologically long numeric suffix can never become an unbounded
#    Python int from unvalidated `TaskIn.key` data (there is no length limit
#    on `TaskIn.key` — see the out-of-scope note in the task filing);
#  - `\d` is deliberately avoided — it is Unicode-aware, so e.g. the Arabic-
#    Indic digit run in ``"AUTH-٨"`` would otherwise parse as decimal 8.
_TASK_KEY_RE = re.compile(r"^(?P<prefix>.+)-(?P<n>[0-9]{1,18})$")

# The FREE (zero-storage-read) syntactic gate a namespace-suffix candidate
# must pass before auto-seed will even query the task table: it must look
# like a task-key prefix a human would actually mint — upper-case
# alphanumeric segments joined by single dashes. This is what makes the
# lowercase/path-shaped namespaces auto-seed sees on every first use dirt
# cheap: ``lock:pcb-ecp5-fx3-board/gen/gen_mic.py``, plain ``migration``, and
# the lowercase ``task-key-``/``key-`` decoration candidates are ALL rejected
# here with zero reads, before any task (or epic) row is ever touched.
_PREFIX_SHAPE_RE = re.compile(r"^[A-Z][A-Z0-9]*(-[A-Z0-9]+)*$")


def task_key_prefix_candidates(namespace: str) -> list[str]:
    """Every ``-``-boundary suffix of ``namespace``, in an order that is NOT
    significant — the namespace itself happens to come first, but this is
    not a precedence order: every candidate that survives the shape gate is
    probed the same way, and ``max_task_key_number`` takes the max over the
    UNION of matches across every candidate, so an earlier-listed candidate
    never shadows or wins over a later one. ``"task-key-AUTH"`` ->
    ``["task-key-AUTH", "key-AUTH", "AUTH"]``; ``"epic-task-key-DOCS"``
    includes ``"DOCS"``. A namespace with no ``-`` yields itself only.
    Unfiltered — see ``shaped_prefix_candidates`` for the subset auto-seed
    actually probes against real task keys."""
    parts = namespace.split("-")
    return ["-".join(parts[i:]) for i in range(len(parts))]


def shaped_prefix_candidates(namespace: str) -> list[str]:
    """``task_key_prefix_candidates(namespace)`` filtered to the ones that
    pass the free syntactic shape gate (``_PREFIX_SHAPE_RE``) — the only
    candidates worth spending a storage read on. Both adapters call this
    (never the unfiltered list) before touching the task table: an empty
    result means auto-seed is a guaranteed no-op for ``namespace`` and the
    caller must do ZERO storage reads to know that."""
    return [c for c in task_key_prefix_candidates(namespace) if _PREFIX_SHAPE_RE.match(c)]


def parse_task_key(key: str) -> tuple[str, int] | None:
    """Split a task key like ``"AUTH-8"`` into ``("AUTH", 8)``, or ``None`` if
    it does not match the ``<prefix>-<digits>`` convention. A key with a
    non-numeric suffix — e.g. ``"RULEPERF-9c"`` — deliberately does NOT
    parse, so it is skipped rather than mis-treated as ``("RULEPERF-9c", ...)``
    or silently truncated."""
    m = _TASK_KEY_RE.match(key)
    if not m:
        return None
    return m.group("prefix"), int(m.group("n"))


def max_task_key_number(keys: Iterable[str | None], prefixes: set[str]) -> int:
    """The highest ``<n>`` among ``keys`` whose parsed prefix is a member of
    ``prefixes``, or 0 if none match. A parsed ``n`` above ``RESERVE_SEED_MAX``
    is skipped (not clamped) — a key outside the dispenser's own valid range
    is not a legitimate seed, e.g. a task key minted with an out-of-range
    numeric suffix must never poison an otherwise-healthy namespace. Shared by
    both adapters so the derived auto-seed is byte-identical regardless of
    which backend produced ``keys``."""
    best = 0
    for key in keys:
        if not key:
            continue
        parsed = parse_task_key(key)
        if parsed is None:
            continue
        prefix, n = parsed
        if prefix in prefixes and n > best and n <= RESERVE_SEED_MAX:
            best = n
    return best


def reserve_autoseed_scan_exceeded_message(namespace: str, cap: int) -> str:
    """The 409 body when the auto-seed scan for ``namespace`` reads more than
    ``cap`` matching task-key rows without finishing — shared so the message
    is byte-identical on both backends (same rationale as
    ``reserve_occupied_message`` above). Fails CLOSED rather than silently
    seeding low, and names the one remedy: an explicit ``initial_value``,
    which skips the scan entirely instead of merely bounding it."""
    return (
        f"Reservation namespace {namespace!r} could not be auto-seeded: "
        f"the auto-seed scan matched more than {cap} existing task keys "
        f"without finishing. Pass an explicit 'initial_value' (the highest "
        f"number already in use) instead — that skips the auto-seed scan "
        f"entirely."
    )


def folders_conflict_message(read_current, expected_version: int) -> str:
    """The 412 text for a lost ``put_project_folders`` race, shared by BOTH
    adapters so the message is identical. The write has definitely failed, so the
    re-read of the current version is BEST-EFFORT: if it errors, the caller still
    gets the 412 (without the version) rather than a 500/503 masking it."""
    try:
        current = f"v{read_current()}"
    except Exception:  # noqa: BLE001 - never let the diagnostic mask the 412
        current = "a newer version"
    return (f"Version conflict: project folders are at {current}, you sent "
            f'If-Match "v{expected_version}". Re-read and retry.')


@dataclass(frozen=True)
class ListPage:
    """A ``list_tasks_page`` result: the LIST-projection rows (scalars + ``tags``;
    ``commits``/``notes`` NOT populated — see ``list_tasks``/``list_tasks_page``
    below) plus a count
    matching the filter, ignoring ``limit``/``offset`` — the header-truncation
    support for ``GET .../tasks`` (``app.helpers.list_page_response``).

    ``total`` is a snapshot count, NOT guaranteed atomic with ``items`` (two
    separate reads/statements under READ COMMITTED on Postgres) — advisory,
    for progress/UI only. Never derive the next offset from it or from
    ``limit``: a page may be SHORTER than ``limit`` (the response byte
    budget), so follow ``Link`` or use ``offset + len(items)``.

    ``items`` mirrors whatever over-fetch the caller requested (typically
    ``limit + 1`` rows, to derive ``has_more`` without a second query)."""
    items: list
    total: int | None


@runtime_checkable
class StorageBackend(Protocol):
    # --- health ---------------------------------------------------------
    def ping(self) -> None: ...                                           # BackendUnavailable
    """Cheap liveness probe used by /readyz; returns None on success,
    raises BackendUnavailable on failure."""

    # --- projects -------------------------------------------------------
    def list_projects(self) -> list[ProjectDTO]: ...
    # ``consistent`` (get_project/get_epic/get_task, unscoped): a STRONG read on
    # DynamoDB (base-table GetItem; a task key's GSI3 hop stays eventual, as in
    # every mutator); Postgres is always current. Used by the SPRINT-14
    # enforced-policy pre-write check, where a stale read would refuse a write.
    def get_project(self, slug: str, *, consistent: bool = False) -> ProjectDTO: ...  # NotFound
    def create_project(self, data: dict, *, creator_sub: str | None = None,
                       creator_name: str | None = None) -> ProjectDTO: ...     # Conflict; creator->admin member (atomic)
    def update_project(self, slug: str, patch: dict, *,
                       client_change_allowed: bool = True) -> ProjectDTO: ...  # NotFound; NotPermitted
    def delete_project(self, slug: str, *,
                       allow_audit_erasure: bool = False,
                       allow_price_audit_erasure: bool = False) -> None: ...  # NotFound; NotPermitted; cascade
    # 7e71f6fa: a project holding ``model_price`` audit entries (the audit of a
    # GLOBAL price change, ``create_model_prices``) additionally needs
    # ``allow_price_audit_erasure=True`` (the route passes it only for the global
    # price authority), else ``NotPermitted`` (403,
    # ``model_prices.PRICE_AUDIT_DELETE_MSG``) with nothing deleted. Checked at
    # the same points, under the same locks/markers, as the rule below.
    # c3cd9384 (human decision 2026-11-20): a project with project-scope audit
    # entries is deleted only with ``allow_audit_erasure=True`` (the route
    # passes it for a human caller with billing on the project); otherwise
    # ``NotPermitted`` (403, ``audit.AUDITED_PROJECT_DELETE_MSG``) and no audit
    # entry is deleted. Postgres checks under the project row lock (``FOR
    # UPDATE``, which an audit insert's FK ``KEY SHARE`` conflicts with), in
    # the delete's own transaction, so nothing is deleted. DynamoDB checks
    # before it marks the project (f59957e9) and on every sweep's consistent
    # snapshot before deleting any of it, so an audit item is never deleted
    # unless allowed; once marked, no audited write can land (404), so an
    # entry can only stop a delete part-way if it bypassed the adapter. The
    # default refuses: fail closed for every caller.
    # f59957e9 (parity): a write racing the delete is NotFound (404) and
    # leaves nothing behind on both backends. DynamoDB marks META ``deleting``
    # first, and every transactional child write and counter create checks
    # that marker; a part-deleted project still reads but takes no writes
    # (except a timer stop and in-place updates of items that still exist)
    # until a repeated delete finishes.

    # --- clients (CLIENT; declared in CLIENT-1, implemented in CLIENT-2) --
    # Clients span projects; a project uses one through an attachment. Every
    # ``client_id`` here is the client's ``public_id`` (a canonical uuid; the
    # DynamoDB keys refuse anything else). Clients are archived, never deleted.
    # Implemented in CLIENT-2 by both adapters; the validators, fixed error
    # messages and sort order are in app/storage/clients.py. Authorization and client
    # confinement are the HTTP layer's job (CLIENT-3, ACCESS-5/6); an unknown
    # and an unattached client must be indistinguishable to a caller who may
    # not list all clients (no existence oracle). Rules the implementations owe:
    # * Resolve a client id named on a project, epic or task THROUGH that
    #   project's attachment in one lookup (Postgres: project_clients JOIN
    #   clients; DynamoDB: GetItem PCLIENT#), never a global client lookup
    #   followed by an FK error. Unknown, unattached and malformed ids
    #   (``ValueError`` from the key guard, ``DataError`` from a UUID column)
    #   all raise the SAME error. Never surface IntegrityError text.
    # * Validate ``currency`` (``^[A-Z]{3}$``) and ``portal_settings`` (an object
    #   of allow-listed keys) in ONE helper both adapters call, including import
    #   and copy_backend. The Postgres CHECKs are only a backstop: DynamoDB has
    #   none, so skipping the helper is a parity bug.
    # * ``portal_settings`` is PER (client, project) pair (task 18b3aaaf): it
    #   lives on the attachment, ``create_client``/``update_client`` refuse it
    #   (``ValueError``), a global client read returns it as ``None``, and an
    #   attach starts it hidden. Read it through a project only.
    # * ``list_project_clients`` returns every client on the project; a client
    #   principal must never receive it unfiltered.
    def list_clients(self, *, include_archived: bool = False) -> list[ClientDTO]: ...
    def get_client(self, client_id: str) -> ClientDTO: ...                    # NotFound
    def create_client(self, data: dict) -> ClientDTO: ...
    def update_client(self, client_id: str, patch: dict, *,
                      attached_within: frozenset | None = None) -> ClientDTO: ...  # NotFound; Conflict
    # attached_within (8f18886d): when given, the write is refused with
    # ``Conflict(CL.CLIENT_ATTACH_CHANGED)`` if, AT THE WRITE, the client is
    # attached to any project outside this set of ``(slug, project public_id)``
    # pairs (a slug re-used by a new project is outside it). The check and the write
    # must be atomic against attach_client: Postgres re-reads the attachments
    # under the client row's FOR UPDATE (attach takes FOR SHARE on it); DynamoDB
    # conditions the write on ``attach_seq``, which every attach bumps in its
    # transaction. A concurrent DETACH only shrinks the set, so it is not fenced.
    # INVARIANT for DynamoDB: ANY write that creates or re-puts a ``PCLIENT#``
    # item (attach today; a CLIENT-6 import or copier later) MUST, in the SAME
    # transaction, ``ADD attach_seq :1, attached_slugs :{slug}`` on the client
    # item, or it silently bypasses this fence on DynamoDB only (a parity bug).
    def set_client_portal_settings(self, slug: str, client_id: str, settings, *,
                                   actor_sub: str) -> ClientDTO: ...  # NotFound; Conflict; ValueError; InvalidInput
    # PORTAL-3, the H3 opt-in setter: what a client may be shown of time and
    # money ON PROJECT ``slug`` ONLY (task 18b3aaaf: per (client, project) pair;
    # it writes only that attachment, never the client or another project).
    # ``settings`` is validated by ``clients.validate_portal_settings``
    # (``ValueError`` on an unknown key, a non-boolean, or ``show_amounts``
    # without ``show_hours``; ``None`` = the defaults, everything off). The
    # client must be attached to ``slug`` NOW (else ``NotFound(CLIENT_NOT_FOUND)``,
    # the same body as an unknown client). Postgres locks the attachment row
    # (FOR UPDATE), so a concurrent detach either waits or wins (then
    # NotFound); DynamoDB conditions the attachment Update on its
    # ``portal_seq`` and retries, then ``Conflict(CLIENT_SETTINGS_CHANGED)``
    # (retryable). Returns the client with THIS project's settings.
    # AUDIT: in the SAME transaction exactly one entry, ``entity_type="client"``,
    # ``entity_id=<client public id>``, ``action="update"``, ``before``/``after``
    # = ``{"show_amounts": bool, "show_hours": bool}`` ONLY (an explicit
    # allow-list, normalised: ``None``/``{}`` read as both false), ``actor_sub``
    # the VERIFIED sub the route passes, scoped to PROJECT ``slug`` (read it with
    # ``list_audit_entries(project=slug, entity_type="client", entity_id=<id>)``,
    # behind billing). A write that changes nothing (same normalised settings)
    # writes NO entry and no row, and returns the client. Staff only: a client
    # request never reaches it (the storage guard refuses it).
    def client_portal_settings(self, slug: str, client_id: str) -> dict | None: ...  # NotFound
    # Task 18b3aaaf: the stored settings of the (client, project) pair,
    # consistently read (``clients.portal_settings_out`` form: ``None`` =
    # hidden). ``NotFound`` for an unknown project, or a client that is
    # unknown, malformed or not attached (one body, ``CLIENT_NOT_FOUND``). A
    # client request may call it only with its own client and a project it is
    # verified to see (``scoped_reads.CLIENT_SAFE_STORAGE``). DynamoDB: an
    # attachment item without the attribute inherits the client item's frozen
    # legacy value (``clients.PCLIENT_SETTINGS_ATTR``).
    def list_client_projects(self, client_id: str) -> list[tuple[str, str]]: ...  # NotFound (malformed)
    # Sorted ``(slug, project public_id)`` of the projects the client is attached to NOW, read
    # consistently (DynamoDB: never the eventually consistent GSI alone).
    # Stranded attachments are excluded; an unknown client is ``[]``.
    def archive_client(self, client_id: str) -> ClientDTO: ...                # NotFound; idempotent
    def list_project_clients(self, slug: str) -> list[ClientDTO]: ...         # NotFound (project)
    # Each DTO carries THAT project's ``portal_settings`` (task 18b3aaaf).
    def attach_client(self, slug: str, client_id: str, *,
                      allow_archived: bool = False) -> None: ...  # NotFound; idempotent
    # A NEW attachment starts with the defaults (hidden). Re-attaching an
    # already attached client changes nothing, its settings included.
    def detach_client(self, slug: str, client_id: str) -> None: ...           # NotFound; Conflict
    # detach_client: refused with ``Conflict`` while the project, or any of its
    # epics or tasks, still names ``client_id`` as its override. Postgres: the
    # composite FKs (ON DELETE RESTRICT), which also serialise detach against
    # override writes. DynamoDB has no FK, so CLIENT-2 must close the race, with
    # sign-off from reliability-reviewer. The recommended protocol is a detach mark,
    # not a reference counter (a counter that drifts low allows an unsafe detach):
    #   1. UpdateItem PCLIENT#X SET detaching = :token (condition: attached and
    #      not already detaching; the mark has NO TTL);
    #   2. a ConsistentRead Query of P#<slug> for META/EPIC#/TASK# items whose
    #      client_id = X (bounded to the partition, never a Scan);
    #   3. none found: Delete conditioned on detaching = :token; otherwise REMOVE
    #      the mark (conditioned on the token) and raise Conflict.
    # The other half of the rule: EVERY DynamoDB write whose RESULTING item names
    # client X includes ConditionCheck PCLIENT#X (exists AND not detaching) in
    # the same TransactWriteItems. That covers any whole-item re-put that did not
    # mean to change client_id, and import. A write that SETs only the patched
    # attributes and never touches client_id cannot re-introduce a detached
    # override; since BOARDS-PRE-3 that is how update_project/update_epic write.
    # Contract notes (both backends, CLIENT-2 round 2):
    # * attach_client is idempotent EXCEPT an archived (or unknown) client, which
    #   is NotFound. Under contention attach/detach may raise a retryable
    #   Conflict(CLIENT_DETACH_BUSY) (409) on both backends.
    # * A retried detach after a lost response returns NotFound (deliberately NOT
    #   idempotent: that would be an existence oracle). So does a detach that
    #   loses to a concurrent detach that already removed the attachment (the
    #   DynamoDB conditional delete finding the item absent == Postgres's 0-row
    #   DELETE): NotFound on both backends.
    # * An override write may see a transient rejection while a detach is in
    #   flight (CLIENT-4: ``CL.override_rejected()``, 422, see below).
    # * Any reader of the GSI5 CLIENT#<id>#PROJECTS partition must re-check the
    #   item's project_public_id against the project META (stranded attachments).
    #
    # Override writes (CLIENT-4). ``client_id`` is accepted by update_project,
    # create_epic/update_epic and create_task/update_task (None clears it):
    # * Unknown, unattached, being-detached and malformed ids all raise
    #   ``CL.override_rejected()`` = ``InvalidInput(CLIENT_NOT_FOUND)`` (422, one
    #   body), AFTER the project/epic/task lookups, If-Match and owner checks. Not
    #   CLIENT-3's 404: the URL's entity exists (DECISIONS.md CLIENT-4).
    # * Postgres resolves through ``_attached_client_pk``; a detach that commits
    #   in between trips the composite FK, mapped to the same 422.
    # * DynamoDB: a write naming X carries ``_override_checks`` (META public_id +
    #   ``_attachment_condition_check``) in its transaction; either failing is the
    #   same 422; a TransactionConflict on them is retried, bounded. A project
    #   PATCH pins ``public_id`` on its own Update instead of the META check.
    #   The override is stored under exactly ``CL.CLIENT_ATTR``.
    # * WHOLE-ITEM re-puts that keep a read ``client_id`` (claim/status/complete/
    #   release/relations/import updates of a TASK) need no check because every
    #   one is conditioned on ``version`` and every client_id change bumps
    #   ``version``: a re-put whose read still named X can only commit if X was
    #   never removed, so detach saw X and refused. EPICS have no version, so the
    #   import writes every EXISTING epic as a SET of its own fields (never a
    #   whole re-put from its eventually consistent read): ``_import_epic_updates``. Any NEW unversioned
    #   whole-item writer of a task/epic/META carrying client_id must add the
    #   checks or do the same.
    # * cb325a28 (human decision 2026-11-20): ``client_change_allowed=False``
    #   (the caller lacks billing) refuses, with ``CL.change_refused()`` (403),
    #   any write that would CHANGE an effective client: a task's client_id or
    #   epic_key (task ?? epic ?? project, before vs after), an epic's client_id
    #   (epic ?? project), the project's client_id, and a create whose explicit
    #   client_id differs from what it would inherit (creating a task under an
    #   epic is placement, not a change). Same-value writes pass. Decided after
    #   the client id is parsed (malformed -> 422) and before it is resolved
    #   through the attachment, from ONE consistent snapshot of the levels read
    #   (Postgres: one statement, the written row locked; DynamoDB:
    #   TransactGetItems, the written item pinned by version / updated_at), so a
    #   concurrent billing write serialises before or after it. Default True:
    #   internal callers (copy) are not gated here; import_doc takes the same
    #   flag (CLIENT-6, see below).
    # * effective_client_id = task ?? epic ?? project is computed on read and
    #   never stored; change snapshots carry the override only. The epic hop on
    #   Postgres requires ``epic.project_id = task.project_id``.

    # --- client users (ACCESS-5) -----------------------------------------
    # A principal (verified Cognito ``sub``) is linked to AT MOST ONE client.
    # Postgres: ``client_members`` PK(principal_sub). DynamoDB: the per-principal
    # ``PRINCIPAL#<sub>/CLIENTOF`` item (authoritative, conditional put) plus
    # ``CLIENT#<id>/CMEMBER#<sub>``, in one TransactWriteItems. Rules, both backends:
    # * add: the client must exist and NOT be archived, else
    #   ``NotFound(CLIENT_NOT_FOUND)`` (malformed id too). Re-adding the same link
    #   is an idempotent no-op returning the stored DTO; a principal already
    #   linked to ANOTHER client is ``Conflict(CLIENT_MEMBER_TAKEN)``, never a
    #   silent move. An invalid sub is ``InvalidInput``. Atomic against
    #   archive_client (Postgres FOR SHARE on the client row; DynamoDB a
    #   ConditionCheck on the client item in the same transaction).
    # * remove: idempotent; removes the link only if it names THIS client.
    # * Contention: add may raise the retryable ``Conflict(CLIENT_MEMBER_BUSY)``
    #   (409) on BOTH backends (Postgres: a racing link committed and vanished
    #   before the re-read; DynamoDB: its retry budget ran out). remove may raise
    #   it on DynamoDB only (Postgres remove is a single DELETE). A DynamoDB
    #   cancellation that is not a failed condition or a TransactionConflict
    #   (throttling, validation, item size) is ``BackendUnavailable`` (503).
    # * get: ``None`` when unlinked (consistent read). The visibility rule that
    #   uses it (archived client => nothing) is ``helpers.client_can_see_project``.
    # * ``client_attached(slug, client_id)``: the exact, consistent "is this
    #   client attached to this live project now" read (stranded DynamoDB
    #   attachments excluded; a detaching-marked one still counts, as the row
    #   still exists on Postgres until the detach commits). False for an unknown
    #   project or a malformed id: no exception, so no oracle.
    def add_client_member(self, client_id: str, principal_sub: str, *,
                          allow_archived: bool = False) -> ClientMemberDTO: ...
    # ``allow_archived`` (attach_client, add_client_member; CLIENT-7): skip the
    # archived-client refusal. ONLY copy_backend passes it, to land an archived
    # source client's attachments and links as they were; no route ever does.
    def remove_client_member(self, client_id: str, principal_sub: str) -> None: ...
    def get_client_member(self, principal_sub: str) -> ClientMemberDTO | None: ...
    def list_client_members(self, client_id: str) -> list[ClientMemberDTO]: ...  # NotFound (malformed)
    def client_attached(self, slug: str, client_id: str) -> bool: ...

    # --- agents ---------------------------------------------------------
    def list_agents(self, slug: str) -> list[AgentDTO]: ...
    def upsert_agent(self, slug: str, data: dict) -> AgentDTO: ...

    # --- project membership (ISO-1; dormant — no enforcement yet) -------
    # ``principal_sub`` is the server-verified, immutable Cognito ``sub``; callers
    # MUST pass the identity proven by the auth layer, never a client-supplied one.
    def get_membership(self, project_slug: str,
                       principal_sub: str) -> MemberDTO | None: ...          # NotFound (project)
    def list_members(self, project_slug: str) -> list[MemberDTO]: ...        # NotFound (project)
    #
    # 2484f2cf: ``expected`` makes the write a compare-and-set against what the
    # caller read (see ``ANY_MEMBERSHIP``). ``expected=None`` on add: insert only
    # if still absent. ``expected=<MemberDTO>``: write only if the stored role,
    # billing (absent == False) and principal_name still equal it; on remove, an
    # already-absent member is still the idempotent no-op. WARNING:
    # ``remove_member(expected=None)`` writes NOTHING even if the member now
    # exists -- it means "I read it as absent", for a route whose decision was
    # made from that read. Never pass it to mean "remove whatever is there". A mismatch writes
    # nothing and raises ``MemberChanged`` (409). The check and the write are ONE
    # atomic statement on both backends (Postgres ``INSERT .. ON CONFLICT DO
    # NOTHING`` / ``UPDATE|DELETE .. WHERE <fields>``; DynamoDB a
    # ``ConditionExpression`` on the Put/Update/Delete), never read-then-write.
    def add_member(self, project_slug: str, principal_sub: str,
                   principal_name: str | None, role: str,
                   billing: bool = False, *,
                   expected=ANY_MEMBERSHIP) -> MemberDTO: ...  # NotFound; MemberChanged; idempotent upsert (full replace)
    def remove_member(self, project_slug: str, principal_sub: str, *,
                      expected=ANY_MEMBERSHIP) -> None: ...  # NotFound (project); MemberChanged; idempotent
    # cfd836f3 (human decision 2026-11-19): every remove that does not raise
    # (and is not ``expected=None``, which writes nothing) also closes
    # ``principal_sub``'s running time entry in THIS project (``max(now,
    # started_at)``, or the cap), in the SAME transaction as the delete,
    # including when the member was already absent at the write (a concurrent
    # remover; over HTTP an absent READ is always ``expected=None``, so a
    # re-sent DELETE never stops a timer). A timer elsewhere is left alone. A
    # ``MemberChanged`` stops nothing. Race-free against
    # ``start_timer(require_member=True)`` and against the automatic start
    # (TIME-5) of a starter who has a membership, on both backends: Postgres
    # orders the DELETE before the stopper, and both starts take FOR KEY SHARE
    # on the membership row before the person's running row; DynamoDB pins the
    # sentinel as read (or closes the entry) in the removal's transaction and
    # both starts ConditionCheck the membership item.
    def list_projects_for_principal(self,
                                    principal_sub: str) -> list[MemberDTO]: ...

    # --- per-principal project folders (/me/project-folders) ------------
    # ONE document per principal, replaced whole. ``principal_sub`` MUST be the
    # identity proven by the auth layer (never a request body). The layout is
    # stored as given (already validated by ``ProjectFoldersIn``); visibility
    # filtering is the HTTP layer's job, at read time.
    def get_project_folders(self, principal_sub: str) -> ProjectFoldersDTO: ...
    """The principal's layout, or ``ProjectFoldersDTO(folders=[], version=0)``
    when none has ever been saved. Never raises NotFound."""

    def put_project_folders(self, principal_sub: str, folders: list, *,
                            expected_version: int) -> ProjectFoldersDTO: ...
    """Replace the whole layout iff the stored version == ``expected_version``
    (0 = "no layout yet"); the new version is ``expected_version + 1``. ONE
    guarded write on both backends -- Postgres ``INSERT ... ON CONFLICT DO
    NOTHING`` (v0) / ``UPDATE ... WHERE version = :expected``, DynamoDB a
    conditional ``PutItem`` (``attribute_not_exists(PK)`` / ``version =
    :expected``) -- so of N racers on the same version exactly one wins and the
    rest raise ``VersionConflict`` (-> 412). Never a read-then-write."""

    # --- client-scoped reads (ACCESS-6, BOARDS_DEEPDIVE §6.3) -------------
    # 257ba424: ROUTES never call these nine directly for a client-reachable
    # read; they use ``app.scoped_reads.scoped_reads(slug)``. ``None`` is for
    # internal, never-client-reachable callers; inside a request carrying a
    # verified client token, an unscoped call is refused by the instance guard
    # ``scoped_reads.install_scope_guard`` (missing-project NotFound).
    # ``client_scope`` (keyword-only, default None = unconfined, unchanged) on
    # list_epics / get_epic / list_epic_notes / list_tasks / list_tasks_page /
    # get_task / list_task_notes / list_relations / list_task_status_intervals
    # is the client public_id a CLIENT caller is confined to
    # (``helpers.client_read_scope``: the server's own value, never the
    # reader's ``?client=`` filter, which is applied IN ADDITION to it). Both
    # adapters decide it in the storage read, before pagination, with the rules
    # in ``storage/clients.py`` (ACCESS-6 block): only tasks/epics whose
    # EFFECTIVE client equals the scope; anything outside it raises the SAME
    # NotFound a missing one does (no existence oracle; ``?epic=`` included); a
    # visible task under an out-of-scope epic comes back with ``epic_key`` None
    # (also on its status intervals); a relation is listed only when its other
    # end is in scope. Postgres: one SQL predicate feeding COUNT and page;
    # DynamoDB: the CLIENT-5 effective map over the whole filtered set.
    # PORTAL-2 (human decision 2a1e9051): a client's ``list_task_status_intervals``
    # shows history only from the moment the task became theirs. Each of
    # project/epic/task stores a nullable ``client_changed_at`` marker, set at
    # create and moved (server clock, in the SAME write/transaction) by every write
    # that changes its stored ``client_id`` (a task's also by an ``epic_key``
    # change; imports included, via ORM events on Postgres and the import Put on
    # DynamoDB; same-value writes do not move it). ``clients.client_since`` takes
    # the max over the task's current effective path and ``clip_intervals`` keeps
    # only intervals with ``left_at > since``, raising ``entered_at`` to ``since``.
    # A missing marker on the path (rows from before q16clientsince) is UNKNOWN
    # and fails closed: a client sees no intervals. Copies (``copy_backend`` goes
    # through ``create_*``) get FRESH markers: history starts at the copy.
    # ``client_scope=None`` (staff) is unchanged. Markers are internal: on no DTO
    # and no schema.
    # PORTAL-2 round 2, the same ``since`` also governs everything else a client
    # reads about a task (all on BOTH backends, ``clients.clip_notes`` /
    # ``clamp_task_times`` / ``clamp_relation_time``): in ``get_task`` and
    # ``list_task_notes`` (and ``list_epic_notes`` from the epic's own since) a
    # note is kept only if client-visible AND ``created_at > since`` AND its
    # ``client_id`` is NULL or the scope; in ``get_task`` / ``list_tasks`` /
    # ``list_tasks_page`` ``status_entered_at`` / ``completed_at`` (hidden when
    # ``since`` is unknown) and ``updated_at`` are raised to ``since``; in
    # ``list_relations`` ``created_at`` is raised to ``since`` (None when unknown).
    # A scoped read that finds ``since`` unknown logs ONE WARNING line
    # ``{"client_event":"client_history_unknown","read":"<method>"}`` per call.
    # DynamoDB reads the scope and ``since`` from ONE strongly consistent read set.
    # Client-only writes (``client_scope`` REQUIRED, keyword-only; the guard in
    # ``scoped_reads`` admits them only with the verified scope):
    #   record_client_approval(slug, ident, {"decision": "approve" |
    #       "request_changes", "comment": str | None}, *, client_scope)
    #       -> ClientApprovalDTO. InvalidInput on a bad decision; NotPermitted
    #       with no scope. The task's EFFECTIVE client is re-checked INSIDE the
    #       write (Postgres: task/epic/project rows locked FOR SHARE in the
    #       transaction; DynamoDB: one TransactWriteItems whose ConditionChecks
    #       pin the task's version and the epic/META client_id that decided it,
    #       re-reading and retrying a lost check); out of scope, missing and
    #       raced away are the SAME ``NotFound("Task '<ident>' not found.")``.
    #       Stores a ``client_approvals`` row / ``APPROVAL#`` item (agent_sub =
    #       the VERIFIED sub, never a parameter) and, in the same transaction,
    #       one ``client_approval`` Event (message ``client <decision>``,
    #       payload {decision, comment, client_id}). Approvals SURVIVE a task
    #       delete on both backends; a project delete removes them.
    #       Postgres lock order for both client writes is BOTTOM-UP (task,
    #       epic, project; ``delete_project`` deletes the children before it
    #       locks the project row, c3cd9384), each FOR SHARE, with
    #       ``SET LOCAL lock_timeout = '5s'``; a deadlock / serialization failure
    #       / lock timeout is ``BackendUnavailable`` (503, retry-safe). The task
    #       row is held FOR SHARE for the transaction, so a concurrent
    #       ``claim-next`` (FOR UPDATE SKIP LOCKED) may SKIP that task for those
    #       milliseconds (DynamoDB never skips). DynamoDB answers
    #       ``BackendUnavailable`` when its retries run out, logging one WARNING
    #       ``{"client_event":"client_write_exhausted","write":"<method>"}``;
    #       the approval transaction carries a ClientRequestToken so a lost
    #       response resent by the SDK cannot commit a second approval.
    #   list_client_approvals(slug, ident, *, client_scope, limit, offset)
    #       -> list[ClientApprovalDTO]: only the (task, client_scope) approvals,
    #       newest first (created_at desc, public_id desc), offset/limit applied
    #       AFTER the client filter; never read from the event feed.
    #   append_client_note(slug, ident, body, *, client_scope) -> NoteDTO: a
    #       ``visibility="client"`` task note, ``author`` = the verified caller,
    #       ``author_label`` None, ``client_id`` = the scope; same event and
    #       change record as ``append_task_note``, same in-write scope re-check.

    # --- epics ----------------------------------------------------------
    def list_epics(self, slug: str, *,
                   client_scope: str | None = None) -> list[EpicDTO]: ...
    def create_epic(self, slug: str, data: dict, *,
                    client_change_allowed: bool = True) -> EpicDTO: ...      # Conflict; NotPermitted
    def get_epic(self, slug: str, key: str, *, client_scope: str | None = None,
                 consistent: bool = False) -> EpicDTO: ...                   # NotFound
    def update_epic(self, slug: str, key: str, patch: dict, *,
                    client_change_allowed: bool = True) -> EpicDTO: ...      # NotFound; NotPermitted
    def list_epic_notes(self, slug: str, key: str, *,
                        client_scope: str | None = None) -> list[NoteDTO]: ...
    # L8 (ACCESS-7): ``author_label=`` is for a trusted out-of-request copier
    # only (default ``authorship.DERIVE``: from the request).
    def append_epic_note(self, slug: str, key: str, data: dict, *,
                         author_label=...) -> NoteDTO: ...

    # --- tasks: CRUD ----------------------------------------------------
    def list_tasks(self, slug: str, flt: dict, *,
                   client_scope: str | None = None) -> list[TaskDTO]: ...
    """Returns the LIST projection: scalar fields and ``tags`` are populated,
    but the per-task nested COLLECTIONS (``commits``/``notes``) are NOT —
    same reasoning as ``iter_tasks`` below (they are the expensive per-task
    fan-out/aggregation most list callers don't need). Identical contract on
    both backends. Callers that need the collections must re-read via
    ``get_task`` (the DETAIL projection) — see ``scripts/copy_backend.py
    Backend._all_tasks`` for why silently treating a list result as hydrated
    is a data-loss bug, not a style nit."""
    def list_tasks_page(self, slug: str, flt: dict, *,
                        client_scope: str | None = None) -> ListPage: ...
    """Same LIST projection as ``list_tasks`` above (``commits``/``notes`` NOT
    populated), with the same filtering/ordering/paging (``flt["limit"]``/
    ``flt["offset"]`` applied verbatim — pass ``limit + 1`` to over-fetch, as
    ``list_tasks`` callers already do at the blueprint layer), but ALSO
    returns a count matching the filter (ignoring limit/offset), for the
    ``X-Total-Count`` truncation header. See ``ListPage`` above: this count is
    a snapshot, NOT atomic with ``items``, and NOT a substitute for following
    ``Link``/``X-Has-More``. Postgres: a second COUNT query over the same
    filtered ``select`` — measured NOT index-only in any filter shape, and it
    exactly doubles buffer reads (on the ``q`` filter it costs MORE than the
    page query itself: 0.783 ms vs 0.532 ms). DynamoDB: free — ``list_tasks``
    already materializes and sorts the whole filtered row set before slicing,
    so the total is the length of that set before the slice, no extra read."""
    def iter_tasks(self, slug: str) -> Iterator[TaskDTO]: ...                  # NotFound (project)
    """Yield EVERY task in the project in a single O(n) cursor pass (Postgres
    keyset ``id > last`` / DynamoDB ``ExclusiveStartKey``) — the scalable read for
    whole-project aggregation. Use this instead of offset-paging ``list_tasks`` to
    completion, which is O(n^2) on DynamoDB (offset re-reads from the start each
    page). Order is unspecified. The per-task nested COLLECTIONS
    (``commits``/``notes``) are NOT populated — they are the expensive per-task
    fan-out and aggregation callers don't need them; scalar fields and ``tags`` are
    populated. Identical contract on both backends."""
    def create_task(self, slug: str, data: dict, *,
                    client_change_allowed: bool = True) -> TaskDTO: ...      # Conflict/NotFound; NotPermitted
    # 6183a460: ``create_task`` with an optional ``Idempotency-Key``. With a key
    # (and ``serialize``), the replay record (status 201, body ``serialize(dto)``,
    # scope ``keys.task_create_idem_endpoint(idempotency_principal)``, i.e. per
    # verified caller) is written ATOMICALLY with the task (Postgres: one
    # transaction; DynamoDB: the same TransactWriteItems). The lookup runs right
    # after the project is resolved, BEFORE the epic/key/client/sprint checks, so
    # a re-send replays (``replay_body``/``replay_status``) instead of 409; the
    # replayed body is stored, never compared with the new one. Concurrent
    # same-key creates: one task, every loser replays the winner. No key: exactly
    # ``create_task``. ``create_task`` itself returns this method's ``.result``.
    # 6183a460: the stored replay for a keyed create, or None. The route calls it
    # only when the sprint-policy 422 would otherwise hide a replay.
    def lookup_task_create_replay(self, slug: str, idempotency_key: str,
                                  idempotency_principal: str | None = None
                                  ) -> IdempotentOutcome | None: ...
    def create_task_idempotent(self, slug: str, data: dict, *,
                               client_change_allowed: bool = True,
                               idempotency_key: str | None = None,
                               idempotency_principal: str | None = None,
                               serialize=None) -> IdempotentOutcome: ...
    def get_task(self, slug: str, ident: str, *, client_scope: str | None = None,
                 consistent: bool = False) -> TaskDTO: ...                   # NotFound
    # 1db68968 / 5d0a60ff: with ``require_owner`` the write is refused with
    # LeaseNotHeld (409 ``lease_not_held``) when ``task_held_by_other`` is true
    # of the task as read (under the row lock / version-conditioned read), after
    # the If-Match check. Same for ``release_task`` and ``set_status``. Default
    # ``False`` = no guard (an admin/manager, or a release with If-Match).
    def update_task(self, slug: str, ident: str, patch: dict,
                    expected_version: str | None, *, agent: str | None = None,
                    require_owner: bool = False,
                    client_change_allowed: bool = True,
                    sprint_reason: str | None = None) -> TaskDTO: ...      # VersionConflict; NotPermitted
    # ``sprint_reason`` (SPRINT-13, internal): the ``left_reason`` of the
    # history interval a sprint move writes (default ``moved``/``removed``).
    # delete_task (faffc225): in the SAME transaction as the delete, write the
    # task's deleted-task record (its epic key and RAW client override as read
    # under the row lock / version-pinned read; Postgres ``deleted_tasks``
    # upserted on (project, task_public_id), DynamoDB ``TGONE#<pubid>`` Put),
    # so reports keep attributing its surviving time entries and intervals.
    # It is history, not an override: Postgres references ``clients`` (not
    # ``project_clients``), DynamoDB stores it as ``gone_client_id`` (not
    # ``client_id``), so it never blocks or is cleared by ``detach_client``,
    # and it may name a client detached since: report consumers must treat
    # such a slice as unattributed, never bill or show it to that client and
    # never re-cascade it (``ReportTupleDTO``).
    # Removed with the project; never exported, imported or copied (neither
    # are the time entries and intervals it attributes).
    def delete_task(self, slug: str, ident: str) -> None: ...

    # --- tasks: the two atomic guarantees + lifecycle -------------------
    def claim_next(self, slug: str, agent: str, *, epic: str | None = None,
                   priority_max: str | None = None, component: str | None = None,
                   lease_ttl: int | None = None, idempotency_key: str | None = None,
                   serialize=None, sprint: str | None = None) -> IdempotentOutcome: ...
    # SPRINT-11 (``SPRINTS_DEEPDIVE.md`` §5.5, H-S9): ``sprint`` is a filter
    # exactly like ``epic`` (the ``?sprint=`` vocabulary: a key/public_id or
    # ``backlog``, ``active``, ``none``); an unknown sprint is 404, ``active``
    # with none is "nothing claimable". Omitted, a project with
    # ``claim_prefers_active_sprint`` tries its active sprint first and then
    # claims unfiltered. Every attempt is one ordinary atomic claim, so the
    # exactly-one-winner guarantee is unchanged on both backends.
    def claim_task(self, slug: str, ident: str, agent: str, *,
                   lease_ttl: int | None = None,
                   expected_version: str | None = None) -> TaskDTO: ...
    # 9e44bf07: claim ONE named task (``POST /tasks/{ident}/claim``). The same
    # claimability predicate as ``claim_next`` (``errors.claim_refusal``): a
    # todo task unowned or owned by ``agent``, or an in_progress task whose
    # lease has EXPIRED, whoever held it (claim-next's reclaim, unchanged).
    # The same write too: Postgres ``services.stamp_claim`` under a blocking
    # ``FOR UPDATE`` of the row; DynamoDB claim-next's conditional
    # ``TransactWriteItems`` with this task as the only candidate. So N
    # concurrent claimers of one id give exactly one winner on both backends.
    # ``lease_ttl`` is clamped like ``renew_task_lease``'s.
    # Raises, in this order: NotFound (unknown project/task, or a task in
    # another project), VersionConflict (412, ``expected_version`` given and
    # stale), NotClaimable (409 ``not_claimable`` — not todo and not a
    # reclaimable in_progress), TaskHeld (409 ``task_held`` — another owner,
    # a live lease, or the caller's own claim), BackendUnavailable (503,
    # DynamoDB transient cancellations only). Nothing is written on any of them.
    # No Idempotency-Key: a retry of a claim that landed gets ``task_held``
    # naming the caller as owner, which is the answer the retry needs.

    # Guarded like ``renew_task_lease`` below: ONE conditional write on both
    # backends (Postgres ``UPDATE ... WHERE ... RETURNING``, DynamoDB a
    # ``ConditionExpression`` on the base item's ``Put`` inside the same
    # ``TransactWriteItems`` that already covers commit/event/change) — never
    # a read-then-write. The guard is:
    #
    #   status NOT IN TERMINAL_STATUSES AND (owner IS NULL OR owner = :agent)
    #
    # You may complete a task if nobody owns it, or if you ARE its owner. An
    # expired lease is NOT a licence for a stranger to complete it: the owner
    # can always complete their own task regardless of lease liveness, and a
    # genuinely dead owner is recovered by ``claim-next`` (which reclaims the
    # expired lease and re-stamps ``owner``) or ``POST /release`` — never by
    # a stranger's ``complete`` racing the clock. This is deliberately
    # STRICTER than a lease-liveness version of the guard and is
    # time-independent (no clock skew, no representation-compare
    # subtleties): an earlier version of this guard also allowed completion
    # once ``lease_expires_at <= now``, which re-opens the exact defect it
    # was meant to close one lease-expiry later — A claims (L1) -> L1 expires
    # -> B re-claims (L2) -> B's L2 also expires (nothing auto-heartbeats) ->
    # A's late complete arrives, sees "lease expired", and wins, erasing B's
    # ownership and attributing B's work to A. The lease term bought nothing
    # legitimate: an owner completing their own expired-lease task already
    # passes via ``owner = agent``, so it was only ever load-bearing for a
    # non-owner — precisely the dangerous case.
    #
    # ``TERMINAL_STATUSES`` (``done``, ``superseded``, ``cancelled``) — not a
    # bare ``status != done`` — because ``supersedes`` flips the destination
    # task to ``superseded``, and a finished task must not be completable by
    # anyone (it would silently resurrect replaced work). Since BOARDS-PRE-4
    # the flip also clears the destination's owner/lease on both backends, so
    # with ``owner IS NULL`` the ownership term would otherwise let ANY caller
    # through — the status term is what rejects it.
    #
    # Raises NotFound (unknown project/task), VersionConflict (412, ``If-Match``
    # mismatch — checked FIRST, unrelated to this guard), LeaseNotHeld (409
    # ``lease_not_held`` — the task is owned by someone other than ``agent``, or
    # the guarded write raced and lost against a concurrent claim/release/
    # complete), and AlreadyComplete (409 ``already_complete`` — the task is
    # already terminal; re-completing it would silently attribute it to whoever
    # calls last, or resurrect superseded work).
    #
    # ``agent`` is the caller's ASSERTED owner (``None`` means "asserts
    # nothing" — the STRICTEST possible value, since it can never equal a
    # stored ``owner``, so any owned task is rejected).
    #
    # ``version`` is NOT part of the OWNERSHIP guard on either backend —
    # ``expected_version``/``If-Match`` already owns 412, and folding version
    # into this guard would turn a benign concurrent write into a spurious
    # 409. The DynamoDB adapter additionally retains a PRE-EXISTING
    # ``#v = :expected`` condition on its full-item ``Put`` as lost-update
    # protection (``_transact`` does a full-item Put from a stale read, so
    # dropping it would silently lose a concurrent attribute write) — which is
    # why a no-``If-Match`` completion racing an unrelated attribute write can
    # still surface 412 there but 200 on Postgres. That divergence PRE-DATES
    # this guard, is unchanged by it, and is filed as a follow-up.
    #
    # There is no ``on_behalf_of`` parameter here: the blueprint folds it
    # straight into ``agent`` before calling this (both fields still reach
    # the ``completed`` event payload, because the blueprint leaves both in
    # ``data`` and both adapters build that payload from ``data``). Neither
    # adapter reads an ``on_behalf_of`` kwarg — an in-process caller that
    # passed only that would get an UNGUARDED complete, so it was removed
    # from this signature entirely rather than left as a footgun.
    def complete_task(self, slug: str, ident: str, data: dict,
                      expected_version: str | None, *,
                      agent: str | None = None) -> TaskDTO: ...
    # BOARDS-PRE-6: ``expected_version`` is the parsed ``If-Match`` (``None`` when
    # absent -> no check, unchanged lenient behaviour); a mismatch raises
    # VersionConflict (412) before anything is written, as for PATCH/status.
    # 3961c535: a task already in TERMINAL_STATUSES raises AlreadyComplete
    # (409 ``already_complete``), checked after If-Match, nothing written.
    # 6bd5fecf: ``reset_to`` must be an open (non-terminal) status; validated at
    # the API boundary by ``ReleaseIn`` (422). Callers outside the blueprint
    # must re-check — neither adapter does.
    def release_task(self, slug: str, ident: str, reset_to: str,
                     expected_version: str | None = None, *,
                     agent: str | None = None,
                     require_owner: bool = False) -> TaskDTO: ...
    # Heartbeat for the PER-TASK lease that ``claim-next`` takes (LOCK-10) —
    # distinct from the advisory resource lease's ``renew_lock`` above, which
    # guards a caller-named resource OUTSIDE the server. One guarded write; the
    # guard is ``owner = :agent AND lease_expires_at IS NOT NULL AND
    # lease_expires_at > now AND status NOT IN <TERMINAL_STATUSES>`` (Postgres
    # ``UPDATE ... WHERE ... RETURNING``, DynamoDB ``UpdateItem``
    # ``ConditionExpression``) — never a read-then-write. The ``status`` term is
    # needed because ``set_status`` does NOT clear owner/lease the way
    # ``complete_task`` does, so a task set ``done`` that way would otherwise keep
    # a live, indefinitely extendable lease.
    # Raises NotFound (unknown project/task) and LeaseNotHeld (409) when the
    # caller is not the owner, the task is finished, has no lease, or the lease
    # already expired. An expired lease is NEVER revived — the task may already
    # have been legitimately reclaimed by claim-next, and reviving it would cause
    # exactly the double-work the heartbeat exists to prevent. (Precisely: ``now``
    # is captured at handler entry, so a lease that expires DURING the request
    # can still be extended if nobody has taken it — the ``owner`` term rejects
    # the beat the instant a reclaim lands, which is what makes the guarantee
    # safe. The property is "never revived once anyone else has taken it".)
    # It MUST NOT bump ``tasks.version``, MUST NOT write a change-log entry, and
    # MUST NOT touch ``updated_at`` — same carve-out and rationale as
    # ``record_jira_sync``'s D2 rule: a heartbeat beats every TTL/3 and would
    # otherwise invalidate every agent's cached ETag and flood the UI delta feed.
    # ``agent`` is keyword-only and REQUIRED so a blueprint cannot forget to pass
    # one and fall back to trusting a stale value.
    def renew_task_lease(self, slug: str, ident: str, *, agent: str,
                         lease_ttl: int | None = None) -> TaskDTO: ...
    def set_status(self, slug: str, ident: str, status: str, note: str | None,
                   has_note: bool, expected_version: str | None, *,
                   agent: str | None = None,
                   require_owner: bool = False,
                   reopen: bool = False) -> TaskDTO: ...
    # ``reopen`` (BOARDUI-5 step 1): the caller's ``reopen: true``. Not enforced
    # yet; a finished->open move without it commits and is logged once, after
    # the commit, by ``reopen.warn_if_unflagged`` on both backends.
    def add_commit(self, slug: str, ident: str, data: dict) -> TaskDTO: ...
    def list_task_notes(self, slug: str, ident: str, *,
                        client_scope: str | None = None) -> list[NoteDTO]: ...
    def append_task_note(self, slug: str, ident: str, data: dict, *,
                         author_label=...) -> NoteDTO: ...  # L8: see append_epic_note
    # PORTAL-2 client-only writes/reads (contract: the PORTAL-2 block above).
    def append_client_note(self, slug: str, ident: str, body: str, *,
                           client_scope: str | None = None) -> NoteDTO: ...
    def record_client_approval(self, slug: str, ident: str, data: dict, *,
                               client_scope: str | None = None
                               ) -> ClientApprovalDTO: ...
    def list_client_approvals(self, slug: str, ident: str, *,
                              client_scope: str | None = None, limit: int = 50,
                              offset: int = 0) -> list[ClientApprovalDTO]: ...
    def add_relation(self, slug: str, ident: str, target: str, kind: str) -> str: ...
    # Removes exactly the edge (ident, target, kind) -- the natural key on both
    # backends. Raises NotFound if either ``ident`` or ``target`` does not
    # resolve to a task; otherwise ALWAYS returns rather than raising, even
    # when no matching edge exists (idempotent retry of a delete). Returns
    # True if an edge was actually removed, False if there was none. Writes
    # NOTHING -- no change entry, no seq allocated -- when there is nothing to
    # do (gap-free, parity with the no-op branch of add_commit). A
    # ``supersedes`` edge additionally clears the destination's
    # ``superseded_by`` pointer but leaves its ``status`` at ``superseded``
    # (see the adapters for the full rationale). ``actor`` is the
    # server-verified caller identity (``current_identity()``, NEVER a request
    # body field) attached to the audit event emitted when something is
    # actually removed/cleared; keyword-only so a blueprint cannot forget it
    # and fall back to trusting a body value.
    def delete_relation(self, slug: str, ident: str, target: str, kind: str, *,
                        actor: str | None = None) -> bool: ...
    def list_relations(self, slug: str, ident: str, *,
                       client_scope: str | None = None) -> list[dict]: ...    # NotFound
    """Every edge touching task ``ident``, from that task's perspective. Each
    dict is ``{direction: "outgoing"|"incoming", kind, task, task_id,
    created_at}`` where ``task`` is the OTHER task's display id (its
    ``RelationOut`` representation) and ``task_id`` the OTHER task's
    ``public_id`` as stored (what ``ClientRelationOut`` shows a client: a
    client never sees keys; 21c38083). Both adapters MUST return ``task_id``."""

    # --- reservations / counters (atomic reservation) ------------------
    #
    # ``initial_value`` seeds a namespace's FIRST use over pre-existing numbering:
    # it is the highest number already in use, so the first value handed back is
    # ``initial_value + 1``. It applies ONLY when the counter does not yet exist
    # and is IGNORED (never an error, never a rewind) once it does — a counter
    # that can move backwards would destroy the collision-proof guarantee. Both
    # adapters enforce that structurally, inside the SAME single atomic statement
    # that already backs the allocation, never a read-then-write:
    #
    #   Postgres:  INSERT ... VALUES (:pid, :ns, :seed + 1)
    #              ON CONFLICT DO UPDATE SET current_value = current_value + 1
    #              -- the seed exists only in the INSERT arm
    #   DynamoDB:  SET current_value = if_not_exists(current_value, :seed) + :one
    #              -- if_not_exists collapses to the live value when the item is there
    def reserve_number(self, slug: str, namespace: str, *, reserved_by: str | None = None,
                       task_key: str | None = None, note: str | None = None,
                       initial_value: int = 0,
                       idempotency_key: str | None = None,
                       serialize=None) -> IdempotentOutcome: ...
    def list_reservations(self, slug: str, namespace: str | None) -> list[ReservationDTO]: ...
    def list_counters(self, slug: str) -> list[CounterDTO]: ...

    # --- resource leases (advisory named-resource mutual exclusion) -----
    # The FOURTH concurrency guarantee: at most one live holder per
    # ``(project, resource)``, with a TTL, a monotonic fence, renew, release,
    # steal-on-expiry and admin force-break. Distinct from the other three —
    # ``claim-next`` hands you WORK, ``reserve_number`` hands you a NAME, this
    # hands you PERMISSION to touch something outside the server.
    #
    #   Postgres:  INSERT ... ON CONFLICT (project_id, resource) DO UPDATE ...
    #              WHERE state <> 'active' OR expires_at <= :now OR holder = :h
    #              RETURNING   -- zero rows => held-and-live => LockHeld (409)
    #   DynamoDB:  conditional PutItem on PK=P#<slug>, SK=LOCK#<resource> with
    #              attribute_not_exists(PK) OR #state <> :active
    #              OR expires_at <= :now OR holder = :holder
    #              -- ConditionalCheckFailedException => LockHeld (409)
    #
    # It is ADVISORY: it coordinates agents that call the API before touching the
    # resource; nothing intercepts `terraform apply`, `git commit`, or an editor.
    #
    # ``holder`` is keyword-ONLY and REQUIRED on every method that mutates a
    # lease, so a blueprint physically cannot forget to pass one and fall back to
    # a body field. It MUST be the server-verified identity (``current_identity()``),
    # NEVER echoed from the request body the way ``reserve_number``'s purely
    # informational ``reserved_by`` is — for a lease, trusting the body would let
    # any writer renew or release anybody else's lease (§4.9.1).
    #
    # Expiry is enforced INLINE by the conditional write on every acquire, never
    # by a sweep: DynamoDB's ``ttl`` attribute is GC-only (deletion lags up to
    # ~48 h) and ``reap_locks`` is hygiene. Errors are ``Conflict`` subclasses
    # (409) — deliberately never 412, which stays reserved for If-Match.
    def acquire_lock(self, slug: str, resource: str, *, holder: str,
                     ttl_seconds: int | None = None, note: str | None = None,
                     idempotency_key: str | None = None,
                     serialize=None) -> IdempotentOutcome: ...
    """Take (or steal an expired) lease. ``result`` is a LockDTO whose ``is_new``
    is True for a fresh acquire/steal and False for an idempotent re-acquire by
    the holder that already had it (SAME fence, extended ``expires_at``; not
    reentrant, no depth counter). ``ttl_seconds`` is clamped to LOCK_MAX_TTL, not
    rejected. Raises NotFound (project) / LockHeld (held by a live other)."""

    def renew_lock(self, slug: str, resource: str, *, holder: str, fence: int,
                   ttl_seconds: int | None = None) -> LockDTO: ...
    """Heartbeat: extend ``expires_at``. Raises LockNotHeld if the caller is not
    the holder, the fence is stale, or the lease already expired — a renew NEVER
    resurrects an expired lease, or a paused holder could silently reclaim a
    resource another agent has already taken."""

    def release_lock(self, slug: str, resource: str, *, holder: str,
                     fence: int) -> None: ...
    """Idempotent release: returns None, stamping a real `released` state and
    `released_at`, for a matching holder+fence whether the stored state is
    `active` OR `expired` — so `reap_locks` timing never changes the outcome
    of a release that outran its TTL. `released`/`broken` are terminal no-ops
    (returns None without re-writing). Raises LockNotHeld when the resource is
    currently held LIVE by someone else (or by a later acquisition) —
    releasing another agent's lease must fail loudly, never succeed
    silently."""

    def break_lock(self, slug: str, resource: str, *, broken_by: str,
                   reason: str | None = None) -> None: ...
    """Admin force-break (the human escape hatch; agents must never call it).
    Unconditional. Raises NotFound when no lease row/item exists."""

    def get_lock(self, slug: str, resource: str) -> LockDTO | None: ...
    """Read one lease, or None if the resource has never been leased. Raises
    NotFound only for an unknown project."""

    def list_locks(self, slug: str, *, holder: str | None = None,
                   include_expired: bool = False) -> list[LockDTO]: ...
    """Leases for a project, ordered by ``resource``. Default: only LIVE ones
    (effective state ``active``). ``include_expired`` also returns expired /
    released / broken ones."""

    def reap_locks(self, slug: str, *, now=None) -> int: ...
    """Hygiene sweep: flip stored state ``active`` -> ``expired`` for leases past
    ``expires_at``; returns how many. Reclaim already happens inline in acquire,
    and every read path reports the effective state, so no lease OUTCOME depends
    on whether this ran — GIVEN a `now` consistent with the readers' clock. `now`
    is caller-supplied (``flask reap-locks``, run from an operator shell against
    the live table) and both backends' acquire conditions key off the durable
    `state` alone once it is not `active`, ignoring `expires_at` — so a sweeper
    whose clock runs ahead of the fleet can hand a still-live lease to a second
    holder (201 where the control was 409); its own follow-up, not fixed here.
    Since the `release_lock` state-allowlist fix, the terminal state of a late
    release no longer depends on sweep timing either (previously the one
    exception). The sweep itself is still visible: it tidies the stored
    ``state`` column and emits its own ``lock_expired``/``lock_reaped`` log
    lines — that visibility is the point of running it, not a side effect to
    avoid."""

    # --- events / notes-feed / decisions -------------------------------
    def create_event(self, slug: str, data: dict, *,
                     agent_sub=...) -> EventDTO: ...  # L8: agent_sub= copier only
    def list_events(self, slug: str, flt: dict) -> list[EventDTO]: ...
    def list_project_notes(self, slug: str, flt: dict) -> list[ProjectNoteDTO]: ...
    def iter_project_notes(self, slug: str,
                           scope: str) -> Iterator[ProjectNoteDTO]: ...        # NotFound (project)
    """Yield EVERY note in the merged project feed for ``scope`` (``task``/``epic``/
    ``all``) in a single O(n) cursor pass — the scalable read for whole-project
    aggregation. Same rationale as ``iter_tasks``: replaces offset-paging
    ``list_project_notes`` to completion (O(n^2) on DynamoDB). Order is
    unspecified. Identical contract on both backends."""
    def list_decisions(self, slug: str) -> list[DecisionDTO]: ...
    def create_decision(self, slug: str, data: dict) -> DecisionDTO: ...

    # --- status intervals (STATUSLOG; declared in STATUSLOG-1) ----------
    # Read side of the status-interval log. Intervals are WRITTEN only inside the
    # status-changing operations themselves (same transaction /
    # TransactWriteItems, STATUSLOG-2), never through a public append method,
    # so a status change and its interval are all-or-nothing. The writer
    # contract (which paths write one, clamp, single clock, actor, mismatch,
    # 412) is ``app/storage/status_clock.py``. Both adapters implement these
    # reads (STATUSLOG-2); the HTTP surface is STATUSLOG-3.
    def list_status_intervals(self, slug: str, *, start: datetime,
                              end: datetime) -> list[StatusIntervalDTO]: ...  # NotFound (project)
    """Every CLOSED interval in project ``slug`` that OVERLAPS ``[start, end]``
    (aware datetimes): ``left_at >= start AND entered_at <= end``, unclipped,
    ordered by ``(left_at, task_pubid, task_version)`` -- the DynamoDB SK
    order, which Postgres must reproduce explicitly. Postgres: the
    ``(project_id, left_at)`` index; DynamoDB: one ``SK BETWEEN`` read with
    bounds ``keys.status_interval_range(start, now)`` on the base partition,
    filtered on ``entered_at <= end`` afterwards. The upper bound is NOW, not
    ``end``: an interval may close long after ``end``, so ``left_at`` has no
    tighter bound. Never an open-ended ``SK >= STINT#...`` -- that also returns
    every ``TASK#`` item, which sorts after ``STINT#``. Open
    intervals are NOT returned; derive them from the task's
    ``status_entered_at``. Per-epic reports filter this by ``epic_key``."""

    def list_task_status_intervals(self, slug: str, task_pubid: str, *,
                                   client_scope: str | None = None
                                   ) -> list[StatusIntervalDTO]: ...  # NotFound (project)
    """A task's closed intervals ordered by ``(entered_at, task_version)`` (the
    GSI1SK order; Postgres must ORDER BY both explicitly), keyed on the stable
    ``public_id`` so history outlives a deleted task. Postgres: the
    ``(project_id, task_public_id, entered_at)`` index; DynamoDB: GSI1
    ``P#<slug>#STTASK#<pubid>``."""

    # --- report tuples (BILLING-4) -----------------------------------------
    # Read-only. The shared rules (read order, clipping, cap, the torn-read
    # rule, attribution, sort, the read bound) are ``app/storage/report.py``;
    # an adapter only does the bounded range reads listed there, in that
    # order, and calls ``report.build``. Never a Scan; every row a bounded read
    # returns counts toward the ``budget`` and past it ``ReportTooLarge``
    # (422) is raised, never a partial list. DynamoDB keeps only items of the
    # right ``type`` whose ``project_public_id`` matches META (time entries,
    # intervals, deleted-task records), as the other readers do. A deleted
    # task is attributed from its deleted-task record (step 6, faffc225).
    # Task reads (061273c8): only the NON-terminal tasks, and only for a
    # status report (they carry the open slices); every other task a tuple
    # needs is read by key. So the read is bounded by a project's open work,
    # never its history, and time in a terminal status is never reported. The result is eventually
    # consistent; open slices are provisional and invoicing prices closed
    # slices only.
    # MONEY-ADJACENT (H1, ACCESS-11, H3): tracked tuples are per-person time.
    # A route must serve them only behind ``require_project_billing``, or for
    # staff with ``principal_sub`` forced to the caller's own verified sub and
    # ``include={"tracked"}``; never to a bare global admin or an admin agent
    # (no billing bypass). A client (portal) surface may show only totals
    # grouped by client/project/epic/task, never by principal, and only when
    # the (client, project) ``show_hours`` is set. Status tuples carry no person, but
    # an ``in_progress`` slice equals the mover's auto-timer on a task one
    # person works alone (STATUSLOG-3's single-person collapse): serve status
    # slices to a non-billing caller only at the level STATUSLOG-3 allows.
    def report_tuples(self, slug: str, *, start: datetime, end: datetime,
                      include=None, principal_sub: str | None = None,
                      now: datetime | None = None,
                      budget=None) -> list[ReportTupleDTO]: ...  # NotFound (project); InvalidInput; ReportTooLarge
    """``ReportTupleDTO`` slices of project ``slug`` clipped to ``[start, end)``
    (aware; ``end > start``; span <= 366 days; years 2000-2999), sorted as
    ``report.build`` sorts. ``include`` is a subset of ``{"tracked",
    "status"}`` (default both). ``principal_sub`` keeps only that person's
    tracked time (DynamoDB GSI2 ``#TUSER#``); status tuples carry no principal
    and are unaffected. ``now`` (default the server clock) ends running timers
    and open intervals; routes leave it unset (a past ``now`` is not an as-of
    view). ``budget`` (a ``report.Budget``, default a fresh one) lets a
    cross-project report bound the whole request with one shared,
    thread-safe budget."""

    # --- client billing inputs (PORTAL-3) -----------------------------------
    def client_billing_inputs(self, slug: str, *, client_scope: str,
                              start: datetime, end: datetime
                              ) -> ClientBillingInputsDTO: ...  # NotPermitted (no scope); NotFound; InvalidInput; ReportTooLarge
    # The ONE client-facing money read (H3). ``client_scope`` is REQUIRED (the
    # server's own verified value; none -> ``NotPermitted``). Returns, for
    # project ``slug`` and that client, only what its billing summary needs: the
    # client's EFFECTIVE tasks (existing ones; epic_key None when the epic is not
    # visible to it), and the closed tracked slices of exactly those tasks inside
    # ``[start, end)``, CLIPPED at each task's hand-over time (PORTAL-2 ``since``;
    # unknown since -> no slices; ``seconds`` recomputed, floored). A client sees
    # only totals of ITS effective-client work after the hand-over: never another
    # client's time, never a running timer, never a deleted task, never a
    # person (``principal_sub`` is stripped) and never a rate on a response: the
    # project's and the client's rates are returned for PRICING by the route,
    # which must not serialise them. It is a single method on both adapters
    # backed by ``client_billing.build`` (parity by construction); it composes
    # the adapter's public reads on the CLASS, bypassing the request-scope guard
    # on purpose (it is itself the guarded, scoped entry point). Bounded by one
    # ``report.Budget`` (``ReportTooLarge`` -> 422). List it in
    # ``scoped_reads.SCOPED_READS``. ``client.portal_settings`` on the result
    # is THIS project's (task 18b3aaaf), read in the same call.
    # --- audit log (ACCESS-2) ---------------------------------------------
    # Append-only. An entry is WRITTEN only inside the transaction of the change
    # it records, never through a public append method, so the change and its
    # entry are all-or-nothing (the status-interval pattern above). The shared
    # rules are ``app/storage/audit.py``. Every audited write MUST follow ALL of
    # these rules (gates: reliability-reviewer F1-F3, data-reviewer P2-3):
    # * BUILD THE ENTRY PER ATTEMPT, from the read the change is guarded on.
    #   Call ``audit.new_entry(actor_sub=<verified sub>, entity_type=...,
    #   entity_id=..., action=..., before=..., after=..., at=<the write's own
    #   timestamp>)`` inside any retry loop, AFTER the re-read, and pin the
    #   change to that read (a version condition / ``FOR UPDATE`` row lock, or
    #   ``attribute_not_exists`` for a create), so ``before`` is exactly what
    #   the change replaced. Snapshots should carry the entity's ``version`` so
    #   the history can be ordered exactly (``at`` is a server clock and two
    #   Lambdas' clocks can disagree). One ``AuditEntry`` is written ONCE, under
    #   ONE scope (Postgres enforces ``public_id`` globally, DynamoDB per key).
    # * Postgres: ``self._audit_add(entry, project_id=<id>)`` (or
    #   ``client_id=<clients.id>``) adds the row to the open session; the
    #   caller's commit/rollback decides both. Add it LAST, immediately before
    #   the commit, and never commit in between. NEVER call, after it, a
    #   helper that does ``db.session.rollback()`` and carries on: that throws
    #   away the change AND its entry while the caller still commits and
    #   reports success. Today that is ``services.reserve_number``'s collision
    #   retry; ``store_idempotent`` and ``insert_status_interval`` roll back but
    #   then end the operation (replay / raise), which is safe.
    # * DynamoDB: append ``self._audit_put(entry, slug=<slug>,
    #   project_public_id=<pid>)`` (or ``client_id=<public_id>``) as the LAST
    #   action of the SAME ``TransactWriteItems`` as the change, so the indexes
    #   the caller classifies cancellations by do not move. It is ONE extra
    #   action (a Put conditioned on ``attribute_not_exists(PK)``): the caller's
    #   own actions stay within 99. The Put cannot check its scope, so the SAME
    #   transaction must condition on it: for a project, either META with
    #   ``attribute_exists(PK) AND public_id = :pid`` -- the SAME ``pid`` passed
    #   to ``_audit_put``, or the entry commits and is then filtered out of
    #   every read -- or, when the transaction already writes META (one
    #   transaction cannot touch an item twice), an item that exists only while
    #   the project does (the audited item itself with ``attribute_exists(PK)``,
    #   as ``update_time_entry`` does), with ``pid`` read from that META. For a
    #   client, a ConditionCheck on ``CLIENT#<id>/META`` (Postgres has the FK).
    #   A ConditionalCheckFailed AT THE AUDIT INDEX is never retried and never
    #   a 412: with a fresh entry per attempt it means a uuid4 collision or a
    #   reused entry whose earlier write already committed. Log it at ERROR and
    #   answer 503 (``BackendUnavailable``).
    # Every audited change writes exactly one entry; an entry never outlives a
    # rolled-back change and a change never commits without its entry. There is
    # no update or delete method on either backend. Postgres also refuses a row
    # UPDATE, or a DELETE other than the cascade from deleting the project,
    # with a trigger; DynamoDB has no backstop beyond the conditioned Put (IAM
    # cannot condition on a sort key). Deleting a project removes its entries
    # on both backends (DynamoDB deletes ``AUDIT#`` after the data it
    # describes). Audit rows are money data and this read has no guard of its
    # own: serve a PROJECT-scope read only behind ``require_project_billing``
    # on that project (H1, ACCESS-11); a CLIENT-scope read has no project
    # slug, so it needs billing on EVERY project the client is attached to,
    # never a bare ``spec-admins`` (to be enforced by the first route that
    # serves it). Unbounded: an HTTP route must page or cap it (an entry can
    # be ~33 KB; the Lambda response cap is 6 MB).
    def list_audit_entries(self, *, project: str | None = None,
                           client_id: str | None = None, entity_type: str,
                           entity_id: str) -> list[AuditEntryDTO]: ...
    """One entity's audit history in exactly one scope (``project`` slug XOR
    ``client_id``; both or neither is ``InvalidInput``), ordered by
    ``(at, public_id)``. ``NotFound`` when the project or client does not
    exist; ``InvalidInput`` for an unknown ``entity_type``; an ``entity_id``
    that is not a canonical uuid has no history (``[]``, no oracle). Postgres:
    the ``(scope, entity_type, entity_id, at)`` index; DynamoDB: one
    ConsistentRead ``begins_with(keys.audit_entity_prefix(...))`` on the
    scope's partition, dropping project items whose ``project_public_id`` does
    not match META (stranded by an interrupted ``delete_project``)."""

    # --- milestones (SPRINT-2) ---------------------------------------------
    # The target a sprint aims at (``SPRINTS_DEEPDIVE.md`` §4.1). Shared rules
    # (validation, fixed messages, list order): ``app/storage/milestones.py``.
    # * ``ident`` is the milestone ``key`` or its ``public_id``. Unknown, or a
    #   milestone of another project: ``NotFound`` (fixed message).
    # * ``key`` matches ``milestones.KEY_RE``, is unique per project
    #   (``Conflict`` on a duplicate, also under a race: exactly one of N
    #   concurrent creates of one key wins) and is immutable.
    # * ``version`` starts at 1; every ``update_milestone`` bumps it, even an
    #   empty patch. ``expected_version`` (a parsed ``If-Match``) that does not
    #   match is ``VersionConflict`` (412), checked atomically with the write:
    #   of N concurrent updates sending the same version exactly one wins.
    #   Without it the update is unconditional and never 412s (Postgres row
    #   lock; DynamoDB re-reads and retries, ``BackendUnavailable`` (503) after
    #   its retries, nothing written).
    # * Actors (``actor_sub``/``actor_label``) come from the verified caller,
    #   never the body; ``None`` in open local mode. Stored at create only.
    # * No delete: close it. A project delete takes its milestones on both
    #   backends (Postgres CASCADE; DynamoDB ``MILESTONE#`` in the partition
    #   sweep). Not yet in the change feed, export/import or copy_backend
    #   (SPRINT-15).
    def create_milestone(self, slug: str, data: dict, *, actor_sub: str | None = None,
                         actor_label: str | None = None) -> MilestoneDTO: ...  # NotFound (project); Conflict; InvalidInput
    """Create a milestone from ``key``, ``title`` and optional ``description``,
    ``due_date`` (``date`` or ``YYYY-MM-DD``) and ``state`` (default ``open``)."""

    def get_milestone(self, slug: str, ident: str) -> MilestoneDTO: ...  # NotFound
    """One milestone by key or public_id. Consistent read."""

    def list_milestones(self, slug: str, *, state: str | None = None) -> list[MilestoneDTO]: ...  # NotFound (project); InvalidInput
    """Every milestone of the project, optionally one ``state``, in
    ``milestones.sort_rows`` order (by key). Unbounded (a project has tens);
    an HTTP route must page it. Consistent read."""

    def update_milestone(self, slug: str, ident: str, patch: dict,
                         expected_version: str | None = None) -> MilestoneDTO: ...  # NotFound; InvalidInput; VersionConflict; BackendUnavailable
    """Change any of ``title``, ``description``, ``due_date``, ``state``
    (``key`` refused), bump ``version`` and ``updated_at``; returns the stored
    milestone."""

    # --- sprints (SPRINT-3) ------------------------------------------------
    # Shared rules: ``app/storage/sprints.py`` (``SprintConflict`` carries a
    # stable string ``code``). ``ident`` is a key or a canonical public_id (key
    # first), as for milestones. ``actor_*`` come from the verified caller.
    # * ``create_sprint``: an ITERATION, state ``planned``, targeting an OPEN
    #   milestone of the project (``NotFound`` "Milestone not found." if
    #   absent; ``SprintConflict`` ``milestone_closed`` if closed), checked
    #   atomically with the insert. Duplicate key: ``Conflict``. The key
    #   ``backlog`` (any case) is reserved: ``InvalidInput``.
    # * ``ensure_backlog_sprint``: the project's single backlog sprint,
    #   created on first call; concurrent first calls all return the same one.
    # * ``update_sprint``: ``name``/``goal`` any time; dates while ``planned``
    #   or ``active`` (``sprint_not_open`` otherwise); ``milestone`` while
    #   ``planned`` (``sprint_not_planned``), to an open milestone as at
    #   create; the backlog only ``name``/``goal`` (``sprint_is_backlog``).
    # * ``start_sprint``: ``planned -> active``. At most ONE active-or-closing
    #   iteration per project, also under a race: the loser gets
    #   ``sprint_active_exists`` naming the active sprint. ``cancel_sprint``:
    #   ``planned -> cancelled`` (SPRINT-9: its unfinished tasks move like a
    #   close). Either on another state: ``sprint_not_planned``; on the
    #   backlog: ``sprint_is_backlog``.
    # * Every mutation bumps ``version``; a stale ``expected_version`` is
    #   ``VersionConflict``. Without it DynamoDB may 503 after its retries.
    # * ``update_milestone`` to ``closed`` is refused with
    #   ``milestone_has_open_sprints`` while a planned/active/closing sprint
    #   targets it, atomically with a concurrent sprint create or retarget.
    # * Project delete takes its sprints (Postgres CASCADE; DynamoDB sweep).
    # * Free text (milestone ``title``/``description``, sprint ``name``/``goal``)
    #   refuses NUL and lone surrogates with ``InvalidInput`` on both backends
    #   (``milestones.require_storable``): Postgres cannot store them (SPRINT-4).
    def create_sprint(self, slug: str, data: dict, *, actor_sub: str | None = None,
                      actor_label: str | None = None) -> SprintDTO: ...
    def ensure_backlog_sprint(self, slug: str, *, actor_sub: str | None = None,
                              actor_label: str | None = None) -> SprintDTO: ...
    def get_sprint(self, slug: str, ident: str) -> SprintDTO: ...  # NotFound
    def list_sprints(self, slug: str, *, state: str | None = None,
                     milestone: str | None = None) -> list[SprintDTO]: ...
    """``sprints.sort_rows`` order (backlog first, then start_date, key).
    ``state`` is one state or a comma-separated list (``"active,closing"``),
    validated by ``sprints.require_state_filter`` (``InvalidInput``).
    ``milestone`` filters to sprints targeting that milestone key."""
    def update_sprint(self, slug: str, ident: str, patch: dict,
                      expected_version: str | None = None) -> SprintDTO: ...
    def start_sprint(self, slug: str, ident: str,
                     expected_version: str | None = None) -> SprintDTO: ...
    # --- progress (SPRINT-10) -------------------------------------------------
    # Shared rules: ``app/storage/sprint_progress.py`` (H-S1 A, H-S2 A).
    # ``milestone_progress``: ``MilestoneProgressDTO`` over every sprint that
    # targets the milestone (404 ``Milestone not found.``). ``sprint_progress``:
    # ``SprintProgressDTO``, the sprint's own counts plus its milestone's
    # progress (``None`` for the backlog); 404 ``Sprint not found.``. Computed
    # on read, strongly consistent on both backends (never a GSI).
    def milestone_progress(self, slug: str, ident: str): ...
    def sprint_progress(self, slug: str, ident: str): ...

    # --- close / cancel with carry-over (SPRINT-9) ---------------------------
    # Shared rules (one decision path for both backends):
    # ``app/storage/sprint_close.py``. ``close_sprint``: ``active -> closing ->
    # closed``; ``cancel_sprint``: ``planned -> cancelled``; both then move every
    # NON-terminal task to ``carry_over_to`` (or the H-S10 default) in chunks,
    # each move guarded on the task still being in the sprint, bumping its
    # version, writing its history interval (``carried_over`` /
    # ``sprint_cancelled``) and change entry; an epic with a carried task joins
    # the target. Returns ``sprint_close.CloseResult``; ``complete=False`` means
    # the time budget ran out (or ``max_chunks``, for tests) and the same call
    # resumes. A failed chunk is rolled back alone: what was carried is kept.
    # DynamoDB deletes ``SPACTIVE`` in the transaction that sets ``closed``.
    # Postgres maps a deadlock / lock timeout to ``BackendUnavailable``.
    def close_sprint(self, slug: str, ident: str, carry_over_to=None,
                     expected_version: str | None = None, *,
                     max_chunks: int | None = None,
                     confirm_cross_milestone: bool = False): ...
    def cancel_sprint(self, slug: str, ident: str,
                      expected_version: str | None = None, *, carry_over_to=None,
                      max_chunks: int | None = None): ...

    # --- sprint membership of tasks (SPRINT-5) ------------------------------
    # Shared rules: ``app/storage/sprint_membership.py``. ``create_task`` and
    # ``update_task`` accept ``sprint`` (a sprint key or public_id, ``backlog``
    # or ``None``) and every ``TaskDTO`` carries ``sprint_key`` and
    # ``sprint_entered_at``.
    # * Error order on PATCH: unknown sprint 404 (``sprints.not_found``) BEFORE
    #   the 412 and ``lease_not_held`` checks; ``sprint_not_open``
    #   (``SprintConflict``) AFTER them. On create: after the epic/key/client
    #   checks. Sending the current sprint is a no-op, never refused.
    # * A move writes, all-or-nothing with the version-bumping task write and
    #   its change entry: the closed interval of the sprint left (``moved`` /
    #   ``removed``, ``entity_version`` = the version before the move) and, on
    #   DynamoDB, the old pointer Delete + new pointer Put + the join
    #   ConditionCheck. Postgres holds the target sprint FOR SHARE (taken BEFORE
    #   the task row) instead.
    # * ``delete_task`` closes the open interval as ``deleted`` and (DynamoDB)
    #   deletes the pointer, in the delete's transaction (L6).
    # * Lifecycle writes (claim, complete, release, status, renew) and imports
    #   never change a task's sprint.
    # --- sprint membership of epics (SPRINT-6) ------------------------------
    # An epic is in a SET of sprints (``EpicDTO.sprints``, sorted keys). It
    # changes only through these two idempotent calls (and ``create_epic``'s
    # optional ``sprints`` list), never through ``update_epic`` (epics have no
    # version, L1). Errors: epic 404, then a malformed ref ``InvalidInput``,
    # then sprint 404 (``sprints.not_found``); add of a non-member to a sprint
    # that is not open is ``SprintConflict`` ``sprint_not_open``. Already a
    # member (add) / not a member (remove) returns the epic unchanged, writing
    # nothing. A real change writes the epic's change entry and, on remove,
    # one closed ``sprint_memberships`` interval (``removed``, no version), in
    # one transaction.
    def add_epic_sprint(self, slug: str, key: str, sprint_ref: str) -> EpicDTO: ...
    def remove_epic_sprint(self, slug: str, key: str, sprint_ref: str) -> EpicDTO: ...

    def list_sprint_memberships(self, slug: str, entity_type: str,
                                entity_pubid: str) -> list[SprintMembershipDTO]: ...
    """The CLOSED intervals of one task/epic, ``sprint_membership.sort_history``
    order; ``[]`` for an unknown or malformed id. Strongly consistent on both."""

    # --- sprint filters (SPRINT-8) -------------------------------------------
    # ``list_tasks``/``list_tasks_page`` take ``flt["sprint"]``
    # (``sprint_membership.parse_filter``: key/public_id, ``none``, ``active``),
    # applied before paging; unknown sprint 404. DynamoDB reads the sprint's
    # SPITEM# pointers + BatchGetItem (strong) for a key or ``active``.
    # ``list_sprint_epics``: the epics in that sprint now, strongly consistent,
    # ``list_epics`` order.
    def list_sprint_epics(self, slug: str, ref: str) -> list[EpicDTO]: ...
    # SPRINT-12: whether epic ``key`` has open work, for the sprint policy
    # (``app/sprint_policy.py``): ``"open"`` (at least one non-terminal task),
    # ``"closed"`` (tasks, all terminal) or ``"empty"`` (no tasks). 404 for an
    # unknown epic. Strongly consistent on both backends. Postgres: one EXISTS
    # pair. DynamoDB (a0611675): one strong descending ``Limit 1`` query of the
    # epic's ``EPTASK#`` marker items (``epic_markers``), constant cost. While a
    # project's markers are not backfilled (no ``eptask_ready`` on META), the
    # SPRINT-12 subtree read, capped in pages and time (0c2f2109); over the cap
    # it raises ``epic_markers.EpicStateUnknown`` (a ``BackendUnavailable``).
    def epic_open_state(self, slug: str, key: str) -> str: ...
    # SPRINT-13 (shared rules: ``app/storage/sprint_backfill.py``).
    # ``sprint_enforce_state``: ``(stored sprint_policy, markers ready)`` from
    # one STRONG read (Postgres always ready; DynamoDB META's ``eptask_ready``).
    # ``task_sprint_state``: ``(status, sprint key, version)`` of a task by
    # public_id, strong and minimal, or None when it is gone. Both 404 for an
    # unknown project.
    # ``unscheduled_open``: the open tasks and epics with no open sprint
    # (``sprint_backfill.Unscheduled``, legacy non-uuid ids included; callers
    # ``split()`` them off); Postgres two statements, DynamoDB the non-terminal
    # GSI1 status partitions (eventually consistent) plus a strong ``EPIC#``
    # read and one marker query per epic in no open sprint.
    # ``update_project`` calls ``sprint_backfill.check_enforce_switch`` first
    # (409 ``epic_markers_not_ready`` / ``sprint_backfill_required``).
    def sprint_enforce_state(self, slug: str) -> tuple: ...
    def task_sprint_state(self, slug: str, pubid: str): ...
    # ``task_sprint_states``: the same for many tasks at once, ``{public_id:
    # (status, sprint key, version)}`` (absent = gone); Postgres one IN query,
    # DynamoDB a strong BatchGetItem per 100.
    def task_sprint_states(self, slug: str, pubids) -> dict: ...
    def unscheduled_open(self, slug: str): ...

    # --- sprint history reads (SPRINT-7) -------------------------------------
    # * ``sprint_history``: the closed intervals PLUS the open one(s) from the
    #   current membership (``sprint_membership.open_row``: ``left_at`` None),
    #   ``sort_history`` order. Strongly consistent on both backends. The caller
    #   resolves the entity first (404 / client scope); history outlives it.
    # * ``list_sprint_past_members``: closed intervals whose sprint is
    #   ``sprint_ident`` (404 if no such sprint), optionally one ``entity_type``
    #   and a ``left_at`` range, ``sort_past_members`` order. DynamoDB reads a
    #   GSI (eventually consistent; Postgres is immediate): a history view only.
    #   Both re-read the open state around the closed read and retry (bounded,
    #   then 503) if it moved, so a response never tears across a concurrent
    #   move. ``entity_key`` (the epic's key) lets DynamoDB GetItem the epic.
    #   ``list_sprint_past_members`` is paged in storage: ``ListPage`` of
    #   ``limit`` rows from ``offset`` in ``past_member_key`` order + a total.
    def sprint_history(self, slug: str, entity_type: str, entity_pubid: str, *,
                       entity_key: str | None = None) -> list[SprintMembershipDTO]: ...
    def list_sprint_past_members(self, slug: str, sprint_ident: str, *,
                                 entity_type: str | None = None, start=None, end=None,
                                 limit: int = 200, offset: int = 0) -> ListPage: ...

    # --- rates (BILLING-2) -------------------------------------------------
    # Insert-only, effective-dated billing rates (decisions H6, H7, H8;
    # ``BOARDS_DEEPDIVE.md`` §8.1). Shared rules: ``app/storage/rates.py``.
    # * A rate is set on a scope: ``client`` (``scope_id`` = the client's
    #   ``public_id``; no slug), or ``project``/``epic``/``task`` of project
    #   ``slug`` (``scope_id`` = that entity's ``public_id``; for ``project`` it
    #   must be the slug's project). ``rate_kind`` is ``tracked``, ``agent`` or
    #   ``status:<task status>``. ``amount_minor_per_hour`` is an integer
    #   0..``rates.MAX_AMOUNT_MINOR_PER_HOUR`` (never a float).
    # * ``currency`` must equal the scope's EFFECTIVE client's currency at
    #   write time (CLIENT-4: task ?? epic ?? project; a client rate: that
    #   client), else 422; a scope with no effective client is 422
    #   (``rates.RATE_NO_CLIENT``). This is write-time validation only, not an
    #   invariant: a later override or client currency change does not touch
    #   stored rates, so PRICING (BILLING-5) must re-check each rate's currency
    #   against the priced work's client and never sum across currencies.
    # * ``effective_from`` defaults to the write's own time (not retroactive,
    #   H6). An explicit earlier value is a back-dated correction and is
    #   recorded as such by the audit entry; nothing is ever updated or deleted.
    # * Every create writes exactly one ``audit_log`` entry (entity ``rate``,
    #   entity id = the new rate's ``public_id``, action ``create``, ``after``
    #   = ``rates.snapshot``) in the SAME transaction, following the "audit
    #   log (ACCESS-2)" rules below: project scope for project/epic/task
    #   rates, client scope for client rates. ``actor_sub`` must be the
    #   VERIFIED Cognito ``sub`` (``InvalidInput`` otherwise): open local mode
    #   and ``API_KEYS`` mode cannot set a rate.
    # * Errors: ``NotFound`` (project, epic, task or client missing or a
    #   malformed scope id; fixed messages, never the id); ``InvalidInput``
    #   for every field rule above; ``BackendUnavailable`` (503) when DynamoDB
    #   kept conflicting or the audit Put was refused (logged at ERROR).
    #   Without ``idempotency_key`` a re-sent create after a timeout inserts a
    #   second, identical rate (harmless to resolution, but a second audit
    #   entry). BILLING-3: with ``idempotency_key`` (and ``serialize``, which
    #   the route wraps in ``idempotency.withhold_money``, b25d80dc) the record
    #   is written in the SAME transaction as the rate, so a commit-then-timeout
    #   retry replays: on DynamoDB its Puts go BEFORE the audit Put, which stays
    #   the last action (the audit refusal is classified by
    #   ``len(actions) - 1``); on Postgres ``store_idempotent`` runs before
    #   ``_audit_add``. The record lives under ONE project: the rate's own
    #   (``slug``) for a project/epic/task rate, ``idempotency_slug`` (the
    #   route's URL project) for a client rate, whose META the DynamoDB write
    #   then pins as Postgres's FK does. Its endpoint is
    #   ``rates.create_idem_endpoint(actor_sub, scope_type, scope_id)``, so the
    #   key is scoped to the creator and the scope. The lookup runs right after
    #   field validation, BEFORE any scope or currency read, so a retry answers
    #   as the commit did. Losing the same-key race (``uq_idempotency`` /
    #   the record's ``attribute_not_exists``) rolls this write back and replays
    #   the winner: a replay, never a 503.
    # * Resolution (H7): for each scope in task -> epic -> project -> client
    #   order, the rate in force at ``at`` is the newest ``effective_from <=
    #   at``, ties broken by the newest ``(created_at, public_id)``; the first
    #   scope that has one wins, even with amount 0. ``None`` means no rate
    #   anywhere in the chain: 0 for ``status:<s>`` and ``agent`` (off by
    #   default, H7/H8); an unpriced ``tracked`` slice is 0 and flagged
    #   ``no_rate`` (BILLING-5, ``app/billing.py``). The caller passes the chain it wants priced (from a
    #   ``ReportTupleDTO``: task, epic, effective client). A ``client_id``
    #   that is not attached to the project is ``InvalidInput``
    #   (``rates.RATE_CLIENT_NOT_ATTACHED``), so this project's billing never
    #   reads another client's rates; nothing checks that the epic/task still
    #   exists (a deleted task's rate still prices its time). The first hit
    #   wins even when its currency is not the priced work's client's (a task
    #   whose client differs from the project's). Decided 2026-11-21
    #   (3a39d3a6): pricing SKIPS a rate in another currency and goes on up
    #   the chain. So pricing does not call this method: the reports route
    #   (BILLING-5) reads ``list_rates`` once per project and resolves in
    #   memory with ``billing.resolve``, which applies the skip. A tuple whose
    #   ``epic_key`` is ``None`` (no epic, or a key naming no epic) gets no
    #   epic rate.
    # * Rates of a deleted project go with it on both backends (Postgres
    #   CASCADE; DynamoDB ``RATE#`` in the partition sweep, before ``AUDIT#``).
    #   Their audit entries make the project's delete need a human with
    #   billing (c3cd9384). Rates are NOT in ``export_doc``/import (money must
    #   not go there, 4410e910). ``scripts/copy_backend.py`` copies them store
    #   to store (28988752), with their audit entries, never into a document.
    # * MONEY (H1, ACCESS-11): every read and write here is billing data.
    #   Serve it only behind ``require_project_billing`` on the project (a
    #   client-scope rate: billing on EVERY project the client is attached
    #   to), never to a bare ``spec-admins`` or an admin agent, and dump it
    #   only through ``schemas.RateOut`` (money-marked). Nothing here checks
    #   permissions.
    def create_rate(self, data: dict, *, actor_sub: str,
                    slug: str | None = None, idempotency_key: str | None = None,
                    idempotency_slug: str | None = None,
                    serialize=None) -> IdempotentOutcome: ...  # NotFound; InvalidInput; BackendUnavailable
    """Insert one rate (fields: ``scope_type``, ``scope_id``, ``rate_kind``,
    ``amount_minor_per_hour``, ``currency``, optional aware
    ``effective_from``) and its audit entry, atomically. ``slug`` is required
    for project/epic/task scopes and refused (``InvalidInput``) for a client
    scope. ``idempotency_slug`` is required with a key on a client scope and
    must be omitted or equal ``slug`` otherwise (``InvalidInput``,
    ``rates.RATE_IDEM_NEEDS_PROJECT``); its project missing is ``NotFound``.
    Returns ``IdempotentOutcome``: ``result`` is the stored rate, or
    ``replay_body``/``replay_status`` the recorded response of an earlier
    create with the same key."""

    def list_rates(self, *, project: str | None = None, client_id: str | None = None,
                   scope_type: str | None = None, scope_id: str | None = None,
                   rate_kind: str | None = None) -> list[RateDTO]: ...  # NotFound; InvalidInput
    """The rate history of one owner (``project`` slug XOR ``client_id``):
    every project/epic/task rate of the project, or every rate of the client,
    optionally narrowed to one ``scope_type``, one scope (``scope_id`` needs
    ``scope_type``) and one ``rate_kind``, in ``rates.sort_rows`` order.
    ``NotFound`` when the project or client does not exist. Unbounded (rates
    are rare): an HTTP route must page or cap it. Consistent reads."""

    def resolve_rate(self, slug: str, *, rate_kind: str, at: datetime,
                     task_id: str | None = None, epic_id: str | None = None,
                     client_id: str | None = None) -> RateDTO | None: ...  # NotFound (project); InvalidInput
    """The rate in force at aware ``at`` for ``rate_kind`` on the chain task
    -> epic -> project ``slug`` -> client (ids are public ids; omitted ones are
    skipped; ``client_id`` must be attached to the project, else
    ``InvalidInput``), by the resolution rule above, or ``None``. Postgres: one indexed
    ``ORDER BY ... DESC LIMIT 1`` per scope; DynamoDB: one ConsistentRead
    reverse ``SK BETWEEN`` range read per scope (``keys.rate_series_upto``),
    dropping items whose ``project_public_id`` does not match META."""

    # --- time entries and running timers (TIME; declared in TIME-2) -----
    # Implemented on both adapters in TIME-3, with the shared rules in
    # ``app/storage/timers.py``. The HTTP surface is TIME-4, the automatic
    # start/stop on status changes TIME-5, ``reap-timers`` TIME-6.
    # TIME-3 additions (task 7827c32d and the TIME-3 brief):
    # * Every method taking ``slug`` refuses a slug that does not match
    #   ``schemas.PROJECT_SLUG_RE`` with ``InvalidInput`` (422), on reads too,
    #   because ``copy_backend``/import can bring a legacy ``#`` slug back.
    # * ``principal_sub`` must be a canonical lowercase uuid (a Cognito sub),
    #   else ``InvalidInput``. ``start_timer`` takes an explicit ``actor_kind``
    #   (``timers.ACTOR_HUMAN``/``ACTOR_AGENT``) and refuses anything but human
    #   with ``NotPermitted`` (403): the storage layer never guesses.
    # * Start on a task in a TERMINAL status is ``Conflict``.
    # * Running on another task without ``switch`` is ``TimerRunning`` (409,
    #   ``code="timer_running"``), whose ``entry`` the HTTP layer may show only
    #   to a caller with billing on ``entry.project``.
    # * A manual start or stop by a person is not a status change.
    # * TIME-5 (H10): every status change touches timers IN ITS OWN
    #   TRANSACTION, on both backends (``timers.status_effect``): leaving
    #   ``in_progress``, or finishing the task from any status, runs the same
    #   stopper ``delete_task`` uses (any caller, agent included); moving INTO
    #   ``in_progress`` starts the mover's timer (``source="auto"``, always
    #   switching) only when ``timers.auto_starter`` names a verified human
    #   (the ``spec-humans`` marker in the verified token, 53e2f746) who is a
    #   MEMBER of the project (aa9c96e0: a non-member global admin, or any
    #   caller with isolation off, moves the task but starts nothing) -- agents,
    #   ``API_KEYS`` and open-mode callers never start one. Paths: PATCH,
    #   ``/status``, claim-next (not a reclaim), complete, release (a
    #   take-over with ``reset_to=in_progress`` is a human move, BOARDUI-6),
    #   supersede (the destination), delete. Import does not (follow-up). A
    #   timer never refuses a move: already timing the task or the runner cap
    #   reached starts nothing; a project with a non-conforming slug touches no
    #   timers. DynamoDB appends the timer actions AFTER every action the path
    #   classifies by index; a cancellation at a timer index re-reads and
    #   retries (never 412). Agent-visible responses are unchanged.
    # The schema and keys are ``models.TimeEntry`` and the TIME-2 block in
    # ``keys.py``. Rules the implementations owe, on BOTH backends (gates:
    # data-reviewer P1-1..4, reliability-reviewer F1-F9):
    # * ONE RUNNING TIMER PER PERSON ACROSS THE DEPLOYMENT (H9).
    #   - Postgres: the partial unique index ``uq_one_running_timer``. Only an
    #     IntegrityError NAMING that index means "already running" (re-read under
    #     a savepoint and answer as below); an FK violation on the task is
    #     NotFound; anything else propagates. Never a 500 for a lost race.
    #   - DynamoDB: start is ONE TransactWriteItems: put the sentinel
    #     ``PRINCIPAL#<sub>/TIMER`` with ``attribute_not_exists(PK)``; put the
    #     entry; ConditionCheck that the ``TASK#`` item exists (the FK's twin);
    #     ADD this runner to ``TRUN#<task>`` with ``ADD rv :1``, conditioned on
    #     ``rv = :read_rv`` when the ConsistentRead found the item, or on
    #     ``attribute_not_exists(rv)`` when it found none (never a disjunction
    #     with a made-up ``:read_rv``); put the idempotency item. EVERY write to
    #     ``TRUN#`` both conditions on ``rv`` AND does ``ADD rv :1``, so no
    #     reader's ``rv = :read_rv`` can miss it. A ``TRUN#`` whose
    #     ``project_public_id`` does not match META (stranded by a part-done
    #     project delete, then the slug and task id reused by an import) is
    #     stale: overwrite it conditioned on its ``rv``, never skip it, or the
    #     task could never be timed again.
    #     A switch writes the sentinel ONCE (a Put conditioned on
    #     ``entry_id = :old``): one transaction cannot touch an item twice.
    # * NO STATUS CHANGE MISSES A RUNNER. Anything that stops the timers on a task
    #   (a status change leaving ``in_progress``, delete_task, TIME-5) reads them
    #   AFTER taking its own guard on the task, and start serialises against it:
    #   - Postgres: start takes ``SELECT ... FOR NO KEY UPDATE`` on the task row
    #     and counts its running entries after the lock. That conflicts with
    #     ``FOR UPDATE``, with supersede's ``FOR NO KEY UPDATE`` and with another
    #     start (so the runner cap below is exact, as ``rv`` makes it on
    #     DynamoDB), but not with an FK's ``KEY SHARE``. The stopper reads running
    #     entries only after locking the task row. Keep the start transaction
    #     short: while it holds the lock, ``claim-next``'s ``SKIP LOCKED`` skips
    #     that task.
    #   - DynamoDB: the stopper reads ``TRUN#`` with ConsistentRead and includes
    #     it in its transaction conditioned on ``rv = :read_rv``, or, when it read
    #     the item as ABSENT, on ``attribute_not_exists(rv)``. ``TRUN#`` is never
    #     deleted while its task exists (rv must not restart: ABA): only
    #     delete_task's transaction deletes it, and ``delete_project`` deletes
    #     ``TRUN#`` items in or after the chunk that deletes their ``TASK#``,
    #     never before. A cancelled stopper or stop re-reads and retries a
    #     bounded number of times (like ``_RELATION_FLIP_ATTEMPTS``; exhausted:
    #     ``BackendUnavailable``) and never surfaces 412: the caller's If-Match
    #     was right.
    #   - At most ``TIMER_MAX_RUNNERS_PER_TASK`` people time one task; the next
    #     start on it is refused with ``Conflict`` on both backends, so a
    #     status-change transaction stays far below the 100-item limit (each
    #     runner adds about two items).
    # * STALE SENTINELS. A sentinel is trusted only while the entry it names
    #   exists, is still running, and carries the same ``project_public_id`` as
    #   the project's META (all ConsistentRead). Otherwise it is stale (a
    #   project deleted part-way, slug reuse, an old backup): start replaces it
    #   conditioned on ``entry_id = <the stale id>`` AND re-checks the staleness
    #   in the same transaction: ConditionCheck the entry ``attribute_not_exists
    #   (PK) OR attribute_exists(ended_at)``, or META ``attribute_not_exists(PK)
    #   OR public_id <> :pid``. The ``attribute_not_exists`` arm is required: a
    #   comparison against a missing item is false in DynamoDB, so without it a
    #   running entry stranded in a deleted project would block that person's
    #   starts forever (Postgres has already cascaded it away).
    #   ``get_running_timer`` applies the same rule and the same cap and returns
    #   ``None`` for a stale sentinel, as Postgres does after a project delete.
    # * PROJECT IDENTITY ON EVERY ITEM. ``TE#`` and ``TRUN#`` items (and the
    #   sentinel) carry ``project_public_id``; readers drop any whose value does
    #   not match META. ``delete_project`` has a documented window in which a
    #   child write lands after the sweep, and an entry stranded there must never
    #   show in the reports of a new project that reuses the slug.
    # * STOP is idempotent by entry id and can never stop the NEXT timer: close
    #   the entry with ``attribute_not_exists(ended_at)`` (Postgres: ``WHERE
    #   ended_at IS NULL``); read the sentinel and, only when it names this
    #   entry, delete it conditioned on ``entry_id = :e`` (absent, or naming
    #   another entry: leave it out; a sentinel can never come to name an old
    #   entry, and a moved-on one must never make a stop impossible); remove the runner from
    #   ``TRUN#`` conditioned on ``rv = :read_rv`` (with ``ADD rv :1``) when the
    #   read found it, and leave ``TRUN#`` out of the transaction when the read
    #   found none; an UpdateItem must never re-create the item. A cancel
    #   re-reads and retries, as above. A
    #   missing sentinel or ``TRUN#`` (a part-done project delete, an import)
    #   must never make a stop impossible. A repeated stop returns the same
    #   closed entry.
    # * DELETES. ``delete_task`` and ``delete_project`` stop every running timer
    #   on what they delete, sentinel included. On DynamoDB the sentinel is
    #   OUTSIDE the project partition, so ``delete_project``'s partition sweep
    #   alone strands it: on EVERY sweep it reads the running ``TE#`` items and
    #   deletes the sentinels they name (each conditioned on still naming that
    #   entry) right AFTER the ``TE#``/``TRUN#`` group goes, never before
    #   (TIME-3, reliability P1-1: deleting first let a person start a second
    #   timer while the old entry still ran, through every budget-limited 503,
    #   and left that entry unstoppable). A crash in between leaves a STALE
    #   sentinel, which the stale rule repairs on the next start.
    # * Server clock only. ``ended_at = max(now, started_at)``. A running entry
    #   older than ``TIMER_MAX_HOURS`` (default 12, H10) is closed at
    #   ``started_at + cap`` with ``source="cap"`` by the next start, by stop and
    #   by ``reap-timers``; reports apply the same cap on read.
    # * IDENTITY. ``principal_sub`` is keyword-only and is the verified Cognito
    #   ``sub`` (``current_identity()``). Whenever ANY auth is configured
    #   (Cognito or ``API_KEYS``) and there is no verified sub, timer and entry
    #   mutations are refused: do NOT copy the locks fallback to a body holder,
    #   which would let any API-key holder book time as anyone. A body principal
    #   is accepted only with auth completely off (local dev), and must pass
    #   ``keys.require_principal_sub``. Agents never start timers (H10): the
    #   caller of ``start_timer`` must be a human principal, decided by the
    #   HTTP/service layer from an explicit agent marker (an open point, see
    #   BOARDS_DEEPDIVE.md §7.4), never from the agent ``owner`` slug. The
    #   idempotency endpoint label is scoped by principal, as for locks.
    # * OWNERSHIP AND SCOPE. ``stop_timer`` refuses an entry whose
    #   ``principal_sub`` is not the caller's with ``NotFound`` (no existence
    #   oracle). Whose entries a caller may edit or delete (their own; others'
    #   only with billing on the project, TIME-4) is the HTTP layer's check,
    #   made against ``TimeEntryDTO.project``. Every by-id read and write is
    #   scoped to the project: Postgres filters on ``project_id`` (DynamoDB is
    #   scoped by its PK). A ``Conflict`` for a timer running in ANOTHER project
    #   must not reveal that entry to a caller without billing there.
    # * GSI READERS keep only items of ``type == "time_entry"`` whose
    #   ``project_public_id`` matches META. Slugs and owners may contain ``#``,
    #   so a GSI2 ``#TUSER#`` partition can equal another project's ``#OWN#``
    #   partition (security P2-1, reproduced); the key alone proves nothing.
    # * EDITS. ``update_time_entry`` never changes ``ended_at`` between NULL and
    #   not NULL (only start, stop, the cap and delete do; Postgres would refuse
    #   a reopen on the index, DynamoDB would silently allow a second running
    #   timer), and ``task_pubid`` and ``principal_sub`` are immutable: those
    #   attempts are ``Conflict``. An entry with ``invoiced_at`` set is LOCKED
    #   (Q2): update and delete raise ``Conflict``. A running entry cannot be
    #   invoiced. Deleting a RUNNING entry removes its sentinel and its ``TRUN#``
    #   runner in the same transaction, exactly as stop does.
    # * SPAN CAP (task 0a1b557d). ``create_time_entry``, and an
    #   ``update_time_entry`` that sets ``started_at`` or ``ended_at`` on a
    #   finished entry, refuse with ``InvalidInput`` (422) a span longer than
    #   ``timers.MAX_ENTRY_SPAN`` (7 days, the report lookback floor), via the
    #   shared ``check_manual_times`` / ``plan_update``. An edit that leaves an
    #   older, longer row's times unchanged (a note, or the same times re-sent)
    #   still passes. A stop or the cap ends a running entry within
    #   ``timers.timer_max()``, which is clamped to the same 7 days whatever
    #   ``TIMER_MAX_HOURS`` says, so no stored span outgrows the lookback.
    # * COPY AND IMPORT write a running entry together with its sentinel and
    #   ``TRUN#`` runner in ONE transaction (never the sentinel first, which a
    #   concurrent start would judge stale). A running entry for a principal who
    #   already has a running timer is refused with ``Conflict`` on both backends.
    # * Per-person time is money-adjacent (H1, ACCESS-11): ANOTHER person's
    #   entries need billing on the project. A person's OWN time does not (human
    #   decision 2026-11-16, TIME-4): the routes serve it behind
    #   ``helpers.guard_own_time_blueprint`` (verified human member) and show
    #   others' rows only after ``caller_has_project_billing``. Every serializer
    #   field named like money or duration must be stripped for callers without
    #   billing and allow-listed in ``tests/test_money_isolation.py``.
    def start_timer(self, slug: str, task_pubid: str, *, principal_sub: str,
                    actor_kind: str, principal_label: str | None = None,
                    source: str = "manual", switch: bool = False,
                    idempotency_key: str | None = None,
                    serialize=None,
                    require_member: bool = False) -> IdempotentOutcome: ...  # NotFound; TimerRunning; Conflict; NotPermitted; InvalidInput
    """Start ``principal_sub``'s timer on the task. ``result`` is the running
    TimeEntryDTO with ``is_new`` True for a fresh start (201) and False when it
    was already running on THIS task (the existing entry, nothing written;
    200). Running on another task: ``Conflict`` carrying the running entry,
    unless ``switch`` (automatic starts always switch), which stops it and starts
    this one atomically. ``require_member`` (cfd836f3; the start route passes
    it): the start commits only while ``principal_sub`` holds a membership of
    ``slug``, checked atomically with the write, else ``NotFound`` (the
    project 404), so no start lands after a ``remove_member`` that missed it."""

    def stop_timer(self, slug: str, entry_id: str, *,
                   principal_sub: str,
                   cap_only: bool = False) -> TimeEntryDTO: ...  # NotFound; idempotent
    """Close the entry (``timers.close_at``) and return it. ``cap_only``
    (TIME-6, ``flask reap-timers``): close it ONLY if, on the entry as locked
    (Postgres ``FOR UPDATE``) or strongly read and version-conditioned
    (DynamoDB), it has run past ``TIMER_MAX_HOURS``; otherwise return it
    unchanged, still running. The reaper decides from an eventually consistent
    list, so this re-check is what stops it closing a live timer whose
    ``started_at`` a PATCH moved forward after that list."""
    def get_running_timer(self, principal_sub: str) -> TimeEntryDTO | None: ...
    """The principal's one running entry anywhere in the deployment, read
    exactly (Postgres: the partial index; DynamoDB: ConsistentRead of the
    sentinel, then of the entry and META), or ``None``, including for a stale
    sentinel. A running entry past the cap is reported as capped."""

    def get_time_entry(self, slug: str, entry_id: str) -> TimeEntryDTO: ...  # NotFound
    def list_time_entries(self, slug: str, *, start: datetime, end: datetime,
                          principal_sub: str | None = None) -> list[TimeEntryDTO]: ...  # NotFound (project)
    """Entries in project ``slug`` that STARTED in ``[start, end]``, optionally
    one person's, ordered by ``(started_at, public_id)`` (the GSI sort order,
    which Postgres must reproduce explicitly). DynamoDB: GSI2 ``#TUSER#`` with a
    principal, GSI4 ``#FEED#TE`` without; ``keys.time_entry_gsi_range``."""

    def list_task_time_entries(self, slug: str,
                               task_pubid: str) -> list[TimeEntryDTO]: ...  # NotFound (project)
    """A task's entries ordered by ``(started_at, public_id)``, keyed on the
    stable pubid so they outlive the task. DynamoDB: GSI1 ``#TTASK#``."""

    def create_time_entry(self, slug: str, task_pubid: str, data: dict, *,
                          principal_sub: str,
                          principal_label: str | None = None) -> TimeEntryDTO: ...  # NotFound
    """A FINISHED entry entered by hand (``source="edit"``); never a running one,
    which only ``start_timer`` creates."""

    def update_time_entry(self, slug: str, entry_id: str, patch: dict, *,
                          expected_version: int) -> TimeEntryDTO: ...  # NotFound; VersionConflict; Conflict (locked)
    def delete_time_entry(self, slug: str, entry_id: str, *,
                          expected_version: int) -> None: ...  # NotFound; VersionConflict; Conflict (locked)

    # --- change-log (UI-DELTA) -----------------------------------------
    # Every UI-relevant mutation writes a change entry in the SAME transaction /
    # TransactWriteItems as the entity write (no lost-write gap). ``changes_head``
    # is the cheap cursor read; ``list_changes`` is the ascending delta query
    # (its HTTP endpoint lands in UI-DELTA-5).
    def changes_head(self, slug: str) -> int: ...                             # NotFound
    def list_changes(self, slug: str, since: int, limit: int) -> list[ChangeDTO]: ...  # NotFound
    # Batched fan-out head poll (UI-DELTA-10): the head map for MANY projects in one
    # call, so a multi-project dashboard replaces N per-project ``changes_head`` polls
    # with a single request. Returns ``{slug: {"cursor", "min_retained_seq"}}`` for
    # each EXISTING slug in ``slugs`` (unknown slugs are omitted, never errored — the
    # caller has already isolation-scoped the input to visible projects). Each value
    # is identical to what ``changes_head`` + the ``min_retained_seq`` watermark yield
    # for that project alone.
    def changes_heads_for(self, slugs: list[str]) -> dict[str, dict]: ...

    # --- chains ---------------------------------------------------------
    def create_chain_run(self, slug: str, ident: str, started_by: str | None) -> ChainRunDTO: ...
    def list_chain_runs(self, slug: str, task_ident: str | None = None, *,
                        limit: int = 200, offset: int = 0) -> list[ChainRunDTO]: ...
    def get_chain_run(self, slug: str, run_pubid: str) -> ChainRunDTO: ...
    def update_chain_run(self, slug: str, run_pubid: str, status: str | None) -> ChainRunDTO: ...
    def upsert_chain_step(self, slug: str, run_pubid: str, step_name: str,
                          data: dict) -> ChainStepDTO: ...

    # --- jira integration config (SLS-J3) ------------------------------
    # A per-project singleton. The stored token is ALWAYS ciphertext
    # (``api_token_encrypted``); the plaintext never crosses this port — the
    # blueprint encrypts before calling and decrypts (only for outbound Jira
    # calls) after reading. Create-once (Conflict) / update-existing (NotFound)
    # semantics are identical on both backends.
    def get_jira_config(self, slug: str) -> JiraConfigDTO | None: ...          # NotFound (project); None if unset
    def create_jira_config(self, slug: str, data: dict) -> JiraConfigDTO: ...  # NotFound (project); Conflict if one exists
    def update_jira_config(self, slug: str, data: dict) -> JiraConfigDTO: ...  # NotFound (project or config)
    def set_jira_transitions(self, slug: str, transitions: dict) -> None: ...  # NotFound (project or config)
    # Best-effort write-back of a Jira sync result (SLS-J4). Updates ONLY the two
    # task attributes ``jira_issue_key`` (set when ``issue_key`` is given) and
    # ``jira_sync_error`` (set to ``error``, i.e. cleared to None on success).
    # D2 (hard rule): it MUST NOT bump ``task.version`` and MUST NOT write a
    # change-log entry — this is best-effort background metadata that must not
    # perturb optimistic-locking (If-Match) or the UI delta feed. On error it MAY
    # emit the existing ``jira_sync_error`` audit event (the /events path — events
    # are NOT the change-log delta feed). Identical behaviour on both backends.
    def record_jira_sync(self, slug: str, task_ident: str, *,
                         issue_key: str | None = None,
                         error: str | None = None) -> None: ...                # NotFound (project or task)

    # --- agent runs (TELEM-2) -------------------------------------------
    # Contract "agent-run v1" (DECISIONS.md, TELEM-1); shared rules in
    # ``storage/agent_runs.py``. A run is ONE record per (project, run_id),
    # replaced by every applied post (cumulative SET, never ADD). The write is a
    # conditional upsert, never read-then-write: Postgres one ``INSERT ... ON
    # CONFLICT DO UPDATE ... WHERE``, DynamoDB a create ``TransactWriteItems``
    # (run + ``RUNIDX#`` pointer) then a replaceable-fields-only ``UpdateItem``.
    # A post applies only when the caller owns the run, its seq is higher, and
    # the run is open or reaped; otherwise ``agent_runs.classify`` decides
    # (404 NotFound / 200 applied:false / 409 RunFrozen). ``task_missing`` and
    # ``parent_missing`` are computed at create, inside the project only.
    # ``agent_run_scope`` resolves the project ONCE per request (a batch shares
    # it); its value is opaque and only valid for the same adapter.
    def agent_run_scope(self, slug: str): ...                                   # NotFound (project)
    def upsert_agent_run(self, scope, record: dict, *, agent_sub: str,
                         now: datetime): ...                                    # -> agent_runs.WriteResult; NotFound, RunFrozen, BackendUnavailable
    # The stored run as a plain dict (``agent_runs.READ_FIELDS``: JSON fields
    # parsed, timestamps aware UTC), or None. For CCPLUGIN-12 reads and tests.
    def get_agent_run(self, slug: str, run_id: str) -> dict | None: ...        # NotFound (project)

    # --- agent-run reads (CCPLUGIN-12/13) -------------------------------
    # The project's runs NEWEST FIRST -- ``(started_at DESC, run_id DESC)``,
    # identical on both backends -- with ``start <= started_at < end`` (either
    # bound optional) and, with ``task_id``, that task's runs only. One indexed
    # range read per chunk, never a Scan: Postgres ``ix_agent_runs_started`` /
    # ``ix_agent_runs_task`` keyset pages; DynamoDB the ``RUNIDX#`` pointers on
    # GSI4 (date) / GSI1 (task) then a ConsistentRead BatchGetItem of the RUN#
    # items, pointers and runs of another incarnation of the slug dropped.
    # Yields lists of at most ``chunk`` (1-1000) ``get_agent_run``-shaped dicts (lazily:
    # stop iterating and nothing more is read). The project is resolved before
    # the first yield (NotFound raised by the call). ``omit`` names fields left
    # out of the read (None in the dicts; ``agent_runs.LIST_OMIT`` /
    # ``SUMMARY_OMIT``; ``run_id`` and ``started_at`` are always read). ``max_rows``: at most that many INDEX ENTRIES are read
    # (DynamoDB pointers, including any of another incarnation of the slug that
    # are then dropped; Postgres rows); the runs within it are yielded first,
    # and a further pull when more entries exist raises
    # ``agent_runs.too_many_runs`` (422), never a silent partial read.
    # ``agent_runs.check_deadline`` runs before every storage call (503
    # ``deadline`` past the request's read budget). ``skip``: pass over that
    # many of the project's entries without reading their runs (they count
    # toward ``max_rows``). ``precount``: count the entries (at most
    # ``max_rows + 1``, index only) and refuse before any run is read. GSI
    # reads are eventually consistent: a run posted a moment ago may not be
    # listed yet. Parity caveat: a DynamoDB pointer whose run is missing (only
    # after a crashed delete) counts toward ``skip``/``max_rows`` and yields
    # nothing; Postgres has no such entry.
    def iter_agent_runs(self, slug: str, *, task_id: str | None = None,
                        start: datetime | None = None, end: datetime | None = None,
                        chunk: int = 100, omit=(), max_rows: int | None = None,
                        skip: int = 0, precount: bool = False): ...           # NotFound (project)
    # ``{task_id: epic key or None}`` for each id given that names a LIVE task
    # of the project (its epic NOW); ids of missing or deleted tasks are absent.
    # ``check_project=False`` skips the project read (a caller that already
    # resolved it this request): an unknown slug then maps nothing.
    def agent_run_task_epics(self, slug: str, task_ids, *,
                             check_project: bool = True) -> dict: ...         # NotFound (project)

    # --- agent-run reaper (TELEM-3) -------------------------------------
    # Close the project's OPEN runs whose server-owned ``last_received_at`` is
    # before ``cutoff``: status ``aborted``, ``source=reaped``, ``ended_at`` =
    # ``agent_runs.reap_end``. Each close is conditional (still open, same seq)
    # so a racing post wins; at most ``limit`` closes. DynamoDB also reconciles
    # stale ``RUNOPEN`` markers (defense in depth). Returns the closes made.
    # Candidates are taken in (last_received_at, run_id) order on both backends.
    # ``limit`` bounds CLOSES only: DynamoDB still reads every open marker and
    # its reconciliation writes are not counted. A throttled or otherwise
    # failed write raises BackendUnavailable (never a silent skip).
    def reap_agent_runs(self, slug: str, *, cutoff: datetime, limit: int = 500) -> int: ...  # NotFound

    # --- model prices (TELEM-3) -----------------------------------------
    # GLOBAL, insert-only, effective-dated (``storage/model_prices.py``).
    # ``data`` is validated by ``model_prices.validate_new``; ``created_by`` names
    # the operator (the CLI's --by). ``model_price_at`` is the row in force for
    # one price class at ``at`` (``model_prices.newest``), by an indexed read.
    def create_model_price(self, data: dict, *, created_by: str): ...           # -> ModelPriceDTO; InvalidInput
    def list_model_prices(self, *, price_class: str | None = None) -> list: ...   # -> [ModelPriceDTO], sort_key order
    def model_price_at(self, price_class: str, at: datetime): ...               # -> ModelPriceDTO | None
    def create_model_prices(self, rows: list, *, actor_sub: str, slug: str,
                            idempotency_key: str | None = None,
                            serialize=None) -> IdempotentOutcome: ...  # NotFound; InvalidInput; BackendUnavailable
    """The audited batch create behind ``POST /projects/{slug}/model-prices``
    (task 7e71f6fa). ALL-OR-NOTHING: every row is validated first
    (``model_prices.validate_batch``: 1..``MAX_BATCH`` rows, each through
    ``validate_new``), then every row, one ``audit_log`` entry per row (entity
    ``model_price``, entity id = the row's ``public_id``, action ``create``,
    ``after`` = ``model_prices.snapshot``, project scope = ``slug``) and, with a
    key, the idempotency record commit in ONE transaction (Postgres) / ONE
    ``TransactWriteItems`` (DynamoDB: META ConditionCheck pinning ``public_id``,
    the row Puts, the idempotency Puts, then the audit Puts LAST: 2n+2, at most
    2n+11 = 61 actions). Two rows with one ``(price_class, effective_from)`` in
    one batch are ``InvalidInput``. ``created_by`` on each row is ``actor_sub``, which must be the
    VERIFIED Cognito sub (``audit.require_actor``; open local mode and API_KEYS
    mode cannot write here). The prices stay GLOBAL: ``slug`` only scopes the
    audit entries and the Idempotency-Key record (endpoint
    ``model_prices.create_idem_endpoint(actor_sub)``), looked up after
    validation and before any write, so a retry after a lost response replays.
    The record is stored through ``serialize`` (the route passes
    ``idempotency.withhold_money``, b25d80dc: no amount or currency in a stored
    body). Losing the same-key race replays the winner. ``NotFound`` when the
    project is missing (or deleted mid-write). ``result`` is the list of new
    ``ModelPriceDTO`` in input order. Nothing here checks permissions."""

    # --- ports (SPEC.md round-trip) ------------------------------------
    def import_spec(self, slug: str, parsed) -> dict: ...
    def render_spec_text(self, slug: str) -> str: ...

    # --- ports (PORT-8: full-fidelity JSON migration transport) --------
    # Lossless: carries EVERY task (keyed AND keyless); import is idempotent on
    # each task's stable ``public_id`` (not its key), so keyless tasks round-trip.
    def export_doc(self, slug: str) -> dict: ...
    def import_doc(self, slug: str, doc: dict, *, allowed_settings=None,
                   client_change_allowed: bool = True,
                   project_fields_allowed: bool = True) -> dict: ...
    # SPRINT-15: ``allowed_settings`` (sprint_port.prepare) = the project
    # settings the caller may change; a larger change set is Conflict (409).
    # CLIENT-6: export carries ``client_id`` (the OVERRIDE, a public id, never
    # the effective client) on the project, every epic and every task, plus the
    # attached ``clients`` (informational). Import, both backends identically:
    # * absent ``client_id`` leaves the stored override alone; null clears it;
    #   an id must name a client attached to THIS project (resolved through the
    #   attachment, the detach protocol's checks in the same write), else the
    #   row goes to ``failed`` with ``CL.CLIENT_NOT_FOUND``: a task is skipped,
    #   an epic or the project header keeps its stored override, the rest of it
    #   applies. Import never creates or attaches a client.
    # * the project header (name, description, default_branch, client_id) is
    #   applied per ``CL.project_import_plan`` (L9): only changed fields, only
    #   with ``project_fields_allowed`` (admin), the client also needing
    #   ``client_change_allowed`` (billing); otherwise a ``project`` failed row.
    # * ``client_change_allowed=False``: no override is ever written; a row whose
    #   override would change is a ``failed`` row with the billing message,
    #   judged for a task on the locked (Postgres) / version-pinned (DynamoDB)
    #   read its write uses. The route refuses (403) a document naming any
    #   client before calling this, so in practice this decides null-clears.
    # * the unchanged-row checks compare ``client_id`` when the key is present.
    # * the ORDER of ``failed`` rows is unspecified (the set is the contract).
    # * Postgres applies the header AFTER the tasks (task locks, then the
    #   project row and the change-seq counter: the task writers' order), all in
    #   one transaction, re-run once on a composite-FK trip (``_ImportFkTrip``).
    #   DynamoDB is not all-or-nothing: the header is its own update_project
    #   transaction, and a new epic's override is a second write after the epic
    #   (a crash in between leaves it unset; re-sending the document heals it).

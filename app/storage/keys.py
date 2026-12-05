"""DynamoDB single-table key encoders (SLS-3).

Pure functions that build the ``PK``/``SK`` and GSI key strings for every item
type in the single-table design. The layout is the source-of-truth from
``STORAGE_ABSTRACTION_DEEPDIVE.md`` §3.1 (item shapes) and §3.2 (the 5 GSIs) and
mirrors ``infra/terraform/dynamodb.tf``.

Conventions
-----------
* Every item for a project lives under partition ``P#<slug>``.
  ``delete_project`` removes that partition and nothing else, so ANY item stored
  outside it that names a project (its slug or public_id) must either be removed
  by ``delete_project`` too or be harmless to a later project on the same slug
  (a42fe447). Today's such items, and how each is handled:

  - the running-timer sentinel ``PRINCIPAL#<sub>/TIMER`` (names a time entry):
    ``delete_project`` drops it right after the batch that deleted its entry
    (TIME-3). One left by a crash in between is stale, and the person's next
    start replaces it (``_sentinel_state``), so it never blocks a timer;
  - the folder layout ``PRINCIPAL#<sub>/PROJECT_FOLDERS`` (stores SLUGS): kept;
    readers filter it to the slugs the caller can see now
    (``app/blueprints/me.py:_filtered``), so it never reveals a project and a
    deleted one drops out. A slug re-created before the owner's next save,
    and visible to them, does reappear in the old folder: a layout quirk, not
    an access path (82d52534, open);
  - a client's ``attached_slugs`` set on ``CLIENT#<id>/META``: never shrunk by
    design (the currency fence, 8f18886d); readers confirm each slug by
    consistent reads of META and ``PCLIENT#<id>`` with matching
    ``project_public_id``, both in the project partition, which go with it;
  - agent-enrollment tokens (their own table, not this one) are not revoked by
    a delete, but each is bound to the project's ``public_id`` at mint (legacy
    rows by ``created_at``, failing closed), and preview and redeem refuse once
    the slug names another project, so a re-created slug cannot be joined
    (e11815c0).

  A new item kind outside ``P#<slug>`` that names a project needs an entry here
  and either a step in ``delete_project`` or the reason it is harmless.
* A task's children (notes/commits/relations) share the ``TASK#<pubid>`` SK
  prefix so one ``Query begins_with`` returns the task + its children.
* ``<ts>`` is an ISO-8601 UTC timestamp (lexicographically sortable).
* Numeric sort keys (priority/position/reservation value) are zero-padded so a
  string range key sorts identically to the numeric value.

No user input is ever interpolated into a DynamoDB *expression*; these strings
only ever become item key *values* (bound via ExpressionAttributeValues or the
resource layer), so there is no injection surface — the analogue of the
parameterised SQL rule.
"""
from __future__ import annotations

import hashlib
import uuid
from datetime import datetime, timezone

# --- GSI attribute names (must match dynamodb.tf) ------------------------- #
GSI1 = "GSI1"   # claim / status
GSI2 = "GSI2"   # owner (sparse)
GSI3 = "GSI3"   # task-key (sparse)
GSI4 = "GSI4"   # feed: events / notes
GSI5 = "GSI5"   # all-projects
GSI6 = "GSI6"   # project membership: list a principal's projects (ISO-1)
GSI7 = "GSI7"   # change-log: per-project ascending seq feed (UI-DELTA)

# Feed "kind" discriminators for GSI4.
FEED_EVENT = "EVT"
FEED_TASK_NOTE = "TN"
FEED_EPIC_NOTE = "EN"
#: TIME-2: the project's time entries by start time (a date-range report read).
#: Its own GSI4 partition, so no event or note feed read can return an entry.
FEED_TIME_ENTRY = "TE"
#: TELEM-2: the project's agent runs by start time. Carried by the ``RUNIDX#``
#: pointer item only, never by the run item (DECISIONS.md, TELEM-1).
FEED_RUN = "RUN"

_ALL_PROJECTS = "PROJECTS"
_ALL_CLIENTS = "CLIENTS"

# Priority -> rank (lower sorts first); no-priority sorts last, matching the
# Postgres ``_priority_sql_order`` (P0..P3 then NULL).
PRIORITY_RANK = {"P0": 0, "P1": 1, "P2": 2, "P3": 3}
NO_PRIORITY_RANK = 9


# --- partition key -------------------------------------------------------- #
def pk(slug: str) -> str:
    return f"P#{slug}"


def principal_pk(sub: str) -> str:
    """Partition for PER-PRINCIPAL (per-user) items, e.g. the project-folder
    layout. Deliberately NOT under ``P#<slug>``: the data belongs to a user, not a
    project, so no project-partition Query (begins_with on a project's SK space)
    can ever return it. Distinct from ``GSI6PK = MEMBER#<sub>`` (a GSI attribute,
    not a base-table PK)."""
    return f"PRINCIPAL#{sub}"


def project_folders_sk() -> str:
    """The single per-principal project-folder layout item (one per user)."""
    return "PROJECT_FOLDERS"


# --- sort keys ------------------------------------------------------------ #
def project_sk() -> str:
    return "META"


def agent_sk(slug: str) -> str:
    return f"AGENT#{slug}"


def epic_sk(key: str) -> str:
    return f"EPIC#{key}"


def member_sk(sub: str) -> str:
    return f"MEMBER#{sub}"


def member_prefix() -> str:
    """begins_with prefix returning a project's membership item collection."""
    return "MEMBER#"


def epic_note_sk(key: str, ts: str, uid: str) -> str:
    return f"EPIC#{key}#NOTE#{ts}#{uid}"


_HEX = frozenset("0123456789abcdefABCDEF")


def canonical_uuid(value) -> str | None:
    """The canonical lowercase hyphenated form of ``value`` under PostgreSQL's
    ``uuid_in`` grammar (utils/adt/uuid.c ``string_to_uuid``), or ``None`` when
    Postgres would reject it. Not ``uuid.UUID``: Python accepts a superset
    (``urn:uuid:``, a hyphen at any position) that Postgres refuses, so the two
    backends would disagree on what names a task. Grammar: optional ``{``; 16
    hex pairs, each odd-indexed pair (except the last) optionally followed by one
    ``-``; a closing ``}`` iff opened; then end of string. ASCII hex only."""
    if not isinstance(value, str):
        return None
    i, n = 0, len(value)
    braces = n > 0 and value[0] == "{"
    if braces:
        i = 1
    digits = []
    for byte in range(16):
        if i + 2 > n or value[i] not in _HEX or value[i + 1] not in _HEX:
            return None
        digits.append(value[i:i + 2])
        i += 2
        if byte % 2 == 1 and byte < 15 and i < n and value[i] == "-":
            i += 1
    if braces:
        if i >= n or value[i] != "}":
            return None
        i += 1
    if i != n:
        return None
    h = "".join(digits).lower()
    return f"{h[:8]}-{h[8:12]}-{h[12:16]}-{h[16:20]}-{h[20:]}"


def task_sk(pubid: str) -> str:
    return f"TASK#{pubid}"


def task_gone_sk(pubid: str) -> str:
    """What a DELETED task was attributed to (task faffc225):
    ``PK=P#<slug>, SK=TGONE#<pubid>``. Deliberately NOT under ``TASK#<pubid>``,
    so the delete's own child sweep (``task_prefix``) never removes it and no
    ``TASK#`` reader (the detach reference check included) ever sees it."""
    return f"TGONE#{_require_uuid(pubid)}"


def task_gone_prefix() -> str:
    """begins_with prefix returning a project's deleted-task records."""
    return "TGONE#"


def approval_sk(task_pubid: str, client_id: str, created_at: datetime,
                public_id: str) -> str:
    """A client approval (PORTAL-2): ``PK=P#<slug>,
    SK=APPROVAL#<task_pubid>#<client_id>#<fixed-width UTC created_at>#<public_id>``.
    Outside ``TASK#<pubid>``, so a task delete's child sweep keeps it (the same
    as Postgres, where the row has no FK to the task). The fixed-width timestamp
    makes the SK order the creation order."""
    return (f"APPROVAL#{_require_uuid(task_pubid)}#{_require_uuid(client_id)}"
            f"#{interval_ts(created_at)}#{_require_uuid(public_id)}")


def approval_prefix(task_pubid: str, client_id: str) -> str:
    """begins_with prefix returning ONE client's approvals of ONE task."""
    return f"APPROVAL#{_require_uuid(task_pubid)}#{_require_uuid(client_id)}#"


def task_prefix(pubid: str) -> str:
    """begins_with prefix that returns the task item + all its children."""
    return f"TASK#{pubid}"


def task_note_sk(pubid: str, ts: str, uid: str) -> str:
    return f"TASK#{pubid}#NOTE#{ts}#{uid}"


def commit_sk(pubid: str, sha: str) -> str:
    return f"TASK#{pubid}#COMMIT#{sha}"


def relation_sk(pubid: str, kind: str, dst_pubid: str) -> str:
    return f"TASK#{pubid}#REL#{kind}#{dst_pubid}"


def relation_in_sk(dst_pubid: str, kind: str, src_pubid: str) -> str:
    """Mirror SK for the INCOMING edge (D1, SLS-J2).

    The forward edge lives under the source's ``TASK#<src>#REL#<kind>#<dst>``;
    this mirror item lives under the destination's ``TASK#<dst>#RELIN#<kind>#<src>``
    so an incoming-edge query is a ``begins_with(TASK#<dst>#RELIN#)`` range read on
    the same partition — no new GSI. Written in the same TransactWriteItems as the
    forward edge, so the pair is all-or-nothing."""
    return f"TASK#{dst_pubid}#RELIN#{kind}#{src_pubid}"


def relation_out_prefix(pubid: str) -> str:
    """begins_with prefix returning a task's OUTGOING relation edges."""
    return f"TASK#{pubid}#REL#"


def relation_in_prefix(pubid: str) -> str:
    """begins_with prefix returning a task's INCOMING relation mirror edges."""
    return f"TASK#{pubid}#RELIN#"


def jira_config_sk() -> str:
    """Singleton SK for a project's Jira integration config (SLS-J3).

    Exactly one config item per project lives under ``P#<slug>`` at this fixed
    SK, mirroring the Postgres ``UNIQUE(project_id)`` on ``jira_project_config``.
    A conditional put on ``attribute_not_exists(PK)`` enforces create-once
    (Conflict), matching the Postgres uniqueness backstop."""
    return "JIRACFG"


def counter_sk(namespace: str) -> str:
    return f"COUNTER#{namespace}"


def reservation_sk(namespace: str, value: int) -> str:
    return f"RES#{namespace}#{value:020d}"


def reservation_prefix(namespace: str | None = None) -> str:
    return "RES#" if namespace is None else f"RES#{namespace}#"


# Advisory resource lease (LOCK-3). ONE item per (project, resource) at a fixed
# SK, mutated in place by conditional writes — the exact twin of the Postgres
# ``resource_locks`` row keyed (project_id, resource). ``resource`` is
# caller-controlled text and lands here as a key *value* only; it is bound via
# ExpressionAttributeValues / the resource layer and is NEVER interpolated into a
# condition or update expression (see the module docstring). No GSI is needed:
# a project's leases are a low-cardinality ``begins_with(SK, 'LOCK#')`` range read
# on the base partition.
def lock_sk(resource: str) -> str:
    return f"LOCK#{resource}"


def lock_prefix() -> str:
    """begins_with prefix returning a project's resource-lease item collection."""
    return "LOCK#"


# Milestones (SPRINT-2; SPRINTS_DEEPDIVE.md §4.1/§4.5). One item per milestone
# under the project partition: ``PK=P#<slug>, SK=MILESTONE#<key>``, no GSI
# attribute. The key is validated by ``milestones.KEY_RE`` (no ``#``, L5) before
# it is ever interpolated here, so it can never forge a second SK segment. A
# project's milestones are one ``begins_with(SK, 'MILESTONE#')`` read. Items
# carry ``project_public_id``; readers drop one that does not match META (a
# leftover of an interrupted ``delete_project``), as the rate and audit readers
# do. ``MILESTONE#`` shares no prefix with any other SK family under ``P#<slug>``
# (``MEMBER#`` differs at the second character).
def milestone_sk(key: str) -> str:
    from .milestones import require_key
    return f"MILESTONE#{require_key(key)}"


def milestone_prefix() -> str:
    """begins_with prefix returning a project's milestone items."""
    return "MILESTONE#"


# Sprints (SPRINT-3; SPRINTS_DEEPDIVE.md §4.2/§4.5). ``PK=P#<slug>,
# SK=SPRINT#<key>`` (key validated by ``milestones.KEY_RE``, so no ``#``), no
# GSI attribute, carrying ``project_public_id`` like milestones. The project's
# single active-or-closing iteration is pinned by ONE guard item at the fixed
# ``SK=SPACTIVE`` (``sprint_key`` = the holder), Put with
# ``attribute_not_exists`` in the same TransactWriteItems as ``planned ->
# active`` and deleted when the sprint closes (SPRINT-9). ``SPRINT#`` and
# ``SPACTIVE`` share no prefix with each other (``SPR`` vs ``SPA``) or with any
# other SK family under ``P#<slug>`` (``STINT#`` differs at the second char).
def sprint_sk(key: str) -> str:
    from .milestones import require_key
    return f"SPRINT#{require_key(key)}"


def sprint_prefix() -> str:
    """begins_with prefix returning a project's sprint items."""
    return "SPRINT#"


def sprint_active_sk() -> str:
    """The project's active-sprint guard item (H-S4)."""
    return "SPACTIVE"


# Sprint membership (SPRINT-5; SPRINTS_DEEPDIVE.md §4.4/§4.5, L6, L8). Both live
# in the BASE table under ``P#<slug>``, outside the ``TASK#`` collection (so a
# task delete must remove the pointer explicitly, L6), and are read with
# ConsistentRead (L8: a GSI would make DynamoDB counts stale where Postgres's
# are fresh).
#
# * Pointer (current membership): ``SPITEM#<sprint_key>#<T|E>#<pubid>``, keys
#   and ``joined_at`` only. "Items in sprint S" is ``begins_with
#   sprint_item_prefix(S)`` -- the TRAILING ``#`` is load-bearing, so sprint
#   ``S1`` never matches ``S10``'s pointers.
# * History (closed intervals, append-only, Put with attribute_not_exists only):
#   ``SPHIST#<T|E>#<pubid>#<interval_ts(joined_at)>#<uid>``; an entity's history
#   is ``begins_with sprint_hist_prefix(...)`` (trailing ``#`` again). A sprint's
#   past members are GSI1 ``P#<slug>#SPHIST#<sprint_key>`` /
#   ``<interval_ts(left_at)>#<T|E>#<pubid>`` (eventually consistent: a history
#   view only, never an input to a guarantee or a count).
#
# Sprint keys are validated by ``milestones.KEY_RE`` (no ``#``) and entity ids
# must be canonical uuids, so no segment can forge another. ``SPITEM#`` and
# ``SPHIST#`` share no prefix with each other, with ``SPRINT#``/``SPACTIVE``
# (third/second character differs) or with any other SK family here.
def _entity_code(entity_type: str) -> str:
    from .sprint_membership import ENTITY_CODE
    return ENTITY_CODE[entity_type]


def sprint_item_prefix(sprint_key: str, entity_type: str | None = None) -> str:
    """begins_with prefix: every pointer of one sprint, or of one entity type
    in it. Always ends in ``#``."""
    from .milestones import require_key
    base = f"SPITEM#{require_key(sprint_key)}#"
    return base if entity_type is None else f"{base}{_entity_code(entity_type)}#"


def sprint_item_sk(sprint_key: str, entity_type: str, pubid: str) -> str:
    return f"{sprint_item_prefix(sprint_key, entity_type)}{_require_uuid(pubid)}"


# Epic task markers (a0611675): ONE item per task that has an epic,
# ``PK=P#<slug>``, ``SK=EPTASK#<epic hash>#<o|c>#<task_pubid>`` (``o`` = the task
# is not terminal, ``c`` = it is). "Does epic E have open work" is then ONE
# ``Limit 1`` strong ``Query begins_with EPTASK#<hash(E)>#`` read in descending
# order (``o`` sorts after ``c``): constant cost, never a read of the project's
# task subtree. The epic key is free text of any length, so its segment is the
# fixed-width SHA-256 hex of its UTF-8 bytes (data-reviewer/reliability P1: an
# escaped key could push the SK past DynamoDB's 1024-byte limit where
# ``EPIC#<key>`` still fits). 64 hex characters hold no ``#``, so one epic's
# prefix can never match another's; the marker item keeps the key itself in its
# ``epic_key`` attribute. The task pubid comes LAST, after a fixed-width state
# segment, so a legacy pubid holding ``#`` cannot forge a prefix either.
# ``EPTASK#`` shares no prefix with any other SK family here (``EPIC#`` differs
# at the third character).
EPIC_TASK_OPEN = "o"
EPIC_TASK_CLOSED = "c"


def _epic_segment(epic_key: str) -> str:
    return hashlib.sha256(str(epic_key).encode("utf-8", "surrogatepass")).hexdigest()


def epic_task_family() -> str:
    """begins_with prefix of every epic task marker of a project."""
    return "EPTASK#"


def epic_task_prefix(epic_key: str, state: str | None = None) -> str:
    """begins_with prefix: every marker of one epic, or of one state of it.
    Always ends in ``#``."""
    if not epic_key:
        raise ValueError("epic task marker needs an epic key")
    base = f"EPTASK#{_epic_segment(epic_key)}#"
    if state is None:
        return base
    if state not in (EPIC_TASK_OPEN, EPIC_TASK_CLOSED):
        raise ValueError("epic task marker state must be 'o' or 'c'")
    return f"{base}{state}#"


def epic_task_sk(epic_key: str, state: str, task_pubid: str) -> str:
    if not task_pubid:
        raise ValueError("epic task marker needs a task pubid")
    return f"{epic_task_prefix(epic_key, state)}{task_pubid}"


def epic_task_state(sk: str, epic_key: str) -> str:
    """The ``o``/``c`` segment of a marker SK of ``epic_key``."""
    return sk[len(epic_task_prefix(epic_key))]


def sprint_hist_prefix(entity_type: str, pubid: str) -> str:
    """begins_with prefix returning ONE entity's closed sprint intervals."""
    return f"SPHIST#{_entity_code(entity_type)}#{_require_uuid(pubid)}#"


def sprint_hist_sk(entity_type: str, pubid: str, joined_at: datetime, uid: str) -> str:
    if not uid or "#" in uid:
        raise ValueError("sprint history uid must be non-empty and contain no '#'")
    return f"{sprint_hist_prefix(entity_type, pubid)}{interval_ts(joined_at)}#{uid}"


def gsi1_sprint_hist_pk(slug: str, sprint_key: str) -> str:
    from .milestones import require_key
    return f"P#{slug}#SPHIST#{require_key(sprint_key)}"


def gsi1_sprint_hist_sk(left_at: datetime, entity_type: str, pubid: str) -> str:
    return f"{interval_ts(left_at)}#{_entity_code(entity_type)}#{_require_uuid(pubid)}"


# Status intervals (STATUSLOG-1; BOARDS_DEEPDIVE.md §4). One CLOSED interval per
# status transition. The SK is deliberately OUTSIDE the ``TASK#`` prefix: the task
# list reads the whole ``begins_with(SK, 'TASK#')`` range and filters afterwards,
# so a child item there would tax every list read forever. Leading with
# ``left_at`` makes a date-range report ONE range read on the base partition:
# every interval overlapping ``[from, to]`` has ``from <= left_at <= now``, so the
# read is ``SK BETWEEN status_interval_range(from, now)``, filtered on
# ``entered_at <= to`` and clipped afterwards. NEVER an open-ended
# ``SK >= STINT#<from>``: ``TASK#`` sorts after ``STINT#``, so that would read
# the whole task collection too.
# Per-task history is GSI1 (projects ALL; see ``gsi1_status_task_pk``).
#
# Every timestamp in these keys -- AND the item's ``entered_at``/``left_at``
# attributes, which reads compare as strings -- MUST go through ``interval_ts`` -- a FIXED-WIDTH
# UTC form -- so lexicographic order is chronological order. ``isoformat()`` is
# not safe here: it drops ``.ffffff`` when microsecond == 0 and keeps the
# caller's offset, either of which mis-sorts a range read.
def interval_ts(dt: datetime) -> str:
    """Fixed-width, sortable UTC key timestamp: ``YYYY-MM-DDTHH:MM:SS.ffffffZ``.
    Rejects naive datetimes rather than guessing their zone."""
    if dt.tzinfo is None:
        raise ValueError("interval_ts requires an aware datetime")
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _require_uuid(task_pubid: str) -> str:
    """The interval keys are only collision-free because the task pointer is a
    canonical uuid (no ``#``). That is NOT guaranteed upstream -- the JSON import
    path stores ``public_id`` verbatim on DynamoDB -- so enforce it here, at the
    key layer, rather than trusting every caller."""
    if str(uuid.UUID(task_pubid)) != task_pubid:
        raise ValueError("task_pubid must be a canonical lowercase uuid")
    return task_pubid


def _version_part(task_version: int) -> str:
    # The interval's identity within its task: the task's version BEFORE the
    # transition (unique per transition, same meaning as the Postgres
    # ``UNIQUE(task_id, task_version)``). Zero-padded so it sorts numerically.
    if task_version < 1:
        raise ValueError("task_version must be >= 1")
    return f"{task_version:010d}"


def status_interval_sk(left_at: datetime, task_pubid: str, task_version: int) -> str:
    return (f"STINT#{interval_ts(left_at)}#{_require_uuid(task_pubid)}"
            f"#{_version_part(task_version)}")


def status_interval_prefix() -> str:
    """begins_with prefix returning a project's status-interval collection."""
    return "STINT#"


def status_interval_range(start: datetime, end: datetime) -> tuple[str, str]:
    """Inclusive ``SK BETWEEN`` bounds selecting every interval whose ``left_at``
    lies in ``[start, end]`` (a ``left_at`` range, NOT an overlap test -- for
    overlap pass ``end=now``). The upper bound carries a ``~`` suffix (sorts after
    ``#`` and every uuid character) so intervals that left AT ``end`` are kept."""
    return (f"STINT#{interval_ts(start)}", f"STINT#{interval_ts(end)}~")


# Clients (CLIENT-1; BOARDS_DEEPDIVE.md §5 and §10). A client spans projects, so
# its item lives in its OWN partition ``CLIENT#<id>`` (never under any ``P#``),
# where ACCESS-5's ``CMEMBER#<sub>`` items will join it. The attachment lives in
# the PROJECT's partition, at ``PCLIENT#<id>``, so a task/epic write can
# ``ConditionCheck`` it inside the project's TransactWriteItems (CLIENT-4).
# ``PCLIENT#`` shares no prefix with any other SK under ``P#<slug>``.
#
# The client id is the client's ``public_id`` and MUST be a canonical uuid
# (``_require_uuid``): it is interpolated into a PK, an SK and a GSI5 partition
# key, and a ``#`` in it could forge another key. The ids reach these encoders
# from request bodies (overrides, import), so the key layer enforces it.
def client_pk(client_id: str) -> str:
    return f"CLIENT#{_require_uuid(client_id)}"


def client_sk() -> str:
    """The client's own item in its partition (the twin of a project's META)."""
    return "META"


def project_client_sk(client_id: str) -> str:
    """A client attached to a project: ``PK=P#<slug>, SK=PCLIENT#<id>``."""
    return f"PCLIENT#{_require_uuid(client_id)}"


def project_client_prefix() -> str:
    """begins_with prefix returning a project's attached clients."""
    return "PCLIENT#"


# Client users (ACCESS-5; BOARDS_DEEPDIVE.md §10). The AUTHORITATIVE lookup
# "which client is this principal" is ONE item in the per-principal partition,
# ``PK=PRINCIPAL#<sub>, SK=CLIENTOF`` (never under any ``P#``), whose
# ``attribute_not_exists(PK)`` put makes "one client per principal" a condition.
# The per-client listing is ``PK=CLIENT#<id>, SK=CMEMBER#<sub>``, written in the
# same TransactWriteItems. ``CMEMBER#`` shares no prefix with any other SK under
# ``CLIENT#<id>`` (``META``, ``RATE#``, ``AUDIT#``).
def client_of_sk() -> str:
    return "CLIENTOF"


def client_member_sk(sub: str) -> str:
    return f"CMEMBER#{require_principal_sub(sub)}"


def client_member_prefix() -> str:
    return "CMEMBER#"


# Time entries and running timers (TIME-2; BOARDS_DEEPDIVE.md §7.1-§7.2).
#
# * The ENTRY lives at ``PK=P#<slug>, SK=TE#<entry_id>``. It is OUTSIDE the
#   ``TASK#`` prefix, so neither the task list nor ``delete_task``'s
#   ``begins_with(TASK#<pubid>)`` sweep touches it; ``delete_project`` removes
#   it with the partition. The SK is the immutable entry id, NOT the start time
#   (the design's first draft): ``started_at`` is editable, an SK that embedded
#   it would turn every edit into a delete+put that must also re-point the
#   sentinel and the ``TRUN#`` map, and a lookup by id (stop, PATCH, DELETE)
#   would need a secondary index. Reads by task, by person and by date are GSIs
#   on the same item, all sorted by ``time_entry_gsi_sk`` (start time, then id):
#     GSI1 ``P#<slug>#TTASK#<task_pubid>`` -- entries on a task;
#     GSI2 ``P#<slug>#TUSER#<sub>``        -- a person's entries in a project;
#     GSI4 ``P#<slug>#FEED#TE``            -- the project's entries by date.
#   An edit of ``started_at`` rewrites the three GSI sort keys in the same
#   UpdateItem. GSI reads are eventually consistent: anything that must be
#   exact (the running timer, the timers to stop on a status change) reads the
#   two items below with ConsistentRead instead.
# * The SENTINEL ``PK=PRINCIPAL#<sub>, SK=TIMER`` makes "one running timer per
#   person across the deployment" (H9) a conditional write: start puts it with
#   ``attribute_not_exists(PK)`` in the same TransactWriteItems as the entry.
#   It lives in the per-principal partition, never under any ``P#``, because the
#   rule spans projects. It stores the running entry's id, the project slug AND
#   the project's ``public_id`` (a stale sentinel can then never be mistaken for
#   a timer in a new project that reuses the slug), and the task pubid. The
#   ``TE#`` and ``TRUN#`` items carry ``project_public_id`` too, and readers drop
#   any that do not match META: an item stranded by an interrupted
#   ``delete_project`` must never surface in a new project with the same slug.
# * The per-task RUNNING INDEX ``PK=P#<slug>, SK=TRUN#<task_pubid>`` maps each
#   principal with a running timer on that task to their entry id (a string
#   set of ``<sub>#<entry_id>``: ADD creates the item, a nested map path could
#   not be SET on a missing one), with a counter ``rv`` every write conditions
#   on and increments (``ADD rv :1``). It is never deleted while its task
#   exists (``rv`` must not restart). A status change reads it with
#   ConsistentRead and stops every listed timer inside its own transaction
#   (H10). ``TRUN#`` shares no prefix with ``TASK#`` or any other SK family.
#
# Every id here is a canonical uuid (``_require_uuid``); the principal must
# pass ``require_principal_sub``. A slug is not validated anywhere, so a reader
# of a GSI partition keeps only items whose ``type`` it expects.
#: Longest principal accepted in a time key (characters). The Postgres CHECK
#: ``ck_time_entries_principal`` uses the same number.
PRINCIPAL_SUB_MAX = 256


def require_principal_sub(sub: str) -> str:
    """A principal in a key is non-empty, at most ``PRINCIPAL_SUB_MAX``
    characters, valid UTF-8 with no NUL, and has no ``#`` (it is the last
    segment of the GSI2 partition key and the tail of the sentinel's PK). The
    Postgres CHECK ``ck_time_entries_principal`` is the same rule (a Postgres
    TEXT cannot hold NUL or a lone surrogate at all), so both backends refuse
    the same principals with a validation error rather than a key-size or
    encoding failure. Cognito subs are uuids; this only bites a body-supplied
    principal when auth is off."""
    if (not isinstance(sub, str) or not sub or len(sub) > PRINCIPAL_SUB_MAX
            or "#" in sub or "\x00" in sub):
        raise ValueError("principal_sub must be 1-256 characters, without '#' or NUL")
    try:
        sub.encode("utf-8")
    except UnicodeEncodeError:
        raise ValueError("principal_sub must be valid UTF-8") from None
    return sub


def time_entry_sk(entry_id: str) -> str:
    return f"TE#{_require_uuid(entry_id)}"


def time_entry_prefix() -> str:
    """begins_with prefix returning a project's time-entry collection."""
    return "TE#"


def timer_pk(sub: str) -> str:
    """Partition of the running-timer sentinel: the principal's own partition."""
    return principal_pk(require_principal_sub(sub))


def timer_sk() -> str:
    """The one running-timer sentinel per principal (H9)."""
    return "TIMER"


def task_running_sk(task_pubid: str) -> str:
    """The per-task running-timer index: ``PK=P#<slug>, SK=TRUN#<task_pubid>``."""
    return f"TRUN#{_require_uuid(task_pubid)}"


def task_running_prefix() -> str:
    """begins_with prefix returning a project's per-task running indexes."""
    return "TRUN#"


# Audit log (ACCESS-2; BOARDS_DEEPDIVE.md §8.1, §10). An entry lives in the
# partition of its scope -- ``P#<slug>`` for a project, ``CLIENT#<id>`` for a
# client-scope rate -- at
#   ``SK=AUDIT#<entity_type>#<entity_id>#<at>#<public_id>``.
# The design's first sketch was ``AUDIT#<at>#<uid>``; that would make the one
# read the task needs ("this entity's history") a FilterExpression over every
# audit item of the project. Leading with the entity makes it ONE
# ``begins_with(audit_entity_prefix(...))`` range read on the base partition,
# ConsistentRead, already in ``(at, public_id)`` order -- the order Postgres
# gives with its ``(scope, entity_type, entity_id, at)`` index plus
# ``ORDER BY at, public_id``. No GSI attribute: nothing reads audit items
# across partitions. ``AUDIT#`` shares no prefix with any other SK family under
# ``P#<slug>`` or ``CLIENT#<id>``, and ``delete_project`` removes it with the
# partition (the twin of the Postgres CASCADE).
#
# ``entity_type`` is one of ``models.AUDIT_ENTITY_TYPES`` (no ``#``) and the
# entity id and entry id are canonical uuids (``_require_uuid``), so no segment
# can forge a neighbouring key. ``<at>`` goes through ``interval_ts``
# (fixed-width UTC), so lexicographic order is chronological order. The item
# attribute name ``at`` is RESERVED for audit items: no other item type may
# use it, so a future "audit by date" GSI keyed on ``at`` is sparse by
# construction and needs no backfill.
def _require_audit_entity_type(entity_type: str) -> str:
    from ..models import AUDIT_ENTITY_TYPES
    if entity_type not in AUDIT_ENTITY_TYPES:
        raise ValueError("unknown audit entity_type")
    return entity_type


def audit_entity_prefix(entity_type: str, entity_id: str) -> str:
    """begins_with prefix returning ONE entity's audit history."""
    return (f"AUDIT#{_require_audit_entity_type(entity_type)}"
            f"#{_require_uuid(entity_id)}#")


def audit_sk(entity_type: str, entity_id: str, at: datetime, entry_id: str) -> str:
    return (f"{audit_entity_prefix(entity_type, entity_id)}{interval_ts(at)}"
            f"#{_require_uuid(entry_id)}")


def audit_prefix() -> str:
    """begins_with prefix returning a partition's whole audit collection."""
    return "AUDIT#"


# Rates (BILLING-2; BOARDS_DEEPDIVE.md §8.1, §10). Insert-only, effective-dated.
# A rate lives in the partition of its owner -- ``P#<slug>`` for a project,
# epic or task rate, ``CLIENT#<id>`` for a client rate -- at
#   ``SK=RATE#<scope_type>#<scope_id>#<rate_kind>#<effective_from>#<created_at>#<public_id>``.
# "The rate in force for (scope, kind) at T" is ONE reverse range read:
# ``SK BETWEEN rate_series_prefix(...) AND rate_series_upto(..., T)``,
# ``ScanIndexForward=False``, first item -- the newest ``effective_from <= T``,
# ties broken by the newest ``created_at`` then ``public_id``, exactly the
# Postgres ``ORDER BY effective_from DESC, created_at DESC, public_id DESC``.
# The design sketch's ``...#<effective_from>`` alone would make two rows with
# the same ``effective_from`` (a same-instant correction) overwrite each
# other. Every segment is fixed: ``scope_type`` is one of
# ``models.RATE_SCOPE_TYPES``, ``rate_kind`` one of ``models.RATE_KINDS`` (no
# ``#``), ids are canonical uuids and timestamps go through ``interval_ts``,
# so no segment can forge a neighbouring key and string order is time order.
# ``RATE#`` shares no prefix with any other SK family (``RES#`` differs at the
# second letter). No GSI attribute: nothing reads rates across partitions.
def _require_rate_series(scope_type: str, scope_id: str, rate_kind: str) -> str:
    from ..models import RATE_KINDS, RATE_SCOPE_TYPES
    if scope_type not in RATE_SCOPE_TYPES:
        raise ValueError("unknown rate scope_type")
    if rate_kind not in RATE_KINDS:
        raise ValueError("unknown rate_kind")
    return f"RATE#{scope_type}#{_require_uuid(scope_id)}#{rate_kind}#"


def rate_series_prefix(scope_type: str, scope_id: str, rate_kind: str) -> str:
    """begins_with prefix returning ONE (scope, kind) rate history."""
    return _require_rate_series(scope_type, scope_id, rate_kind)


def rate_series_upto(scope_type: str, scope_id: str, rate_kind: str,
                     at: datetime) -> str:
    """Inclusive upper bound selecting every rate of the series with
    ``effective_from <= at`` (``~`` sorts after ``#`` and every digit/hex)."""
    return f"{_require_rate_series(scope_type, scope_id, rate_kind)}{interval_ts(at)}#~"


def rate_sk(scope_type: str, scope_id: str, rate_kind: str, effective_from: datetime,
            created_at: datetime, rate_id: str) -> str:
    return (f"{_require_rate_series(scope_type, scope_id, rate_kind)}"
            f"{interval_ts(effective_from)}#{interval_ts(created_at)}"
            f"#{_require_uuid(rate_id)}")


def rate_scope_prefix(scope_type: str | None = None, scope_id: str | None = None) -> str:
    """begins_with prefix: every rate in the partition, or of one scope type,
    or of one scope."""
    from ..models import RATE_SCOPE_TYPES
    if scope_type is None:
        return "RATE#"
    if scope_type not in RATE_SCOPE_TYPES:
        raise ValueError("unknown rate scope_type")
    if scope_id is None:
        return f"RATE#{scope_type}#"
    return f"RATE#{scope_type}#{_require_uuid(scope_id)}#"


def event_sk(ts: str, uid: str) -> str:
    return f"EVT#{ts}#{uid}"


def decision_sk(ts: str, uid: str) -> str:
    return f"DEC#{ts}#{uid}"


def chain_run_sk(run_pubid: str) -> str:
    return f"CRUN#{run_pubid}"


def chain_step_sk(run_pubid: str, step_name: str) -> str:
    return f"CRUN#{run_pubid}#STEP#{step_name}"


def chain_step_prefix(run_pubid: str) -> str:
    return f"CRUN#{run_pubid}#STEP#"


def chain_run_prefix() -> str:
    """begins_with prefix for a project's chain-run item collection (runs +
    their step children share the ``CRUN#`` prefix; filter by ``type``)."""
    return "CRUN#"


def idempotency_sk(endpoint: str, key: str) -> str:
    return f"IDEM#{endpoint}#{key}"


#: The idempotency endpoint prefix of a task create (6183a460).
TASK_CREATE_ENDPOINT = "task-create"


def task_create_idem_endpoint(principal: str | None) -> str:
    """The idempotency endpoint of a task create, scoped by the verified caller
    (the ``rates.create_idem_endpoint`` / ``timers.start_idem_endpoint``
    pattern): a key reused by ANOTHER caller misses the stored record and takes
    a real create, so it can never replay someone else's task. ``principal`` is
    the caller's verified ``sub``, or ``None``/empty when there is no verified
    identity (auth off, shared ``API_KEYS``). Hashed, so a fixed length on both
    backends whatever the sub."""
    digest = hashlib.sha256((principal or "").encode("utf-8")).hexdigest()
    return f"{TASK_CREATE_ENDPOINT}:{digest}"


# --- GSI keys ------------------------------------------------------------- #
def gsi1_status_pk(slug: str, status: str) -> str:
    return f"P#{slug}#ST#{status}"


def gsi1_sk(priority_rank: int, position: float, pubid: str) -> str:
    # zero-padded so lexicographic order == (priority, position) numeric order.
    return f"{priority_rank}#{position:020.4f}#{pubid}"


# GSI1 also carries per-task status history (STATUSLOG-1). It stays disjoint
# from the claim partitions ``P#<slug>#ST#<status>`` ONLY because the task pubid
# is forced to a canonical uuid (``_require_uuid``): with a free-text pubid such
# as ``Y#ST#todo`` (possible via DynamoDB import) and a slug containing ``#``,
# ``P#a#STTASK#Y#ST#todo`` would equal slug ``a#STTASK#Y``'s claim key. Readers
# of either partition should still keep only their own item ``type``.
def gsi1_status_task_pk(slug: str, task_pubid: str) -> str:
    return f"P#{slug}#STTASK#{_require_uuid(task_pubid)}"


def gsi1_status_task_sk(entered_at: datetime, task_version: int) -> str:
    return f"{interval_ts(entered_at)}#{_version_part(task_version)}"


# GSI1 also carries entries by task (TIME-2). ``#TTASK#`` is disjoint from the
# claim partitions ``#ST#<status>`` and from ``#STTASK#`` for the same reason
# as above (a canonical uuid task pointer).
def gsi1_time_task_pk(slug: str, task_pubid: str) -> str:
    return f"P#{slug}#TTASK#{_require_uuid(task_pubid)}"


def time_entry_gsi_sk(started_at: datetime, entry_id: str) -> str:
    """The sort key of a time entry on GSI1, GSI2 and GSI4: start time (fixed
    width, ``interval_ts``), then the entry id, so ties sort deterministically
    and a ``BETWEEN`` on start time is one range read."""
    return f"{interval_ts(started_at)}#{_require_uuid(entry_id)}"


def time_entry_gsi_range(start: datetime, end: datetime) -> tuple[str, str]:
    """Inclusive ``BETWEEN`` bounds on ``time_entry_gsi_sk`` selecting entries
    that STARTED in ``[start, end]``. The ``~`` suffix keeps entries that
    started exactly at ``end``. This is a start-time range, not an overlap test:
    an entry that started before ``start`` and ran into it is not returned, so
    an overlap report widens ``start`` by the longest entry it allows."""
    return (interval_ts(start), f"{interval_ts(end)}~")


def gsi2_owner_pk(slug: str, owner: str) -> str:
    return f"P#{slug}#OWN#{owner}"


def gsi2_sk(pubid: str) -> str:
    return f"TASK#{pubid}"


# GSI2 also carries a person's time entries in a project (TIME-2). Disjoint
# from the owner partitions ``#OWN#<owner>``; the principal is the last
# segment, so ``require_principal_sub`` refuses a ``#`` in it.
def gsi2_time_user_pk(slug: str, sub: str) -> str:
    return f"P#{slug}#TUSER#{require_principal_sub(sub)}"


def gsi3_key_pk(slug: str, key: str) -> str:
    return f"P#{slug}#KEY#{key}"


def gsi3_sk(pubid: str) -> str:
    return f"TASK#{pubid}"


def gsi4_feed_pk(slug: str, kind: str) -> str:
    return f"P#{slug}#FEED#{kind}"


def gsi4_sk(ts: str, uid: str) -> str:
    return f"{ts}#{uid}"


def gsi5_pk() -> str:
    return _ALL_PROJECTS


def gsi5_sk(slug: str) -> str:
    return slug


# GSI5 also lists clients (CLIENT-1). Only client META items carry
# ``GSI5PK=CLIENTS``; only project META items carry ``PROJECTS``, so neither list
# ever returns the other's items. GSI5SK is the client id: names are mutable and
# not unique, so callers sort by name after the read.
def gsi5_clients_pk() -> str:
    return _ALL_CLIENTS


def gsi5_client_sk(client_id: str) -> str:
    return _require_uuid(client_id)


# Reverse attachment lookup: "which projects is client X attached to". The
# ``PCLIENT#`` item itself carries ``GSI5PK=CLIENT#<id>#PROJECTS``,
# ``GSI5SK=gsi5_sk(slug)``, so the forward and reverse views are ONE item and can
# never disagree after a crash (no mirror item to keep in step). GSI reads are
# eventually consistent, and an attachment can be ORPHANED. Since d694ce14,
# ``delete_project`` deletes ``PCLIENT#`` first and META last, so an interrupted
# delete no longer strands one under a slug that reads as free. Two ways remain:
# items stranded in production before that fix (f9a4a6f8), and a write racing
# the delete (f59957e9). Either would make a new project reusing the slug
# appear attached to X. So the ``PCLIENT#`` item also
# stores the project's ``public_id``, and a reader that must be exact -- client
# confinement and billing above all -- reads META and ``PCLIENT#`` together with
# ConsistentRead (TransactGetItems or a consistent BatchGetItem) and trusts the
# attachment only when the two ``public_id`` values match. Checking ``PCLIENT#``
# alone is NOT enough. Every project holding work whose
# EFFECTIVE client is X is in this list, because an override can only name an
# attached client. "All work for client X" is therefore this Query, then each
# project's task read with the effective client computed in memory; the
# effective client is never stored, so it cannot be indexed.
def gsi5_client_projects_pk(client_id: str) -> str:
    return f"CLIENT#{_require_uuid(client_id)}#PROJECTS"


# GSI6: list a principal's projects. Reserved index number 6 (namespace
# "dynamo-gsi"). PK=MEMBER#<sub> gathers every project a principal belongs to;
# SK=<slug> so a principal's projects sort by slug. Member items only.
def gsi6_member_pk(sub: str) -> str:
    return f"MEMBER#{sub}"


def gsi6_sk(slug: str) -> str:
    return slug


# --- change-log (UI-DELTA) ------------------------------------------------ #
# The change item lives on the base partition under SK CHANGE#<zero-padded seq>
# so a base-table range read is already in numeric seq order. GSI7 (reserved
# index number 7, namespace "dynamo-gsi") gives an ascending "seq > cursor"
# delta query: PK=P#<slug>#CHANGES, SK=<zero-padded seq>. Zero-padding makes the
# lexicographic string order identical to the numeric seq order.
def change_sk(seq: int) -> str:
    return f"CHANGE#{seq:020d}"


def change_prefix() -> str:
    return "CHANGE#"


def gsi7_changes_pk(slug: str) -> str:
    return f"P#{slug}#CHANGES"


def gsi7_sk(seq: int) -> str:
    return f"{seq:020d}"


# --------------------------------------------------------------------------- #
# TELEM-2: agent runs (contract "agent-run v1", DECISIONS.md TELEM-1)
#
# * ``PK=P#<slug>, SK=RUN#<run_id>`` -- the run summary, replaced by every
#   applied post. It carries NO GSI attribute: GSI1/GSI2/GSI4 are ALL-projection,
#   so a run item on them would pay its full size again on every post.
# * ``PK=P#<slug>, SK=RUNIDX#<run_id>`` -- a small pointer written with the run
#   in the create transaction. Its GSI1 (by task) and GSI4 (by date) keys derive
#   only from fixed fields, so they never change. Its sparse GSI2 ``RUNOPEN``
#   attributes are its only mutable part: set while the run is open.
#
# ``RUN#`` / ``RUNIDX#`` share no prefix with ``RES#``, ``CRUN#`` or ``TRUN#``;
# a ``begins_with("RUN#")`` read does not match ``RUNIDX#``.
# --------------------------------------------------------------------------- #
#: The GSI1 task segment of a run bound to no task (the "unattributed" row).
RUN_NO_TASK = "none"


def run_sk(run_id: str) -> str:
    return f"RUN#{_require_uuid(run_id)}"


def run_prefix() -> str:
    return "RUN#"


def run_index_sk(run_id: str) -> str:
    return f"RUNIDX#{_require_uuid(run_id)}"


def gsi1_run_task_pk(slug: str, task_pubid: str | None) -> str:
    seg = RUN_NO_TASK if task_pubid is None else _require_uuid(task_pubid)
    return f"P#{slug}#RUNTASK#{seg}"


def run_gsi_sk(started_at: datetime, run_id: str) -> str:
    """GSI1 and GSI4 sort key of a run pointer: fixed-width start time, then the
    run id, so a ``BETWEEN`` on start time is one range read."""
    return f"{interval_ts(started_at)}#{_require_uuid(run_id)}"


def gsi2_open_runs_pk(slug: str) -> str:
    """The sparse open-run partition the reaper (TELEM-3) queries."""
    return f"P#{slug}#RUNOPEN"


# --------------------------------------------------------------------------- #
# TELEM-3: model prices -- GLOBAL, one partition. A price class matches
# ``[A-Za-z0-9._:@/|-]`` (no ``#``), so ``MPRICE#<class>#`` is an exact prefix.
# --------------------------------------------------------------------------- #
PRICES_PK = "PRICES"


def model_price_prefix(price_class: str | None = None) -> str:
    return "MPRICE#" if price_class is None else f"MPRICE#{price_class}#"


def model_price_sk(price_class: str, effective_from: datetime, created_at: datetime,
                   public_id: str) -> str:
    return (f"{model_price_prefix(price_class)}{interval_ts(effective_from)}#"
            f"{interval_ts(created_at)}#{_require_uuid(public_id)}")


def model_price_upto(price_class: str, at: datetime) -> str:
    """Inclusive upper bound of the rows effective at or before ``at``."""
    return f"{model_price_prefix(price_class)}{interval_ts(at)}~"

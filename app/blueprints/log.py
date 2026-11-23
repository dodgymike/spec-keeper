"""Append-only event log (replaces AGENT_LOG.md) and decision records
(replaces DECISIONS.md)."""
from __future__ import annotations

import dataclasses

from flask import current_app
from flask.views import MethodView
from flask_smorest import Blueprint

from ..helpers import (
    caller_has_project_billing, current_identity, list_page_response, require_project_perm,
)
from ..schemas import (
    ChangesHeadOut,
    ChangesPageOut,
    ChangesQuery,
    DecisionIn,
    DecisionOut,
    EventIn,
    EventOut,
    EventQuery,
    NoteQuery,
    ProjectNoteOut,
)

blp = Blueprint(
    "log", __name__, url_prefix="/api/v1/projects/<slug>",
    description="Append-only event log and decision records.",
)

#: OpenAPI declaration for the list-truncation headers (app.helpers.
#: list_page_response). Deliberately NO ``X-Total-Count`` here (unlike
#: app/blueprints/tasks.py's _LIST_TRUNCATION_HEADERS): on DynamoDB the
#: unfiltered event query pushes ``Limit`` straight into DynamoDB
#: (app/storage/dynamo.py's ``list_events`` -> ``_query_first``) precisely so
#: it does NOT read the whole feed partition; an exact total would force a
#: full-partition read on every call. Emitting it on Postgres only would
#: violate backend parity, and a wrong/estimated total is worse than none.
#: ``X-Has-More`` is still exact (derived from the limit+1 over-fetch below).
_EVENT_LIST_TRUNCATION_HEADERS = {
    "X-Has-More": {
        "description": (
            '"true" when the page was truncated (more rows exist beyond it, '
            "whether by the `limit` filter or the LIST_MAX_BYTES response byte "
            "budget). A page may be SHORTER than `limit` when the byte budget "
            "trims it, so never compute the next offset from `limit`: take it "
            'from `Link`, or use `offset + len(page)`. `X-Has-More` is the '
            "exact loop terminator — stop exactly when it is \"false\", never "
            "when the page length looks smaller than `limit`."
        ),
        "schema": {"type": "string", "enum": ["true", "false"]},
    },
    "Link": {
        "description": (
            'RFC 8288 next-page link, relative URI-reference (rel="next"). '
            'Present only when X-Has-More is "true"; its `offset` query '
            "param is already the correct next-page offset — follow it "
            "directly rather than deriving your own."
        ),
        "schema": {"type": "string"},
    },
}


#: Hot Lambda path (every GET .../events) — instantiate the (many=True)
#: schema once at import time rather than once per request.
_EVENT_OUT_MANY = EventOut(many=True)


def _redact_event_subs(slug: str, rows: list) -> list:
    """L8 (ACCESS-7): an event's verified ``agent_sub`` plus its timestamp is
    per-person time (a ``claimed``/``completed`` starts and stops the actor's
    automatic timer, TIME-5), so it is shown only to a caller holding billing on
    the project, or on the caller's OWN events -- the TIME-4 rule status
    history's ``actor_sub`` follows (``tasks._redact_actors``). The asserted
    ``agent`` is shown to every reader, exactly as before L8."""
    if caller_has_project_billing(slug):
        return rows
    me = (current_identity() or {}).get("sub")
    return [e if (me and e.agent_sub == str(me)) else dataclasses.replace(e, agent_sub=None)
            for e in rows]


@blp.route("/events")
class EventsCollection(MethodView):
    @blp.arguments(EventQuery, location="query")
    @blp.response(200, EventOut(many=True), headers=_EVENT_LIST_TRUNCATION_HEADERS)
    def get(self, args, slug):
        """Read the event stream (newest first). Filter by type/agent/task.

        Truncation is signalled via headers, never an envelope: ``X-Has-More``
        and, when truncated, a ``Link: rel="next"`` header carrying the next
        page's query string. A page may be SHORTER than ``limit`` (the
        response byte budget can trim it), so never compute the next offset
        from ``limit``: take it from ``Link``, or use
        ``offset + len(page)``. ``X-Has-More`` is the exact loop terminator.

        Deliberately no ``X-Total-Count`` here, on BOTH backends: the
        unfiltered event query pushes ``limit`` straight into DynamoDB so it
        never reads the whole feed partition, and an exact total would force
        a full-partition scan on every call. Emitting it on Postgres only
        would violate backend parity, and a wrong/estimated total is worse
        than none — so it is omitted everywhere, on purpose."""
        require_project_perm(slug, "read")
        # Over-fetch by one against the EXISTING list_events (unchanged on
        # both backends) so has_more is derived from the extra row, never a
        # second count/scan. A NEW dict — args is not mutated in place.
        over_fetch = dict(args)
        over_fetch["limit"] = args["limit"] + 1
        rows = current_app.storage.list_events(slug, over_fetch)
        return list_page_response(_EVENT_OUT_MANY, _redact_event_subs(slug, rows),
                                  args, total=None)

    @blp.arguments(EventIn)
    @blp.response(201, EventOut)
    def post(self, data, slug):
        """Append an event (e.g. a free-form note or a chain-step record)."""
        require_project_perm(slug, "write")
        return current_app.storage.create_event(slug, data)


@blp.route("/notes")
class ProjectNotes(MethodView):
    @blp.arguments(NoteQuery, location="query")
    @blp.response(200, ProjectNoteOut(many=True))
    def get(self, args, slug):
        """List notes across a project (newest first), tagged by scope.

        ``scope`` selects ``task``, ``epic``, or ``all`` (default). Filter with
        ``author``, ``task`` (key/public_id), ``epic`` (key), ``since`` (ISO
        time); paginate with ``limit``/``offset``."""
        require_project_perm(slug, "read")
        return current_app.storage.list_project_notes(slug, args)


def _min_retained_seq(slug: str) -> int:
    """The watermark: the largest cursor still fully serviceable from deltas.

    A client whose ``since >= min_retained_seq`` can be served entirely from the
    retained change-log; a smaller ``since`` predates the window (entries it needs
    were pruned) and must full-resync. It equals ``lowest_retained_seq - 1`` (0 when
    the log is empty or nothing has been pruned, so ``since=0`` stays serviceable).
    Nothing is pruned today, so this is 0 — but the value is derived from the
    actual lowest retained ``seq`` so a future TTL raises it automatically."""
    first = current_app.storage.list_changes(slug, 0, 1)
    return (first[0].seq - 1) if first else 0


@blp.route("/changes")
class ChangesFeed(MethodView):
    @blp.arguments(ChangesQuery, location="query")
    @blp.response(200, ChangesPageOut)
    def get(self, args, slug):
        """Incremental change feed (UI-DELTA-5): entries with ``seq > since`` in
        ascending order. ``cursor`` is the max seq in this page (or the head when
        empty); re-poll with it while ``truncated``. ``full_resync_required`` when
        the cursor predates the retained window. ETag is the cursor."""
        require_project_perm(slug, "read")
        since = args["since"]
        limit = args["limit"]
        changes = current_app.storage.list_changes(slug, since, limit)
        if changes:
            cursor = changes[-1].seq
        else:
            cursor = current_app.storage.changes_head(slug)
        min_retained = _min_retained_seq(slug)
        page = {
            "cursor": cursor,
            "changes": changes,
            "truncated": len(changes) == limit,
            "full_resync_required": since < min_retained,
            "min_retained_seq": min_retained,
        }
        return page, 200, {"ETag": f'"{cursor}"'}


@blp.route("/changes/head")
class ChangesHead(MethodView):
    @blp.response(200, ChangesHeadOut)
    def get(self, slug):
        """Cheap cursor read (UI-DELTA-5): the current head seq + retained
        watermark, for the idle poll. ETag is the cursor."""
        require_project_perm(slug, "read")
        cursor = current_app.storage.changes_head(slug)
        min_retained = _min_retained_seq(slug)
        return ({"cursor": cursor, "min_retained_seq": min_retained},
                200, {"ETag": f'"{cursor}"'})


@blp.route("/decisions")
class DecisionsCollection(MethodView):
    @blp.response(200, DecisionOut(many=True))
    def get(self, slug):
        """List decision records (newest first)."""
        require_project_perm(slug, "read")
        return current_app.storage.list_decisions(slug)

    @blp.arguments(DecisionIn)
    @blp.response(201, DecisionOut)
    def post(self, data, slug):
        """Record an ADR-style decision."""
        require_project_perm(slug, "write")
        return current_app.storage.create_decision(slug, data)

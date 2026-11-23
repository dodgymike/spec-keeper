"""The client portal API (PORTAL-2), for client principals only.

Routes, all under ``/api/v1/portal`` (``{task}`` is the task's ``public_id``;
a client never names a task by key):

  * ``GET  /projects``                               the projects the client can see
  * ``GET  /projects/{slug}``                        one of them (``ClientProjectOut``)
  * ``GET  /projects/{slug}/tasks``                  the client's board (``status``,
    ``epic``, ``q``, ``limit``, ``offset``; paging headers)
  * ``GET  /projects/{slug}/epics``                  the epics the client can see
  * ``GET  /projects/{slug}/tasks/{task}``           one task, client notes only
  * ``GET  /projects/{slug}/tasks/{task}/relations`` its edges to tasks the client can see
  * ``GET  /projects/{slug}/tasks/{task}/status-history``  from the moment the task
    became the client's only (decision 2a1e9051)
  * ``POST /projects/{slug}/tasks/{task}/comments``  ``{body}``: a client-visible note
  * ``POST /projects/{slug}/tasks/{task}/approvals`` ``{decision, comment?}``: a sign-off
  * ``GET  /projects/{slug}/tasks/{task}/approvals`` past sign-offs by your client, newest first
  * ``GET  /projects/{slug}/billing``                your client's hours (and amounts) per task
    and epic, only when a manager opted your client in (H3; PORTAL-3)

Every refusal is a 404 byte-identical to a missing resource; a portal route
never answers 403 (no token is 401, bad input 422, throttling 429).

Who may call: a VERIFIED client-group token only
(``helpers.guard_client_portal_blueprint``, the blueprint's first hook). Every
other caller, global admins and admin agents included, gets the unknown-URL
404; with no Cognito (local open mode, static keys) every route is that 404.

Confinement: every read goes through ``app.scoped_reads.portal_reads`` (the gate, the
verified client scope and the deny-by-default storage guard), every response
schema is a client allow-list, and anything the client may not see is
byte-identical to something that does not exist. The two writes are the
client-scoped storage writes that re-check the scope inside the write; the
comment is always ``visibility: client`` and its author is the verified caller
(L8); a sign-off carries the verified ``agent_sub`` (H11), is also put on the
staff event feed as ``client_approval``, and changes no task status.
"""
from __future__ import annotations

from datetime import date, datetime, time as dtime, timedelta, timezone

from flask.views import MethodView
from flask_smorest import Blueprint
from flask import current_app, request

from .. import billing as B
from .. import helpers
from ..helpers import list_page_response
from ..helpers import current_identity
from ..scoped_reads import ClientScopeRefused, client_projects, portal_reads
from ..storage.errors import NotFound, ReportTooLarge
from ..schemas import (
    ClientEpicOut,
    ClientNoteOut,
    ClientProjectOut,
    PortalRelationOut,
    ClientTaskListOut,
    ClientTaskOut,
    PortalApprovalIn,
    PortalApprovalOut,
    PortalApprovalQuery,
    PortalBillingOut,
    PortalBillingQuery,
    PortalStatusHistoryQuery,
    PortalCommentIn,
    PortalTaskQuery,
    StatusIntervalClientOut,
)
from .tasks import _LIST_TRUNCATION_HEADERS

blp = helpers.guard_client_portal_blueprint(Blueprint(
    "portal", __name__, url_prefix="/api/v1/portal",
    description=("The client portal: what a client principal (spec-clients) sees of the "
                 "projects its client is attached to. Client tokens only; every other "
                 "caller gets 404."),
))

_TASK_LIST_OUT = ClientTaskListOut(many=True)
_INTERVALS_OUT = StatusIntervalClientOut(many=True)
_APPROVALS_OUT = PortalApprovalOut(many=True)
_NOT_FOUND = "Not found -- or not yours: the two answer identically."
_RETRY_503 = ("Retry-safe: nothing was written (the write kept losing to concurrent "
              "changes of the same task, or a lock wait timed out).")


@blp.route("/projects")
class PortalProjects(MethodView):
    @blp.response(200, ClientProjectOut(many=True))
    def get(self):
        """The projects your client is attached to now, by slug. Empty when your
        user is not linked to a client, or your client is archived."""
        return client_projects()


@blp.route("/projects/<slug>")
class PortalProject(MethodView):
    @blp.response(200, ClientProjectOut)
    @blp.alt_response(404, description=_NOT_FOUND)
    def get(self, slug):
        """One project your client is attached to."""
        return portal_reads(slug).get_project()


@blp.route("/projects/<slug>/tasks")
class PortalTasks(MethodView):
    @blp.arguments(PortalTaskQuery, location="query")
    @blp.response(200, ClientTaskListOut(many=True), headers=_LIST_TRUNCATION_HEADERS)
    @blp.alt_response(404, description=_NOT_FOUND + " Also an ``epic`` you cannot see.")
    @blp.alt_response(422, description=(
        "A bad filter value, or ``owner``/``priority``/``tag`` (never shown to a client)."))
    def get(self, args, slug):
        """Your client's tasks on this project, in board order. Truncation is
        in the headers: follow ``Link`` until ``X-Has-More`` is false."""
        reads = portal_reads(slug)
        helpers.reject_client_task_filters(reads.scope, request.args)
        over_fetch = dict(args)
        over_fetch["limit"] = args["limit"] + 1
        page = reads.list_tasks_page(over_fetch)
        return list_page_response(_TASK_LIST_OUT, page.items, args, total=page.total)


@blp.route("/projects/<slug>/epics")
class PortalEpics(MethodView):
    @blp.response(200, ClientEpicOut(many=True))
    @blp.alt_response(404, description=_NOT_FOUND)
    def get(self, slug):
        """The epics your client can see on this project, in board order."""
        return portal_reads(slug).list_epics()


@blp.route("/projects/<slug>/tasks/<task_id>")
class PortalTask(MethodView):
    @blp.response(200, ClientTaskOut)
    @blp.alt_response(404, description=_NOT_FOUND)
    def get(self, slug, task_id):
        """One of your client's tasks, with its client-visible notes."""
        return portal_reads(slug).get_task(task_id)


@blp.route("/projects/<slug>/tasks/<task_id>/relations")
class PortalTaskRelations(MethodView):
    @blp.response(200, PortalRelationOut(many=True))
    @blp.alt_response(404, description=_NOT_FOUND)
    def get(self, slug, task_id):
        """The task's edges whose other end your client can also see, each with
        that task's title. Edges to anything else are not listed at all."""
        reads = portal_reads(slug)
        rows = []
        for edge in reads.list_relations(task_id):
            try:  # the other end, read through the same scope
                other = reads.get_task(edge["task_id"])
            except ClientScopeRefused:
                raise
            except NotFound:  # left the client's scope since the edge read
                continue
            rows.append({**edge, "title": other.title})
        return rows


@blp.route("/projects/<slug>/tasks/<task_id>/status-history")
class PortalTaskStatusHistory(MethodView):
    @blp.arguments(PortalStatusHistoryQuery, location="query")
    @blp.response(200, StatusIntervalClientOut(many=True), headers=_LIST_TRUNCATION_HEADERS)
    @blp.alt_response(404, description=_NOT_FOUND)
    @blp.alt_response(422, description=(
        "A time without a zone, end before start, or a range over 366 days."))
    def get(self, flt, slug, task_id):
        """The task's CLOSED status intervals from the moment it became your
        client's (decision 2a1e9051): earlier intervals are not listed, and one
        that began earlier starts at that moment. Oldest first, paginated.
        Empty for a task whose hand-over time is not recorded."""
        reads = portal_reads(slug)
        task = reads.get_task(task_id)
        start, end = flt.get("start"), flt.get("end")
        rows = [iv for iv in reads.list_task_status_intervals(task.public_id)
                if (start is None or iv.left_at >= start)
                and (end is None or iv.entered_at <= end)]
        offset, limit = flt["offset"], flt["limit"]
        link = {k: (v.isoformat() if isinstance(v, datetime) else v) for k, v in flt.items()}
        return list_page_response(_INTERVALS_OUT, rows[offset:offset + limit + 1], link,
                                  total=len(rows))


@blp.route("/projects/<slug>/tasks/<task_id>/comments")
class PortalTaskComments(MethodView):
    @blp.arguments(PortalCommentIn)
    @blp.response(201, ClientNoteOut)
    @blp.alt_response(404, description=_NOT_FOUND)
    @blp.alt_response(503, description=_RETRY_503)
    def post(self, data, slug, task_id):
        """Comment on one of your client's tasks. The studio sees it as written by
        you (your verified user); it is visible to your client's users."""
        return portal_reads(slug).client_comment(task_id, data["body"])


def _me() -> str | None:
    return (current_identity() or {}).get("sub")


def _approval_row(a) -> dict:
    me = _me()
    return {"id": a.public_id, "task_id": a.task_pubid, "decision": a.decision,
            "comment": a.comment, "created_at": a.created_at,
            "from_you": bool(me) and a.agent_sub == me}


@blp.route("/projects/<slug>/tasks/<task_id>/approvals")
class PortalTaskApprovals(MethodView):
    @blp.arguments(PortalApprovalQuery, location="query")
    @blp.response(200, PortalApprovalOut(many=True), headers=_LIST_TRUNCATION_HEADERS)
    @blp.alt_response(404, description=_NOT_FOUND)
    def get(self, args, slug, task_id):
        """Sign-offs on this task made by your client's users, newest first: the
        first row is the latest decision. Paged like every portal list: follow
        ``Link`` until ``X-Has-More`` is false."""
        over = portal_reads(slug).client_approvals(task_id, limit=args["limit"] + 1,
                                                    offset=args["offset"])
        rows = [_approval_row(a) for a in over]
        return list_page_response(_APPROVALS_OUT, rows, args)

    @blp.arguments(PortalApprovalIn)
    @blp.response(201, PortalApprovalOut)
    @blp.alt_response(404, description=_NOT_FOUND)
    @blp.alt_response(503, description=_RETRY_503)
    def post(self, data, slug, task_id):
        """Approve a task, or request changes. Recorded for the studio with your
        verified user; it does not change the task's status, whatever that status
        is. Each call is a new record."""
        return _approval_row(portal_reads(slug).client_approval(
            task_id, data["decision"], data.get("comment")))


def _billing_range(args):
    """``[from 00:00Z, to + 1 day 00:00Z)`` of the range ``PortalBillingQuery``
    filled in and checked (years 2000-2999, at most 366 days)."""
    frm, to = args["from_"], args["to"]
    start = datetime.combine(frm, dtime.min, tzinfo=timezone.utc)
    end = datetime.combine(to + timedelta(days=1), dtime.min, tzinfo=timezone.utc)
    return frm, to, start, end


#: One client-worded refusal for a summary too large to build (reliability F2):
#: never the cap, the project's volume or the staff report wording.
_TOO_LARGE = "This summary is too large to build. Choose a shorter date range."
_NO_STORE = {"Cache-Control": "private, no-store"}


@blp.route("/projects/<slug>/billing")
class PortalBilling(MethodView):
    @blp.arguments(PortalBillingQuery, location="query")
    @blp.response(200, PortalBillingOut, headers={"Cache-Control": {
        "description": "Always private, no-store: client money.", "schema": {"type": "string"}}})
    @blp.alt_response(404, description=_NOT_FOUND)
    @blp.alt_response(422, description="A bad date (years 2000-2999), to before from, a range "
                                       "over 366 days, or a summary too large to build.")
    @blp.alt_response(429, description="Too many summaries in a short time; slow down.")
    def get(self, args, slug):
        """Your client's booked hours on this project, per task and per epic, and
        the amounts if your studio shares them (H3). Not shared answers
        ``hours_enabled: false`` with nothing else, whatever time exists."""
        reads = portal_reads(slug)
        project = reads.get_project()  # the facade read (and the project public id)
        frm, to, start, end = _billing_range(args)
        client = current_app.storage.get_client(reads.scope)  # own link only (guard)
        ps = client.portal_settings if isinstance(client.portal_settings, dict) else {}
        if ps.get("show_hours") is not True:  # cheap path: no throttle, no report read
            return {**B.client_summary_disabled(), "from_": frm, "to": to}, 200, _NO_STORE
        from .reports import _throttle
        _throttle(_me())
        try:
            inp = reads.client_billing_inputs(start, end)
        except ReportTooLarge:
            from flask_smorest import abort
            abort(422, message=_TOO_LARGE)
        if inp is None:  # opted out between the two reads: the read decides
            return {**B.client_summary_disabled(), "from_": frm, "to": to}, 200, _NO_STORE
        ips = inp.client.portal_settings
        body = B.client_summary(slug=slug, project_public_id=project.public_id,
                                client=inp.client, tuples=inp.tuples, tasks=inp.tasks,
                                epics=inp.epics, epic_ids=inp.epic_ids, rates=inp.rates,
                                show_amounts=ips.get("show_amounts") is True)
        return {**body, "from_": frm, "to": to}, 200, _NO_STORE

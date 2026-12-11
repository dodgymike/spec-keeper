"""Sprints (SPRINT-4): the HTTP surface over the sprint storage of SPRINT-3
(``SPRINTS_DEEPDIVE.md`` §4.2, §4.3, §5.1, §5.4).

* ``GET /projects/{slug}/sprints`` (read; paged; ``?state=``, ``?kind=``,
  ``?milestone=``), ``GET .../sprints/{key}`` (read; ``ETag``),
  ``POST .../sprints`` (write), ``PATCH .../sprints/{key}`` (write),
  ``POST .../sprints/{key}/start``, ``.../cancel`` and (SPRINT-9) ``.../close``
  (write; cancel and close sweep unfinished tasks to ``carry_over_to``,
  ``app/storage/sprint_close.py``). ``{key}`` is the sprint key or its
  ``public_id``.
* Permission (H-S8 A): every write needs ``write`` on the project; agents create
  and start sprints (R5). Off the client allow-list (404).
* Actors come from the verified token, never the body (unknown body fields are a
  422). ``If-Match`` is parsed to a bounded version before storage sees it.
* Conflicts with a reason carry a STRING ``code`` (``sprint_active_exists``,
  ``sprint_not_planned``, ``sprint_not_open``, ``sprint_is_backlog``,
  ``milestone_closed``), from the ``SprintConflict`` handler in ``create_app``.
* "The current sprint" is the ``kind=iteration`` sprint in ``active`` (or
  ``closing``): the backlog sprint is always ``state: active`` too, so
  ``?state=active`` alone also returns it. ``?kind=iteration`` excludes it.
"""
from __future__ import annotations

import dataclasses

from flask import current_app
from flask.views import MethodView
from flask_smorest import Blueprint

from ..helpers import (
    etag_headers,
    list_page_response,
    parsed_version_from_request,
    require_project_perm,
    verified_actor,
)
from ..schemas import (
    EpicOut, SprintActionIn, SprintCloseIn, SprintCloseOnlyIn, SprintCloseOut,
    SprintHistoryOut, SprintIn,
    SprintItemsQuery, SprintOut, SprintProgressOut,
    SprintPastMembersQuery, SprintPatch, SprintQuery, TaskListOut,
)
from ..storage import sprints as SP
from .milestones import ETAG_HEADER, LIST_HEADERS

blp = Blueprint(
    "sprints", __name__, url_prefix="/api/v1/projects/<slug>/sprints",
    description="Sprints (SPRINT-4): per-project iterations, one active at a time, "
                "plus the project's backlog sprint. Versioned: If-Match, 412 when stale.",
)

_OUT_MANY = SprintOut(many=True)
_STALE = ("If-Match is stale or not one version (`\"v<n>\"`). Nothing written; re-GET "
          "and retry.")
_RETRY = ("Always send If-Match so a retry can be classified: after a timeout or 5xx "
          "your first call may have landed. GET the sprint and decide by the outcome: "
          "the target state means it is done as you asked; planned at a higher version "
          "means someone changed it; `sprint_active_exists` naming another sprint is a "
          "real loss.")
_NF = "`Sprint not found.` (or the project)."


@blp.route("")
class Sprints(MethodView):
    @blp.arguments(SprintQuery, location="query")
    @blp.response(200, SprintOut(many=True), headers=LIST_HEADERS)
    def get(self, args, slug):
        """List the project's sprints, paged: the backlog sprint first, then by
        `start_date` and key. The current sprint is the iteration in state
        `active` or `closing`; `state` takes a comma-separated list, so
        `?state=active,closing&kind=iteration` returns it in one query."""
        require_project_perm(slug, "read")
        rows = current_app.storage.list_sprints(
            slug, state=args.get("state"), milestone=args.get("milestone"))
        if args.get("kind"):
            rows = [s for s in rows if s.kind == args["kind"]]
        offset, limit = args["offset"], args["limit"]
        return list_page_response(_OUT_MANY, rows[offset:offset + limit + 1], args,
                                  total=len(rows))

    @blp.arguments(SprintIn)
    @blp.response(201, SprintOut, headers=ETAG_HEADER)
    @blp.alt_response(200, schema=SprintOut, headers=ETAG_HEADER, description=(
        '`{"kind": "backlog"}`: the project\'s backlog sprint, created on first use; '
        "every call returns the same one."))
    @blp.alt_response(404, description="`Milestone not found.` (or the project).")
    @blp.alt_response(409, description=(
        "`Sprint '<key>' already exists.` (numeric code), or `code: milestone_closed`. "
        "After a timeout, GET the key and compare every field you sent "
        "(`created_by_sub` is per Cognito user, not per agent instance)."))
    def post(self, data, slug):
        """Create a `planned` iteration targeting an open milestone (write; agents
        included), or ensure the backlog sprint with `{"kind": "backlog"}`."""
        require_project_perm(slug, "write")
        sub, label = verified_actor()
        storage = current_app.storage
        kind = data.pop("kind")
        if kind == SP.KIND_BACKLOG:
            sp = storage.ensure_backlog_sprint(slug, actor_sub=sub, actor_label=label)
            return sp, 200, etag_headers(sp)
        sp = storage.create_sprint(slug, data, actor_sub=sub, actor_label=label)
        return sp, 201, etag_headers(sp)


@blp.route("/<key>")
class SprintItem(MethodView):
    @blp.response(200, SprintOut, headers=ETAG_HEADER)
    @blp.alt_response(404, description=_NF)
    def get(self, slug, key):
        """One sprint by key or public_id."""
        require_project_perm(slug, "read")
        sp = current_app.storage.get_sprint(slug, key)
        return sp, 200, etag_headers(sp)

    @blp.arguments(SprintPatch)
    @blp.response(200, SprintOut, headers=ETAG_HEADER)
    @blp.alt_response(404, description=_NF)
    @blp.alt_response(409, description=(
        "`code`: `sprint_not_open` (re-dating a closing, closed or cancelled sprint), "
        "`sprint_not_planned` (a milestone change after start), `sprint_is_backlog`, "
        "`milestone_closed`."))
    @blp.alt_response(412, description=_STALE)
    def patch(self, data, slug, key):
        """Update `name`, `goal`, `start_date`, `end_date` or `milestone`. Every
        update bumps `version`. Send `If-Match: "v<n>"`."""
        require_project_perm(slug, "write")
        expected = parsed_version_from_request()
        sp = current_app.storage.update_sprint(slug, key, data, expected_version=expected)
        return sp, 200, etag_headers(sp)


@blp.route("/<key>/start")
class SprintStart(MethodView):
    @blp.arguments(SprintActionIn, required=False)
    @blp.response(200, SprintOut, headers=ETAG_HEADER)
    @blp.alt_response(404, description=_NF)
    @blp.alt_response(409, description=(
        "`code: sprint_active_exists` (with `active_sprint`, the active sprint's key): "
        "the project already has an active sprint; at most one, also under a race. "
        "`code: sprint_not_planned`: the sprint is not planned (already started, "
        "cancelled or closed). `code: sprint_is_backlog`. " + _RETRY))
    @blp.alt_response(412, description=_STALE)
    def post(self, _body, slug, key):
        """`planned -> active`. No body. Send `If-Match: "v<n>"` so a retry cannot
        start a sprint someone else changed."""
        require_project_perm(slug, "write")
        expected = parsed_version_from_request()
        sp = current_app.storage.start_sprint(slug, key, expected_version=expected)
        return sp, 200, etag_headers(sp)


def _close_response(res):
    """200 when the sweep finished, 202 when it ran out of time (re-send)."""
    body = {**dataclasses.asdict(res.sprint), "carried": res.carried,
            "stayed_done": res.stayed_done, "stayed_excluded": res.stayed_excluded,
            "complete": res.complete}
    return body, 200 if res.complete else 202, etag_headers(res.sprint)


_SWEEP_422 = (
    "`code: carry_over_target_required`: unfinished work and no target (none sent, "
    "and the milestone does not have exactly one other planned sprint). "
    "`code: carry_over_target_invalid`: unknown sprint, or the sprint itself. "
    "Nothing written. Also any body field but `carry_over_to`.")


@blp.route("/<key>/close")
class SprintClose(MethodView):
    @blp.arguments(SprintCloseOnlyIn, required=False)
    @blp.response(200, SprintCloseOut, headers=ETAG_HEADER)
    @blp.alt_response(202, schema=SprintCloseOut, headers=ETAG_HEADER, description=(
        "The sweep ran out of time: the sprint is `closing`. Re-send the same request."))
    @blp.alt_response(404, description=_NF)
    @blp.alt_response(409, description=(
        "`code: sprint_not_active` (only an active sprint closes; also a close re-sent "
        "after it finished: GET it), `sprint_is_backlog`, `sprint_not_open` (the target "
        "is closing, closed or cancelled), `close_in_progress` (a different target than "
        "the recorded one, which is still open; with `carry_over_to`), "
        "`carry_over_cross_milestone` (the target is the backlog or in another "
        "milestone; re-send with `confirm_cross_milestone: true`; carries `carry_over_to`, "
        "`milestone`, `target_milestone`)."))
    @blp.alt_response(412, description=_STALE)
    @blp.alt_response(422, description=_SWEEP_422)
    @blp.alt_response(503, description=(
        "A transient conflict mid-sweep. What was carried is kept; re-send."))
    def post(self, body, slug, key):
        """`active -> closing -> closed` (SPRINT-9), releasing the project's active
        slot. Send `If-Match: "v<n>"` and optionally `{"carry_over_to": "<key>"}`.
        Unfinished tasks (not done, cancelled or superseded) move to the target,
        chunk by chunk, each bumping its version and writing a history interval;
        finished ones stay. An epic with a carried task joins the target. 202
        (`complete: false`): out of time, re-send the SAME request to resume (also
        after a 503 or a timeout); `If-Match` is not checked on a resume. A target
        outside the sprint's milestone (or the backlog) needs
        `"confirm_cross_milestone": true` on every send, resumes included."""
        require_project_perm(slug, "write")
        expected = parsed_version_from_request()
        res = current_app.storage.close_sprint(
            slug, key, (body or {}).get("carry_over_to"), expected_version=expected,
            confirm_cross_milestone=bool((body or {}).get("confirm_cross_milestone")))
        return _close_response(res)



@blp.route("/<key>/cancel")
class SprintCancel(MethodView):
    @blp.arguments(SprintCloseIn, required=False)
    @blp.response(200, SprintCloseOut, headers=ETAG_HEADER)
    @blp.alt_response(202, schema=SprintCloseOut, headers=ETAG_HEADER, description=(
        "The sweep ran out of time: the sprint is `cancelled` with unfinished tasks "
        "left. Re-send the same request."))
    @blp.alt_response(404, description=_NF)
    @blp.alt_response(409, description=(
        "`code: sprint_not_planned` (only a planned sprint can be cancelled; also a "
        "cancel re-sent after it finished), `sprint_is_backlog`, `sprint_not_open` (the "
        "target), `close_in_progress`. " + _RETRY))
    @blp.alt_response(412, description=_STALE)
    @blp.alt_response(422, description=_SWEEP_422)
    @blp.alt_response(503, description=(
        "A transient conflict mid-sweep. What was carried is kept; re-send."))
    def post(self, body, slug, key):
        """`planned -> cancelled`, then its unfinished tasks move to
        `carry_over_to` like a close (`left_reason: sprint_cancelled`); finished
        ones stay. Send `If-Match: "v<n>"`. 202 (`complete: false`): re-send the
        SAME request to finish; `If-Match` is not checked on a resume."""
        require_project_perm(slug, "write")
        expected = parsed_version_from_request()
        res = current_app.storage.cancel_sprint(
            slug, key, expected_version=expected,
            carry_over_to=(body or {}).get("carry_over_to"))
        return _close_response(res)



@blp.route("/<key>/history")
class SprintHistory(MethodView):
    @blp.arguments(SprintPastMembersQuery, location="query")
    @blp.response(200, SprintHistoryOut(many=True), headers=LIST_HEADERS)
    @blp.alt_response(404, description="No such sprint.")
    def get(self, flt, slug, key):
        """Past members of a sprint (SPRINT-7): every CLOSED interval of a task
        or epic in it, by ``left_at``. Current members are not listed (see the
        task list's sprint filter). ``kind`` narrows to tasks or epics;
        ``start``/``end`` bound ``left_at``. On DynamoDB this reads a secondary
        index, so a move made a moment ago can be missing briefly (Postgres is
        immediate). Paginated: ``X-Has-More``, ``Link``, ``X-Total-Count``."""
        from .tasks import sprint_history_page
        require_project_perm(slug, "read")
        page = current_app.storage.list_sprint_past_members(
            slug, key, entity_type=flt.get("kind"), start=flt.get("start"),
            end=flt.get("end"), limit=flt["limit"] + 1, offset=flt["offset"])
        return sprint_history_page(slug, page.items, flt, total=page.total, sliced=True)


@blp.route("/<key>/items")
class SprintItems(MethodView):
    @blp.arguments(SprintItemsQuery, location="query")
    @blp.response(200, TaskListOut(many=True), headers=LIST_HEADERS, description=(
        "kind=task (default): task-list rows (TaskListOut), the same rows and order as "
        "GET .../tasks?sprint=<key>. kind=epic: epic rows (EpicOut), in epic-list order."))
    @blp.alt_response(404, description="No such sprint.")
    def get(self, flt, slug, key):
        """The CURRENT members of a sprint (SPRINT-8), paged with ``Link`` /
        ``X-Has-More`` / ``X-Total-Count``. ``kind=task`` (default) returns the
        task-list projection (no notes/commits) and takes ``status``;
        ``kind=epic`` returns epic rows. Strongly consistent on both backends
        (DynamoDB reads the sprint's base-table pointers, then batch-gets the
        task items, and reads the epics with a consistent read). Past members:
        ``GET .../sprints/{key}/history``."""
        require_project_perm(slug, "read")
        # The resolved public_id, never the key: a legacy sprint keyed `none` or
        # `active` must not turn into the filter keyword (data-reviewer P2-1).
        sprint_id = current_app.storage.get_sprint(slug, key).public_id
        if flt["kind"] == "epic":
            epics = current_app.storage.list_sprint_epics(slug, sprint_id)
            offset, limit = flt["offset"], flt["limit"]
            return list_page_response(EpicOut(many=True), epics[offset:offset + limit + 1],
                                      flt, total=len(epics))
        q = {"sprint": sprint_id, "offset": flt["offset"], "limit": flt["limit"] + 1}
        if flt.get("status"):
            q["status"] = flt["status"]
        page = current_app.storage.list_tasks_page(slug, q)
        return list_page_response(TaskListOut(many=True), page.items, flt, total=page.total)


@blp.route("/<key>/progress")
class SprintProgress(MethodView):
    @blp.response(200, SprintProgressOut)
    @blp.alt_response(404, description=_NF)
    @blp.alt_response(429, description="Progress rate limit (30 a minute per person by "
                                       "default, shared with the milestone route); see "
                                       "Retry-After.")
    @blp.alt_response(503, description="Throttled or kept changing during the read; retry.")
    def get(self, slug, key):
        """The sprint's own counts (its CURRENT tasks) and, for an iteration, its
        milestone's progress (SPRINT-10; the same body as
        `GET /milestones/{key}/progress`, `milestone_progress`; null for the
        backlog). The sprint's counts equal its `by_sprint` row. Strongly
        consistent on both backends; do not poll it (see the milestone route)."""
        require_project_perm(slug, "read")
        from .milestones import progress_throttle
        progress_throttle()
        return current_app.storage.sprint_progress(slug, key)

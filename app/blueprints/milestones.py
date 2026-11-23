"""Milestones (SPRINT-4): the HTTP surface over the milestone storage of SPRINT-2
(``SPRINTS_DEEPDIVE.md`` §4.1, §5.1, §5.4).

* ``GET /projects/{slug}/milestones`` (read; paged, ``?state=``),
  ``GET .../milestones/{key}`` (read; ``ETag``), ``POST .../milestones`` (write),
  ``PATCH .../milestones/{key}`` (write; ``If-Match`` -> 412),
  ``GET .../milestones/{key}/progress`` (read; SPRINT-10). ``{key}`` is the
  milestone key or its ``public_id``.
* Permission (H-S8 A): every write needs ``write`` on the project, so agents in
  ``spec-writers`` plan milestones too. Off the client allow-list (404).
* ``created_by_sub``/``created_by_label`` come from the verified token
  (``helpers.verified_actor``), never the body; the body schema RAISEs on any
  unknown field, so a body ``created_by_*`` is a 422.
* ``If-Match`` is parsed to a bounded version (``parsed_version_from_request``)
  before storage sees it. No delete: close it (``state: closed``), refused with
  409 ``milestone_has_open_sprints`` while a sprint still targets it.
"""
from __future__ import annotations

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
from ..schemas import (MilestoneIn, MilestoneOut, MilestonePatch, MilestoneProgressOut,
                       MilestoneQuery)

blp = Blueprint(
    "milestones", __name__, url_prefix="/api/v1/projects/<slug>/milestones",
    description="Milestones (SPRINT-4): per-project targets that sprints aim at. "
                "Versioned: If-Match on PATCH, 412 when stale.",
)

LIST_HEADERS = {
    "X-Has-More": {"description": '"true" when more rows exist beyond this page. Follow '
                                  "`Link`.", "schema": {"type": "string", "enum": ["true", "false"]}},
    "X-Total-Count": {"description": "Rows matching the query, all pages.",
                      "schema": {"type": "string"}},
    "Link": {"description": 'Relative next-page link (rel="next"); only when X-Has-More is '
                            '"true".', "schema": {"type": "string"}},
}
ETAG_HEADER = {"ETag": {"description": 'The version, e.g. "v3"; send it back as If-Match.',
                        "schema": {"type": "string"}}}
_OUT_MANY = MilestoneOut(many=True)
_NF = "`Milestone not found.` (or the project)."


@blp.route("")
class Milestones(MethodView):
    @blp.arguments(MilestoneQuery, location="query")
    @blp.response(200, MilestoneOut(many=True), headers=LIST_HEADERS)
    def get(self, args, slug):
        """List the project's milestones by key, paged; optionally one `state`."""
        require_project_perm(slug, "read")
        rows = current_app.storage.list_milestones(slug, state=args.get("state"))
        offset, limit = args["offset"], args["limit"]
        return list_page_response(_OUT_MANY, rows[offset:offset + limit + 1], args,
                                  total=len(rows))

    @blp.arguments(MilestoneIn)
    @blp.response(201, MilestoneOut, headers=ETAG_HEADER)
    @blp.alt_response(409, description=(
        "`Milestone '<key>' already exists.` Of concurrent creates of one key exactly "
        "one wins. After a timeout, GET the key and compare every field you sent before "
        "treating a 409 as someone else's (`created_by_sub` is per Cognito user, not "
        "per agent instance)."))
    def post(self, data, slug):
        """Create a milestone (write; agents included). The creator is the verified
        caller, never the body."""
        require_project_perm(slug, "write")
        sub, label = verified_actor()
        ms = current_app.storage.create_milestone(slug, data, actor_sub=sub, actor_label=label)
        return ms, 201, etag_headers(ms)


@blp.route("/<key>")
class MilestoneItem(MethodView):
    @blp.response(200, MilestoneOut, headers=ETAG_HEADER)
    @blp.alt_response(404, description=_NF)
    def get(self, slug, key):
        """One milestone by key or public_id."""
        require_project_perm(slug, "read")
        ms = current_app.storage.get_milestone(slug, key)
        return ms, 200, etag_headers(ms)

    @blp.arguments(MilestonePatch)
    @blp.response(200, MilestoneOut, headers=ETAG_HEADER)
    @blp.alt_response(404, description=_NF)
    @blp.alt_response(409, description=(
        "`code: milestone_has_open_sprints`: closing it while a planned, active or "
        "closing sprint targets it. Close or cancel the sprint first."))
    @blp.alt_response(412, description=(
        "If-Match is stale or not one version (`\"v<n>\"`). Nothing written; re-GET "
        "and retry."))
    def patch(self, data, slug, key):
        """Update `title`, `description`, `due_date` or `state`. Every update bumps
        `version`. Send `If-Match: "v<n>"`; without it the update is unconditional."""
        require_project_perm(slug, "write")
        expected = parsed_version_from_request()
        ms = current_app.storage.update_milestone(slug, key, data, expected_version=expected)
        return ms, 200, etag_headers(ms)


@blp.route("/<key>/progress")
class MilestoneProgress(MethodView):
    @blp.response(200, MilestoneProgressOut)
    @blp.alt_response(404, description=_NF)
    @blp.alt_response(429, description="Progress rate limit (30 a minute per person by "
                                       "default); see Retry-After.")
    @blp.alt_response(503, description="Throttled or kept changing during the read; retry.")
    def get(self, slug, key):
        """How far the milestone is (SPRINT-10; H-S1 A, H-S2 A): every task whose
        CURRENT sprint targets it, counted. `percent_done` = done / (total -
        excluded); `by_sprint` splits it per sprint. Computed on read, strongly
        consistent on both backends. About 0.5 KB per sprint, but on DynamoDB it
        reads about one unit per task in scope: call it at most once per page
        load, never on a timer; a live view can add up its delta-synced task
        rows instead."""
        require_project_perm(slug, "read")
        progress_throttle()
        return current_app.storage.milestone_progress(slug, key)


def progress_throttle() -> None:
    """SPRINT-10 (reliability P2-1): a per-person budget on the progress reads,
    which read about one unit per task in scope, on top of the API-wide one.
    The ``reports._throttle`` store and fail-open rules, its own ``progress#``
    key space; 429 with ``Retry-After``."""
    from flask_smorest import abort

    from ..api_ratelimit import check_rate_limit
    from ..helpers import current_identity
    cfg = current_app.config
    limited, retry_after = check_rate_limit({
        "API_RATELIMIT_TABLE": cfg.get("API_RATELIMIT_TABLE"),
        "AWS_REGION": cfg.get("AWS_REGION"),
        "DYNAMODB_ENDPOINT_URL": cfg.get("DYNAMODB_ENDPOINT_URL"),
        "API_RATELIMIT_MAX": cfg.get("PROGRESS_RATELIMIT_MAX", 30),
        "API_RATELIMIT_WINDOW_S": cfg.get("PROGRESS_RATELIMIT_WINDOW_S", 60),
    }, (current_identity() or {}).get("sub"), key_prefix="progress#")
    if limited:
        abort(429, message="Progress rate limit exceeded; slow down.",
              headers={"Retry-After": str(retry_after)})

"""Reports (BILLING-5): tracked time and time-in-status, with money, per client,
project, epic, task or person.

  * ``GET /projects/{slug}/reports``   one project
  * ``GET /reports``                   every project you are a member of

Query (``schemas.ReportQuery``): ``from``, ``to`` (UTC dates, ``to`` inclusive,
at most 366 days), ``group_by`` (``client`` default, ``project``, ``epic``,
``task``, ``principal``), ``include`` (``tracked`` default, ``status``) and
``format`` (``json`` default, ``csv``).

WHO (decisions H1, H3, 7dd9ba19, ACCESS-11). Both routes sit behind
``helpers.guard_own_time_blueprint``: a verified Cognito sub (else 401), a HUMAN
caller (``spec-humans``; an agent gets the missing-project 404 on the project
route and 403 on ``/reports``), and on the project route a membership of the
project, with NO global-admin bypass, else the missing-project 404,
byte-identical. Then, per project:

  * with billing (``helpers.project_money_visible``: a human manager or billing
    member): everyone's time, ``status`` if asked, and money. View ``billing``.
  * without it (staff, readers, writers): ONLY your own tracked time (the
    person filter is forced to your verified sub), no money, no
    time-in-status and no per-person grouping (asking for either is 403).
    View ``own``.

Clients see nothing here (H3): a client token is confined to the
``CLIENT_ALLOWED_ENDPOINTS`` allow-list before routing and gets the unknown-URL
404 on both routes.

``/reports`` covers the projects you hold billing on, when there is at least
one (view ``billing``); otherwise every project you are a member of, with your
own tracked time only (view ``own``). The response's ``projects`` names them.
Its money is shown only through ``helpers.declare_money_projects``, i.e. only
while you hold billing on EVERY project it covers.

Money is computed once, in ``app/billing.py``, over the storage layer's
``report_tuples`` (BILLING-4) and ``list_rates`` (BILLING-2), and every money
field is marked and stripped at dump time (4410e910). The CSV is rendered from
the dumped JSON, so it can never hold a field the dump stripped.

Limits: one ``report.Budget`` (20,000 source items) per request, shared by
every project of a cross-project report; at most 10,000 rows, 20 projects,
``billing.MAX_RESPONSE_BYTES`` of escaped envelope and
``billing.REPORT_DEADLINE_S`` of wall clock. Past any of them: 422 ``code:
"report_too_large"``, never a partial or truncated report. Each caller may run
``REPORT_RATELIMIT_MAX`` reports per ``REPORT_RATELIMIT_WINDOW_S`` (429 with
``Retry-After``; off unless ``API_RATELIMIT_TABLE`` is set, and fails open).
Every report served logs one JSON line ``{"report_event": "served", ...}``
(duration, rows, source items, bytes); a refused one logs ``too_large``.
"""
from __future__ import annotations

import json
import logging
import time
from datetime import datetime, time as dtime, timedelta, timezone

from flask import Response, current_app
from flask.views import MethodView
from flask_smorest import Blueprint, abort

from .. import billing as B
from ..helpers import (
    declare_money_projects,
    guard_own_time_blueprint,
    own_time_sub,
    project_money_visible,
)
from ..schemas import ReportOut, ReportQuery
from ..storage import report as RP
from ..storage.errors import NotFound, ReportTooLarge

_log = logging.getLogger(__name__)

blp = guard_own_time_blueprint(Blueprint(
    "reports", __name__, url_prefix="/api/v1",
    description="Reports: time and money per client, project, epic, task or person. "
                "Your own tracked time without billing; everything with billing."))

_NEEDS_BILLING = ("Time-in-status and per-person reports need billing on the project; "
                  "without it a report shows only your own tracked time.")
_ERRORS = {
    401: "No verified person (API keys and open mode carry no identity).",
    403: "No billing for `status` or `group_by=principal`; or an agent on /reports.",
    404: "Project missing, or you are not a human member of it.",
    422: "Bad query, or `code: report_too_large`.",
    429: "Report rate limit; see Retry-After.",
}


def _doc(fn):
    for status, text in _ERRORS.items():
        fn = blp.alt_response(status, description=text)(fn)
    return fn


def _throttle(sub: str) -> None:
    """Per-person report budget, on top of the API-wide one (SEC-DOS-2): a
    report reads far more than an ordinary call. Same store and fail-open rules
    as ``api_ratelimit.check_rate_limit``, its own ``report#`` key space."""
    from ..api_ratelimit import check_rate_limit
    cfg = current_app.config
    limited, retry_after = check_rate_limit({
        "API_RATELIMIT_TABLE": cfg.get("API_RATELIMIT_TABLE"),
        "AWS_REGION": cfg.get("AWS_REGION"),
        "DYNAMODB_ENDPOINT_URL": cfg.get("DYNAMODB_ENDPOINT_URL"),
        "API_RATELIMIT_MAX": cfg.get("REPORT_RATELIMIT_MAX", 30),
        "API_RATELIMIT_WINDOW_S": cfg.get("REPORT_RATELIMIT_WINDOW_S", 60),
    }, sub, key_prefix="report#")
    if limited:
        abort(429, message="Report rate limit exceeded; slow down.",
              headers={"Retry-After": str(retry_after)})


def _range(args):
    start = datetime.combine(args["from_"], dtime.min, tzinfo=timezone.utc)
    end = datetime.combine(args["to"] + timedelta(days=1), dtime.min, tzinfo=timezone.utc)
    return start, end


def _context(slug: str, tuples, *, priced: bool, group_by: str, budget,
             client_rates: dict) -> B.ProjectContext:
    """The reads pricing and labels need, after the tuples: the project, its
    clients attached NOW, its epics (rates are keyed by epic public id), its
    rates and its attached clients' rates (priced only; a client's rates are
    read once per request, ``client_rates``), and member names
    (``group_by=principal`` only, which needs billing). Every row these return
    counts toward the request's ``budget`` too, so no read is unbounded."""
    st = current_app.storage
    proj = st.get_project(slug)
    ctx = B.ProjectContext(slug=slug, name=proj.name, public_id=proj.public_id)
    if not tuples:
        return ctx
    if priced or group_by == B.GROUP_CLIENT:
        clients = st.list_project_clients(slug)
        budget.take(len(clients), project=slug)
        ctx.clients = {c.public_id: c for c in clients}
    if priced or group_by == B.GROUP_EPIC:
        epics = st.list_epics(slug)
        budget.take(len(epics), project=slug)
        ctx.epic_ids = {e.key: e.public_id for e in epics}
        ctx.epic_titles = {e.key: e.title for e in epics}
    if priced:
        rows = list(st.list_rates(project=slug))
        budget.take(len(rows), project=slug)
        used = {ctx.client_of(t) for t in tuples if not t.open} - {None}
        for cid in sorted(used):
            if cid not in client_rates:
                client_rates[cid] = list(st.list_rates(client_id=cid))
                budget.take(len(client_rates[cid]), project=slug)
            rows.extend(client_rates[cid])
        ctx.rates = B.RateIndex(rows)
    if group_by == B.GROUP_PRINCIPAL:
        members = st.list_members(slug)
        budget.take(len(members), project=slug)
        ctx.member_names = {m.principal_sub: m.principal_name for m in members}
    return ctx


def _check_deadline(t0: float, slugs) -> None:
    if time.monotonic() - t0 > B.REPORT_DEADLINE_S:
        _too_large("This report took too long to build. Narrow the date range, "
                   "group by a coarser field, or report on fewer projects.", slugs)


def _run(args, slugs, *, billing: bool, sub: str, cross: bool, t0: float):
    """Build, dump and serialise one report over ``slugs``. ``billing`` means
    the caller holds billing on EVERY one of them (the route checked). On the
    cross-project route a project deleted mid-request is left out (and out of
    ``projects``), as the membership pre-filter would have done."""
    group_by, include, fmt = args["group_by"], args["include"], args["format"]
    if not billing and (group_by == B.GROUP_PRINCIPAL or RP.KIND_STATUS in include):
        abort(403, message=_NEEDS_BILLING)
    if len(slugs) > B.MAX_REPORT_PROJECTS:
        _too_large(f"This report would cover more than {B.MAX_REPORT_PROJECTS} projects. "
                   "Report on one project at a time.", slugs)
    start, end = _range(args)
    now = datetime.now(timezone.utc)
    budget = RP.Budget()
    projects, covered, client_rates = [], [], {}
    st = current_app.storage
    for slug in slugs:
        _check_deadline(t0, slugs)
        try:
            tuples = st.report_tuples(
                slug, start=start, end=end, include=include if billing else {RP.KIND_TRACKED},
                principal_sub=None if billing else sub, now=now, budget=budget)
            if not billing:  # belt and braces: a non-billing report is only YOUR time
                tuples = [t for t in tuples
                          if t.kind == RP.KIND_TRACKED and t.principal_sub == sub]
            ctx = _context(slug, tuples, priced=billing, group_by=group_by, budget=budget,
                           client_rates=client_rates)
        except NotFound:
            if not cross:
                raise
            continue  # deleted since the membership read: not covered
        projects.append((ctx, tuples))
        covered.append(slug)
    _check_deadline(t0, slugs)
    body = B.aggregate(projects, group_by=group_by, priced=billing)
    if len(body["rows"]) > B.MAX_REPORT_ROWS:
        _too_large(f"This report would have more than {B.MAX_REPORT_ROWS} rows. Group by "
                   "a coarser field (client, project or epic) or narrow the date range.",
                   slugs)
    body.update(
        range={"from_": args["from_"], "to": args["to"], "start": start,
               "end": max(start, min(end, now))},
        generated_at=now, view="billing" if billing else "own", group_by=group_by,
        include=sorted(include if billing else {RP.KIND_TRACKED}), projects=covered,
        rounding=B.ROUNDING, truncated=False)
    _check_deadline(t0, slugs)
    dumped = ReportOut().dump(body)
    if fmt == "csv":
        data = B.to_csv(dumped, group_by).encode("utf-8")
        name = f"report-{slugs[0] if (len(slugs) == 1 and not cross) else 'all'}"
        resp_kw = {"mimetype": "text/csv", "headers": {
            "Content-Disposition":
                f'attachment; filename="{name}-{args["from_"]}-{args["to"]}.csv"',
            "Cache-Control": "private, no-store"}}
    else:
        data = json.dumps(dumped, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        resp_kw = {"mimetype": "application/json",
                   "headers": {"Cache-Control": "private, no-store"}}
    envelope = B.envelope_bytes(data)
    if envelope > B.MAX_RESPONSE_BYTES:
        _too_large("This report is too large to return. Group by a coarser field or "
                   "narrow the date range.", slugs)
    _log.info("%s", json.dumps({
        "report_event": "served", "projects": len(covered), "cross": cross,
        "view": "billing" if billing else "own", "group_by": group_by,
        "include": sorted(include if billing else {RP.KIND_TRACKED}),
        "days": (args["to"] - args["from_"]).days + 1,
        "format": fmt, "rows": len(body["rows"]), "source_items": budget.used,
        "bytes": len(data), "envelope_bytes": envelope,
        "duration_ms": round((time.monotonic() - t0) * 1000)}))
    return Response(data, status=200, **resp_kw)


def _too_large(message: str, slugs) -> None:
    _log.warning("%s", json.dumps({"report_event": "too_large", "projects": len(slugs),
                                   "reason": message.split(".")[0]}))
    raise ReportTooLarge(message)


@blp.route("/projects/<slug>/reports")
class ProjectReport(MethodView):
    @blp.arguments(ReportQuery, location="query", as_kwargs=False)
    @blp.response(200, ReportOut)
    @_doc
    def get(self, args, slug):
        """A report on one project (JSON or CSV). With billing: everyone's time
        and money; without: your own tracked time only."""
        t0 = time.monotonic()
        sub = own_time_sub()
        _throttle(sub)
        return _run(args, [slug], billing=project_money_visible(slug), sub=sub, cross=False,
                    t0=t0)


@blp.route("/reports")
class CrossProjectReport(MethodView):
    @blp.arguments(ReportQuery, location="query", as_kwargs=False)
    @blp.response(200, ReportOut)
    @_doc
    def get(self, args):
        """A report across your projects: those you hold billing on (with money),
        or, holding billing on none, every project you are a member of (your own
        tracked time only)."""
        t0 = time.monotonic()
        sub = own_time_sub()
        _throttle(sub)
        st = current_app.storage
        memberships = sorted({m.project_slug for m in st.list_projects_for_principal(sub)})
        if len(memberships) > B.MAX_REPORT_PROJECTS:  # before any per-project read
            _too_large(f"This report would cover more than {B.MAX_REPORT_PROJECTS} projects. "
                       "Report on one project at a time.", memberships)
        slugs = []
        for slug in memberships:
            # The list may lag a removal (a GSI on DynamoDB): re-read by key. It
            # may also lag an ADD by about a second there; a re-run shows it.
            try:
                if st.get_membership(slug, sub) is None:
                    continue
            except NotFound:
                continue  # project deleted since
            slugs.append(slug)
        billed = [s for s in slugs if project_money_visible(s)]
        if billed:
            if not declare_money_projects(billed):  # pragma: no cover - same cache
                abort(503, message="Backend temporarily unavailable.")
            return _run(args, billed, billing=True, sub=sub, cross=True, t0=t0)
        return _run(args, slugs, billing=False, sub=sub, cross=True, t0=t0)

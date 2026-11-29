"""Agent-run telemetry ingestion (TELEM-2): the write half of "agent-run v1".

The contract is ``DECISIONS.md`` (TELEM-1, 2026-11-21); the storage rules are
``app/storage/agent_runs.py``. The READ routes (CCPLUGIN-12/13) are at the end:
the list, the detail view, the O-T4 ``ack`` and the summary; their shared rules
are ``app/telemetry.py``.

* **Agents only.** ``helpers.require_agent_writer`` is the one gate: humans 403,
  clients the confinement 404 (no route here joins ``CLIENT_ALLOWED_ENDPOINTS``),
  shared API_KEYS mode 403. The run owner is the VERIFIED token's ``sub``.
* **The gate and the size cap run in ``before_request``**, before the body is
  parsed, so a caller who may not write learns nothing from a 422.
* **Cumulative SET with a monotonic seq**, idempotent by construction: no
  ``Idempotency-Key`` is read or stored, no event is emitted, no body is logged.
* **The response never carries tokens or money**: ``{run_id, seq, status,
  applied, prompt_stored}``, seq and status as STORED after the post.
* **Reads (CCPLUGIN-12/13, H-P3)**: list, detail and summary are for human
  project members (``helpers.require_run_reader``; an agent 403, a client the
  confinement 404, a non-member the missing-project 404). Tokens, cost, producer
  cost, prompt hash/length, human-wait time and the run owner are
  ``money_field``s: ABSENT without billing on the project, and the price table
  is not even read then. ``.../ack`` is the producer's own ``{seq, status}``
  (agents only, through the writer gate; another principal's run is 404).
"""
from __future__ import annotations

import functools
import json
import time

from flask import Response, current_app, g, request
from flask.views import MethodView
from flask_smorest import Blueprint, abort
from marshmallow import ValidationError

from .. import telemetry as TM
from ..billing import MAX_RESPONSE_BYTES
from ..helpers import (
    RUN_READ_HUMANS_ONLY,
    list_page_response,
    require_agent_writer,
    require_run_reader,
    response_may_carry_money,
)
from ..models import utcnow
from ..schemas import (
    AgentRunAckOut,
    AgentRunBatchIn,
    AgentRunBatchOut,
    AgentRunDetailOut,
    AgentRunIn,
    AgentRunOut,
    AgentRunQuery,
    AgentRunSummaryOut,
    AgentRunSummaryQuery,
    AgentRunWriteOut,
)
from ..storage import agent_runs as AR
from ..storage import model_prices as MP
from ..storage.errors import BackendUnavailable, NotFound, RunFrozen, RunReadTooLarge

#: One schema instance for every run of a batch (building one per run costs
#: ~0.8 ms of nested-schema setup; performance-reviewer).
_RUN_SCHEMA = AgentRunIn()

#: Batch wall-clock budget: the Lambda timeout is 15 s and a kill there loses
#: every outcome, so stop before it with per-run 503 ``deadline``.
BATCH_DEADLINE_S = 10.0

_LIST_HEADERS = {
    "X-Has-More": {"description": '"true" when more runs exist beyond this page. Follow '
                                  "`Link`.", "schema": {"type": "string", "enum": ["true", "false"]}},
    "Link": {"description": 'Relative next-page link (rel="next").', "schema": {"type": "string"}},
}
_RUN_OUT_MANY = AgentRunOut(many=True)
_SUMMARY_OUT = AgentRunSummaryOut()

blp = Blueprint(
    "telemetry", __name__, url_prefix="/api/v1/projects/<slug>/agent-runs",
    description=(
        "Agent-run telemetry (contract agent-run/1). Writes: agents only; each post "
        "carries the run's cumulative totals and a monotonic seq, so retries never "
        "double-count, and the response carries no tokens and no money. Reads (list, "
        "detail, summary): human project members; tokens, cost and prompt data only "
        "with billing. ack: an agent's own run, seq and status only."
    ),
)


def _bounded_read(fn):
    """A read's wall-clock budget (``agent_runs.READ_DEADLINE_S``, checked
    before every storage call by both adapters) and its failure shapes: a
    storage fault or the deadline is a 503 with ``Retry-After``, never an API
    Gateway 5xx after the Lambda timeout (reliability-reviewer). One JSON log
    line per refused read (``agent_run_read_event``)."""
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        AR.set_deadline(time.monotonic() + AR.READ_DEADLINE_S)
        try:
            return fn(*args, **kwargs)
        except RunReadTooLarge:
            current_app.logger.warning(json.dumps(
                {"agent_run_read_event": "too_many_runs", "path": request.path}, sort_keys=True))
            raise
        except BackendUnavailable as exc:
            current_app.logger.error(json.dumps(
                {"agent_run_read_event": "unavailable", "path": request.path,
                 "error": type(exc).__name__}, sort_keys=True))
            abort(503, message="Backend temporarily unavailable; retry.",
                  headers={"Retry-After": "5"})
        finally:
            AR.set_deadline(None)
    return wrapper


@blp.before_request
def _gate_and_cap():
    if request.method == "OPTIONS":
        return None  # a CORS preflight carries no body and no credentials
    slug = (request.view_args or {}).get("slug")
    if request.method != "POST":
        # Fail closed: every non-POST is a read; only the ack takes the writer gate.
        rule = request.url_rule.rule if request.url_rule is not None else ""
        if rule.endswith("/ack"):
            g.agent_run_owner = require_agent_writer(slug)
        else:
            require_run_reader(slug)
        return None
    g.agent_run_owner = require_agent_writer(slug)
    limit = (AR.MAX_BATCH_BYTES if request.path.rstrip("/").endswith("/batch")
             else AR.MAX_RUN_BYTES)
    size = request.content_length
    if size is None:
        size = len(request.get_data(cache=True))
    if size > limit:
        abort(413, message=f"Request body over {limit} bytes.")


def _write(scope, data: dict, now) -> AR.WriteResult:
    record = AR.normalise(data, now=now)
    record["run_id"] = data["run_id"]
    return current_app.storage.upsert_agent_run(
        scope, record, agent_sub=g.agent_run_owner, now=now)


@blp.route("")
class AgentRuns(MethodView):
    @blp.arguments(AgentRunIn)
    @blp.response(200, AgentRunWriteOut)
    @blp.alt_response(201, schema=AgentRunWriteOut, description="The run was created.")
    @blp.alt_response(404, description="Project not found, or the run belongs to another principal.")
    @blp.alt_response(409, description="code=run_frozen: a higher seq after the run was closed. "
                                       "Permanent: drop the post.")
    @blp.alt_response(413, description="Body over 64 KiB.")
    def post(self, data, slug):
        """Report one agent run (cumulative SET; agents only).

        201 creates the run, 200 replaces it (``applied: true``) or changes
        nothing (``applied: false``: an equal or lower seq, a safe retry)."""
        now = utcnow()
        scope = current_app.storage.agent_run_scope(slug)
        res = _write(scope, data, now)
        return res.body(), res.status_code

    @blp.arguments(AgentRunQuery, location="query")
    @blp.response(200, AgentRunOut(many=True), headers=_LIST_HEADERS)
    @blp.alt_response(403, description="An agent, or shared API_KEYS mode: `" +
                      RUN_READ_HUMANS_ONLY + "`")
    @blp.alt_response(404, description="Project not found (or not a member).")
    @blp.alt_response(422, description="code=too_many_runs: over 5,000 runs would be read "
                                       "for this page. Narrow from/to.")
    def get(self, args, slug):
        """List agent runs, newest first (started_at, then run_id, descending).

        Filters: ``task`` (full public_id), ``epic`` (the task's epic NOW),
        ``agent`` (agent_label), ``model``, ``from``/``to`` (started_at,
        half-open). Paged by ``limit``/``offset``: follow ``Link`` while
        ``X-Has-More`` is true. Human project members only. Tokens, cost,
        producer cost, prompt hash/length, human_wait_seconds and agent_sub
        appear only with billing on the project."""
        return _list(args, slug)


@_bounded_read
def _list(args, slug):
    flt = TM.RunFilter(task=args.get("task"), epic=args.get("epic"),
                       agent=args.get("agent"), model=args.get("model"),
                       start=args.get("start"), end=args.get("end"))
    items = TM.list_runs(current_app.storage, slug, flt,
                         limit=args["limit"], offset=args["offset"])
    book = _book()
    views = [TM.run_view(r, book=book) for r in items]
    link = {k: v for k, v in (("task", flt.task), ("epic", flt.epic),
                              ("agent", flt.agent), ("model", flt.model),
                              ("from", _iso(flt.start)), ("to", _iso(flt.end)))
            if v is not None}
    link.update(limit=args["limit"], offset=args["offset"])
    return list_page_response(_RUN_OUT_MANY, views, link)


def _canonical(v: str) -> bool:
    import uuid
    try:
        return str(uuid.UUID(v)) == v
    except (ValueError, AttributeError, TypeError):
        return False


def _too_big(item) -> bool:
    return len(json.dumps(item, separators=(",", ":")).encode("utf-8")) > AR.MAX_RUN_BYTES


@blp.route("/batch")
class AgentRunBatch(MethodView):
    @blp.arguments(AgentRunBatchIn)
    @blp.response(200, AgentRunBatchOut)
    @blp.alt_response(413, description="Body over 256 KiB.")
    @blp.alt_response(503, description="The first run faulted or hit the deadline; retry.")
    def post(self, data, slug):
        """Report 1-25 agent runs; one outcome per run, in order.

        Each run is validated and written independently. The batch stops at the
        first storage fault or after 10 s: that run gets 503
        ``backend_unavailable`` and every later one 503 ``not_attempted`` or
        ``deadline`` (all retryable). If the first run faulted, the whole
        response is 503."""
        start = time.monotonic()
        AR.set_deadline(start + BATCH_DEADLINE_S)
        try:
            return self._batch(data, slug, start)
        finally:
            AR.set_deadline(None)  # never leak into a later request on this app context

    @staticmethod
    def _batch(data, slug, start):
        now = utcnow()
        scope = current_app.storage.agent_run_scope(slug)
        results, stop = [], None
        for i, item in enumerate(data["runs"]):
            rid = item.get("run_id")
            if not (isinstance(rid, str) and _canonical(rid)):
                rid = None  # never echo arbitrary caller text back
            out = {"index": i, "run_id": rid}
            if stop is None and time.monotonic() - start > BATCH_DEADLINE_S:
                stop = "deadline"
            if stop is not None:
                results.append({**out, "status_code": 503, "code": stop,
                                "message": "Not attempted; retry."})
                continue
            if _too_big(item):
                results.append({**out, "status_code": 413, "code": "too_large",
                                "message": f"Run over {AR.MAX_RUN_BYTES} bytes."})
                continue
            try:
                run = _RUN_SCHEMA.load(item)
            except ValidationError as exc:
                results.append({**out, "status_code": 422, "code": "invalid",
                                "message": "Invalid run.", "errors": exc.messages})
                continue
            try:
                res = _write(scope, run, now)
            except NotFound:
                results.append({**out, "status_code": 404, "code": "not_found",
                                "message": AR.RUN_NOT_FOUND})
                continue
            except RunFrozen as exc:
                results.append({**out, "status_code": 409, "code": exc.code,
                                "message": str(exc)})
                continue
            except AR.DeadlineExceeded:
                results.append({**out, "status_code": 503, "code": "deadline",
                                "message": "Not attempted; retry."})
                stop = "deadline"
                continue
            except BackendUnavailable as exc:
                current_app.logger.error("agent-run batch: backend unavailable: %s", exc)
                results.append({**out, "status_code": 503, "code": "backend_unavailable",
                                "message": "Backend temporarily unavailable."})
                stop = "not_attempted"
                continue
            except Exception as exc:  # noqa: BLE001 -- one bad run never sinks the other 24
                current_app.logger.error("agent-run batch: run %d failed (%s)", i,
                                         type(exc).__name__)
                results.append({**out, "status_code": 500, "code": "internal",
                                "message": "Internal error for this run."})
                continue
            results.append({**out, "status_code": res.status_code, **res.body()})
        counts: dict = {}
        for r in results:
            key = r.get("code") or str(r["status_code"])
            counts[key] = counts.get(key, 0) + 1
        current_app.logger.info(json.dumps({"agent_run_batch": counts, "runs": len(results)},
                                           sort_keys=True))
        if results and results[0]["status_code"] == 503:
            abort(503, message="Backend temporarily unavailable; retry the batch.",
                  headers={"Retry-After": "5"})
        return {"results": results}


# --------------------------------------------------------------------------- #
# CCPLUGIN-12/13: reads. The gate ran in ``_gate_and_cap``.
# --------------------------------------------------------------------------- #
def _book():
    """The price table, read ONCE per request, and only when this response may
    carry money (a reader without billing never costs a price read)."""
    if not response_may_carry_money():
        return None
    return MP.PriceBook(current_app.storage.list_model_prices())


def _iso(dt):
    return None if dt is None else dt.isoformat()


def _run_or_404(slug, run_id):
    if not _canonical(run_id):
        abort(404, message=AR.RUN_NOT_FOUND)
    AR.check_deadline()
    run = current_app.storage.get_agent_run(slug, run_id)
    if run is None:
        abort(404, message=AR.RUN_NOT_FOUND)
    return run


@blp.route("/summary")
class AgentRunSummary(MethodView):
    @blp.arguments(AgentRunSummaryQuery, location="query")
    @blp.response(200, AgentRunSummaryOut)
    @blp.alt_response(403, description="An agent, or shared API_KEYS mode.")
    @blp.alt_response(404, description="Project not found (or not a member).")
    @blp.alt_response(422, description="code=too_many_runs: the range (and task) holds over "
                                       "5,000 runs, whatever the agent/model filters or a known "
                                       "epic (an unknown epic is an empty 200), or the body would "
                                       "pass the response cap. Narrow from/to.")
    def get(self, args, slug):
        """Aggregate the runs that started in ``[from, to)`` by ``group_by``.

        Optional filters, as on the list: ``task`` (full public_id), ``epic``
        (the task's epic NOW), ``agent`` (agent_label), ``model``. A filtered
        run counts whole (a ``model`` filter keeps its other models' tokens).
        Only ``from``/``to`` and ``task`` narrow the 5,000-run bound;
        ``runs_read`` counts the runs read before the other filters.

        Each row: runs, wall/active seconds, DISTINCT human prompts (H-P2: one
        prompt shared by parallel runs counts once), marked corrections,
        interrupts, tool denials, error counts and models; with billing also
        human_wait_seconds, tokens per model and cost. A null ``key`` is the
        unattributed row. With ``group_by=model`` a run counts in each model
        it used, so those rows do not add up to ``totals``; every other
        grouping partitions the runs. Never a partial result."""
        return _summary(args, slug)


@_bounded_read
def _summary(args, slug):
    flt = TM.RunFilter(task=args.get("task"), epic=args.get("epic"),
                       agent=args.get("agent"), model=args.get("model"))
    body = TM.summarise(current_app.storage, slug, group_by=args["group_by"],
                        start=args.get("start"), end=args.get("end"), book=_book(), f=flt)
    dumped = _SUMMARY_OUT.dump(body)
    # Encoded ONCE: the bytes measured are the bytes sent (performance gate).
    data = (current_app.json.dumps(dumped, separators=(",", ":")) + "\n").encode("utf-8")
    if len(data) > MAX_RESPONSE_BYTES:
        raise RunReadTooLarge(
            "This summary would be too large to return. Narrow the from/to range "
            "or group more coarsely.")
    return Response(data, mimetype="application/json")


@blp.route("/<run_id>")
class AgentRunDetail(MethodView):
    @blp.response(200, AgentRunDetailOut)
    @blp.alt_response(403, description="An agent, or shared API_KEYS mode.")
    @blp.alt_response(404, description="Project or run not found.")
    def get(self, slug, run_id):
        """One run with its events and producer. Money-marked keys need billing."""
        return _detail(slug, run_id)


@_bounded_read
def _detail(slug, run_id):
    run = _run_or_404(slug, run_id)
    return TM.run_view(run, book=_book(), detail=True)


@blp.route("/<run_id>/ack")
class AgentRunAck(MethodView):
    @blp.response(200, AgentRunAckOut)
    @blp.alt_response(404, description="Project not found, or no run of YOURS has this id.")
    def get(self, slug, run_id):
        """O-T4: the producer's read-back of its OWN run: ``{run_id, seq,
        status}`` as stored. Agents only (the writer gate); another
        principal's run is the same 404 as a missing one."""
        return _ack(slug, run_id)


@_bounded_read
def _ack(slug, run_id):
    run = _run_or_404(slug, run_id)
    if run.get("agent_sub") != g.agent_run_owner:
        abort(404, message=AR.RUN_NOT_FOUND)
    return {"run_id": run["run_id"], "seq": run["seq"], "status": run["status"]}

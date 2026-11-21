"""Agent-run telemetry ingestion (TELEM-2): the write half of "agent-run v1".

The contract is ``DECISIONS.md`` (TELEM-1, 2026-11-21); the storage rules are
``app/storage/agent_runs.py``. Read routes (list, detail, the O-T4 ``ack``,
the summary) are CCPLUGIN-12/13, not here.

* **Agents only.** ``helpers.require_agent_writer`` is the one gate: humans 403,
  clients the confinement 404 (no route here joins ``CLIENT_ALLOWED_ENDPOINTS``),
  shared API_KEYS mode 403. The run owner is the VERIFIED token's ``sub``.
* **The gate and the size cap run in ``before_request``**, before the body is
  parsed, so a caller who may not write learns nothing from a 422.
* **Cumulative SET with a monotonic seq**, idempotent by construction: no
  ``Idempotency-Key`` is read or stored, no event is emitted, no body is logged.
* **The response never carries tokens or money**: ``{run_id, seq, status,
  applied, prompt_stored}``, seq and status as STORED after the post.
"""
from __future__ import annotations

import json
import time

from flask import current_app, g, request
from flask.views import MethodView
from flask_smorest import Blueprint, abort
from marshmallow import ValidationError

from ..helpers import require_agent_writer
from ..models import utcnow
from ..schemas import (
    AgentRunBatchIn,
    AgentRunBatchOut,
    AgentRunIn,
    AgentRunWriteOut,
)
from ..storage import agent_runs as AR
from ..storage.errors import BackendUnavailable, NotFound, RunFrozen

#: One schema instance for every run of a batch (building one per run costs
#: ~0.8 ms of nested-schema setup; performance-reviewer).
_RUN_SCHEMA = AgentRunIn()

#: Batch wall-clock budget: the Lambda timeout is 15 s and a kill there loses
#: every outcome, so stop before it with per-run 503 ``deadline``.
BATCH_DEADLINE_S = 10.0

blp = Blueprint(
    "telemetry", __name__, url_prefix="/api/v1/projects/<slug>/agent-runs",
    description=(
        "Agent-run telemetry ingestion (contract agent-run/1). Agents only; each post "
        "carries the run's cumulative totals and a monotonic seq, so retries never "
        "double-count. Responses carry no tokens and no money."
    ),
)


@blp.before_request
def _gate_and_cap():
    if request.method == "OPTIONS":
        return None  # a CORS preflight carries no body and no credentials
    slug = (request.view_args or {}).get("slug")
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

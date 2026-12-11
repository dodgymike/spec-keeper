"""SPEC.md round-trip: import a file into the DB and export the DB back to a file.

The migration bridge — a repo can run file-and-server in parallel, then go
server-only. ``/import`` and ``/export`` exchange raw ``text/markdown`` so an
agent can ``curl --data-binary @SPEC.md`` and ``curl ... > SPEC.md`` directly.
"""
from __future__ import annotations

from flask import Response, current_app, jsonify, request
from flask.views import MethodView
from flask_smorest import Blueprint, abort
from marshmallow import ValidationError
from werkzeug.exceptions import HTTPException

from ..helpers import (caller_has_project_billing, caller_is_project_admin_or_manager,
                       require_project_perm)
from ..sprint_policy import POLICY_FIELDS
from ..storage import clients as CL
from ..storage import sprint_port as SPP
from ..storage.errors import InvalidInput
from ..schemas import ExportDocOut, ExportDiffOut, ImportResultOut, MessageOut
from ..specmd import normalize, parse_spec

blp = Blueprint(
    "ports", __name__, url_prefix="/api/v1/projects/<slug>",
    description="SPEC.md import/export round-trip (the migration bridge).",
)


def _require_import_client_billing(slug: str) -> None:
    """cb325a28: an import can move existing tasks between epics, which changes
    a task's effective client when the project or an epic names one. The import
    paths do not evaluate that per task, so an import into such a project needs
    billing (``caller_has_project_billing(slug, "write")``), else the same 403
    as any other effective-client change. Where no level names a client, no
    move can change one, so write is enough. (Coarse on purpose: refusing a
    no-op import fails closed; a per-task check is a follow-up.)"""
    storage = current_app.storage
    if not (storage.get_project(slug).client_id
            or any(e.client_id for e in storage.list_epics(slug))):
        return
    if not caller_has_project_billing(slug, "write"):
        abort(403, message=CL.CLIENT_CHANGE_NEEDS_BILLING)


def _require_import_settings_perm(slug: str, doc: dict) -> frozenset:
    """SPRINT-15: an import that CHANGES project settings needs what the
    project PATCH of those settings needs: ``sprint_policy`` and
    ``sprint_enforce_after`` project admin or manager, anything else (here
    ``claim_prefers_active_sprint``) project admin. A document whose settings
    equal the project's (a re-import) needs only write. Checked before any
    write, so a refused import writes nothing. Returns the settings the caller
    may change; the import re-checks its own change set against them (security
    P2-3), so a setting someone changed in between is never undone under a
    weaker permission (409, nothing written)."""
    try:
        changed = set(SPP.settings_patch(current_app.storage.get_project(slug),
                                         (doc or {}).get("project")))
    except InvalidInput as exc:
        abort(422, message=f"Invalid export document: {exc}")
    if not changed:
        return frozenset()
    if changed <= POLICY_FIELDS and caller_is_project_admin_or_manager(slug):
        return frozenset(POLICY_FIELDS)
    require_project_perm(slug, "admin")
    return frozenset(SPP.SETTINGS)
def _doc_names_a_client(doc: dict) -> bool:
    """CLIENT-6: does the document set an explicit client anywhere? 6f8752fc:
    setting any override (even one equal to what is stored or inherited) needs
    billing, so such an import needs billing whatever the project holds."""
    rows = [doc.get("project") or {}, *(doc.get("epics") or []),
            *(doc.get("tasks") or [])]
    return any(r.get("client_id") is not None for r in rows)


def _project_fields_allowed(slug: str, doc: dict) -> bool:
    """CLIENT-6 / L9: may this import change the project header? A project
    PATCH needs admin, so the same fields by import do too. Probed only when
    the header would change something as read here (the adapter re-judges on
    the row it writes; a change it may not make is a ``failed`` row, never a
    write), so an ordinary writer's import pays no extra check."""
    head = doc.get("project") or {}
    keys = [k for k in (*CL.IMPORT_PROJECT_FIELDS, "client_id") if k in head]
    if not keys:
        return False
    project = current_app.storage.get_project(slug)
    if all(head[k] == getattr(project, k, None) for k in keys):
        return False
    try:
        require_project_perm(slug, "admin")
    except HTTPException as exc:
        if exc.code in (403, 404):
            return False
        raise  # a 401 / 429 stays itself (security P3), never a "needs admin" row
    return True


def _import_result(counts: dict, warnings: list | None = None,
                   warnings_total: int = 0) -> dict:
    """Shape the storage adapter's counts into the structured ``ImportResultOut``
    body (shared by the SPEC.md and full-fidelity JSON import paths)."""
    failed = counts.get("failed") or []
    plan_failed = counts.get("plan_failed") or []
    # CLIENT-6: ``failed`` may also hold ``project`` / ``epic <KEY>`` rows; they
    # are reported but are not tasks, so ``total`` stays a task count.
    task_failed = len(failed) - counts.get("failed_other", 0)
    created, updated = counts["tasks_created"], counts["tasks_updated"]
    unchanged = counts.get("tasks_unchanged", 0)
    sprint_counts = {k: counts.get(k, 0) for k in (
        "milestones_created", "sprints_created", "sprint_unknown_to_backlog",
        "tasks_placed_in_backlog")}
    sprint_msg = "".join(
        f"; {n} {label}" for n, label in (
            (sprint_counts["milestones_created"], "milestone(s) created"),
            (sprint_counts["sprints_created"], "sprint(s) created"),
            (len(plan_failed), "plan item(s) failed (see plan_failed)"),
            (sprint_counts["sprint_unknown_to_backlog"],
             "assignment(s) to unknown sprints placed in backlog"),
            (sprint_counts["tasks_placed_in_backlog"],
             "unscheduled open task(s) placed in backlog")) if n)
    warnings = list(warnings or [])
    warn_msg = (f" {warnings_total} heading(s) not recognised (see warnings)."
                if warnings_total else "")
    return {
        "message": (
            f"imported: {created} task(s) created, {updated} updated, "
            f"{unchanged} unchanged"
            + (f", {len(failed)} failed" if failed else "")
            + f"; {counts['epics_created']} epic(s) created, "
            f"{counts['epics_updated']} updated" + sprint_msg + "." + warn_msg
        ),
        "total": created + updated + unchanged + task_failed,
        "created": created, "updated": updated, "unchanged": unchanged,
        "failed": failed,
        "epics_created": counts["epics_created"],
        "epics_updated": counts["epics_updated"],
        **sprint_counts,
        "project_settings_updated": list(counts.get("project_settings_updated") or []),
        "plan_failed": plan_failed,
        "warnings": warnings,
        "warnings_total": warnings_total,
    }


def _import_json(slug: str) -> dict:
    """Parse + validate a full-fidelity JSON document (PORT-8) and upsert it,
    idempotent on each task's ``public_id``. A non-object body or a body that
    fails schema validation is a 400/422 (not a 500).

    CLIENT-6: a document that names a client anywhere needs billing (403
    otherwise, nothing written). The adapter gets ``client_change_allowed``
    (billing) and ``project_fields_allowed`` (admin) and reports, rather than
    writes, any override or project change the caller may not make."""
    raw = request.get_json(silent=True)
    if not isinstance(raw, dict):
        abort(400, message=(
            "Expected a JSON object: the full-fidelity export document "
            "({format, project, epics, tasks})."))
    try:
        doc = ExportDocOut().load(raw)
    except ValidationError as exc:
        abort(422, message=f"Invalid export document: {exc.messages}")
    allowed = _require_import_settings_perm(slug, doc)
    billing = caller_has_project_billing(slug, "write")
    if _doc_names_a_client(doc) and not billing:
        abort(403, message=CL.CLIENT_CHANGE_NEEDS_BILLING)
    return current_app.storage.import_doc(
        slug, doc, allowed_settings=allowed, client_change_allowed=billing,
        project_fields_allowed=_project_fields_allowed(slug, doc))


@blp.route("/import")
class ImportSpec(MethodView):
    @blp.response(200, ImportResultOut)
    @blp.alt_response(207, schema=ImportResultOut, description=(
        "Multi-Status: some rows in ``failed`` were not applied (a task that "
        "failed validation was skipped; a JSON import's ``project`` / "
        "``epic <KEY>`` row names a field that was not written), or (SPRINT-15) "
        "some milestones or sprints were not created (see ``plan_failed``); the "
        "rest were imported."))
    @blp.alt_response(409, schema=MessageOut, description=(
        "SPRINT-15: the project's sprint settings changed after the import's "
        "permission check; nothing was written. Re-send it."))
    @blp.alt_response(413, schema=MessageOut, description=(
        "Payload too large (over ``MAX_CONTENT_LENGTH``). The limit and its "
        "approximate task capacity are stated in the message."))
    def post(self, slug):
        """Import a backlog into the project — idempotent, batched, size-capped.

        Two body formats are dispatched on ``Content-Type``:

        * ``text/markdown`` (default) — a SPEC.md file; tasks dedup on their human
          ``key`` (keyless tasks get a synthetic key). Task order is read from the
          document, not position numbers, so an unchanged export re-imports as a
          no-op and a reordered line rewrites only the moved task (see
          AGENTS_API.md, "Migrate a SPEC.md in and out").
        * ``application/json`` — the full-fidelity JSON document (PORT-8); tasks
          dedup on their stable ``public_id`` so KEYLESS tasks round-trip
          losslessly and a re-export -> re-import is a genuine no-op.

        Either way: re-importing an unchanged backlog makes no writes at all
        (``unchanged``); a malformed individual task is reported in ``failed``
        (HTTP 207), not a 500; an oversize body is rejected with 413, not a 500."""
        require_project_perm(slug, "write")
        _require_import_client_billing(slug)
        ctype = (request.content_type or "").split(";", 1)[0].strip().lower()
        if ctype == "application/json":
            counts = _import_json(slug)
            warnings, warnings_total = [], 0
        else:
            parsed = parse_spec(request.get_data(as_text=True))
            counts = current_app.storage.import_spec(slug, parsed)
            warnings, warnings_total = parsed.warnings, parsed.warnings_total
        result = _import_result(counts, warnings, warnings_total)
        return (result, 207) if result["failed"] or result["plan_failed"] else result


@blp.route("/export")
class ExportSpec(MethodView):
    def get(self, slug):
        """Export the project's backlog.

        Default (``text/markdown``): the human-readable SPEC.md mirror (keyed
        tasks only; within a section and epic, ordered by ``(position, key)``),
        plus a read-only "## Milestones" / "## Current sprint"
        planning block that import and /export/diff ignore (see AGENTS_API.md,
        "Migrate a SPEC.md in and out"). Request the full-fidelity JSON
        migration document (PORT-8) — EVERY task, keyed AND keyless, on its stable
        ``public_id`` — with ``?format=json`` or ``Accept: application/json``."""
        require_project_perm(slug, "read")
        fmt = (request.args.get("format") or "").lower()
        want_json = fmt == "json" or (
            fmt == "" and request.accept_mimetypes.best == "application/json"
        )
        if want_json:
            doc = current_app.storage.export_doc(slug)
            return jsonify(ExportDocOut().dump(doc))
        return Response(current_app.storage.render_spec_text(slug),
                        mimetype="text/markdown")


def _keys_str(keys: list, limit: int = 20, width: int = 200) -> str:
    """Render epic keys for the diff message: at most ``limit`` keys, each cut
    to ``width`` chars, ``, +N more`` when the list was cut (epic keys have no
    length limit, so the message must not grow with them)."""
    shown = [k if len(k) <= width else k[:width - 1] + "…" for k in keys[:limit]]
    out = "[" + ", ".join(repr(k) for k in shown) + "]"
    if len(keys) > limit:
        out = out[:-1] + f", +{len(keys) - limit} more]"
    return out


@blp.route("/export/diff")
class ExportDiff(MethodView):
    @blp.response(200, ExportDiffOut)
    def post(self, slug):
        """Dry-run: compare a posted SPEC.md against what export would produce.
        Reports tasks that differ, so adoption is safe."""
        require_project_perm(slug, "write")
        posted_spec = parse_spec(request.get_data(as_text=True))
        current_spec = parse_spec(current_app.storage.render_spec_text(slug))
        posted = normalize(posted_spec)
        current = normalize(current_spec)
        # CCPLUGIN-61: epics, by key (a title change is "changed").
        p_ep = {k: e.title for k, e in posted_spec.epics.items()}
        c_ep = {k: e.title for k, e in current_spec.epics.items()}
        ep_new = sorted(set(p_ep) - set(c_ep))
        ep_gone = sorted(set(c_ep) - set(p_ep))
        ep_changed = sorted(k for k in set(p_ep) & set(c_ep) if p_ep[k] != c_ep[k])
        warnings = posted_spec.warnings
        warnings_total = posted_spec.warnings_total

        posted_by = {r["key"]: r for r in posted}
        current_by = {r["key"]: r for r in current}
        added = sorted(set(posted_by) - set(current_by))
        removed = sorted(set(current_by) - set(posted_by))
        changed = sorted(
            k for k in set(posted_by) & set(current_by)
            if posted_by[k] != current_by[k]
        )
        return {"message": (
            f"diff vs posted: {len(added)} new ({added}), "
            f"{len(removed)} only-in-server ({removed}), "
            f"{len(changed)} changed ({changed}); "
            f"epics: {len(ep_new)} new ({_keys_str(ep_new)}), "
            f"{len(ep_gone)} only-in-server ({_keys_str(ep_gone)}), "
            f"{len(ep_changed)} changed ({_keys_str(ep_changed)})"
            + (f"; {warnings_total} heading(s) not recognised (see warnings)"
               if warnings_total else "") + "."
        ), "warnings": warnings, "warnings_total": warnings_total}

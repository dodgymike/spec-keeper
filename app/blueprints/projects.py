"""Project CRUD."""
from __future__ import annotations

from flask import current_app
from flask.views import MethodView
from flask_smorest import Blueprint

from ..helpers import (
    caller_has_project_billing,
    caller_may_write_model_prices,
    caller_is_global_admin,
    caller_is_project_admin_or_manager,
    current_identity,
    require_api_key,
    client_change_allowed,
    require_project_perm,
    verified_actor,
)
from ..schemas import (ProjectHeadsOut, ProjectIn, ProjectOut, ProjectPatch,
                       SprintBackfillOut)
from ..storage import sprint_backfill as SB
from ..sprint_policy import POLICY_FIELDS

blp = Blueprint(
    "projects", __name__, url_prefix="/api/v1/projects",
    description="Projects (one per repo/codebase).",
)


def _visible_projects(storage, projects=None):
    """The projects the CALLER may see — the single source of truth for isolation
    scoping shared by ``GET /projects`` and the ``GET /projects/heads`` fan-out.

    With per-project isolation ON (ISO-4), a non-admin caller sees only the projects
    they are a member of (via the verified token's ``sub``); a global spec-admin sees
    all; with it OFF, every project is visible (today's behaviour). ``None`` sub while
    enforced -> fail closed (empty). The global read gate is applied by the caller.
    ``projects`` lets a caller that already holds ``storage.list_projects()`` reuse
    it instead of a second identical query."""
    if projects is None:
        projects = storage.list_projects()
    if not current_app.config.get("PROJECT_ISOLATION_ENFORCED"):
        return projects
    if caller_is_global_admin():
        return projects
    sub = (current_identity() or {}).get("sub")
    if not sub:
        return []  # fail closed: no verified identity -> no visible projects
    allowed = {m.project_slug for m in storage.list_projects_for_principal(sub)}
    return [p for p in projects if p.slug in allowed]


@blp.route("")
class ProjectsCollection(MethodView):
    @blp.response(200, ProjectOut(many=True))
    def get(self):
        """List projects.

        With per-project isolation ON (ISO-4), a non-admin caller sees only the
        projects they are a member of (via the verified token's ``sub``); a global
        spec-admin sees all. With it OFF, every project is listed (today's
        behaviour). This is not project-scoped (no ``slug``), so it applies the
        global read gate directly, then filters."""
        require_api_key()
        return _visible_projects(current_app.storage)

    @blp.arguments(ProjectIn)
    @blp.response(201, ProjectOut)
    def post(self, data):
        """Create a project (creator-auto-admin, ISO-4).

        The VERIFIED creator (the token's ``sub``) is atomically recorded as an
        ``admin`` member of the new project — regardless of the isolation flag, so
        the backlog is ready before the flag is flipped. When there is no
        authenticated identity (local/auth-off) the membership insert is skipped.
        The creator identity comes ONLY from the verified token, never the body."""
        require_api_key()
        identity = current_identity() or {}
        return current_app.storage.create_project(
            data,
            creator_sub=identity.get("sub"),
            creator_name=identity.get("username"),
        )


@blp.route("/heads")
class ProjectsHeads(MethodView):
    @blp.response(200, ProjectHeadsOut)
    def get(self):
        """Batched change-log head map (UI-DELTA-10).

        One request returns ``{"heads": {slug: {cursor, min_retained_seq}}}`` for the
        caller's VISIBLE projects, so a dashboard showing many projects decides which
        advanced in a SINGLE call instead of polling ``/changes/head`` once per
        project (an N-request fan-out). Isolation is respected EXACTLY like
        ``GET /projects`` — the map is scoped to the same visible-project set, so a
        non-member's project head is never present (no cross-project leak). The input
        is bounded by that visible set (no caller-supplied slug list), so the fan-out
        cannot be widened. Reuses the per-project ``changes_head`` primitive on both
        backends via the ``changes_heads_for`` storage port."""
        require_api_key()
        storage = current_app.storage
        slugs = [p.slug for p in _visible_projects(storage)]
        return {"heads": storage.changes_heads_for(slugs)}


def _require_policy_perm(slug):
    """SPRINT-12 (H-S6/§5.4): project admin or manager. Global admin, or a
    member whose role is admin or manager (verified identity only; false in
    API_KEYS and open modes), else project admin."""
    require_project_perm(slug, "write")
    if not caller_is_project_admin_or_manager(slug):
        require_project_perm(slug, "admin")


@blp.route("/<slug>")
class ProjectItem(MethodView):
    @blp.response(200, ProjectOut)
    def get(self, slug):
        """Get a project by slug."""
        require_project_perm(slug, "read")
        return current_app.storage.get_project(slug)

    @blp.arguments(ProjectPatch)
    @blp.response(200, ProjectOut)
    @blp.alt_response(409, description=(
        "SPRINT-13, a switch of `sprint_policy` to `enforced` only (nothing written): "
        "`code: sprint_backfill_required` with `unscheduled_open_count` while any open "
        "task or epic has no open sprint (run `POST .../sprint-backfill` until "
        "`has_more` is false, then retry); `code: epic_markers_not_ready` on a "
        "DynamoDB project whose epic markers are not reconciled yet."))
    @blp.alt_response(503, description=(
        "DynamoDB only: the PATCH lost repeated races to other PATCHes of the "
        "same project (each attempt pins the change-feed snapshot it writes). "
        "Nothing was written; safe to retry."))
    def patch(self, data, slug):
        """Update a project.

        Needs project admin. SPRINT-12: a PATCH that sets ONLY
        ``sprint_policy``/``sprint_enforce_after`` also accepts a project
        manager (H-S6/§5.4: "project admin or manager", like members)."""
        if data and set(data) <= POLICY_FIELDS:
            _require_policy_perm(slug)
        else:
            require_project_perm(slug, "admin")
        return current_app.storage.update_project(
            slug, data, client_change_allowed=client_change_allowed(slug, data))

    @blp.response(204)
    @blp.alt_response(503, description=(
        "Retry-safe: repeat the DELETE until 204 or 404. DynamoDB: the batched "
        "delete stopped part-way (time budget or a storage error); the project "
        "still exists with some contents gone, and every write that would add to "
        "it is 404 (a timer stop and in-place updates of existing items still "
        "work) until a repeated DELETE finishes it (f59957e9). Postgres: "
        "blocked by concurrent writes (a deadlock or a lock wait over 5 s); "
        "nothing was deleted."))
    @blp.alt_response(403, description=(
        "c3cd9384: the project has audit-log entries and the caller is not a "
        "human (spec-humans) with billing on it. Admin agents and admins without "
        "billing are refused; nothing was deleted (on DynamoDB an audited write "
        "cannot land once the delete has started: it is 404)."))
    def delete(self, slug):
        """Delete a project and everything it owns.

        A later project with the same slug does not inherit them (see
        AGENTS_API.md for the remaining gaps). On DynamoDB the delete runs in
        batches; on Postgres it can be blocked by concurrent writes (503,
        nothing deleted). On either backend, after any 5xx or a timeout,
        repeat it until 204 or 404 (never repeat a 403).

        c3cd9384 (human decision 2026-11-20): a project with audit-log entries
        (money history, H6) is deleted only by a HUMAN caller with billing on
        it; anyone else gets 403 and the project is kept. A project holding the
        audit of a global model price change (7e71f6fa) additionally needs a
        global admin who is a billing grantor."""
        require_project_perm(slug, "admin")
        billing = caller_has_project_billing(slug, "write")
        current_app.storage.delete_project(
            slug, allow_audit_erasure=billing,
            # 7e71f6fa: the audit of a GLOBAL price change needs the global price authority
            allow_price_audit_erasure=billing and caller_may_write_model_prices())
        return ""


@blp.route("/<slug>/sprint-backfill")
class ProjectSprintBackfill(MethodView):
    @blp.response(200, SprintBackfillOut)
    @blp.alt_response(409, description=(
        "`code: epic_markers_not_ready` (DynamoDB only): run "
        "`scripts/reconcile_epic_markers.py --apply` for the project first. "
        "Nothing was moved."))
    @blp.alt_response(503, description=(
        "Retry-safe: what was moved so far is kept; re-send the same request."))
    def post(self, slug):
        """SPRINT-13: move every open task and epic without an open sprint into
        `backlog`.

        Project admin or manager. A task with no sprint, or in a closed or
        cancelled one, moves into `backlog` (version bumped, one change entry;
        leaving a closed sprint writes history with reason `backfill`); an open
        epic in no open sprint is added to `backlog`. Idempotent, and
        time-budgeted: re-send until `has_more` is false. Works under any
        sprint policy; it is the precondition for switching to `enforced`."""
        _require_policy_perm(slug)
        sub, label = verified_actor()
        return SB.run(current_app.storage, slug, actor_sub=sub, actor_label=label)

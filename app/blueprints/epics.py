"""Epic CRUD, scoped to a project."""
from __future__ import annotations

from flask import current_app
from flask.views import MethodView
from flask_smorest import Blueprint

from ..helpers import client_change_allowed, client_read_scope, require_project_perm
from ..schemas import EpicIn, EpicOut, EpicPatch, EpicSprintIn, NoteIn, NoteOut

blp = Blueprint(
    "epics", __name__, url_prefix="/api/v1/projects/<slug>/epics",
    description="Epics group tasks and own the task-ID prefix.",
)


@blp.route("")
class EpicsCollection(MethodView):
    @blp.response(200, EpicOut(many=True))
    def get(self, slug):
        """List a project's epics."""
        require_project_perm(slug, "read")
        return current_app.storage.list_epics(slug, client_scope=client_read_scope(slug))

    @blp.arguments(EpicIn)
    @blp.response(201, EpicOut)
    def post(self, data, slug):
        """Create an epic."""
        require_project_perm(slug, "write")
        return current_app.storage.create_epic(
            slug, data, client_change_allowed=client_change_allowed(slug, data))


@blp.route("/<key>")
class EpicItem(MethodView):
    @blp.response(200, EpicOut)
    def get(self, slug, key):
        """Get an epic."""
        require_project_perm(slug, "read")
        return current_app.storage.get_epic(slug, key, client_scope=client_read_scope(slug))

    @blp.arguments(EpicPatch)
    @blp.response(200, EpicOut)
    def patch(self, data, slug, key):
        """Update an epic (move section, reorder, retitle)."""
        require_project_perm(slug, "write")
        return current_app.storage.update_epic(
            slug, key, data, client_change_allowed=client_change_allowed(slug, data))


_NOT_OPEN = ("code=sprint_not_open — the sprint is closing, closed or cancelled; only a "
             "planned or active sprint (or the backlog) can be joined. Nothing was written.")


@blp.route("/<key>/sprints")
class EpicSprints(MethodView):
    @blp.arguments(EpicSprintIn)
    @blp.response(200, EpicOut)
    @blp.alt_response(404, description="No such epic, or no such sprint.")
    @blp.alt_response(409, description=_NOT_OPEN)
    def post(self, data, slug, key):
        """Add the epic to a sprint (SPRINT-6). Idempotent: an epic already in
        the sprint is returned unchanged (never refused, whatever the sprint's
        state). Epics carry no version, so membership changes only through
        this call and the DELETE below, never through PATCH."""
        require_project_perm(slug, "write")
        return current_app.storage.add_epic_sprint(slug, key, data["sprint"])


@blp.route("/<key>/sprints/<sprint>")
class EpicSprintItem(MethodView):
    @blp.response(200, EpicOut)
    @blp.alt_response(404, description="No such epic, or no such sprint.")
    def delete(self, slug, key, sprint):
        """Take the epic out of a sprint (SPRINT-6). Idempotent: an epic not in
        the sprint is returned unchanged. Leaving records a closed interval in
        the epic's sprint history."""
        require_project_perm(slug, "write")
        return current_app.storage.remove_epic_sprint(slug, key, sprint)


@blp.route("/<key>/notes")
class EpicNotes(MethodView):
    @blp.response(200, NoteOut(many=True))
    def get(self, slug, key):
        """List an epic's notes, oldest first."""
        require_project_perm(slug, "read")
        return current_app.storage.list_epic_notes(
            slug, key, client_scope=client_read_scope(slug))

    @blp.arguments(NoteIn)
    @blp.response(201, NoteOut)
    def post(self, data, slug, key):
        """Add a timestamped note to an epic (epic-level journal/reporting)."""
        require_project_perm(slug, "write")
        return current_app.storage.append_epic_note(slug, key, data)

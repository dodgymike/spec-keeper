"""Epic CRUD, scoped to a project."""
from __future__ import annotations

from flask import current_app, jsonify
from flask.views import MethodView
from flask_smorest import Blueprint

from ..helpers import (
    client_change_allowed, client_read_scope, require_client_note_writer,
    require_project_perm,
)
from ..schemas import (
    ClientEpicOut, ClientNoteOut, EpicIn, EpicOut, EpicPatch, NoteIn, NoteOut,
)

blp = Blueprint(
    "epics", __name__, url_prefix="/api/v1/projects/<slug>/epics",
    description="Epics group tasks and own the task-ID prefix.",
)

#: ACCESS-7: the client allow-lists, used instead of the staff schema when the
#: caller has a ``client_read_scope`` (the OpenAPI shows the staff shape).
_CLIENT_EPICS_OUT = ClientEpicOut(many=True)
_CLIENT_EPIC_OUT = ClientEpicOut()
_CLIENT_NOTES_OUT = ClientNoteOut(many=True)


@blp.route("")
class EpicsCollection(MethodView):
    @blp.response(200, EpicOut(many=True))
    def get(self, slug):
        """List a project's epics."""
        require_project_perm(slug, "read")
        scope = client_read_scope(slug)
        epics = current_app.storage.list_epics(slug, client_scope=scope)
        return epics if scope is None else jsonify(_CLIENT_EPICS_OUT.dump(epics))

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
        scope = client_read_scope(slug)
        epic = current_app.storage.get_epic(slug, key, client_scope=scope)
        return epic if scope is None else jsonify(_CLIENT_EPIC_OUT.dump(epic))

    @blp.arguments(EpicPatch)
    @blp.response(200, EpicOut)
    def patch(self, data, slug, key):
        """Update an epic (move section, reorder, retitle)."""
        require_project_perm(slug, "write")
        return current_app.storage.update_epic(
            slug, key, data, client_change_allowed=client_change_allowed(slug, data))


@blp.route("/<key>/notes")
class EpicNotes(MethodView):
    @blp.response(200, NoteOut(many=True))
    def get(self, slug, key):
        """List an epic's notes, oldest first."""
        require_project_perm(slug, "read")
        scope = client_read_scope(slug)
        notes = current_app.storage.list_epic_notes(slug, key, client_scope=scope)
        return notes if scope is None else jsonify(_CLIENT_NOTES_OUT.dump(notes))

    @blp.arguments(NoteIn)
    @blp.response(201, NoteOut)
    def post(self, data, slug, key):
        """Add a timestamped note to an epic (epic-level journal/reporting).
        Authorship and ``visibility`` follow the task notes POST (L8; a
        ``client`` note needs a human)."""
        require_project_perm(slug, "write")
        require_client_note_writer(data)
        return current_app.storage.append_epic_note(slug, key, data)

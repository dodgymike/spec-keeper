"""Epic CRUD, scoped to a project."""
from __future__ import annotations

from flask import current_app
from flask.views import MethodView
from flask_smorest import Blueprint

from ..helpers import (
    client_change_allowed, list_page_response, reject_client_task_filters,
    require_client_note_writer, require_project_perm,
)
from ..scoped_reads import scoped_reads
from .. import sprint_policy
from ..schemas import (
    ClientEpicOut, ClientNoteOut, EpicIn, EpicListQuery, EpicOut, EpicPatch, EpicSprintIn,
    NoteIn, NoteOut, SprintHistoryOut, SprintHistoryQuery,
)
from .tasks import _LIST_TRUNCATION_HEADERS, sprint_history_page

blp = Blueprint(
    "epics", __name__, url_prefix="/api/v1/projects/<slug>/epics",
    description="Epics group tasks and own the task-ID prefix.",
)

#: ACCESS-7: the client allow-lists, used instead of the staff schema when the
#: caller has a ``client_read_scope`` (the OpenAPI shows the staff shape).
_CLIENT_EPICS_OUT = ClientEpicOut(many=True)
_CLIENT_EPIC_OUT = ClientEpicOut()
_CLIENT_NOTES_OUT = ClientNoteOut(many=True)


#: SPRINT-14 (§7.2): the OpenAPI text of the enforced-policy refusals.
_SPRINT_REQUIRED = (
    "Validation error (integer `code` 422), or SPRINT-14 `code: sprint_required` "
    "(a STRING code, with `field: sprint`): the project's effective `sprint_policy` "
    "is `enforced` and this write would leave an open task or epic in no open sprint "
    "(none sent, `sprint: null`, or kept in a closed/cancelled sprint). Nothing was "
    "written. Add a sprint (a planned or active sprint key, or `backlog`) and retry once.")
_SPRINT_POLICY_UNAVAILABLE = (
    "The backend is unavailable, including (SPRINT-14) when an `enforced` sprint-policy "
    "check could not read what it needs (e.g. an epic's open state). Nothing was "
    "written; safe to retry.")


@blp.route("")
class EpicsCollection(MethodView):
    @blp.arguments(EpicListQuery, location="query")
    @blp.response(200, EpicOut(many=True))
    @blp.alt_response(404, description="SPRINT-8: no such sprint (the `sprint` filter).")
    def get(self, flt, slug):
        """List a project's epics. ``sprint`` (SPRINT-8) keeps only the epics
        in that sprint now (an epic may be in several)."""
        reads = scoped_reads(slug)  # 257ba424
        if "sprint" in flt:
            # The sprints of an epic are not in the client view (ACCESS-7).
            reject_client_task_filters(reads.scope, flt)
            return current_app.storage.list_sprint_epics(slug, flt["sprint"])
        return reads.serialize(reads.list_epics(), _CLIENT_EPICS_OUT)

    @blp.arguments(EpicIn)
    @blp.response(201, EpicOut)
    @blp.alt_response(422, description=_SPRINT_REQUIRED)
    @blp.alt_response(503, description=_SPRINT_POLICY_UNAVAILABLE)
    def post(self, data, slug):
        """Create an epic."""
        require_project_perm(slug, "write")
        # SPRINT-14: under ``enforced``, refused (422) before anything is written.
        project = sprint_policy.enforce_epic_create(slug, data)
        epic = current_app.storage.create_epic(
            slug, data, client_change_allowed=client_change_allowed(slug, data))
        sprint_policy.check_epic(slug, epic, new=True, project=project)  # SPRINT-12
        return epic


@blp.route("/<key>")
class EpicItem(MethodView):
    @blp.response(200, EpicOut)
    def get(self, slug, key):
        """Get an epic."""
        reads = scoped_reads(slug)
        return reads.serialize(reads.get_epic(key), _CLIENT_EPIC_OUT)

    @blp.arguments(EpicPatch)
    @blp.response(200, EpicOut)
    @blp.alt_response(422, description=_SPRINT_REQUIRED)
    @blp.alt_response(503, description=_SPRINT_POLICY_UNAVAILABLE)
    def patch(self, data, slug, key):
        """Update an epic (move section, reorder, retitle)."""
        require_project_perm(slug, "write")
        # SPRINT-14: under ``enforced``, refused (422) before anything is written.
        project = sprint_policy.enforce_epic_patch(slug, key)
        epic = current_app.storage.update_epic(
            slug, key, data, client_change_allowed=client_change_allowed(slug, data))
        sprint_policy.check_epic(slug, epic, project=project)  # SPRINT-12: after the commit
        return epic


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


@blp.route("/<key>/sprint-history")
class EpicSprintHistory(MethodView):
    @blp.arguments(SprintHistoryQuery, location="query")
    @blp.response(200, SprintHistoryOut(many=True), headers=_LIST_TRUNCATION_HEADERS)
    @blp.alt_response(404, description="No such epic.")
    def get(self, flt, slug, key):
        """The epic's sprint membership history (SPRINT-7), oldest first: one
        CLOSED interval per sprint it left, and one OPEN interval (``left_at``
        null) per sprint it is in now (an epic may be in several). Strongly
        consistent on both backends. Paginated like the task list."""
        reads = scoped_reads(slug)
        epic = reads.get_epic(key)
        rows = current_app.storage.sprint_history(slug, "epic", epic.public_id,
                                                  entity_key=epic.key)
        return sprint_history_page(slug, rows, flt)


@blp.route("/<key>/notes")
class EpicNotes(MethodView):
    @blp.response(200, NoteOut(many=True))
    def get(self, slug, key):
        """List an epic's notes, oldest first."""
        reads = scoped_reads(slug)
        return reads.serialize(reads.list_epic_notes(key), _CLIENT_NOTES_OUT)

    @blp.arguments(NoteIn)
    @blp.response(201, NoteOut)
    def post(self, data, slug, key):
        """Add a timestamped note to an epic (epic-level journal/reporting).
        Authorship and ``visibility`` follow the task notes POST (L8; a
        ``client`` note needs a human)."""
        require_project_perm(slug, "write")
        require_client_note_writer(data)
        return current_app.storage.append_epic_note(slug, key, data)

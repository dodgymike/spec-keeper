"""Timers and time entries (TIME-4): the HTTP surface over the TIME-3 storage.

  * ``POST   /projects/{slug}/tasks/{task}/timer``          start MY timer on a task
  * ``POST   /projects/{slug}/time-entries/{id}/stop``      stop MY running entry
  * ``GET    /me/timer``                                    MY running timer, any project
  * ``POST   /me/timer/stop``                               stop MY running timer, any project
  * ``GET    /projects/{slug}/time-entries``                list (mine; everyone's with billing)
  * ``POST   /projects/{slug}/time-entries``                a finished entry, by hand
  * ``GET/PATCH/DELETE /projects/{slug}/time-entries/{id}`` one entry (mine; anyone's with billing)

WHO. Every route passes ``helpers.guard_own_time_blueprint`` first: a verified
Cognito sub (else 401), a HUMAN caller (``spec-humans``, never an agent), and on
a project route a membership of the project (no global-admin bypass, decision
H1), else the missing-project 404, byte-identical. The person is ALWAYS the
verified sub: no body, query or header names whose time is booked.

WHAT. A person's own time needs no billing (human decision 2026-11-16). Anyone
else's entries need billing on the project (``caller_has_project_billing``,
``write`` to change them): a caller without it who names another person gets the
missing-project 404, and another person's entry id answers exactly as a missing
one. Stop only ever stops the caller's own entry, even for a billing holder.

``/me/timer`` (and ``/me/timer/stop``) have no slug: they read and stop only
the caller's own running entry (H9: one per person, deployment-wide), from
whatever project it is in. Removing a membership stops the person's timer in
that project in the same transaction (cfd836f3, human decision 2026-11-19), and
after removal they see nothing of that project. Both starts are membership-
checked in their write, so none lands after a removal; an entry in a project
the caller can no longer see anyway (one from before this change, a former
global admin's, one written outside the API) is shown as ``running: null``
with ``hidden: true``, never its
project, task or times; ``/me/timer/stop`` still stops it (``stopped: null``,
``hidden: true``), and the 12 h cap closes it otherwise. "Can still see" is
``helpers.caller_can_see_project``: a membership, or the global-admin /
isolation-off read of every project, so a timer TIME-5 auto-started for a global
admin in a project they are not a member of stays visible to them.
``/me/timer/stop`` needs only the ``read`` group
(``helpers._OWN_TIME_READ_GATE``, POST only), so a person moved to
``spec-readers`` can still stop their own timer.

Lists read DynamoDB GSIs, which are eventually consistent: an entry written a
moment ago may be missing from a list for a short while (the by-id routes and
``/me/timer`` read strongly).
"""
from __future__ import annotations

import re
import uuid
from datetime import datetime, timedelta, timezone

from flask import current_app, jsonify
from flask.views import MethodView
from flask_smorest import Blueprint, abort

from ..helpers import (
    caller_has_project_billing,
    caller_can_see_project,
    current_identity,
    guard_own_time_blueprint,
    list_page_response,
    own_time_sub,
)
from ..idempotency import idempotency_key_from_request, withhold_money
from ..schemas import (
    TIME_LIST_DEFAULT_DAYS,
    TIME_LIST_MAX_DAYS,
    MyTimerOut,
    MyTimerStopOut,
    TimeEntryCreateIn,
    TimeEntryOut,
    TimeEntryPatchIn,
    TimeEntryQuery,
    TimerStartIn,
)
from ..storage import timers as T
from ..storage.errors import NotFound, VersionConflict

blp = guard_own_time_blueprint(Blueprint(
    "timers", __name__, url_prefix="/api/v1",
    description="Timers and time entries: your own without billing; others' with billing.",
))

_ENTRY_MISSING = "Time entry not found."
_VERSION_RE = re.compile(r"[0-9]{1,10}")


def _label() -> str | None:
    return T.clean_label((current_identity() or {}).get("username"))


def _etag(entry) -> dict:
    return {"ETag": f'"v{entry.version}"'}


def _dump(entry) -> dict:
    return TimeEntryOut().dump(T.capped(entry))


def _task_pubid(slug: str, ident: str) -> str:
    """A task's public id. A canonical uuid is taken as is (entries outlive their
    task, so a deleted task's entries stay listable); a key is resolved."""
    try:
        if str(uuid.UUID(ident)) == ident:
            return ident
    except (ValueError, AttributeError, TypeError):
        pass
    return current_app.storage.get_task(slug, ident).public_id


def _entry_for(slug: str, entry_id: str, perm: str):
    """The entry if the caller owns it or holds billing (``perm``) on ``slug``.
    Otherwise the SAME 404 as a missing entry, so no id is an oracle."""
    sub = own_time_sub()
    try:
        entry = current_app.storage.get_time_entry(slug, entry_id)
    except NotFound:
        raise NotFound(_ENTRY_MISSING) from None
    if entry.principal_sub != sub and not caller_has_project_billing(slug, perm):
        raise NotFound(_ENTRY_MISSING)
    return entry


def _expected_version(entry) -> int:
    """``If-Match`` when sent (412 when stale or malformed), else the version the
    authorisation read saw, so the write is pinned to what was checked."""
    from flask import request
    raw = request.headers.get("If-Match")
    if raw is None:
        return entry.version
    token = raw.strip().strip('"').lstrip("v")
    if not _VERSION_RE.fullmatch(token):
        raise VersionConflict("If-Match does not match the current version.")
    return int(token)


@blp.route("/projects/<slug>/tasks/<task_id>/timer")
class TimerStart(MethodView):
    @blp.arguments(TimerStartIn)
    @blp.response(201, TimeEntryOut)
    @blp.alt_response(200, schema=TimeEntryOut,
                      description="Your timer was already running on this task (nothing written).")
    @blp.alt_response(409, description=(
        "code=timer_running: your timer runs on another task; the body's `entry` is it, "
        "or `hidden: true` and no `entry` when that timer is in a project you can no "
        "longer see (cfd836f3). Retry with switch=true (it closes either). Also 409 for "
        "a finished task or 10 people already timing it. 404 (the missing project) if "
        "your membership is removed while the start is in flight."))
    def post(self, data, slug, task_id):
        """Start YOUR timer on a task (a person only; agents get 404).

        One running timer per person across the deployment (H9). Honours
        ``Idempotency-Key`` (scoped to you and the task)."""
        sub = own_time_sub()
        pubid = current_app.storage.get_task(slug, task_id).public_id
        out = current_app.storage.start_timer(
            slug, pubid, principal_sub=sub, actor_kind=T.ACTOR_HUMAN,
            principal_label=_label(), switch=data["switch"],
            idempotency_key=idempotency_key_from_request(), serialize=withhold_money(_dump),
            require_member=True)
        if out.replay_body is not None:
            headers = ({"ETag": f'"v{out.replay_body["version"]}"'}
                       if isinstance(out.replay_body.get("version"), int) else {})
            return jsonify(out.replay_body), out.replay_status, headers
        entry = out.result
        return T.capped(entry), (201 if entry.is_new else 200), _etag(entry)


@blp.route("/projects/<slug>/time-entries/<entry_id>/stop")
class TimerStop(MethodView):
    @blp.response(200, TimeEntryOut)
    def post(self, slug, entry_id):
        """Stop YOUR running entry. Idempotent: a repeat returns the same closed
        entry and can never stop a later timer. Anyone else's entry is 404."""
        entry = current_app.storage.stop_timer(slug, entry_id, principal_sub=own_time_sub())
        return T.capped(entry), 200, _etag(entry)


@blp.route("/me/timer")
class MyTimer(MethodView):
    @blp.response(200, MyTimerOut)
    def get(self):
        """YOUR running timer anywhere in the deployment, or ``running: null``.

        Non-null means your one timer slot is taken (even when the entry reads
        as ended at the 12 h cap). ``hidden: true`` (with ``running: null``)
        means it is taken by a timer in a project you can no longer see: nothing about it is shown;
        ``POST /me/timer/stop`` frees it."""
        entry = current_app.storage.get_running_timer(own_time_sub())
        if entry is None:
            return {"running": None}
        if not caller_can_see_project(entry.project):
            return {"running": None, "hidden": True}
        return {"running": T.capped(entry)}


@blp.route("/me/timer/stop")
class MyTimerStop(MethodView):
    @blp.response(200, MyTimerStopOut)
    def post(self):
        """Stop YOUR running timer, wherever it runs: ``{"stopped": entry}``, or
        ``{"stopped": null}`` when none runs (idempotent).

        No project membership is needed, and the global group gate is only
        ``read`` (a ``spec-readers`` person can still stop their own timer), so
        it also stops a timer in a project where your role is now reader. In a
        project you can no longer see it is stopped but not shown:
        ``{"stopped": null, "hidden": true}``. It only ever stops the entry
        ``GET /me/timer`` reads (stop is keyed on that entry id, so it can
        never stop a timer started after the read)."""
        sub = own_time_sub()
        running = current_app.storage.get_running_timer(sub)
        if running is None:
            return {"stopped": None}
        hidden = not caller_can_see_project(running.project)
        if hidden:
            try:
                current_app.storage.stop_timer(running.project, running.public_id,
                                               principal_sub=sub)
            except NotFound:
                pass  # the project or entry went meanwhile: never name it
            return {"stopped": None, "hidden": True}
        entry = current_app.storage.stop_timer(running.project, running.public_id,
                                               principal_sub=sub)
        return {"stopped": T.capped(entry)}


@blp.route("/projects/<slug>/time-entries")
class TimeEntries(MethodView):
    @blp.arguments(TimeEntryQuery, location="query")
    @blp.response(200, TimeEntryOut(many=True))
    def get(self, flt, slug):
        """Entries that started in ``[start, end]`` (at most 366 days; default
        the last 31), oldest first, paginated (``X-Has-More``, ``Link``,
        ``X-Total-Count``). Yours only, unless you hold billing on the project."""
        sub = own_time_sub()
        end = flt.get("end") or datetime.now(timezone.utc)
        start = flt.get("start") or end - timedelta(days=TIME_LIST_DEFAULT_DAYS)
        if start > end:
            abort(422, message="start must not be after end.")
        if end - start > timedelta(days=TIME_LIST_MAX_DAYS):
            abort(422, message=f"The range may span at most {TIME_LIST_MAX_DAYS} days.")
        who = flt.get("principal_sub")
        if who is not None:
            who = T.require_principal(who)  # 422 for a non-uuid, on both list paths
        if not caller_has_project_billing(slug):
            if who is not None and who != sub:
                raise NotFound(f"Project '{slug}' not found.")
            who = sub
        if flt.get("task_id"):
            pubid = _task_pubid(slug, flt["task_id"])
            rows = [e for e in current_app.storage.list_task_time_entries(slug, pubid)
                    if start <= e.started_at <= end
                    and (who is None or e.principal_sub == who)]
        else:
            rows = current_app.storage.list_time_entries(
                slug, start=start, end=end, principal_sub=who)
        offset, limit = flt["offset"], flt["limit"]
        page = [T.capped(e) for e in rows[offset:offset + limit + 1]]
        link = {k: (v.isoformat() if isinstance(v, datetime) else v)
                for k, v in {**flt, "start": start, "end": end}.items()}
        return list_page_response(TimeEntryOut(many=True), page, link, total=len(rows))

    @blp.arguments(TimeEntryCreateIn)
    @blp.response(201, TimeEntryOut)
    def post(self, data, slug):
        """Book a FINISHED span to yourself by hand (``source: "edit"``)."""
        pubid = current_app.storage.get_task(slug, data["task_id"]).public_id
        entry = current_app.storage.create_time_entry(
            slug, pubid,
            {k: data[k] for k in ("started_at", "ended_at", "note") if k in data},
            principal_sub=own_time_sub(), principal_label=_label())
        return T.capped(entry), 201, _etag(entry)


@blp.route("/projects/<slug>/time-entries/<entry_id>")
class TimeEntryItem(MethodView):
    @blp.response(200, TimeEntryOut)
    def get(self, slug, entry_id):
        """One entry: yours, or anyone's with billing. Otherwise 404."""
        entry = _entry_for(slug, entry_id, "read")
        return T.capped(entry), 200, _etag(entry)

    @blp.arguments(TimeEntryPatchIn)
    @blp.response(200, TimeEntryOut)
    def patch(self, data, slug, entry_id):
        """Edit an entry (yours, or anyone's with billing). ``If-Match`` -> 412
        when stale. A locked (invoiced) entry, or an edit that would start or
        stop a timer, is 409."""
        entry = _entry_for(slug, entry_id, "write")
        updated = current_app.storage.update_time_entry(
            slug, entry.public_id, data, expected_version=_expected_version(entry))
        return T.capped(updated), 200, _etag(updated)

    @blp.response(204)
    def delete(self, slug, entry_id):
        """Delete an entry (yours, or anyone's with billing); a running one
        frees your timer slot. ``If-Match`` -> 412 when stale; locked -> 409."""
        entry = _entry_for(slug, entry_id, "write")
        current_app.storage.delete_time_entry(
            slug, entry.public_id, expected_version=_expected_version(entry))
        return "", 204

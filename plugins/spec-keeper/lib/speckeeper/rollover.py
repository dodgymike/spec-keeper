"""``speckeeper sprint rollover [--dry-run] [--today YYYY-MM-DD]`` (CCPLUGIN-68): the Friday rollover.

The rules are CLAUDE.md "Planning cadence" and ``.claude/agents/spec-keeper.md`` "Friday rollover is your duty".

* **Discovery is by state, never an unfiltered list:** ``GET /sprints?kind=iteration&state=active,closing`` (the
  current iteration; two is an error) and ``...&state=planned``. Due when the current one is ``closing`` (an unfinished
  close, finished first), or ``active`` with ``end_date < today``, or there is none and a planned sprint has
  ``start_date <= today``. Nothing due is exit 0 and writes nothing.
* **Carry-over goes to the earliest planned sprint of the SAME milestone.** With none and no open work the sprint
  closes with no target. With open work and no planned iteration at all, and an open milestone, the next numeric
  sprint ``S<n+1>`` is created (the Friday on or before today, seven days), unless it would end after the milestone's
  ``due_date`` (blocked: that needs a user-confirmed re-plan). With open work and another milestone's planned sprint
  (or a closed milestone) the rollover is BLOCKED, exit 8: the sprint stays active, nothing is closed, and the output
  names the sprint, milestone, open count and the candidate re-plans. There is deliberately no flag to override it:
  the confirmation comes from the user, after which the target is a same-milestone sprint and a normal run works.
* **After a 200 (or a sprint read as ``closed``) the next sprint starts:** the earliest planned iteration with
  ``start_date <= today``, with ``If-Match``. A sprint is never started before its predecessor's close finished.
* **Catch-up** repeats this once per missed Friday, oldest first, at most ``MAX_ROUNDS``; a blocked or stuck step
  ends it. After at least one completed step an open milestone with no planned, active or closing sprint and no open
  work (``total > 0``, ``open == 0``) is closed (``If-Match``); a 409/412 is skipped and reported, a 429 stops the sweep.
* ``--dry-run`` sends only GETs and prints the first step it would take (later catch-up steps and the milestone
  sweep are computed after applying it). Re-running after a rollover is a no-op.
* Exit: 0 done or nothing due, 8 blocked or stuck, the CLI's own codes otherwise (4 conflict, 6 unavailable, 7 maybe
  applied). A failure after some steps completed prints the ``rollover`` object (``"interrupted": true``) before the
  error line, so the finished steps are never lost.
"""
from __future__ import annotations

import datetime
import re

from speckeeper import planning as pl

MAX_ROUNDS = 8
_NUMERIC = re.compile(r"S(\d{1,6})", re.ASCII)
_DETAIL_CROSS = ("carry-over would cross milestones; nothing was closed. A user-confirmed re-plan is required "
                 "before this can proceed")


def _friday_on_or_before(d: datetime.date) -> datetime.date:
    return d - datetime.timedelta(days=(d.weekday() - 4) % 7)


def _due(cur, planned, today: str) -> bool:
    if cur:
        return cur["state"] == "closing" or bool(cur["end_date"] and cur["end_date"] < today)
    return bool(planned and planned[0]["start_date"] and planned[0]["start_date"] <= today)


def _discover(c):
    from speckeeper import api
    cur = pl.list_sprints(c, kind="iteration", state="active,closing")
    if len(cur) > 1:
        raise api.ApiError(0, "invalid_state", "more than one active or closing iteration; fix it before rolling over")
    return (cur[0] if cur else None), pl.earliest(pl.list_sprints(c, kind="iteration", state="planned"))


def _open_count(c, key: str):
    _, d, _ = c.request("GET", f"/sprints/{pl.q(key)}/progress")
    n = pl.progress_view(d)["open"]
    if n is None:
        raise TypeError("the sprint progress has no open count")
    return n


def _auto_create(c, cur: dict, today: datetime.date, dry: bool):
    """The next same-milestone sprint. Returns ``(step, created key)``; raises ``Blocked``."""
    from speckeeper import api
    ms = pl.get_milestone(c, cur["milestone"])
    base = dict(sprint=cur["key"], milestone=cur["milestone"])
    m = _NUMERIC.fullmatch(cur["key"])
    if not m:
        raise pl.Blocked("unnamed_sprint", "the sprint key is not S<number>, so the next sprint cannot be named",
                         **base)
    allk = pl.list_sprints(c, kind="iteration")
    n = max([int(m.group(1))] + [int(x.group(1)) for s in allk if (x := _NUMERIC.fullmatch(s["key"]))]) + 1
    if not cur["end_date"]:
        raise pl.Blocked("unnamed_sprint", "the sprint has no end date to plan after", **base)
    start = _friday_on_or_before(today)
    cend = datetime.date.fromisoformat(cur["end_date"])
    if start <= cend:
        start = cend + datetime.timedelta(days=1)
    end = start + datetime.timedelta(days=6)
    if ms["due_date"] and end.isoformat() > ms["due_date"]:
        raise pl.Blocked("due_date", "the next sprint would end after the milestone's due date; slipping the date "
                         "needs a user-confirmed re-plan", **base, due_date=ms["due_date"], would_end=end.isoformat())
    key = f"S{n}"
    step = {"action": "create_sprint", "sprint": key, "milestone": cur["milestone"], "start_date": start.isoformat(),
            "end_date": end.isoformat()}
    if dry:
        return step, key
    body = {"key": key, "name": f"Sprint {n}", "milestone": cur["milestone"], "start_date": step["start_date"],
            "end_date": step["end_date"]}
    try:
        c.request("POST", "/sprints", body)
    except api.ApiError as e:
        if e.status != 409 or isinstance(e.code, str):
            raise
        g = pl.get_sprint(c, key)  # a plain duplicate: ours (a lost answer) only if every field matches
        if (g["milestone"], g["start_date"], g["end_date"]) != (cur["milestone"], step["start_date"], step["end_date"]):
            raise
        step["existed"] = True
    return step, key


def _close_step(c, cur, target, dry, steps):
    step = {"action": "close", "sprint": cur["key"], "carry_over_to": target}
    if dry:
        steps.append({**step, "planned": True})
        return True
    r = pl.close_sprint(c, cur, target)
    steps.append({**step, "carry_over_to": r["carry_over_to"], "carried": r["carried"], "sends": r["sends"],
                  "already_closed": r["already_closed"]})
    return True


def _round(c, cur, planned, today: datetime.date, dry: bool, steps: list, notes: list):
    """One missed Friday. Returns True when the step completed; raises ``Blocked`` to end the catch-up."""
    t = today.isoformat()
    planned = list(planned)
    if cur is not None:
        if cur["state"] == "active":
            same = [p for p in planned if p["milestone"] == cur["milestone"]]
            if same:
                target = same[0]["key"]
            else:
                n = _open_count(c, cur["key"])
                if n == 0:
                    target = None
                elif not planned and pl.get_milestone(c, cur["milestone"])["state"] == "open":
                    step, target = _auto_create(c, cur, today, dry)
                    steps.append(step if dry else {**step, "done": True})
                    planned.append({"key": target, "state": "planned", "kind": "iteration",
                                    "milestone": cur["milestone"], "start_date": step["start_date"],
                                    "end_date": step["end_date"], "carry_over_to": None, "version": 1})
                else:
                    others = [p for p in planned if p["milestone"] != cur["milestone"]][:3]
                    raise pl.Blocked(
                        "cross_milestone", _DETAIL_CROSS, sprint=cur["key"], milestone=cur["milestone"], open=n,
                        needs_user_confirmation=True,
                        options=[{"action": "retarget_planned_sprint", "sprint": p["key"],
                                  "into_milestone": cur["milestone"]} for p in others]
                        + [{"action": "slip_due_date_and_create_sprint", "milestone": cur["milestone"]}])
        else:
            target = cur["carry_over_to"]  # closing: the recorded target (None: no body)
        _close_step(c, cur, target, dry, steps)
    # The close is 200 or the sprint reads closed: now the earliest planned sprint that is due starts.
    if not dry:
        planned = pl.earliest(pl.list_sprints(c, kind="iteration", state="planned"))
    due = [p for p in planned if p["start_date"] and p["start_date"] <= t]
    if not due:
        nxt = planned[0] if planned else None
        steps.append({"action": "start", "sprint": None, "reason": "next_sprint_not_started",
                      "next": nxt["key"] if nxt else None, "next_start_date": nxt["start_date"] if nxt else None})
        notes.append("no planned sprint is due to start yet" if nxt else
                     "no planned sprint: the milestone has no plannable sprint; propose a due_date slip or the "
                     "next milestone")
        return False
    nk = due[0]["key"]
    if dry:
        steps.append({"action": "start", "sprint": nk, "planned": True})
        return True
    v, already = pl.start_sprint(c, nk)  # reads it fresh, then starts with its own If-Match
    steps.append({"action": "start", "sprint": v["key"] or nk, "already_started": already, "done": True})
    return True


def _sweep(c, steps: list, notes: list) -> None:
    from speckeeper import api
    rows, truncated, _ = pl.list_all(c, "/milestones", {"state": "open"})
    if truncated:
        notes.append("milestone sweep: the open milestone list was truncated")
    for m in (v for v in (pl.milestone_view(r) for r in rows) if v["key"]):
        if pl.list_sprints(c, milestone=m["key"], kind="iteration", state="planned,active,closing"):
            continue
        try:
            _, d, _ = c.request("GET", f"/milestones/{pl.q(m['key'])}/progress")
            p = pl.progress_view(d)
            if not (p["total"] and p["open"] == 0):
                continue
            fresh = pl.get_milestone(c, m["key"])
            if fresh["state"] != "open" or fresh["version"] is None:
                continue
            c.request("PATCH", f"/milestones/{pl.q(m['key'])}", {"state": "closed"},
                      {"If-Match": '"v%d"' % fresh["version"]})
        except api.ApiError as e:
            if e.status == 429:
                notes.append("milestone sweep stopped: rate limited (429)")
                return
            if e.status in (409, 412):
                notes.append(f"milestone {m['key']} not closed: {e.status} (changed meanwhile)")
                continue
            raise
        steps.append({"action": "close_milestone", "milestone": m["key"], "done": True})


def run(args, cfg, c) -> int:
    from speckeeper import api, cli
    if args.today is not None:
        today = pl.need_date(args.today, "--today")
    else:
        today = datetime.datetime.now(datetime.timezone.utc).date()
    dry = bool(args.dry_run)
    steps: list = []
    notes: list = []
    out = {"today": today.isoformat(), "dry_run": dry, "due": False, "steps": steps, "blocked": None, "notes": notes}
    code = 0
    try:
        for i in range(MAX_ROUNDS):
            cur, planned = _discover(c)
            if not _due(cur, planned, today.isoformat()):
                break
            out["due"] = True
            try:
                progressed = _round(c, cur, planned, today, dry, steps, notes)
            except pl.Blocked as b:
                out["blocked"] = b.info
                code = pl.BLOCKED
                break
            if dry:
                notes.append("dry run: later catch-up steps and the milestone sweep are computed after applying this")
                break
            if not progressed:
                break
            if i == MAX_ROUNDS - 1:
                notes.append(f"catch-up stopped after {MAX_ROUNDS} rounds; run it again")
        if not out["due"]:
            notes.append("nothing due")
        elif not dry and any(s["action"] in ("close", "start") and s.get("sprint") for s in steps):
            _sweep(c, steps, notes)
    except api.ApiError:
        if steps:
            cli._emit({"rollover": {**out, "interrupted": True}})
        raise
    cli._emit({"rollover": out})
    return code

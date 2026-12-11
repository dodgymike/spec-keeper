"""Shared core of the milestone and sprint verbs (CCPLUGIN-68): paged reads, whitelisted views, the sprint start
retry and the close engine that ``sprint close`` and ``sprint rollover`` share.

* **No agent field.** These verbs send none: the server attributes a write to the verified token, and an unknown
  body field is a 422.
* **Server text reaches stdout only as a whitelisted, shape-checked value.** An identifier must be key-shaped, a date
  ISO-shaped, a count a small non-negative integer; anything else prints as ``null``. Names, titles, goals and
  descriptions are never echoed.
* **Exit 8** (``BLOCKED``) is new here: the step needs a human or a later run (a cross-milestone carry-over with no
  confirmed re-plan, a close stuck ``closing``, a due-date refusal). Nothing is silently skipped; every other failure
  keeps the CLI's own exit codes (``cli.EXIT``).
* **The close is resumable and never starts the next sprint.** ``close_sprint`` follows AGENTS_API.md "Close a
  sprint": 202 is re-sent with the SAME body and the SAME first ``If-Match``; ``carry_over_to`` is omitted, never
  null; a 503 or a lost answer is retried at most 3 times in a row with back-off, then reported stuck ``closing``.
"""
from __future__ import annotations

import datetime
import re
import time
import urllib.parse

KEY = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", re.ASCII)
DATE = re.compile(r"\d{4}-\d{2}-\d{2}", re.ASCII)
_IF_MATCH = re.compile(r'"?v?(\d{1,10})"?', re.ASCII)
BLOCKED = 8
PAGE_LIMIT = 200
MAX_ROWS = 2000
MAX_PAGES = 30
MAX_RESENDS = 40          # total sends of one close, however they ended
MAX_TRANSIENT = 3         # 503 / lost answers / two empty 202s, in a row
MAX_RETRY_AFTER = 30
SPRINT_STATES = ("planned", "active", "closing", "closed", "cancelled")
KINDS = ("iteration", "backlog")


def sleep(seconds: float) -> None:
    """Module-level so tests inject a no-op; nothing else in the planning verbs sleeps."""
    time.sleep(seconds)


class Blocked(Exception):
    """A step that needs a human or a later run. ``info`` is the printable, whitelisted record."""

    def __init__(self, reason: str, detail: str, **info):
        super().__init__(reason)
        self.info = {"reason": reason, "detail": detail, **info}


# ----------------------------------------------------------------------------------------- shape checks
def key_or_none(v):
    return v if isinstance(v, str) and KEY.fullmatch(v) else None


def date_or_none(v):
    if isinstance(v, str) and DATE.fullmatch(v):
        try:
            datetime.date.fromisoformat(v)
            return v
        except ValueError:
            pass
    return None


def int_or_none(v):
    return v if isinstance(v, int) and not isinstance(v, bool) and 0 <= v < 10 ** 9 else None


def need_key(v: str, what: str) -> str:
    from speckeeper import cli
    if not isinstance(v, str) or not KEY.fullmatch(v):
        raise cli._Usage(f"speckeeper: {what} must be letters, digits, . _ - (at most 64, starting with a letter or digit)")
    return v


def need_date(v: str, flag: str) -> datetime.date:
    from speckeeper import cli
    if not isinstance(v, str) or not DATE.fullmatch(v):
        raise cli._Usage(f"speckeeper: {flag} must be a date, YYYY-MM-DD")
    try:
        return datetime.date.fromisoformat(v)
    except ValueError:
        raise cli._Usage(f"speckeeper: {flag} is not a real date") from None


def norm_if_match(v: str) -> str:
    from speckeeper import cli
    m = _IF_MATCH.fullmatch(v.strip()) if isinstance(v, str) else None
    if not m:
        raise cli._Usage('speckeeper: --if-match must be one version, like "v3"')
    return '"v%s"' % m.group(1)


def q(key: str) -> str:
    return urllib.parse.quote(key, safe="")


# ---------------------------------------------------------------------------------------------- views
def sprint_view(d) -> dict:
    """The only sprint fields this CLI reads or prints (no name, no goal)."""
    d = d if isinstance(d, dict) else {}
    st = d.get("state")
    kd = d.get("kind")
    return {"key": key_or_none(d.get("key")), "state": st if st in SPRINT_STATES else None,
            "kind": kd if kd in KINDS else None, "milestone": key_or_none(d.get("milestone")),
            "start_date": date_or_none(d.get("start_date")), "end_date": date_or_none(d.get("end_date")),
            "carry_over_to": key_or_none(d.get("carry_over_to")), "version": int_or_none(d.get("version"))}


def milestone_view(d) -> dict:
    d = d if isinstance(d, dict) else {}
    st = d.get("state")
    return {"key": key_or_none(d.get("key")), "state": st if st in ("open", "closed") else None,
            "due_date": date_or_none(d.get("due_date")), "version": int_or_none(d.get("version"))}


def progress_view(d) -> dict:
    d = d if isinstance(d, dict) else {}
    pct = d.get("percent_done")
    out = {k: int_or_none(d.get(k)) for k in ("total", "done", "excluded", "open")}
    out["percent_done"] = pct if isinstance(pct, (int, float)) and not isinstance(pct, bool) and 0 <= pct <= 100 \
        else None
    return out


# ---------------------------------------------------------------------------------------------- reading
def list_all(c, path: str, filters: dict, max_rows: int | None = None, max_pages: int | None = None):
    """``(rows, truncated, next_offset)``: the list endpoint's paging (``X-Has-More`` terminates), bounded like
    ``task list``; a row repeated across pages (offset paging is not a snapshot) is kept once, by ``key``."""
    from speckeeper import cmd_task_read as tr
    max_rows = MAX_ROWS if max_rows is None else max_rows
    max_pages = MAX_PAGES if max_pages is None else max_pages
    rows, seen, offset = [], set(), 0
    for _ in range(max_pages):
        limit = min(PAGE_LIMIT, max_rows - len(rows))
        if limit <= 0:
            break
        query = {k: v for k, v in filters.items() if v is not None}
        query.update(limit=limit, offset=offset)
        _, page, headers = c.request("GET", path, query=query)
        if not isinstance(page, list):
            raise TypeError("the list is not a list")
        over = len(page) > limit
        page = page[:limit]
        offset += len(page)
        for r in page:
            k = r.get("key") if isinstance(r, dict) else None
            if isinstance(k, str):
                if k in seen:
                    continue
                seen.add(k)
            rows.append(r)
        flag = tr._header(headers, "X-Has-More")
        if flag is None:
            more = len(page) == limit or 'rel="next"' in str(tr._header(headers, "Link") or "")
        else:
            more = over or str(flag).strip().lower() == "true"
        if not more:
            return rows, False, None
        if not page:
            break
    return rows, True, offset


def list_sprints(c, **filters) -> list[dict]:
    """Normalised sprints (key-less rows dropped). A truncated list is an error: a rollover must not decide on a
    partial view."""
    from speckeeper import api
    rows, truncated, _ = list_all(c, "/sprints", filters)
    if truncated:
        raise api.ApiError(0, "too_many", "the sprint list is longer than this CLI reads; narrow it")
    return [v for v in (sprint_view(r) for r in rows) if v["key"]]


def get_sprint(c, key: str) -> dict:
    _, d, _ = c.request("GET", f"/sprints/{q(key)}")
    v = sprint_view(d)
    if not v["key"]:
        raise TypeError("the sprint answer has no key")
    return v


def get_milestone(c, key: str) -> dict:
    _, d, _ = c.request("GET", f"/milestones/{q(key)}")
    v = milestone_view(d)
    if not v["key"]:
        raise TypeError("the milestone answer has no key")
    return v


def earliest(sprints: list[dict]) -> list[dict]:
    """By (start_date, key); a sprint with no date sorts last."""
    return sorted(sprints, key=lambda s: (s["start_date"] or "9999-99-99", s["key"]))


# ------------------------------------------------------------------------------------------ transient
def transient(e) -> bool:
    """A failure that may be retried with the same request: the server's 503 (nothing written) or a lost answer."""
    return not e.waf and (e.status == 503 or e.code == "maybe_applied")


def _backoff(e, n: int) -> float:
    ra = e.retry_after
    if isinstance(ra, str) and ra.isdigit():
        return float(min(int(ra), MAX_RETRY_AFTER))
    return float(min(2 * n, MAX_RETRY_AFTER))


# ------------------------------------------------------------------------------------------- start
def start_sprint(c, key: str, if_match: str | None = None):
    """``(sprint view, already_started)``. Without ``if_match`` the sprint is read first and started with its own
    ``"v<version>"``. On a 503 or a lost answer the SAME If-Match is re-sent (at most 3 attempts); any 412 (or a 409
    ``sprint_not_planned``) is settled by reading the sprint: ``active`` means the start landed, anything else is a
    conflict. A 409 ``sprint_active_exists`` stays a conflict."""
    from speckeeper import api
    if if_match is None:
        v = get_sprint(c, key)
        if v["version"] is None:
            raise TypeError("the sprint has no version")
        if_match = '"v%d"' % v["version"]
    for attempt in range(1, 4):
        try:
            _, d, _ = c.request("POST", f"/sprints/{q(key)}/start", headers={"If-Match": if_match})
            return sprint_view(d) if isinstance(d, dict) else get_sprint(c, key), False
        except api.ApiError as e:
            if e.status == 412 or (e.status == 409 and e.code == "sprint_not_planned"):
                g = get_sprint(c, key)  # AGENTS_API "Retrying a start": reading it active means the start landed
                if g["state"] == "active":
                    return g, True
                raise  # still planned at a newer version, cancelled, ...: a conflict, re-run to re-read
            if transient(e) and attempt < 3:
                sleep(_backoff(e, attempt))
                continue
            raise
    raise AssertionError("unreachable")


# -------------------------------------------------------------------------------------------- close
def _same_milestone_target(c, sv: dict, exclude: set) -> str | None:
    if sv["milestone"] is None:  # two unknown milestones are not "the same milestone"
        return None
    cands = [s for s in list_sprints(c, kind="iteration", state="planned", milestone=sv["milestone"])
             if s["milestone"] is not None and s["milestone"] == sv["milestone"] and s["key"] not in exclude
             and s["key"] != sv["key"]]
    return earliest(cands)[0]["key"] if cands else None


def _crosses(c, sv: dict, target: str) -> bool:
    """True when carrying to ``target`` leaves the sprint's milestone. An unknown milestone (None) on either side
    counts as crossing: two Nones are never "the same"."""
    if sv["milestone"] is None or target.lower() == "backlog":
        return True
    t = get_sprint(c, target)
    return t["kind"] == "backlog" or t["milestone"] is None or t["milestone"] != sv["milestone"]


def _blocked(sv: dict, reason: str, detail: str, **extra) -> Blocked:
    return Blocked(reason, detail, sprint=sv["key"], milestone=sv["milestone"], state=sv["state"], **extra)


def resume_check(c, sv: dict) -> dict:
    """Read a ``closing`` sprint fresh and refuse (``Blocked``, before any POST) a resume that would carry across
    milestones: the server keeps the recorded ``carry_over_to`` (it may be ``backlog``, or a sprint PATCHed into
    another milestone since), and a cross-milestone carry-over lets the sweep close the source milestone as done.
    A null recorded target is fine: it is re-sent with no body and the server defaults to the one same-milestone
    planned sprint. Returns the fresh view (whatever its state)."""
    g = get_sprint(c, sv["key"])
    if g["state"] != "closing":
        return g
    if g["milestone"] is None:
        raise _blocked(g, "unknown_milestone", "the sprint's milestone is unknown, so a carry-over cannot be "
                       "checked; nothing was closed")
    rec = g["carry_over_to"]
    if rec is not None and _crosses(c, g, rec):
        raise _blocked(g, "cross_milestone", "the sprint is closing toward a target outside its milestone; it "
                       "stays closing until a user-confirmed re-plan", carry_over_to=rec,
                       needs_user_confirmation=True)
    return g


def close_sprint(c, sv: dict, target: str | None = None) -> dict:
    """Close the sprint read as ``sv`` (``active`` or ``closing``) and return
    ``{"state": "closed", "carry_over_to", "carried", "sends", "already_closed"}``. Raises ``Blocked`` (a human or a
    later run is needed) or ``ApiError`` (a conflict: 412, or a 409 that is not ours to resolve). It never sends a
    null ``carry_over_to`` and never starts the next sprint."""
    from speckeeper import api
    key = sv["key"]
    if sv["state"] == "closed":
        return {"state": "closed", "carry_over_to": sv["carry_over_to"], "carried": 0, "sends": 0,
                "already_closed": True, "resolved_by_read": False}
    if sv["state"] == "closing":
        sv = resume_check(c, sv)  # a fresh read; blocks a cross-milestone recorded target before any POST
        if sv["state"] == "closed":
            return {"state": "closed", "carry_over_to": sv["carry_over_to"], "carried": 0, "sends": 0,
                    "already_closed": True, "resolved_by_read": False}
        if sv["state"] != "closing":
            raise ValueError(f"the sprint is {sv['state']}; only an active or closing sprint can close")
        target = sv["carry_over_to"] or target  # the server holds the recorded target; a resume must use it
        headers = None                           # ignored once closing (AGENTS_API "Close a sprint")
    elif sv["state"] == "active":
        if sv["version"] is None:
            raise TypeError("the sprint has no version")
        if sv["milestone"] is None:
            raise _blocked(sv, "unknown_milestone", "the sprint's milestone is unknown, so a carry-over cannot "
                           "be checked; nothing was closed")
        headers = {"If-Match": '"v%d"' % sv["version"]}  # the FIRST close's header, re-sent unchanged
    else:
        raise ValueError(f"the sprint is {sv['state']}; only an active or closing sprint can close")
    path = f"/sprints/{q(key)}/close"
    carried_total = sends = transient_run = empty = 0
    tried_not_open: set = set()
    cip = required = False
    seen_cip = None

    def done(carried=0):
        return {"state": "closed", "carry_over_to": target, "carried": carried_total + carried, "sends": sends,
                "already_closed": False, "resolved_by_read": False}

    def resolved(g):
        """The sprint reads closed after a refusal or a lost answer. The server's recorded target is reported, never
        ours; ``already_closed`` only when none of OUR sends preceded this one (it may have been ours that landed)."""
        return {"state": "closed", "carry_over_to": g["carry_over_to"], "carried": carried_total, "sends": sends,
                "already_closed": sends <= 1, "resolved_by_read": True}

    def stuck(reason, detail, **extra):
        return Blocked(reason, detail, sprint=key, milestone=sv["milestone"], state="closing",
                       carried_so_far=carried_total, sends=sends, **extra)

    while True:
        if sends >= MAX_RESENDS:
            raise stuck("stuck_closing", "the close was re-sent the maximum number of times; run it again later")
        sends += 1
        body = {"carry_over_to": target} if target else None
        try:
            status, d, _ = c.request("POST", path, body, headers)
        except api.ApiError as e:
            if transient(e):
                transient_run += 1
                if transient_run >= MAX_TRANSIENT:
                    raise stuck("stuck_closing", "the server kept failing; the sprint may be closing; "
                                "run it again later") from None
                sleep(_backoff(e, transient_run))
                continue
            transient_run = 0
            code = e.code
            if e.status == 412 or (e.status == 409 and code == "sprint_not_active"):
                g = get_sprint(c, key)
                if g["state"] == "closed":
                    return resolved(g)
                raise  # someone changed it: stop; re-run to re-read
            if e.status == 409 and code == "close_in_progress":
                g = get_sprint(c, key)
                if g["state"] == "closed":
                    return resolved(g)
                rec = g["carry_over_to"]
                if cip or rec is None or rec == seen_cip:  # a second one: another instance retargeted
                    if g["state"] == "closing":
                        raise stuck("stuck_closing", "another close keeps answering close_in_progress; run it "
                                    "again later") from None
                    raise
                cip, seen_cip = True, rec
                if _crosses(c, sv, rec):
                    raise stuck("cross_milestone", "the recorded carry-over target is outside this milestone; a "
                                "user-confirmed re-plan is required", carry_over_to=rec,
                                needs_user_confirmation=True) from None
                target = rec
                continue
            if e.status == 409 and code == "sprint_not_open":
                g = get_sprint(c, key)
                if g["state"] == "closed":
                    return resolved(g)
                tried_not_open.add(target or g["carry_over_to"] or "")
                if len(tried_not_open) > 1:
                    if g["state"] == "closing":
                        raise stuck("stuck_closing", "the carry-over target is still not open after a retarget; "
                                    "plan one, then run it again") from None
                    raise
                nxt = _same_milestone_target(c, sv, tried_not_open)
                if nxt is None:
                    raise stuck("stuck_closing" if g["state"] == "closing" else "target_not_open",
                                "the carry-over target is not open and no same-milestone planned sprint remains; "
                                "plan one, then run it again") from None
                target = nxt
                continue
            if e.status == 422 and code == "carry_over_target_required":
                g = get_sprint(c, key)
                if g["state"] == "closed":
                    return resolved(g)
                if g["state"] != "closing":
                    raise Blocked("target_required", "the sprint has unfinished work and needs a carry-over "
                                  "target; name a same-milestone planned sprint with --carry-over-to",
                                  sprint=key, milestone=sv["milestone"], state=g["state"]) from None
                nxt = None if required else _same_milestone_target(c, sv, set())
                required = True
                if nxt is None:
                    raise stuck("stuck_closing", "the sprint is closing with unfinished work and no same-milestone "
                                "planned sprint; plan one (never backlog), then run it again") from None
                target = nxt
                continue
            raise
        if status == 200:
            n = d.get("carried") if isinstance(d, dict) else None
            return done(carried=n if int_or_none(n) is not None else 0)
        if status == 202:
            n = int_or_none(d.get("carried")) if isinstance(d, dict) else None
            carried_total += n or 0
            if n:
                empty = transient_run = 0
                continue
            empty += 1
            if empty >= 2:  # CCPLUGIN-78: two empty 202s in a row count as one transient failure
                empty = 0
                transient_run += 1
                if transient_run >= MAX_TRANSIENT:
                    raise stuck("stuck_closing", "the close made no progress; run it again later")
                sleep(_backoff(api.ApiError(503, None, ""), transient_run))
            continue
        raise api.ApiError(0, "maybe_applied", f"the close answered {status}; read the sprint before re-running")

"""``speckeeper milestone ...`` (CCPLUGIN-68): plan and close milestones from the CLI.

    speckeeper milestone create --key K --title T [--due YYYY-MM-DD] [--description-file F|-]
    speckeeper milestone list [--state open|closed]
    speckeeper milestone close <key>
    speckeeper milestone progress <key>

* No agent slug: the server attributes the write to the token (an unknown body field is a 422).
* ``close`` reads the milestone, then sends ``PATCH {"state": "closed"}`` with ``If-Match: "v<version>"``. A 409
  ``milestone_has_open_sprints`` or a 412 is exit 4. An already closed milestone is reported, nothing sent.
* Output is one JSON object of whitelisted fields (key, state, due_date, version, counts); titles and descriptions are
  never echoed. ``list`` is paged and bounded like ``task list`` and says so when it stops (``truncated``).
* ``progress`` is rate limited by the server (30 a minute, shared with the sprint progress): a 429 is exit 1 with
  its ``retry_after``.
"""
from __future__ import annotations

from speckeeper import planning as pl


def register(sub) -> None:
    g = sub.add_parser("milestone", help="create, list, close and read the progress of milestones"
                       ).add_subparsers(dest="milestone_verb", required=True)
    c = g.add_parser("create", help="create a milestone")
    c.add_argument("--key", required=True)
    c.add_argument("--title", required=True)
    c.add_argument("--due", metavar="YYYY-MM-DD")
    c.add_argument("--description-file", help="a file, or - for stdin")
    c.set_defaults(plan_run=run_create)
    ls = g.add_parser("list", help="list milestones (paged, read-only)")
    ls.add_argument("--state", choices=("open", "closed"))
    ls.set_defaults(plan_run=run_list)
    cl = g.add_parser("close", help="close a finished milestone (If-Match)")
    cl.add_argument("milestone")
    cl.set_defaults(plan_run=run_close)
    pg = g.add_parser("progress", help="total/done/excluded/open of a milestone (read-only)")
    pg.add_argument("milestone")
    pg.set_defaults(plan_run=run_progress)


def run_create(args, cfg, c) -> int:
    from speckeeper import api, cli
    key = pl.need_key(args.key, "--key")
    body = {"key": key, "title": args.title}
    if args.due is not None:
        pl.need_date(args.due, "--due")
        body["due_date"] = args.due
    if args.description_file is not None:
        body["description"] = cli._read_text(args.description_file)
    _, d, _ = c.request("POST", "/milestones", body)
    v = pl.milestone_view(d)
    if not v["key"]:
        raise api.ApiError(0, "maybe_applied", "the create answered 2xx without a milestone; it was probably "
                           "applied: run `speckeeper milestone list` before re-sending")
    cli._emit({"created": v})
    return 0


def run_list(args, cfg, c) -> int:
    from speckeeper import cli
    rows, truncated, nxt = pl.list_all(c, "/milestones", {"state": args.state})
    out = {"milestones": [v for v in (pl.milestone_view(r) for r in rows) if v["key"]], "truncated": truncated}
    if truncated:
        out["next_offset"] = nxt
    cli._emit(out)
    return 0


def run_close(args, cfg, c) -> int:
    from speckeeper import cli
    key = pl.need_key(args.milestone, "<milestone>")
    m = pl.get_milestone(c, key)
    if m["state"] == "closed":
        cli._emit({"closed": m, "already_closed": True})
        return 0
    if m["version"] is None:
        raise TypeError("the milestone has no version")
    _, d, _ = c.request("PATCH", f"/milestones/{pl.q(key)}", {"state": "closed"},
                        {"If-Match": '"v%d"' % m["version"]})
    cli._emit({"closed": pl.milestone_view(d), "already_closed": False})
    return 0


def run_progress(args, cfg, c) -> int:
    from speckeeper import cli
    key = pl.need_key(args.milestone, "<milestone>")
    _, d, _ = c.request("GET", f"/milestones/{pl.q(key)}/progress")
    d = d if isinstance(d, dict) else {}
    out = {"milestone": pl.key_or_none(d.get("milestone")), **pl.progress_view(d)}
    st = d.get("state")
    out["state"] = st if st in ("open", "closed") else None
    out["by_sprint"] = [{"sprint": pl.key_or_none(r.get("sprint")), **{k: pl.int_or_none(r.get(k)) for k in
                         ("total", "done", "open")}, "state": r.get("state") if r.get("state") in pl.SPRINT_STATES
                         else None} for r in (d.get("by_sprint") or [])[:200] if isinstance(r, dict)]
    cli._emit({"progress": out})
    return 0

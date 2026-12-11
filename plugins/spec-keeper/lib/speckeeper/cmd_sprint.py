"""``speckeeper sprint ...`` (CCPLUGIN-68): plan, start, close and roll over sprints from the CLI.

    speckeeper sprint create --key K --name N --milestone M --start YYYY-MM-DD --end YYYY-MM-DD [--goal-file F|-]
    speckeeper sprint list [--state S[,S...]] [--kind iteration|backlog] [--milestone M]
    speckeeper sprint start <key> [--if-match '"vN"']
    speckeeper sprint close <key> [--carry-over-to TARGET]
    speckeeper sprint progress <key>
    speckeeper sprint rollover [--dry-run] [--today YYYY-MM-DD]      (see rollover.py)

* No agent slug: the server attributes the write to the token (an unknown body field is a 422).
* ``start`` without ``--if-match`` reads the sprint and sends its own ``"v<version>"``. A 503 or a lost answer is
  retried with the SAME If-Match, at most 3 attempts; any 412 (or 409 ``sprint_not_planned``) is settled by reading
  the sprint (``active`` ⇒ success, ``"already_started": true``), anything else is exit 4.
* ``close`` shares the engine of the rollover (planning.close_sprint): 202 is re-sent until 200, 503s back off, a
  stuck close is exit 8. It REFUSES (exit 2, nothing sent) a target outside the sprint's own milestone, ``backlog``
  included: a cross-milestone carry-over also lets the source milestone close as done, and happens only after the
  user confirms a re-plan, which always leaves a same-milestone target. Without ``--carry-over-to`` the field is
  omitted and the server defaults to the one same-milestone planned sprint. A ``closing`` sprint is read fresh first: a recorded target that crosses
  milestones (or a null milestone) is exit 8 (``cross_milestone`` / ``unknown_milestone``) before any POST.
* Exit codes: the CLI's (0, 1, 2, 4 conflict, 5, 6, 7) and 8 = blocked or stuck: a human or a later run is needed.
"""
from __future__ import annotations

from speckeeper import planning as pl


def register(sub) -> None:
    from speckeeper import rollover
    g = sub.add_parser("sprint", help="create, list, start, close, roll over and read the progress of sprints"
                       ).add_subparsers(dest="sprint_verb", required=True)
    c = g.add_parser("create", help="create a planned iteration sprint")
    c.add_argument("--key", required=True)
    c.add_argument("--name", required=True)
    c.add_argument("--milestone", required=True)
    c.add_argument("--start", required=True, metavar="YYYY-MM-DD")
    c.add_argument("--end", required=True, metavar="YYYY-MM-DD")
    c.add_argument("--goal-file", help="a file, or - for stdin")
    c.set_defaults(plan_run=run_create)
    ls = g.add_parser("list", help="list sprints (paged, read-only)")
    ls.add_argument("--state", help="one state or a comma list: planned, active, closing, closed, cancelled")
    ls.add_argument("--kind", choices=pl.KINDS)
    ls.add_argument("--milestone")
    ls.set_defaults(plan_run=run_list)
    st = g.add_parser("start", help="start a planned sprint (If-Match)")
    st.add_argument("sprint")
    st.add_argument("--if-match", help='the version to start, like "v3" (default: read it first)')
    st.set_defaults(plan_run=run_start)
    cl = g.add_parser("close", help="close a sprint, carrying unfinished tasks to a same-milestone sprint")
    cl.add_argument("sprint")
    cl.add_argument("--carry-over-to", help="a planned sprint of the SAME milestone (default: the server's)")
    cl.set_defaults(plan_run=run_close)
    pg = g.add_parser("progress", help="total/done/excluded/open of a sprint (read-only)")
    pg.add_argument("sprint")
    pg.set_defaults(plan_run=run_progress)
    ro = g.add_parser("rollover", help="the Friday rollover under the planning-cadence rules")
    ro.add_argument("--dry-run", action="store_true", help="read only: print the first step it would take")
    ro.add_argument("--today", metavar="YYYY-MM-DD", help="the UTC date to use (default: today)")
    ro.set_defaults(plan_run=rollover.run)


def run_create(args, cfg, c) -> int:
    from speckeeper import api, cli
    key = pl.need_key(args.key, "--key")
    ms = pl.need_key(args.milestone, "--milestone")
    start, end = pl.need_date(args.start, "--start"), pl.need_date(args.end, "--end")
    if end < start:
        raise cli._Usage("speckeeper: --end must not be before --start")
    body = {"key": key, "name": args.name, "milestone": ms, "start_date": args.start, "end_date": args.end}
    if args.goal_file is not None:
        body["goal"] = cli._read_text(args.goal_file)
    _, d, _ = c.request("POST", "/sprints", body)
    v = pl.sprint_view(d)
    if not v["key"]:
        raise api.ApiError(0, "maybe_applied", "the create answered 2xx without a sprint; it was probably applied: "
                           "run `speckeeper sprint list` before re-sending")
    cli._emit({"created": v})
    return 0


def run_list(args, cfg, c) -> int:
    from speckeeper import cli
    if args.state is not None:
        parts = args.state.split(",")
        if len(parts) > 5 or any(p not in pl.SPRINT_STATES for p in parts):
            raise cli._Usage("speckeeper: --state takes up to five of planned, active, closing, closed, cancelled, "
                             "comma-separated")
    if args.milestone is not None:
        pl.need_key(args.milestone, "--milestone")
    rows, truncated, nxt = pl.list_all(c, "/sprints", {"state": args.state, "kind": args.kind,
                                                       "milestone": args.milestone})
    out = {"sprints": [v for v in (pl.sprint_view(r) for r in rows) if v["key"]], "truncated": truncated}
    if truncated:
        out["next_offset"] = nxt
    cli._emit(out)
    return 0


def run_start(args, cfg, c) -> int:
    from speckeeper import cli
    key = pl.need_key(args.sprint, "<sprint>")
    im = pl.norm_if_match(args.if_match) if args.if_match is not None else None
    v, already = pl.start_sprint(c, key, im)
    cli._emit({"started": v, "already_started": already})
    return 0


def run_close(args, cfg, c) -> int:
    from speckeeper import cli
    key = pl.need_key(args.sprint, "<sprint>")
    target = pl.need_key(args.carry_over_to, "--carry-over-to") if args.carry_over_to is not None else None
    sv = pl.get_sprint(c, key)
    if sv["kind"] == "backlog":
        raise cli._Usage("speckeeper: the backlog sprint cannot be closed")
    if sv["state"] not in ("active", "closing", "closed"):
        raise cli._Usage(f"speckeeper: the sprint is {sv['state']}; only an active or closing sprint closes")
    if target is not None:
        if target == key:
            raise cli._Usage("speckeeper: --carry-over-to names the sprint itself")
        if target.lower() == "backlog" or pl._crosses(c, sv, target):
            raise cli._Usage("speckeeper: refusing a cross-milestone carry-over (backlog or another milestone's "
                             "sprint); it needs a user-confirmed re-plan, after which the target is a sprint of "
                             "this milestone")
        if sv["state"] == "closing" and sv["carry_over_to"] and sv["carry_over_to"] != target:
            raise cli._Usage(f"speckeeper: the sprint is closing toward {sv['carry_over_to']}; omit "
                             "--carry-over-to or name that sprint")
    try:
        r = pl.close_sprint(c, sv, target)
    except pl.Blocked as b:
        cli._emit({"close": {"sprint": key, "blocked": b.info}})
        return pl.BLOCKED
    cli._emit({"closed": {"sprint": key, **r}})
    return 0


def run_progress(args, cfg, c) -> int:
    from speckeeper import cli
    key = pl.need_key(args.sprint, "<sprint>")
    _, d, _ = c.request("GET", f"/sprints/{pl.q(key)}/progress")
    d = d if isinstance(d, dict) else {}
    sv = pl.sprint_view(d)
    cli._emit({"progress": {"sprint": pl.key_or_none(d.get("sprint")), "state": sv["state"], "kind": sv["kind"],
                            "milestone": sv["milestone"], "start_date": sv["start_date"],
                            "end_date": sv["end_date"], **pl.progress_view(d)}})
    return 0

"""``speckeeper task create`` (CCPLUGIN-80): file a task, e.g. a follow-up found while working another one.

    speckeeper task create --title T --body-file F|- [--priority P0-P3] [--epic KEY] [--tag X ...]
                           [--sprint KEY|active|backlog] [--component C] [--idempotency-key K]

* The body (the task's ``description``) is read like every other free text: a regular file or stdin, at most 16 KiB
  of UTF-8, and never one of the plugin's secret files, including one redirected into stdin.
* ``--sprint active`` is resolved here to the key of the project's one ``active`` iteration (the server's create takes
  a sprint key or ``backlog``, not ``active``). No active iteration, or more than one, is a usage error.
* **422 ``sprint_required``** (the project enforces sprints, and nothing was written): with no ``--sprint``, the
  create is re-sent ONCE in the active iteration and the output says so (``sprint_added``); with one, or with no
  single active iteration, it is the server's error line, exit 1.
* ``advisories`` from the response are passed on as code and field only (``sprint_missing`` means no sprint was set).
* An ``Idempotency-Key`` is always sent and printed. **The server does not honour it on create yet** (task 6183a460),
  so a create whose answer was lost (exit 7, ``maybe_applied``) must be checked with ``speckeeper task list`` (or
  ``GET .../tasks``) before it is re-sent; re-sending, even with ``--idempotency-key``, can create a duplicate until
  6183a460 is deployed.
* A 2xx without a task in it, a 503 from the create itself, a 404 ``Task '...' not found`` and a 409 with no string
  code are also exit 7 (``maybe_applied``): on DynamoDB each can follow the committed write (server follow-ups
  1eb7386d and 26b8439e). A 503 from the ``GET /sprints`` lookup stays exit 6 (nothing was sent to create).
* Output: one JSON object, ``{"created": {...}, "idempotency_key": ...}``. No binder nonce: a create claims nothing.
"""
from __future__ import annotations

import os
import re
import secrets
import stat
import sys

_CODE = re.compile(r"[a-z0-9_]{1,64}", re.ASCII)
_FIELD = re.compile(r"[a-z0-9_.]{1,64}", re.ASCII)
_SPRINT_KEY = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", re.ASCII)
PRIORITIES = ("P0", "P1", "P2", "P3")
VIEW = ("public_id", "key", "title", "status", "priority", "epic_key", "sprint", "version")
NOT_IDEMPOTENT = ("; the server does not honour Idempotency-Key on create yet (task 6183a460), so run "
                  "`speckeeper task list` (or GET .../tasks) and look for this title before re-sending: a re-send "
                  "can create a duplicate")


def register(sub) -> None:
    """Add ``create`` to the shared ``task`` group on the top-level subparsers ``sub``."""
    from speckeeper.cmd_task import task_group
    p = task_group(sub).add_parser("create", help="create a task (prints its id and key as JSON)")
    p.add_argument("--title", required=True)
    p.add_argument("--body-file", required=True, help="the task description: a file, or - for stdin")
    p.add_argument("--priority", choices=PRIORITIES)
    p.add_argument("--epic", help="an epic key")
    p.add_argument("--tag", action="append", default=[], help="a tag (repeatable)")
    p.add_argument("--sprint", help="a sprint key, active (the active iteration) or backlog")
    p.add_argument("--component")
    p.add_argument("--idempotency-key", help="sent as Idempotency-Key (not yet honoured on create: task 6183a460)")
    p.set_defaults(task_run=run)


def _read_body(path: str) -> str:
    from speckeeper import cli
    if path == "-":  # a secret file redirected into stdin is the same leak as naming it
        try:
            fd = sys.stdin.fileno()
            regular = stat.S_ISREG(os.fstat(fd).st_mode)
        except (OSError, ValueError, AttributeError):
            regular = False
        if regular and cli._is_refused(fd, "-"):
            raise cli._Usage("speckeeper: refusing to send a plugin secret file as text")
    return cli._read_text(path)


def _active_sprint(c) -> str:
    from speckeeper import cli
    _, rows, _ = c.request("GET", "/sprints", query={"state": "active", "kind": "iteration", "limit": 2})
    keys = [r.get("key") for r in rows if isinstance(r, dict)] if isinstance(rows, list) else []
    keys = [k for k in keys if isinstance(k, str) and _SPRINT_KEY.fullmatch(k)]
    if len(keys) != 1:
        raise cli._Usage("speckeeper: --sprint active needs exactly one active iteration; this project has "
                         f"{'none' if not keys else 'more than one'}, so name a sprint key or backlog")
    return keys[0]


def _advisories(data) -> list:
    out = []
    for a in (data.get("advisories") if isinstance(data, dict) else None) or []:
        if isinstance(a, dict) and isinstance(a.get("code"), str) and _CODE.fullmatch(a["code"]):
            f = a.get("field")
            out.append({"code": a["code"], "field": f if isinstance(f, str) and _FIELD.fullmatch(f) else None})
    return out


def _post(c, body: dict, key: str):
    from speckeeper import api
    try:
        return c.request("POST", "/tasks", body, {"Idempotency-Key": key})[1]
    except api.ApiError as e:
        if e.status == 503 and not e.waf:
            # Not "nothing written" for a create: on DynamoDB a 503 can follow the committed write (the post-commit
            # re-read, or an SDK resend that was then throttled; reliability gate). Status 0, so cli.run exits 7.
            e = api.ApiError(0, "maybe_applied", "the server answered 503 to the create; it may have been applied"
                             + NOT_IDEMPOTENT, e.retry_after)
        elif not e.waf and ((e.status == 404 and (e.message or "").startswith("Task '"))
                            or (e.status == 409 and not isinstance(e.code, str))):
            # Also after the committed write, on DynamoDB (reliability gate): a 404 "Task '<id>' not found" from the
            # eventually consistent re-read, or a code-less 409 from an SDK resend of the committed transaction. A
            # pre-write refusal names a Project/Epic (404) or carries a string code (409 sprint_not_open).
            e = api.ApiError(0, "maybe_applied", "the server answered %d to the create after it may have been "
                             "written; it may have been applied" % e.status + NOT_IDEMPOTENT)
        elif e.code == "maybe_applied":
            e.message = (e.message + NOT_IDEMPOTENT)[:600]
        e.idempotency_key = key  # printed with the error line
        raise e from None


def run(args, cfg, c) -> int:
    from speckeeper import api, cli
    agent = cli._agent(args)
    key = args.idempotency_key or secrets.token_hex(16)
    if not cli._IDEM.fullmatch(key):
        raise cli._Usage("speckeeper: --idempotency-key must be 8-128 letters, digits, - or _")
    body = {"title": args.title, "description": _read_body(args.body_file), "created_by": agent}
    for k, v in (("priority", args.priority), ("epic_key", args.epic), ("component", args.component)):
        if v is not None:
            body[k] = v
    if args.tag:
        body["tags"] = list(args.tag)
    if args.sprint is not None:
        body["sprint"] = _active_sprint(c) if args.sprint == "active" else args.sprint
    more = {}
    try:
        t = _post(c, body, key)
    except api.ApiError as e:
        if not (e.status == 422 and e.code == "sprint_required" and args.sprint is None):
            raise
        # Nothing was written (SPRINT-14 refuses before the write): add the active iteration and retry ONCE, with a
        # fresh key, as CLAUDE.md step 7 says. The key printed is the one the landed (or lost) attempt carried.
        try:
            body["sprint"] = more["sprint_added"] = _active_sprint(c)
        except cli._Usage:
            raise e from None  # no single active iteration to add: report the server's 422 itself
        key = secrets.token_hex(16)
        t = _post(c, body, key)
    if not isinstance(t, dict) or not isinstance(t.get("public_id"), str):
        # A 2xx DID create the task (the server does not deduplicate creates yet): never invite a blind re-send.
        e = api.ApiError(0, "maybe_applied", "the create answered 2xx without a task; it was probably applied"
                         + NOT_IDEMPOTENT)
        e.idempotency_key = key
        raise e
    adv = _advisories(t)
    view = {k: t.get(k) for k in VIEW if k in t}
    if "sprint" in view and not (isinstance(view["sprint"], str) and _SPRINT_KEY.fullmatch(view["sprint"])):
        view["sprint"] = None  # server text reaches the model only key-shaped, like the GET /sprints answer
    cli._emit({"created": view, "idempotency_key": key, **more,
               **({"advisories": adv} if adv else {})})
    return 0

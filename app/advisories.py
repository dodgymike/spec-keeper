"""SPRINT-1: machine-readable advisories on successful write responses.

An *advisory* tells a caller that the write it just made SUCCEEDED but relied
on behaviour that is going to change (a flag that will become required, a field
that will be enforced). It is the client-visible half of a staged rollout: the
server warns first, then enforces, and agents learn before the 4xx arrives.

Contract (``AGENTS_API.md`` → "Advisories on successful writes"):

* **Body (authoritative).** A successful (2xx) ``POST``/``PUT``/``PATCH``/
  ``DELETE`` whose JSON body is an object gains a top-level ``advisories``
  array. Each entry is ``{"code", "field", "phase", "enforce_after",
  "message"}``. ``code`` is the stable contract; ``message`` is prose and may
  change. The key is ABSENT when there is nothing to say, and never appears on a
  ``GET``/``HEAD``/``OPTIONS`` or an error response. The body is authoritative
  because the house agent client (``scripts/agent_token.authorized_request``)
  returns ``(status, body)`` and drops response headers.
* **Header (mirror).** ``X-Spec-Advisory: <code>[, <code>...]`` on the same
  responses, for curl, logs and proxies. It is the only channel when the body
  is not a JSON object (a list, or an empty 204). It is deliberately NOT in the
  CORS expose list: the dashboard reads the body.
* **Log.** One structured INFO line per advisory,
  ``{"advisory": "<code>", ...}``, unless the caller already emits its own
  structured line (``reopen_without_flag`` keeps its WARNING).

Codes emitted today (the registry is :data:`EMITTERS`): ``reopen_without_flag``
(BOARDUI-5 step 1, from ``app/storage/reopen.py``) and ``sprint_missing``
(SPRINT-12, from ``app/sprint_policy.py``, which logs its own
``{"sprint_advisory": ...}`` line and so passes ``log=False``).

Rules for producers (read before adding a code):

* Call :func:`add` only once the write has COMMITTED, and on an
  ``Idempotency-Key`` route only once you know this request won (a loser
  returns the winner's replayed body, which must not gain the loser's
  advisory). A replayed response never carries advisories.
* Storage may call it only for a fact that exists only after the commit,
  inside the adapter (``reopen`` needs the committed pre-image). A POLICY
  advisory (e.g. ``sprint_missing``) is decided in the blueprint from the
  returned DTO, never in both adapters (a parity risk).
* ``code``, ``field``, ``message`` and ``enforce_after`` are SERVER text:
  never build any of them from request data (they are reflected into the
  body). ``field`` is checked against the code pattern. ``log_fields`` must
  never carry a username, e-mail or token (log the opaque ``caller_sub``).
* Every route that can emit a code must document ``advisories`` on its
  response schema (``schemas._advisories_out``).
* The INFO line is ``{"advisory": <code>, "field", "phase", "project", ...}``;
  ``project`` is the route's ``slug`` when there is one. A producer that has
  its own structured line passes ``log=False``.

The collector is per REQUEST (``request.environ``), never ``flask.g``: a test
that holds an app context across requests would otherwise leak one request's
advisories into the next. Outside a request (CLI, scripts) ``add`` only logs.
"""
from __future__ import annotations

import json
import logging
import re

_log = logging.getLogger(__name__)

#: The ``request.environ`` key holding this request's advisories.
_ENV_KEY = "spec_server.advisories"
#: The mirror header. Codes only; never caller-supplied text.
HEADER = "X-Spec-Advisory"
#: Advisory codes are server constants. The pattern keeps a header value
#: injection (CR/LF, commas, quotes) impossible even if a caller ever passed a
#: derived string by mistake.
_CODE_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
#: The phases a staged rollout moves through. ``advisory`` = accepted, warned.
PHASES = frozenset({"advisory"})
#: Every code a producer may emit, and the routes (OpenAPI method + path) that
#: emit it. :func:`add` refuses (drops and logs at ERROR) a code that is not
#: here, and ``tests/test_advisories.py`` checks that each listed route
#: documents ``advisories`` on its 2xx response schema (SPRINT-12: the guard
#: test SPRINT-1 deferred). Adding a code means adding its routes here.
EMITTERS: dict[str, tuple[tuple[str, str], ...]] = {
    "reopen_without_flag": (
        ("post", "/api/v1/projects/{slug}/tasks/{ident}/status"),),
    "sprint_missing": (
        ("post", "/api/v1/projects/{slug}/tasks"),
        ("patch", "/api/v1/projects/{slug}/tasks/{ident}"),
        ("post", "/api/v1/projects/{slug}/epics"),
        ("patch", "/api/v1/projects/{slug}/epics/{key}"),
    ),
}
_WRITE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})


def _bucket():
    """This request's advisory list, or ``None`` outside a request."""
    try:
        from flask import has_request_context, request
        if not has_request_context():
            return None
        return request.environ.setdefault(_ENV_KEY, [])
    except RuntimeError:  # pragma: no cover - no request context
        return None


def _route_slug() -> str | None:
    """The current route's ``slug`` path argument, or ``None``."""
    try:
        from flask import has_request_context, request
        if not has_request_context():
            return None
        slug = (request.view_args or {}).get("slug")
        return str(slug)[:64] if slug else None
    except Exception:  # noqa: BLE001 - telemetry only
        return None


def add(code: str, *, message: str, field: str | None = None,
        phase: str = "advisory", enforce_after: str | None = None,
        log: bool = True, **log_fields) -> None:
    """Attach one advisory to the current response.

    Idempotent per ``(code, field)``: a write path that runs twice (a DynamoDB
    retry) still yields one entry. ``log_fields`` go only into the INFO line
    (never into the response). Never raises: an advisory is telemetry about a
    write that has already committed, and must not turn it into a 500."""
    try:
        if not _CODE_RE.fullmatch(code or ""):
            raise ValueError(f"invalid advisory code {code!r}")
        if code not in EMITTERS:
            raise ValueError(f"unregistered advisory code {code!r} (add it to EMITTERS)")
        if phase not in PHASES:
            raise ValueError(f"invalid advisory phase {phase!r}")
        if field is not None and not _CODE_RE.fullmatch(field):
            raise ValueError(f"invalid advisory field {field!r}")
        _check_route(code)
        entry = {"code": code, "field": field, "phase": phase,
                 "enforce_after": enforce_after, "message": str(message)}
        bucket = _bucket()
        if bucket is not None:
            if any(e["code"] == code and e["field"] == field for e in bucket):
                return
            bucket.append(entry)
        if log:
            record = {"advisory": code, "field": field, "phase": phase}
            slug = _route_slug()
            if slug is not None:
                record["project"] = slug
            record.update({k: v for k, v in log_fields.items() if v is not None})
            _log.info("%s", json.dumps(record, default=str))
    except Exception:  # noqa: BLE001 - lose an advisory, never a write
        try:
            _log.exception("advisory emission failed")
        except Exception:  # noqa: BLE001
            pass


_RULE_ARG = re.compile(r"<(?:[^:<>]+:)?([^<>]+)>")


def _check_route(code: str) -> None:
    """SPRINT-12 (architecture-reviewer P2-4): log ERROR (never drop: the write
    committed) when ``code`` is emitted from a route that ``EMITTERS`` does not
    list for it, so its response schema may not document ``advisories``."""
    try:
        from flask import has_request_context, request
        if not has_request_context() or request.url_rule is None:
            return
        path = _RULE_ARG.sub(r"{\1}", request.url_rule.rule)
        if (request.method.lower(), path) not in EMITTERS.get(code, ()):
            _log.error("advisory %s emitted from an unregistered route %s %s "
                       "(add it to app.advisories.EMITTERS)", code, request.method, path)
    except Exception:  # noqa: BLE001 - diagnostics only
        pass


def current() -> list[dict]:
    """A copy of this request's advisories (empty outside a request)."""
    bucket = _bucket()
    return [dict(e) for e in bucket] if bucket else []


def apply(response):
    """``after_request`` hook: put this request's advisories on ``response``.

    Only a 2xx response to a write method carries them. The body gains
    ``advisories`` only when it is a JSON object that does not already define
    the key; otherwise only the header is set. Never raises."""
    try:
        from flask import current_app, request
        items = request.environ.get(_ENV_KEY)
        if not items or request.method not in _WRITE_METHODS:
            return response
        if not 200 <= response.status_code < 300:
            return response
        response.headers[HEADER] = ", ".join(dict.fromkeys(e["code"] for e in items))
        if response.direct_passthrough or not response.is_json:
            return response
        body = response.get_json(silent=True)
        if not isinstance(body, dict) or "advisories" in body:
            return response
        body["advisories"] = [dict(e) for e in items]
        # The provider's own response() keeps the compact separators and the
        # trailing newline of every other JSON response: only the key differs.
        response.set_data(current_app.json.response(body).get_data())
    except Exception:  # noqa: BLE001 - the write already committed
        try:
            _log.exception("advisory injection failed")
        except Exception:  # noqa: BLE001
            pass
    return response


def register(app) -> None:
    """Install :func:`apply` as an app-level ``after_request`` hook."""
    app.after_request(apply)

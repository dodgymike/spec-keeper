"""Spec Server HTTP client for the plugin CLI (CCPLUGIN-7). Standard library only.

* Every request carries ``Authorization: Bearer`` from ``auth.TokenProvider`` (only when the server needs auth),
  a fixed ``User-Agent`` (the deployed API is behind Cloudflare, which bot-blocks Python-urllib's default), and
  JSON built in-process. No free text is ever shell-quoted.
* 401 is retried once after ``invalidate()``. 409, 412 and 503 are surfaced as ``ApiError`` with the server's
  ``code`` and, for 503, ``Retry-After``. They are never retried silently.
* **A Cloudflare HTML 403 is reported as a possible WAF block** (task 5582e608), not as an auth failure: the body
  is HTML, not the server's JSON error.
* Errors carry the status, the server's ``code`` and a short ``message``. They never carry the token or a
  request body.
* **Redirects are never followed** (origin pinning, CCPLUGIN-6): urllib's default handler would re-send the
  ``Authorization`` header to whatever host a 3xx names. A 3xx is an error here.
"""
from __future__ import annotations

import http.client
import json
import re
import socket
import urllib.error
import urllib.parse
import urllib.request

USER_AGENT = "spec-keeper-cc-plugin"
#: Longer than the deployed Lambda's 15 s timeout (infra/terraform/lambda.tf), so a slow write is waited for rather
#: than reported as failed while it still lands (reliability gate). urllib applies it per socket operation.
DEFAULT_TIMEOUT = 20.0
MAX_RESPONSE_BYTES = 8 * 1024 * 1024
_SLUG = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", re.ASCII)
_TASK_REF = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", re.ASCII)
#: A lock resource the server accepts (no leading '/', no whitespace, '?', '#' or control characters), held to
#: printable ASCII here, at most 500 characters (LOCK_RESOURCE_MAX_LEN).
_RESOURCE = re.compile(r"(?!/)(?:(?![?#])[!-~]){1,500}", re.ASCII)
_CODE = re.compile(r"[a-z0-9_]{1,64}", re.ASCII)
_RETRY_AFTER = re.compile(r"\d{1,6}|[A-Za-z]{3}, \d{2} [A-Za-z]{3} \d{4} \d{2}:\d{2}:\d{2} GMT", re.ASCII)
WAF_HINT = ("possible Cloudflare WAF block (task 5582e608): the request was refused by the edge with an HTML page, "
            "not by the Spec Server; shell-shaped text in a body triggers it. This is not an auth failure.")


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None  # urllib then raises HTTPError(code): the token never follows a redirect


_OPENER = urllib.request.build_opener(_NoRedirect)


class ApiError(RuntimeError):
    def __init__(self, status: int, code: str | None, message: str, retry_after: str | None = None,
                 waf: bool = False):
        super().__init__(f"HTTP {status}" + (f" {code}" if code else "") + f": {message}")
        self.status, self.code, self.message, self.retry_after, self.waf = status, code, message, retry_after, waf


def looks_like_waf(status: int, content_type: str, body: bytes) -> bool:
    if status != 403 or "json" in (content_type or "").lower():
        return False  # the server's own JSON 403 is never a WAF block, whatever text it quotes
    head = body[:2048].lower()
    return "html" in (content_type or "").lower() or b"<html" in head or b"cloudflare" in head


def _short(text: str, n: int = 300) -> str:
    text = re.sub(r"\s+", " ", text).strip()
    return text[:n]


def _not_sent(reason) -> bool:
    """A failure before anything reached the server: the name did not resolve or the connection was refused."""
    return isinstance(reason, (socket.gaierror, ConnectionRefusedError)) or (
        isinstance(reason, OSError) and getattr(reason, "errno", None) in (101, 111, 113))  # unreachable, refused


def _maybe_applied(exc) -> "ApiError":
    return ApiError(0, "maybe_applied", "the request was sent but no complete answer came back (%s); it may have "
                    "been applied, so check before re-running" % type(exc).__name__)


class Client:
    def __init__(self, api_base: str, project: str, token_provider=None, opener=None,
                 timeout: float = DEFAULT_TIMEOUT):
        if not _SLUG.fullmatch(project):
            raise ValueError("invalid project slug")
        self.base = api_base.rstrip("/") + "/api/v1/projects/" + project
        self.tokens, self._open, self.timeout = token_provider, opener or _OPENER.open, timeout
        from speckeeper.auth import origin_of
        self._origin_of = origin_of
        self.origin = origin_of(api_base)

    # ------------------------------------------------------------------------------------ transport
    def request(self, method: str, path: str, body=None, headers=None, query=None, raw_body=None,
                content_type=None, raw_response=False, read_only=False):
        """Returns ``(status, parsed JSON or None, response headers)``; raises ApiError on >= 400.

        ``raw_body`` (bytes) with ``content_type`` sends those bytes as-is instead of JSON-encoding ``body`` (the
        import document, CCPLUGIN-60); the two are exclusive. ``raw_response=True`` returns the response bytes
        unparsed in place of the JSON (the export document); a GET body that is too large is then a plain
        error, not ``maybe_applied``, because a read changed nothing (a non-GET keeps ``maybe_applied``). ``read_only=True``
        marks a non-GET call that writes nothing (the import dry run): its failures map like a GET's. Neither changes
        any other guarantee. A body shorter than its ``Content-Length`` (the connection closed early) is an error on
        every path, never a short answer."""
        if raw_body is not None and (body is not None or not content_type):
            raise ValueError("a raw body needs a content type and excludes a JSON body")
        ro = read_only or method == "GET"
        url = self.base + path + (("?" + urllib.parse.urlencode(query)) if query else "")
        data = bytes(raw_body) if raw_body is not None else (json.dumps(body).encode() if body is not None else None)
        for attempt in (0, 1):
            h = {"User-Agent": USER_AGENT, "Accept": "application/json", **(headers or {})}
            if data is not None:
                h["Content-Type"] = content_type if raw_body is not None else "application/json"
            if self.tokens is not None:
                # The token goes only to the approved origin: the URL actually requested must have exactly that
                # origin (security gate, CCPLUGIN-6), whatever the path or query held.
                if self.origin is None or self._origin_of(url.split("?", 1)[0]) != self.origin:
                    raise ApiError(0, "origin", "refusing to send a token to a URL outside the approved API origin")
                h["Authorization"] = "Bearer " + self.tokens.token()
            req = urllib.request.Request(url, data=data, headers=h, method=method)
            try:
                with self._open(req, timeout=self.timeout) as resp:
                    raw = resp.read(MAX_RESPONSE_BYTES + 1)
                    status, headers = resp.status, dict(resp.headers.items())
            except urllib.error.HTTPError as exc:
                raw = exc.read(65536) if exc.fp else b""
                ctype = exc.headers.get("Content-Type", "") if exc.headers else ""
                if exc.code == 401 and attempt == 0 and self.tokens is not None:
                    self.tokens.invalidate()
                    continue
                if looks_like_waf(exc.code, ctype, raw):
                    raise ApiError(403, "waf_block", WAF_HINT, waf=True) from None
                code, msg = None, ""
                try:
                    d = json.loads(raw)
                    if isinstance(d, dict):
                        code = d.get("code") if isinstance(d.get("code"), str) else None
                        msg = d.get("message") if isinstance(d.get("message"), str) else ""
                except ValueError:
                    msg = ""
                # Server-controlled text reaches the model through stdout: only a code-shaped code and a
                # Retry-After that is a number of seconds or an HTTP date are passed on (security gate).
                code = code if code and _CODE.fullmatch(code) else None
                retry = exc.headers.get("Retry-After") if exc.headers else None
                retry = retry.strip() if isinstance(retry, str) and _RETRY_AFTER.fullmatch(retry.strip()) else None
                if not ro and exc.code >= 500 and exc.code != 503:
                    # A Lambda timeout after the write committed surfaces as an API Gateway 500 (or a 502/504 from the
                    # edge): the mutation may have landed (reliability gate). 503 is the server's "nothing written".
                    raise ApiError(exc.code, "maybe_applied", "the server answered %d; the request may have been "
                                   "applied, so check before re-running" % exc.code, retry) from None
                raise ApiError(exc.code, code, _short(msg) or "request failed", retry) from None
            except urllib.error.URLError as exc:
                if ro or _not_sent(exc.reason):  # a read never "may have been applied"
                    raise ApiError(0, "network", f"could not reach the Spec Server ({type(exc.reason).__name__})") \
                        from None
                raise _maybe_applied(exc.reason) from None
            except (TimeoutError, OSError, http.client.HTTPException) as exc:
                if ro:
                    raise ApiError(0, "network", f"could not reach the Spec Server ({type(exc).__name__})") from None
                raise _maybe_applied(exc) from None
            clen = next((v for k, v in headers.items() if k.lower() == "content-length"), None)
            if clen is not None and len(raw) <= MAX_RESPONSE_BYTES and str(clen).strip().isdigit() \
                    and int(str(clen).strip()) != len(raw):
                # http.client returns a short body with no error when the connection closes early
                if ro:
                    raise ApiError(0, "network", "the response was cut short (the connection closed early)")
                raise ApiError(0, "maybe_applied", "the response was cut short; the request may have been applied, "
                               "so check before re-running")
            if raw_response:
                if len(raw) > MAX_RESPONSE_BYTES and not ro:  # a write may have landed
                    raise ApiError(0, "maybe_applied", "the response was too large to read; the request may have "
                                   "been applied, so check before re-running")
                if len(raw) > MAX_RESPONSE_BYTES:
                    raise ApiError(0, "too_large", "the response was larger than the %d byte limit"
                                   % MAX_RESPONSE_BYTES)
                return status, raw, headers
            # A 2xx whose body is cut short, too big or not JSON: the server DID act, the answer just did not arrive.
            if len(raw) > MAX_RESPONSE_BYTES:
                raise ApiError(0, "maybe_applied", "the response was too large to read; the request may have been "
                               "applied, so check before re-running")
            try:
                return status, (json.loads(raw) if raw else None), headers
            except ValueError:
                raise ApiError(0, "maybe_applied", "the response was not JSON; the request may have been applied, "
                               "so check before re-running") from None
        raise ApiError(401, "unauthorized", "authentication failed after a re-mint")

    # ----------------------------------------------------------------------------------- task verbs
    @staticmethod
    def _ref(task: str) -> str:
        if not _TASK_REF.fullmatch(task):
            raise ValueError("invalid task reference")
        return urllib.parse.quote(task, safe="")

    def claim_next(self, agent, epic=None, priority_max=None, lease_ttl=None, idempotency_key=None, sprint=None):
        """``idempotency_key``: send the SAME key when re-sending a claim that timed out or got 503, so a claim
        that did land is returned instead of a second task being taken (AGENTS_API.md → claim-next).
        ``sprint`` (SPRINT-11 filter): a sprint key or public_id, ``backlog``, ``active`` or ``none``; omitted
        when None, so a server deployed before the sprint work never sees the field."""
        body = {"agent": agent}
        for k, v in (("epic", epic), ("priority_max", priority_max), ("lease_ttl", lease_ttl),
                     ("sprint", sprint)):
            if v is not None:
                body[k] = v
        hdr = {"Idempotency-Key": idempotency_key} if idempotency_key else None
        status, data, _ = self.request("POST", "/tasks/claim-next", body, hdr)
        return None if status == 204 else data

    def get_task(self, task):
        return self.request("GET", f"/tasks/{self._ref(task)}")[1]

    def renew(self, task, agent, lease_ttl=None):
        body = {"agent": agent, **({"lease_ttl": lease_ttl} if lease_ttl else {})}
        return self.request("POST", f"/tasks/{self._ref(task)}/renew", body)[1]

    def complete(self, task, agent, commit_sha=None, test_summary=None, proof_cmd=None, repo=None,
                 if_match=None):
        body = {"agent": agent}
        for k, v in (("commit_sha", commit_sha), ("test_summary", test_summary), ("proof_cmd", proof_cmd),
                     ("repo", repo)):
            if v is not None:
                body[k] = v
        hdr = {"If-Match": if_match} if if_match else None
        return self.request("POST", f"/tasks/{self._ref(task)}/complete", body, hdr)[1]

    def release(self, task, agent, reset_to="todo", if_match=None):
        hdr = {"If-Match": if_match} if if_match else None
        return self.request("POST", f"/tasks/{self._ref(task)}/release", {"reset_to": reset_to, "agent": agent},
                            hdr)[1]

    def set_status(self, task, status, agent, note=None):
        return self.request("POST", f"/tasks/{self._ref(task)}/status",
                            {"status": status, "note": note, "agent": agent})[1]

    def note(self, task, body, author):
        return self.request("POST", f"/tasks/{self._ref(task)}/notes", {"body": body, "author": author})[1]

    def reserve(self, namespace, reserved_by, idempotency_key=None):
        hdr = {"Idempotency-Key": idempotency_key} if idempotency_key else None
        return self.request("POST", "/reservations", {"namespace": namespace, "reserved_by": reserved_by}, hdr)[1]

    # ------------------------------------------------------------------------------- resource leases
    @staticmethod
    def _resource(resource: str) -> str:
        if not isinstance(resource, str) or not _RESOURCE.fullmatch(resource) or any(
                seg in (".", "..") for seg in resource.split("/")):
            # a dot segment would let a normalising proxy route the call (and the token) to another path
            raise ValueError("invalid lock resource")
        return urllib.parse.quote(resource, safe=":/@=,+-._~")

    def lock_acquire(self, resource, holder, ttl_seconds=None, note=None):
        """201 fresh/steal, 200 re-acquire by the holder; a live lease held by someone else is a 409 (exit 4),
        with ``Retry-After``. ``holder`` is used by the server only when auth is off."""
        self._resource(resource)
        body = {"resource": resource, "holder": holder}
        if ttl_seconds is not None:
            body["ttl_seconds"] = ttl_seconds
        if note is not None:
            body["note"] = note
        return self.request("POST", "/locks", body)[1]

    def lock_renew(self, resource, fence, holder, ttl_seconds=None):
        body = {"fence": fence, "holder": holder, **({"ttl_seconds": ttl_seconds} if ttl_seconds is not None else {})}
        return self.request("POST", f"/locks/{self._resource(resource)}/renew", body)[1]

    def lock_release(self, resource, fence, holder):
        self.request("POST", f"/locks/{self._resource(resource)}/release", {"fence": fence, "holder": holder})

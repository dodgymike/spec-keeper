"""BOARDUI-5 (staged, human decision 2026-11-19): the reopen flag on ``/status``.

A "reopen" is a ``POST /tasks/{id}/status`` that moves a FINISHED task (any of
``TERMINAL_STATUSES``: done, superseded, cancelled) back to an OPEN status. The
caller says it means it with ``reopen: true``.

Step 1 (this module): the flag is accepted and NOT enforced. A reopen without
it still commits; it only emits one WARNING line so the operator can see which
callers still need updating before step 3 turns it into a 409. ``PATCH`` is
deliberately out of scope (decision note on BOARDUI-5).

Both adapters call :func:`warn_if_unflagged` AFTER their write has committed,
with the status they actually committed FROM (the locked row on Postgres, the
winning attempt's read on DynamoDB), so a 412/409/503 logs nothing.

SPRINT-1: the same call also attaches a ``reopen_without_flag`` advisory to the
response (``app/advisories.py``), so the CALLER sees the warning in the body's
``advisories`` array and the ``X-Spec-Advisory`` header, not only the operator.
"""
from __future__ import annotations

import json
import logging
import unicodedata

from ..models import TERMINAL_STATUSES, TaskStatus

_log = logging.getLogger(__name__)

_TERMINAL = frozenset(s.value for s in TERMINAL_STATUSES)
#: The cap on a logged label; ``_acting_agent`` labels are caller-supplied text.
_LABEL_MAX = 64


def _status_value(status) -> str | None:
    if status is None:
        return None
    return status.value if isinstance(status, TaskStatus) else str(status)


def is_reopen(from_status, to_status) -> bool:
    """True when ``from_status`` is finished and ``to_status`` is open."""
    f, t = _status_value(from_status), _status_value(to_status)
    return f in _TERMINAL and t is not None and t not in _TERMINAL


def _safe_label(label) -> str | None:
    """The agent label, or ``None`` when it looks like an e-mail address.

    ``_acting_agent`` falls back to the verified ``username``, which for a
    Cognito agent is a namespaced e-mail alias (and for a human may be an
    address): never log one."""
    if label is None:
        return None
    text = str(label).strip()
    # NFKC folds lookalikes (fullwidth/small commercial at) to "@"; "%40" is
    # the URL-encoded form (security P2-1).
    folded = unicodedata.normalize("NFKC", text)
    if not text or "@" in folded or "%40" in folded.lower():
        return None
    return text[:_LABEL_MAX]


def _caller_sub() -> str | None:
    """The verified token's ``sub`` (an opaque uuid), or ``None`` outside a
    request or with auth off. Never the username, which can be an e-mail.

    Logged as ``caller_sub``: pseudonymous, log-only (subject to the Lambda log
    group's retention), and already stored server-side as the status-clock and
    timer ``principal_sub``."""
    try:
        from flask import has_request_context
        if not has_request_context():
            return None
        from ..helpers import current_identity
        sub = (current_identity() or {}).get("sub")
        return str(sub)[:_LABEL_MAX] if sub else None
    except RuntimeError:  # pragma: no cover - no app context
        return None


def warn_if_unflagged(*, project: str, task_pubid: str, from_status, to_status,
                      reopen: bool, agent: str | None) -> None:
    """Log ``{"status_event": "reopen_without_flag", ...}`` at WARNING when a
    committed ``/status`` reopened a finished task without ``reopen: true``.

    One JSON object per line (the ``lock_event`` convention in
    ``locks.log_lock_event``): caller-supplied text such as ``agent`` comes back
    JSON-escaped, so it cannot forge another field. Alert on the
    ``status_event`` FIELD. Never raises: the write has already committed, and a
    telemetry failure must not turn it into a 500 the caller would retry."""
    try:
        if reopen or not is_reopen(from_status, to_status):
            return
        record = {"status_event": "reopen_without_flag",
                  "project": str(project),
                  "task": str(task_pubid),
                  "from_status": _status_value(from_status),
                  "to_status": _status_value(to_status)}
        label = _safe_label(agent)
        if label is not None:
            record["agent"] = label
        sub = _caller_sub()
        if sub is not None:
            record["caller_sub"] = sub
        _log.warning("%s", json.dumps(record))
        # The WARNING above is this advisory's structured log line, so the
        # generic INFO line is suppressed (log=False): one line per event.
        from .. import advisories
        advisories.add(
            "reopen_without_flag", field="reopen",
            message=("This moved a finished task back to an open status without "
                     "\"reopen\": true. Send \"reopen\": true on such a move; it "
                     "will become required."),
            log=False)
    except Exception:  # noqa: BLE001 - telemetry may lose a line, never a write
        try:
            _log.exception("reopen telemetry failed")
        except Exception:  # noqa: BLE001
            pass

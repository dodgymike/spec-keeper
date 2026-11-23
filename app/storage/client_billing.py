"""PORTAL-3: the client billing summary's storage inputs, in ONE module both
adapters call (parity by construction, as ``report.py`` does for BILLING-4).

H3 (``BOARDS_DEEPDIVE.md``): a client sees only TOTALS of ITS OWN effective
work, only from the moment each task became its own (the PORTAL-2 hand-over,
``clients.client_since``), never a person, never a rate, never a running timer.

``build`` is the body of ``client_billing_inputs`` on each adapter. It reads
through the adapter's PUBLIC methods called on the CLASS
(``type(store).report_tuples(store, ...)``), NOT ``store.report_tuples(...)``:
the instance attributes are the request-scope guard's wrappers
(``scoped_reads.install_scope_guard``), which would refuse these unscoped reads
inside a verified client request. That is deliberate and sanctioned: the guard
admitted ``client_billing_inputs`` itself with exactly the verified scope, this
method is the scoped entry point, and everything it composes is filtered here
before anything is returned. Nothing else may use this trick.

Also here: the audit snapshot of a (client, project) pair's portal settings
(the H3 opt-in setter, ``set_client_portal_settings``; per project since task
18b3aaaf).
"""
from __future__ import annotations

import dataclasses

from . import clients as CL
from . import report as RP
from .dto import ClientBillingInputsDTO

#: The ONLY keys a ``client`` audit snapshot carries (an explicit allow-list).
SETTINGS_SNAPSHOT_KEYS = ("show_amounts", "show_hours")


def settings_snapshot(portal_settings) -> dict:
    """The normalised, allow-listed audit snapshot of a client's portal
    settings: ``None`` (the defaults) and ``{}`` and ``{"show_hours": False}``
    all read as everything off."""
    ps = portal_settings or {}
    return {k: ps.get(k) is True for k in SETTINGS_SNAPSHOT_KEYS}


def validate_settings(settings) -> dict | None:
    """``CL.validate_portal_settings``, the ONE rule (``ValueError`` on a bad
    value; routes map it to 422). ``None`` = the defaults."""
    return CL.validate_portal_settings(settings)


def clip_tuple(t, since):
    """The slice of ``t`` at or after ``since``, whole seconds floored, else
    ``None`` (``since`` unknown, wholly before it, or under a second left)."""
    if since is None:
        return None
    since = CL._aware(since)
    if t.end <= since:
        return None
    if t.start >= since:
        return t
    start = since
    secs = int((t.end - start).total_seconds())
    if secs <= 0:
        return None
    return dataclasses.replace(t, start=start, seconds=secs)


def build(store, slug: str, *, client_scope, start, end) -> ClientBillingInputsDTO:
    """See the module docstring and ``StorageBackend.client_billing_inputs``."""
    scope = CL.require_client_scope(client_scope)
    cls = type(store)  # class calls: bypass the instance guard on purpose
    budget = RP.Budget()
    client = cls.get_client(store, scope)  # NotFound(CLIENT_NOT_FOUND) if malformed
    # Task 18b3aaaf: the opt-in is THIS project's, never the client's. NotFound
    # when the client is no longer attached here (fail closed).
    client = dataclasses.replace(
        client, portal_settings=cls.client_portal_settings(store, slug, scope))
    # The (cheaper) task read goes first and charges the budget itself, so an
    # over-large project fails before the time-entry read.
    tasks, sinces = store._client_task_sinces(slug, scope, budget)
    raw = cls.report_tuples(store, slug, start=start, end=end,
                            include={RP.KIND_TRACKED}, budget=budget)
    tuples = []
    for t in raw:
        if (t.kind != RP.KIND_TRACKED or t.open or not t.task_exists
                or t.task_pubid not in tasks or t.effective_client_id != scope):
            continue
        t = clip_tuple(t, sinces.get(t.task_pubid))
        if t is not None:
            # Never a person on a client read; pricing does not use it.
            tuples.append(dataclasses.replace(t, principal_sub=None))
    visible = cls.list_epics(store, slug, client_scope=scope)
    budget.take(len(visible), project=slug)
    wanted = {t.epic_key for t in tuples if t.epic_key is not None}
    epic_ids = {}
    if wanted:
        everything = cls.list_epics(store, slug)
        budget.take(len(everything), project=slug)
        epic_ids = {e.key: e.public_id for e in everything if e.key in wanted}
    rates = list(cls.list_rates(store, project=slug))
    budget.take(len(rates), project=slug)
    own = list(cls.list_rates(store, client_id=scope))
    budget.take(len(own), project=slug)
    return ClientBillingInputsDTO(
        client=client, tasks=tasks, sinces=sinces,
        epics={e.key: (e.public_id, e.title) for e in visible},
        epic_ids=epic_ids, tuples=tuples, rates=rates + own)

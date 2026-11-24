"""Billing service (BILLING-5): rates, money and rounding over report tuples.

This module is the ONE place money is computed (``BOARDS_DEEPDIVE.md`` §8.2:
"rate resolution, money and rounding run once, in shared service code"), so the
two storage backends cannot price or round differently: each adapter only
returns ``ReportTupleDTO`` slices (``report_tuples``, BILLING-4) and rate rows
(``list_rates``, BILLING-2), and everything here is plain Python over them. No
Flask, no storage calls, no permission checks: the route
(``app/blueprints/reports.py``) decides who may see what and calls this.

Rules (human decisions H6, H7, H8 and 3a39d3a6; DECISIONS.md, BILLING-5 entry):

* **Integer minor units, one currency per client (H6).** Money is exact while it
  is summed: integer ``seconds * amount_minor_per_hour``, divided by 3600 only
  in the one rounding (a ``Fraction``), never a float. Each output row is rounded half-even ONCE per currency
  (``round_half_even``); every total is rounded once from the EXACT sum of the
  slices, never by adding rounded rows, so the rows of a currency may add up to
  a total that differs from its ``currency_totals`` entry by a few minor units.
  Amounts in different currencies are never added together.
* **Effective-dated rates (H6).** A slice is split at every ``effective_from``
  of a rate on its chain that falls inside it, and each piece is priced with the
  rate in force at the piece's start. Both kinds are split, tracked entries
  included: the deep-dive's "an entry is priced at its start time" leaned on a
  12 h cap that is now 7 days (0a1b557d), long enough for a rate change to
  fall inside one entry. Piece seconds are cut at whole seconds from the slice's
  start, so the pieces always add up to exactly the slice's ``seconds``.
* **The cascade (H7):** task -> epic -> project -> client, most specific first,
  for rate kind ``tracked`` or ``status:<status>``. At each scope the rate in
  force is ``rates.newest`` (newest ``effective_from <= t``, ties to the newest
  ``(created_at, public_id)``).
* **Currency (3a39d3a6, decided 2026-11-21).** A rate's currency is checked
  only when it is written (BILLING-2), so a later override or a client currency
  change can leave a stored rate in another currency. A rate whose currency is
  not the slice's effective client's currency is SKIPPED and the chain carries
  on upward. When nothing on the chain matches, the money is 0 and the row is
  flagged ``no_rate``.
* **No rate.** A ``tracked`` slice with no usable rate is 0 and flagged
  ``no_rate``. A ``status:<s>`` slice with no rate anywhere is the H7 default:
  0, NOT flagged (status billing is off unless a manager sets a rate); it is
  flagged ``no_rate`` only when a rate existed but every one was in another
  currency. ``agent`` time (H8, rate 0) has no source yet (TELEM), so a report
  cannot include it.
* **What is priced.** Only CLOSED slices (``open=False``) of work attributed to
  a client that is attached to the project NOW. An open slice (a running timer,
  a task's current status) is provisional: its seconds are reported and the row
  is flagged ``provisional``, but it carries no money. A slice whose effective
  client is not a live attachment (a deleted task's record naming a client
  detached since; d851eae2 is the open human decision) is ``unattributed``: it
  is never billed, shown under, or re-cascaded to any client; its seconds count
  under a null client and the row is flagged ``unattributed``. Time in a
  terminal status is never reported, so never priced (report.TERMINAL_STATUSES;
  8fe06c93 is the open human decision).
"""
from __future__ import annotations

import bisect
import csv
import io
from dataclasses import dataclass, field
from datetime import timedelta
from fractions import Fraction

from .storage import rates as R
from .storage.dto import ReportTupleDTO
from .storage.report import KIND_STATUS, KIND_TRACKED, REPORTED_STATUSES

ROUNDING = "half_even_per_row"

GROUP_CLIENT, GROUP_PROJECT, GROUP_EPIC = "client", "project", "epic"
GROUP_TASK, GROUP_PRINCIPAL = "task", "principal"
GROUP_BY = (GROUP_CLIENT, GROUP_PROJECT, GROUP_EPIC, GROUP_TASK, GROUP_PRINCIPAL)

#: Most rows one report may return (BOARDS_DEEPDIVE.md §8.2). Past it the
#: report is refused (422 ``report_too_large``), never truncated.
MAX_REPORT_ROWS = 10_000
#: Most projects one cross-project report may cover. Each costs ~20 sequential
#: storage round trips before its time is parsed (performance-reviewer: 50 could
#: pass the 15 s Lambda timeout); checked on the membership list, before any
#: per-project read.
MAX_REPORT_PROJECTS = 20
#: Largest ENVELOPE size, in bytes (``envelope_bytes``): the body is embedded in
#: the Lambda response as a JSON string, so every quote, backslash and control
#: character grows when escaped (up to 2x for a quote-heavy label). 6 MiB is
#: the hard cap; this leaves room for headers. Past it: 422, never a cut body.
MAX_RESPONSE_BYTES = 5_800_000
#: Wall-clock budget of one report, in seconds, checked between projects and
#: before pricing and the dump: past it, 422 ``report_too_large`` with a log
#: line, rather than the 15 s Lambda timeout's code-less 5xx.
REPORT_DEADLINE_S = 10.0

#: Row flags anyone who may see the row sees.
FLAG_PROVISIONAL = "provisional"   # has open (still running) time; it is not priced
FLAG_DELETED = "deleted"           # a task row whose task has been deleted
#: Pricing flags: money data, billing callers only (``price_flags``).
PRICE_NO_RATE = "no_rate"
PRICE_UNATTRIBUTED = "unattributed"

_SECOND = timedelta(seconds=1)


def round_half_even(x: Fraction) -> int:
    """Round an exact amount to an integer, ties to even (H6). Never a float."""
    q, r = divmod(x.numerator, x.denominator)  # floor division: 0 <= r < den
    twice = 2 * r
    if twice > x.denominator or (twice == x.denominator and q % 2 == 1):
        q += 1
    return q


class RateIndex:
    """Rate rows by ``(scope_type, scope_id, rate_kind)``, each series sorted as
    ``rates.newest`` orders them, so the rate in force at ``t`` is one bisect."""

    def __init__(self, rows):
        series: dict[tuple, list] = {}
        for r in rows:
            series.setdefault((r.scope_type, r.scope_id, r.rate_kind), []).append(r)
        self._series = {}
        for k, rs in series.items():
            rs.sort(key=lambda r: (r.effective_from, r.created_at, r.public_id))
            self._series[k] = (rs, [r.effective_from for r in rs])

    def newest(self, scope_type, scope_id, kind, at):
        """``rates.newest`` of one series: the last row with ``effective_from <=
        at`` in ``(effective_from, created_at, public_id)`` order, or None."""
        s = self._series.get((scope_type, scope_id, kind))
        if s is None:
            return None
        rows, starts = s
        i = bisect.bisect_right(starts, at)
        return rows[i - 1] if i else None

    def changes(self, chain, kind, a, b):
        """Every ``effective_from`` of a rate on ``chain`` strictly inside ``(a, b)``."""
        out = set()
        for scope_type, scope_id in chain:
            s = self._series.get((scope_type, scope_id, kind))
            if s is None:
                continue
            _rows, starts = s
            lo = bisect.bisect_right(starts, a)
            hi = bisect.bisect_left(starts, b)
            out.update(starts[lo:hi])
        return sorted(out)


def resolve(index: RateIndex, chain, kind: str, at, currency: str):
    """``(rate or None, skipped)``: the first rate on ``chain`` (most specific
    first) in force at ``at`` whose currency is ``currency``; ``skipped`` is True
    when a rate in another currency was passed over on the way (3a39d3a6)."""
    skipped = False
    for scope_type, scope_id in chain:
        r = index.newest(scope_type, scope_id, kind, at)
        if r is None:
            continue
        if r.currency == currency:
            return r, skipped
        skipped = True
    return None, skipped


@dataclass
class ProjectContext:
    """What pricing and labelling one project's tuples needs, read by the route.
    ``clients``: the clients attached to the project NOW (public id -> DTO).
    ``epic_ids``: epic key -> epic public id (rates are keyed by public id).
    ``rates``: a ``RateIndex`` of the project's rates plus its attached
    clients' rates, or None when the caller may not see money (then nothing is
    priced). ``epic_titles`` / ``member_names`` are labels, read only when the
    grouping needs them."""
    slug: str
    name: str
    public_id: str
    clients: dict = field(default_factory=dict)
    epic_ids: dict = field(default_factory=dict)
    epic_titles: dict = field(default_factory=dict)
    member_names: dict = field(default_factory=dict)
    rates: RateIndex | None = None

    def client_of(self, t: ReportTupleDTO):
        """The slice's effective client if it is attached to the project now,
        else None (unattributed: never billed or shown under any client)."""
        cid = t.effective_client_id
        return cid if cid is not None and cid in self.clients else None


def _kind(t: ReportTupleDTO) -> str:
    return R.KIND_TRACKED if t.kind == KIND_TRACKED else R.KIND_STATUS_PREFIX + t.status


def price(ctx: ProjectContext, t: ReportTupleDTO, client_id: str):
    """Price one CLOSED, attributed slice: ``(amount, no_rate_seconds)``, where
    ``amount`` is the EXACT money times 3600 (an int: seconds x minor units per
    hour), so sums stay integer and ``_amounts`` divides once when rounding.
    The slice is split at the rate changes on its chain inside it."""
    currency = ctx.clients[client_id].currency
    chain = R.chain(task_id=t.task_pubid, epic_id=ctx.epic_ids.get(t.epic_key),
                    project_id=ctx.public_id, client_id=client_id)
    kind = _kind(t)
    cuts = [t.start, *ctx.rates.changes(chain, kind, t.start, t.end)]
    offsets = [min(max((c - t.start) // _SECOND, 0), t.seconds) for c in cuts] + [t.seconds]
    amount, no_rate = 0, 0  # exact: seconds x minor-per-hour, /3600 at rounding
    for i, at in enumerate(cuts):
        secs = offsets[i + 1] - offsets[i]
        if secs <= 0:
            continue
        rate, skipped = resolve(ctx.rates, chain, kind, at, currency)
        if rate is None:
            if kind == R.KIND_TRACKED or skipped:
                no_rate += secs
            continue
        amount += secs * int(rate.amount_minor_per_hour)
    return amount, no_rate


def _key(group_by: str, ctx: ProjectContext, t: ReportTupleDTO, client_id):
    if group_by == GROUP_CLIENT:
        return (client_id,)
    if group_by == GROUP_PROJECT:
        return (ctx.slug,)
    if group_by == GROUP_EPIC:
        return (ctx.slug, t.epic_key)
    if group_by == GROUP_TASK:
        return (ctx.slug, t.task_pubid)
    return (t.principal_sub,)


class _Row:
    __slots__ = ("fields", "label", "tracked", "status", "money", "flags", "price_flags")

    def __init__(self, fields_, label):
        self.fields, self.label = fields_, label
        self.tracked = 0
        self.status: dict[str, int] = {}
        self.money: dict[str, list] = {}   # currency -> [amount x 3600, seconds, no_rate_seconds]
        self.flags: set[str] = set()
        self.price_flags: set[str] = set()


def _fields(group_by, ctx, t, client_id) -> tuple[dict, str | None]:
    if group_by == GROUP_CLIENT:
        c = ctx.clients.get(client_id) if client_id else None
        return {"client_id": client_id}, (c.name if c else None)
    if group_by == GROUP_PROJECT:
        return {"project": ctx.slug}, ctx.name
    if group_by == GROUP_EPIC:
        return ({"project": ctx.slug, "epic_key": t.epic_key},
                ctx.epic_titles.get(t.epic_key) if t.epic_key else None)
    if group_by == GROUP_TASK:
        return {"project": ctx.slug, "task_id": t.task_pubid, "epic_key": t.epic_key}, None
    return {"principal_sub": t.principal_sub}, ctx.member_names.get(t.principal_sub)


def _sort_key(key):
    return tuple(("", "") if v is None else ("1", v) for v in key)


def aggregate(projects, *, group_by: str, priced: bool) -> dict:
    """Group ``projects`` (``[(ProjectContext, [ReportTupleDTO])]``) by
    ``group_by``, summing exact seconds, and price closed attributed slices when
    ``priced`` (the route passes True only for a caller who holds billing on
    EVERY project here; each context then has a ``RateIndex``). Returns the
    report body minus its request echo: ``rows`` (sorted by group key), ``totals``
    and ``currency_totals``. Raises nothing; the route applies the row cap."""
    if group_by not in GROUP_BY:
        raise ValueError(group_by)
    rows: dict[tuple, _Row] = {}
    tot_tracked, tot_status = 0, {}
    tot_money: dict[str, list] = {}
    for ctx, tuples in projects:
        for t in tuples:
            client_id = ctx.client_of(t)
            key = _key(group_by, ctx, t, client_id)
            row = rows.get(key)
            if row is None:
                row = rows[key] = _Row(*_fields(group_by, ctx, t, client_id))
            if t.kind == KIND_TRACKED:
                row.tracked += t.seconds
                tot_tracked += t.seconds
            elif t.kind == KIND_STATUS and t.status in REPORTED_STATUSES:
                row.status[t.status] = row.status.get(t.status, 0) + t.seconds
                tot_status[t.status] = tot_status.get(t.status, 0) + t.seconds
            else:  # pragma: no cover - report_tuples yields only these two
                continue
            if group_by == GROUP_TASK and not t.task_exists:
                row.flags.add(FLAG_DELETED)
            if t.open:
                row.flags.add(FLAG_PROVISIONAL)
                continue  # provisional: reported, never priced
            if client_id is None:
                if priced:
                    row.price_flags.add(PRICE_UNATTRIBUTED)
                continue
            if not priced:
                continue
            amount, no_rate = price(ctx, t, client_id)
            cur = ctx.clients[client_id].currency
            for acc in (row.money.setdefault(cur, [0, 0, 0]),
                        tot_money.setdefault(cur, [0, 0, 0])):
                acc[0] += amount
                acc[1] += t.seconds
                acc[2] += no_rate
            if no_rate:
                row.price_flags.add(PRICE_NO_RATE)
    out_rows = []
    for key in sorted(rows, key=_sort_key):
        r = rows[key]
        item = dict(r.fields)
        item.update(label=r.label, tracked_seconds=r.tracked,
                    status_seconds=dict(sorted(r.status.items())),
                    flags=sorted(r.flags))
        if priced:
            item["amounts"] = _amounts(r.money)
            item["price_flags"] = sorted(r.price_flags)
        out_rows.append(item)
    body = {"rows": out_rows,
            "totals": {"tracked_seconds": tot_tracked,
                       "status_seconds": dict(sorted(tot_status.items()))}}
    if priced:
        body["currency_totals"] = _amounts(tot_money)
    return body


def _amounts(money: dict) -> list[dict]:
    """One entry per currency, each rounded ONCE from its exact sum."""
    return [{"currency": cur, "amount_minor": round_half_even(Fraction(m[0], 3600)),
             "seconds": m[1], "no_rate_seconds": m[2]}
            for cur, m in sorted(money.items())]


def envelope_bytes(body: bytes) -> int:
    """The size ``body`` takes inside the Lambda response envelope, where it is a
    JSON string: measured as an ASCII-escaped JSON string (the worst case, so it
    does not depend on how the runtime escapes non-ASCII)."""
    import json
    return len(json.dumps(body.decode("utf-8")))


# --------------------------------------------------------------------------- #
# CSV
# --------------------------------------------------------------------------- #
_GROUP_COLUMNS = {
    GROUP_CLIENT: ("client_id",),
    GROUP_PROJECT: ("project",),
    GROUP_EPIC: ("project", "epic_key"),
    GROUP_TASK: ("project", "task_id", "epic_key"),
    GROUP_PRINCIPAL: ("principal_sub",),
}
#: A cell starting with one of these is read as a formula by spreadsheet apps
#: (CSV injection); such a cell is prefixed with an apostrophe.
_FORMULA_START = ("=", "+", "-", "@", "\t", "\r", "\n")


def _cell(v) -> str:
    if v is None:
        return ""
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, int):
        return str(v)
    s = str(v)
    return "'" + s if s.startswith(_FORMULA_START) else s


def to_csv(dumped: dict, group_by: str) -> str:
    """The CSV form of an ALREADY DUMPED report body (so the money strip has
    run: a column exists only for a key the dump kept). One line per row, no
    total line (totals are exact sums, in the JSON form only). Columns: the
    group columns, ``label``, ``tracked_seconds``, one ``status_<s>_seconds``
    per status the report carries, then with money one ``amount_<CUR>_minor``
    per currency, ``flags`` and ``price_flags`` (``;``-separated)."""
    rows = dumped.get("rows") or []
    statuses = sorted({s for r in rows for s in (r.get("status_seconds") or {})})
    with_money = any("amounts" in r for r in rows) or "currency_totals" in dumped
    currencies = sorted({a["currency"] for r in rows for a in (r.get("amounts") or [])})
    head = [*_GROUP_COLUMNS[group_by], "label", "tracked_seconds",
            *(f"status_{s}_seconds" for s in statuses)]
    if with_money:
        head += [f"amount_{c}_minor" for c in currencies]
    head.append("flags")
    if with_money:
        head.append("price_flags")
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\r\n")
    w.writerow(head)
    for r in rows:
        line = [_cell(r.get(c)) for c in _GROUP_COLUMNS[group_by]]
        line += [_cell(r.get("label")), _cell(r.get("tracked_seconds", 0))]
        st = r.get("status_seconds") or {}
        line += [_cell(st.get(s, 0)) for s in statuses]
        if with_money:
            am = {a["currency"]: a["amount_minor"] for a in (r.get("amounts") or [])}
            line += [_cell(am.get(c)) for c in currencies]
        line.append(_cell(";".join(r.get("flags") or [])))
        if with_money:
            line.append(_cell(";".join(r.get("price_flags") or [])))
        w.writerow(line)
    return buf.getvalue()


# --------------------------------------------------------------------------- #
# TELEM-3: pricing an agent run (H-P4 a; DECISIONS.md TELEM-1 "Pricing").
# --------------------------------------------------------------------------- #
def price_agent_run(storage, run: dict, *, book=None) -> dict:
    """Price one stored agent run (``storage.get_agent_run``'s dict) at its fixed
    ``started_at``, from the effective-dated model price table.

    Read time, never stored on the run: a back-dated price correction reaches
    existing runs. Exact integer sums, one half-even rounding per currency
    (``model_prices.price_usage``); a class with no price is UNPRICED, never 0;
    each currency is its own line, never added to another. The result is MONEY:
    only a billing-gated schema may serialise it, and never an event, a note or
    an idempotency replay body.

    Returns ``{"costs": {currency: minor}, "unpriced": [price classes]}``.

    ``book``: a ``model_prices.PriceBook`` loaded once for a whole request
    (CCPLUGIN-12/13): every run then prices from memory, with answers identical
    to ``storage.model_price_at``. Without one, each class is one indexed read."""
    from .storage import model_prices as MP

    at = run["started_at"]
    if book is not None:
        return book.price_usage(run.get("usage") or {}, at)
    cache: dict = {}

    def price_at(cls):
        if cls not in cache:
            cache[cls] = storage.model_price_at(cls, at)
        return cache[cls]

    return MP.price_usage(run.get("usage") or {}, price_at)


# --------------------------------------------------------------------------- #
# PORTAL-3: the client portal billing summary (H3).
#
# What a client sees when a manager opted it in on THIS project (the (client,
# project) pair's ``portal_settings``, task 18b3aaaf):
# hours, or hours and amounts, per task and per epic of ITS OWN effective-client
# work, after the hand-over (2a1e9051), closed slices only, tracked time only.
# Never rates, never per-person time (no principal is ever grouped or shown).
#
# CLIENT-VIEW ROUNDING (decided for PORTAL-3; DIFFERENT from the staff report,
# which rounds every total once from the exact sum): each TASK row is rounded
# once (hours to hundredths, money to integer minor units, both half-even from
# its exact sum), and every epic row and the totals are the SUMS OF THOSE ROUNDED
# TASK ROWS, so what a client sees always adds up. Staff reports stay exact.
# --------------------------------------------------------------------------- #
#: ISO 4217 minor-unit exponents that are not 2 (everything else is 2).
_CURRENCY_EXPONENTS = {
    **{c: 0 for c in ("BIF", "CLP", "DJF", "GNF", "ISK", "JPY", "KMF", "KRW", "PYG",
                      "RWF", "UGX", "UYI", "VND", "VUV", "XAF", "XOF", "XPF")},
    **{c: 3 for c in ("BHD", "IQD", "JOD", "KWD", "LYD", "OMR", "TND")},
    **{c: 4 for c in ("CLF", "UYW")},
}


def currency_exponent(code: str) -> int:
    """Digits after the decimal point of ``code``'s minor unit (ISO 4217)."""
    return _CURRENCY_EXPONENTS.get(code, 2)


def _hundredths_of_hour(seconds: int) -> int:
    return round_half_even(Fraction(seconds, 36))


def client_summary(*, slug: str, project_public_id: str, client, tuples, tasks: dict,
                   epics: dict, rates, show_amounts: bool, epic_ids: dict | None = None) -> dict:
    """The opted-in client summary body (see the block comment above).

    ``tuples``: the client's closed, clipped tracked slices; ``tasks``:
    ``{public_id: (title, visible epic_key or None)}``; ``epics``: ``{key:
    (epic public_id, title)}`` for the VISIBLE epics (titles); ``epic_ids``:
    ``{key: epic public_id}`` for every epic on the tuples, hidden ones too
    (pricing only: a hidden key never reaches the body); ``rates``: the project's and client's rate rows
    (used only when ``show_amounts``). Hours are a number with two decimals,
    and ``hours_hundredths`` the same value as an exact integer (f85121a6);
    money is integer ``amount_minor`` in ``currency`` with ``currency_exponent``
    digits (the UI formats it); ``amount_minor`` is null unless amounts are on.
    ``fully_priced`` (null unless amounts are on) is False on a row, and on its
    epic and the totals, when some of its seconds had no usable rate (the
    staff report's ``no_rate``): those seconds count in ``hours`` but add 0 to
    ``amount_minor``, so the client is told rather than shown a silently
    smaller amount (architecture P1-3)."""
    ctx = ProjectContext(slug=slug, name=slug, public_id=project_public_id,
                         clients={client.public_id: client},
                         epic_ids=(dict(epic_ids) if epic_ids is not None
                                   else {k: v[0] for k, v in epics.items()}),
                         rates=RateIndex(rates) if show_amounts else None)
    secs: dict[str, int] = {}
    money: dict[str, int] = {}
    unpriced: set[str] = set()  # tasks with seconds no usable rate covered
    for t in tuples:
        if t.kind != KIND_TRACKED or t.open or t.task_pubid not in tasks:
            continue  # belt and braces: the storage read already filtered
        secs[t.task_pubid] = secs.get(t.task_pubid, 0) + t.seconds
        if show_amounts:
            amount, no_rate = price(ctx, t, client.public_id)
            money[t.task_pubid] = money.get(t.task_pubid, 0) + amount
            if no_rate:
                unpriced.add(t.task_pubid)
    task_rows = []
    for pubid in secs:
        title, epic_key = tasks[pubid]
        task_rows.append({
            "public_id": pubid, "title": title, "epic_key": epic_key,
            "_h": _hundredths_of_hour(secs[pubid]),
            "_m": round_half_even(Fraction(money.get(pubid, 0), 3600)) if show_amounts else None,
            "_p": (pubid not in unpriced) if show_amounts else None,
        })
    task_rows.sort(key=lambda r: (r["title"] or "", r["public_id"]))
    by_epic: dict = {}
    for r in task_rows:
        e = by_epic.setdefault(r["epic_key"], {"_h": 0, "_m": 0, "_p": True})
        e["_h"] += r["_h"]
        if show_amounts:
            e["_m"] += r["_m"]
            e["_p"] = e["_p"] and r["_p"]
    epic_rows = [{"epic_key": k, "title": epics[k][1] if k in epics else None,
                  "_h": v["_h"], "_m": v["_m"] if show_amounts else None,
                  "_p": v["_p"] if show_amounts else None}
                 for k, v in sorted(by_epic.items(), key=lambda kv: (kv[0] is None, kv[0] or ""))]

    def out(r):
        r = dict(r)
        h = r.pop("_h")
        r["hours"] = h / 100
        r["hours_hundredths"] = h  # f85121a6: the exact integer, never re-summed as floats
        r["amount_minor"] = r.pop("_m")
        r["fully_priced"] = r.pop("_p")
        return r
    total_h = sum(r["_h"] for r in task_rows)
    total_m = sum(r["_m"] for r in task_rows) if show_amounts else None
    return {
        "hours_enabled": True, "amounts_enabled": bool(show_amounts),
        "currency": client.currency if show_amounts else None,
        "currency_exponent": currency_exponent(client.currency) if show_amounts else None,
        "totals": {"hours": total_h / 100, "hours_hundredths": total_h,
                   "amount_minor": total_m,
                   "fully_priced": (all(r["_p"] for r in task_rows) if show_amounts else None)},
        "epics": [out(r) for r in epic_rows],
        "tasks": [out(r) for r in task_rows],
    }


def client_summary_disabled() -> dict:
    """The body when the client is not opted in: identical for every client and
    project the caller can see (no oracle on whether time exists)."""
    return {"hours_enabled": False, "amounts_enabled": False, "currency": None,
            "currency_exponent": None, "totals": None, "epics": [], "tasks": []}

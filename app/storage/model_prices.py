"""Model prices (TELEM-3): the rules both adapters share. Contract: DECISIONS.md
(TELEM-1 "Pricing"; H-P4 a). The storage contract is the "model prices
(TELEM-3)" block in ``app/storage/base.py``.

* A price is ONE row per PRICE CLASS (``<model>|<speed>|<tier>|<context>``, the
  same key ``usage`` is posted under), so pricing is an exact lookup: no
  multiplier arithmetic, no modifier table. An operator seeds each class.
* Rows are INSERT-ONLY and effective-dated, like rates: a change is a new row
  with a later ``effective_from``; a correction is a back-dated row. The price
  of a class at T is the row with the latest ``effective_from <= T`` (ties: the
  latest ``created_at``, then the id) -- ``newest`` is the reference rule.
* Prices are GLOBAL (vendor list prices), not per project. They are written by
  the operator CLI (``flask model-prices-add``) or, audited, by
  ``POST /projects/{slug}/model-prices`` (task 7e71f6fa): a global admin who is
  a billing grantor AND holds billing on the URL's project. The URL's project is
  where the batch's audit entries and its Idempotency-Key record live, never a
  scope on the prices themselves (``create_model_prices``).
* Amounts are integer MINOR units of ``currency``: per million tokens for token
  counts, per request for web search/fetch. Never floats.
"""
from __future__ import annotations

import bisect
import hashlib
import re
import uuid
from datetime import datetime, timezone

from .errors import InvalidInput

PRICE_CLASS_RE = re.compile(
    r"\A[A-Za-z0-9._:@/-]{1,100}\|(normal|fast)\|[a-z0-9_-]{1,32}\|(base|long)\Z")
#: Per-million-token prices, keyed by the usage count they price. ``thinking``
#: is a subset of ``output`` and ``api_calls`` is not billed, so neither is here.
TOKEN_KEYS = ("input", "output", "cache_write_5m", "cache_write_1h", "cache_read")
#: Per-request prices: price key -> the usage count it multiplies.
REQUEST_KEYS = {"web_search": "web_search_requests", "web_fetch": "web_fetch_requests"}
MAX_PRICE_MINOR = 10 ** 9
_YEAR_MIN, _YEAR_MAX = 2000, 2999
_FIELDS = {"price_class", "currency", "effective_from", "per_mtok_minor",
           "per_request_minor"}

PRICE_UNKNOWN_FIELD = ("A model price accepts only price_class, currency, effective_from, "
                       "per_mtok_minor and per_request_minor.")


def _amounts(d, keys, what):
    if d is None:
        return {}
    if not isinstance(d, dict) or set(d) - set(keys):
        raise InvalidInput(f"{what} keys must be among: {', '.join(keys)}.")
    out = {}
    for k, v in d.items():
        if isinstance(v, bool) or not isinstance(v, int) or not 0 <= v <= MAX_PRICE_MINOR:
            raise InvalidInput(f"{what}.{k} must be an integer from 0 to {MAX_PRICE_MINOR}.")
        out[k] = v
    return out


def validate_new(data: dict, *, now: datetime) -> dict:
    """The one validator of a new price row (both adapters, the CLI and tests)."""
    if not isinstance(data, dict) or set(data) - _FIELDS:
        raise InvalidInput(PRICE_UNKNOWN_FIELD)
    pc = data.get("price_class")
    if not isinstance(pc, str) or not PRICE_CLASS_RE.match(pc):
        raise InvalidInput("price_class must be '<model>|<normal|fast>|<tier>|<base|long>'.")
    cur = data.get("currency")
    if not isinstance(cur, str) or not re.fullmatch(r"[A-Z]{3}", cur):
        raise InvalidInput("currency must be one ISO 4217 code (e.g. USD).")
    eff = data.get("effective_from", now)
    if isinstance(eff, str):
        try:
            eff = datetime.fromisoformat(eff.replace("Z", "+00:00"))
        except ValueError:
            raise InvalidInput("effective_from must be an ISO-8601 timestamp.") from None
    if not isinstance(eff, datetime) or eff.tzinfo is None:
        raise InvalidInput("effective_from must carry a timezone offset.")
    if not _YEAR_MIN <= eff.year <= _YEAR_MAX:
        raise InvalidInput("effective_from must fall in the years 2000-2999.")
    per_mtok = _amounts(data.get("per_mtok_minor"), TOKEN_KEYS, "per_mtok_minor")
    per_req = _amounts(data.get("per_request_minor"), tuple(REQUEST_KEYS), "per_request_minor")
    if not per_mtok and not per_req:
        raise InvalidInput("A model price needs at least one amount.")
    return {"public_id": str(uuid.uuid4()), "price_class": pc, "currency": cur,
            "effective_from": eff.astimezone(timezone.utc), "per_mtok_minor": per_mtok,
            "per_request_minor": per_req}


def sort_key(row) -> tuple:
    """The one history order both adapters return: class, then effective_from,
    created_at and public_id ascending."""
    return (row.price_class, row.effective_from, row.created_at, row.public_id)


def newest(rows, price_class: str, at: datetime):
    """Reference rule: the row in force for ``price_class`` at ``at``."""
    cands = [r for r in rows if r.price_class == price_class and r.effective_from <= at]
    return max(cands, key=sort_key) if cands else None


def _half_even(num: int, den: int) -> int:
    """``num / den`` rounded half to even, in integers (den > 0, num >= 0)."""
    q, r = divmod(num, den)
    if 2 * r > den or (2 * r == den and q % 2 == 1):
        q += 1
    return q


def class_cost_exact(counts: dict, row):
    """The exact cost of one price class's counts under ``row``, in minor units
    x 10^6 (no rounding), or None when ``row`` is None or does not price a
    nonzero count (UNPRICED, never 0)."""
    if row is None:
        return None
    counts = counts or {}
    acc = 0
    for k in TOKEN_KEYS:
        n = int(counts.get(k) or 0)
        if n:
            if k not in row.per_mtok_minor:
                return None
            acc += n * int(row.per_mtok_minor[k])
    for pk, ck in REQUEST_KEYS.items():
        n = int(counts.get(ck) or 0)
        if n:
            if pk not in row.per_request_minor:
                return None
            acc += n * int(row.per_request_minor[pk]) * 10 ** 6
    return acc


#: The scale of ``class_cost_exact`` (minor units x 10^6).
EXACT_SCALE = 10 ** 6


def round_exact(totals: dict) -> dict:
    """``{currency: exact}`` -> ``{currency: minor}``, half-even, once each."""
    return {c: _half_even(v, EXACT_SCALE) for c, v in sorted(totals.items())}


def price_usage(usage: dict, price_at) -> dict:
    """Price one run's ``usage`` (price class -> counts). ``price_at(cls)`` returns
    the row in force at the run's ``started_at`` (or None).

    Returns ``{"costs": {currency: minor}, "unpriced": [classes]}``. Exact
    integer sums per currency, rounded half-even ONCE per currency at the end;
    a class with no price (or a nonzero count its row does not price) is
    UNPRICED -- never priced at 0. ``costs`` is empty when nothing is priced."""
    totals: dict[str, int] = {}  # currency -> sum in minor x 10^6
    unpriced = []
    for cls in sorted(usage or {}):
        row = price_at(cls)
        acc = class_cost_exact(usage[cls], row)
        if acc is None:
            unpriced.append(cls)
            continue
        totals[row.currency] = totals.get(row.currency, 0) + acc
    return {"costs": round_exact(totals), "unpriced": unpriced}


class PriceBook:
    """The whole price table, read ONCE (``list_model_prices``) and answered in
    memory: ``at(price_class, when)`` is exactly ``newest(rows, price_class,
    when)`` -- the latest ``effective_from <= when``, ties broken by the latest
    ``created_at`` then ``public_id`` (``sort_key``) -- by a bisect per class.

    So pricing N runs costs one storage call, not one per run per class
    (CCPLUGIN-13 prerequisite from the TELEM-3 performance gate)."""

    def __init__(self, rows):
        by_class: dict = {}
        for r in sorted(rows, key=sort_key):
            by_class.setdefault(r.price_class, []).append(r)
        self._rows = by_class
        self._effs = {c: [r.effective_from for r in rs] for c, rs in by_class.items()}

    def at(self, price_class: str, when: datetime):
        effs = self._effs.get(price_class)
        if not effs:
            return None
        i = bisect.bisect_right(effs, when)
        return self._rows[price_class][i - 1] if i else None

    def price_usage(self, usage: dict, when: datetime) -> dict:
        return price_usage(usage, lambda cls: self.at(cls, when))


def require_created_by(v) -> str:
    """The operator recorded on a price row: 1-200 printable characters."""
    if not isinstance(v, str) or not 1 <= len(v) <= 200 or not v.isprintable():
        raise InvalidInput("created_by must be 1-200 printable characters.")
    return v


#: Most rows one ``create_model_prices`` call (one HTTP POST) may add. Bounded by
#: DynamoDB's 100-action ``TransactWriteItems``: one Put per row, one audit Put
#: per row, the project META check and the idempotency record (1 Put, plus up to
#: 9 overflow parts for a very large stored body): 2n+2, at most 2n+11 = 61.
MAX_BATCH = 25
#: 7e71f6fa (data/reliability/security gates): a project holding the audit of a
#: GLOBAL price change is deleted only by the global price authority, so a
#: project-level billing holder cannot erase it. Fixed text, both backends.
PRICE_AUDIT_DELETE_MSG = (
    "This project holds the audit log of global model price changes. Deleting it "
    "erases them, which needs a global admin (spec-admins) who is a billing grantor, "
    "with billing on this project.")
#: The audit entity type a batch create writes (``models.AUDIT_ENTITY_TYPES``).
AUDIT_ENTITY = "model_price"
#: The idempotency endpoint label of a batch create (``create_idem_endpoint``).
CREATE_ENDPOINT = "model-prices-create"


def validate_batch(rows, *, now: datetime) -> list[dict]:
    """Validate EVERY row before any is written (7e71f6fa, the CLI's rule): a
    list of 1..``MAX_BATCH`` rows, each through ``validate_new``. The first bad
    row raises ``InvalidInput`` naming its index; nothing is returned partially."""
    if not isinstance(rows, list) or not 1 <= len(rows) <= MAX_BATCH:
        raise InvalidInput(f"prices must be a list of 1 to {MAX_BATCH} rows.")
    out, seen = [], {}
    for i, row in enumerate(rows):
        try:
            clean = validate_new(row, now=now)
        except InvalidInput as exc:
            raise InvalidInput(f"prices[{i}]: {exc}") from None
        # Two rows of one class and effective_from in ONE batch share created_at,
        # so the uuid would pick the price in force: refuse it (data gate P2).
        k = (clean["price_class"], clean["effective_from"])
        if k in seen:
            raise InvalidInput(f"prices[{i}]: duplicates prices[{seen[k]}] "
                               "(same price_class and effective_from).")
        seen[k] = i
        out.append(clean)
    return out


def create_idem_endpoint(sub: str) -> str:
    """The idempotency endpoint of a batch create, scoped to the creator (the
    ``rates.create_idem_endpoint`` pattern): a key reused by another person misses
    the stored record. Hashed, so it is fixed-width on both backends."""
    digest = hashlib.sha256(f"{sub}\x00model-prices".encode("utf-8")).hexdigest()
    return f"{CREATE_ENDPOINT}:{digest}"


def _ts(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def snapshot(row) -> dict:
    """The audit ``after`` snapshot of a new price: an explicit allow-list of its
    fields (no free text; ``created_by`` is the verified sub, also the entry's
    ``actor_sub``). Fixed-width UTC timestamps so both backends store equal JSON."""
    return {
        "public_id": row.public_id,
        "price_class": row.price_class,
        "currency": row.currency,
        "effective_from": _ts(row.effective_from),
        "per_mtok_minor": {k: int(v) for k, v in sorted(row.per_mtok_minor.items())},
        "per_request_minor": {k: int(v) for k, v in sorted(row.per_request_minor.items())},
        "created_at": _ts(row.created_at),
    }

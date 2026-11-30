"""Agent-run reads (CCPLUGIN-12) and the telemetry summary (CCPLUGIN-13): the
rules both backends share, computed ONCE here so the two cannot answer
differently. The adapters only hand over runs newest first
(``storage.iter_agent_runs``) and a task -> epic map
(``storage.agent_run_task_epics``); filtering, paging, grouping, distinct
counting and pricing all happen in this module.

Visibility (H-P3, ``CC_PLUGIN_DEEPDIVE.md`` §7.4) is enforced by the route gate
(``helpers.require_run_reader``: human project members, never an agent, a client
the confinement 404) plus the ``money_field`` strip on the output schemas:
durations, counts, models and errors for every reader; tokens, cost, producer
cost, prompt hash/length, human-wait time and the run owner only for a billing
holder. Cost is computed only when the response may carry money, so a reader
without billing never costs a price read.

Pricing reads the price table ONCE per request (``model_prices.PriceBook``),
never once per run per class: a summary over thousands of runs makes one price
read. Sums are exact integers (minor units x 10^6), rounded half-even ONCE per
output row; a class with no price is UNPRICED, never 0; currencies never mix.

Bounds: at most ``MAX_RUNS_READ`` runs read per request, else 422
``too_many_runs`` (never a partial result); a summary body over
``billing.MAX_RESPONSE_BYTES`` is the same 422.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime

from .storage import agent_runs as AR
from .storage import model_prices as MP

#: Most index entries one list page or one summary may read (the adapters'
#: ``max_rows``; both backends count the same runs, and DynamoDB also counts a
#: pointer stranded by a part-finished delete). Lower than the reports'
#: ``report.MAX_SOURCE_ITEMS`` (20,000) because a run is a whole item (up to
#: 64 KiB, its JSON parsed), not a projected tuple: 5,000 keeps a summary's
#: reads and parse inside ``agent_runs.READ_DEADLINE_S``.
MAX_RUNS_READ = 5_000
#: The run-read chunk: Postgres rows per keyset query; DynamoDB reads pointers
#: 1,000 per Query whatever this is, and runs at most 100 per BatchGetItem.
CHUNK = 1000
SUMMARY_CHUNK = 1000
#: Unseen task ids per epic lookup (one DynamoDB BatchGetItem holds 100 keys).
EPIC_BATCH = 100

GROUP_TASK, GROUP_EPIC, GROUP_AGENT, GROUP_MODEL, GROUP_DAY = (
    "task", "epic", "agent", "model", "day")
GROUP_BY = (GROUP_TASK, GROUP_EPIC, GROUP_AGENT, GROUP_MODEL, GROUP_DAY)

#: The error counters a summary adds up (``tool_errors`` is summed over tools).
ERROR_COUNTERS = ("api_errors", "refusals", "test_failures", "hook_errors", "spool_dropped")
#: The token and request counts a summary adds up per model.
USAGE_COUNTS = ("input", "output", "thinking", "cache_write_5m", "cache_write_1h",
                "cache_read", "web_search_requests", "web_fetch_requests", "api_calls")


def model_of(price_class: str) -> str:
    """The model id of a usage key ``<model>|<speed>|<tier>|<context>``."""
    return price_class.split("|", 1)[0]


def run_models(run: dict) -> list:
    return sorted({model_of(c) for c in (run.get("usage") or {})})


def _too_many():
    return AR.too_many_runs(MAX_RUNS_READ)


# --------------------------------------------------------------------------- #
# CCPLUGIN-12: the list and the detail view.
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class RunFilter:
    task: str | None = None
    epic: str | None = None
    agent: str | None = None
    model: str | None = None
    start: datetime | None = None
    end: datetime | None = None


def _accepts(f: RunFilter, run: dict, epics: dict) -> bool:
    if f.agent is not None and run.get("agent_label") != f.agent:
        return False
    if f.model is not None and f.model not in run_models(run):
        return False
    if f.epic is not None and (run.get("task_id") is None
                               or epics.get(run["task_id"]) != f.epic):
        return False
    return True


def list_runs(storage, slug: str, f: RunFilter, *, limit: int, offset: int) -> list:
    """Up to ``limit + 1`` runs (the ``list_page_response`` over-fetch), newest
    first, after skipping ``offset`` matches. Stops reading as soon as the page
    is full; more than ``MAX_RUNS_READ`` index entries is a 422.

    Unfiltered (by agent/model/epic), ``offset`` is skipped at the INDEX
    (``skip``): the skipped runs are never read (performance gate). Filtered,
    every run is read and tested in order. The epic filter first checks the
    epic exists (an unknown one is an empty page after one read, never a scan),
    then looks each task up once per request: rows are held until 100 unseen
    tasks, one chunk of rows, or enough rows to fill the page, whichever comes
    first, so the page ends as soon as it is full however few tasks the runs
    name; and a refusal from the stream (the bound, the deadline) first tests
    the rows already held (reviewer, reliability and data-reviewer round 3).
    The order is unchanged."""
    from .storage.errors import BackendUnavailable, NotFound, RunReadTooLarge
    filtered = f.agent is not None or f.model is not None or f.epic is not None
    skip = 0 if filtered else offset
    want = limit + 1 + (offset - skip)
    chunk = CHUNK if filtered else max(1, min(CHUNK, want))
    stream = storage.iter_agent_runs(slug, task_id=f.task, start=f.start, end=f.end,
                                     chunk=chunk, omit=AR.LIST_OMIT,
                                     max_rows=MAX_RUNS_READ, skip=skip)  # resolves the project
    if f.epic is not None:
        AR.check_deadline()
        try:
            storage.get_epic(slug, f.epic, consistent=True)  # parity: Postgres always is
        except NotFound:
            return []
    epics: dict = {}
    matched: list = []
    held: list = []

    def drain() -> bool:
        unseen = ({r["task_id"] for r in held if r["task_id"] and r["task_id"] not in epics}
                  if f.epic is not None else ())   # no epic filter: never a task lookup
        if unseen:
            found = storage.agent_run_task_epics(slug, unseen, check_project=False)
            epics.update({t: found.get(t) for t in unseen})
        for run in held:
            if _accepts(f, run, epics):
                matched.append(run)
                if len(matched) >= want:
                    return True
        held.clear()
        return False

    pulls = iter(stream)
    while True:
        try:
            rows = next(pulls)
        except StopIteration:
            break
        except (RunReadTooLarge, BackendUnavailable):
            # The adapter yields every in-bound row before refusing: the rows
            # held may already fill the page (data-reviewer round 3).
            if drain():
                return matched[offset - skip:]
            raise
        held.extend(rows)
        if (f.epic is not None and len(held) < CHUNK and len(matched) + len(held) < want
                and len({r["task_id"] for r in held
                         if r["task_id"] and r["task_id"] not in epics}) < EPIC_BATCH):
            continue
        if drain():
            return matched[offset - skip:]
    drain()
    return matched[offset - skip:]


def human_view(human: dict | None) -> dict | None:
    """The human-prompt COUNTS a reader sees (never the prompt ids)."""
    if human is None:
        return None
    return {"prompt_count": human.get("prompt_count"),
            "marked_corrections": len(human.get("correction_prompt_ids") or ()),
            "interrupts": human.get("interrupts"),
            "tool_denials": human.get("tool_denials")}


def run_view(run: dict, *, book: "MP.PriceBook | None", detail: bool = False) -> dict:
    """The dict ``AgentRunOut``/``AgentRunDetailOut`` dump. ``book`` is None
    unless the response may carry money; then ``cost`` is the run priced at its
    ``started_at``. The money-marked keys are present here and stripped by the
    schema for a reader without billing."""
    out = {k: run.get(k) for k in (
        "run_id", "task_id", "task_missing", "parent_run_id", "parent_missing",
        "chain_run_id", "chain_step", "agent_label", "binding_source", "status",
        "source", "seq", "started_at", "ended_at", "last_activity_at",
        "wall_seconds", "active_seconds", "shared_prompts", "errors",
        # money-marked (billing only):
        "agent_sub", "human_wait_seconds", "usage", "producer_cost", "prompt")}
    out["models"] = run_models(run)
    out["human"] = human_view(run.get("human"))
    if book is not None:
        out["cost"] = book.price_usage(run.get("usage") or {}, run["started_at"])
    if detail:
        out["events"] = run.get("events") or []
        out["producer"] = run.get("producer")
    return out


# --------------------------------------------------------------------------- #
# CCPLUGIN-13: the summary.
# --------------------------------------------------------------------------- #
class _Facts:
    """One run's contribution, computed ONCE and added to every row it counts
    in plus the totals (performance gate: ``_Acc.add`` re-read the run per row)."""
    __slots__ = ("wall", "active", "human_wait", "prompts", "marked", "interrupts",
                 "tool_denials", "tool_errors", "errors", "usage", "costs")

    def __init__(self, run: dict, book):
        self.wall = int(run.get("wall_seconds") or 0)
        self.active = int(run.get("active_seconds") or 0)
        self.human_wait = int(run.get("human_wait_seconds") or 0)
        human = run.get("human") or {}
        self.prompts = human.get("prompt_ids") or ()
        self.marked = human.get("correction_prompt_ids") or ()
        self.interrupts = int(human.get("interrupts") or 0)
        self.tool_denials = int(human.get("tool_denials") or 0)
        errs = run.get("errors") or {}
        self.tool_errors = sum(int(v or 0) for v in (errs.get("tool_errors") or {}).values())
        self.errors = [int(errs.get(k) or 0) for k in ERROR_COUNTERS]
        usage = run.get("usage") or {}
        self.usage = {cls: [int((usage[cls] or {}).get(k) or 0) for k in USAGE_COUNTS]
                      for cls in usage}
        self.costs = _run_costs(run, book)


@dataclass
class _Acc:
    runs: int = 0
    wall: int = 0
    active: int = 0
    human_wait: int = 0
    prompts: set = field(default_factory=set)
    marked: set = field(default_factory=set)
    interrupts: int = 0
    tool_denials: int = 0
    tool_errors: int = 0
    errors: list = field(default_factory=lambda: [0] * len(ERROR_COUNTERS))
    models: set = field(default_factory=set)
    tokens: dict = field(default_factory=dict)
    exact: dict = field(default_factory=dict)
    unpriced: set = field(default_factory=set)

    def add(self, x: _Facts, classes) -> None:
        """Add one run's facts. ``classes``: the usage keys this row counts (all
        of them, or one model's for ``group_by=model``)."""
        self.runs += 1
        self.wall += x.wall
        self.active += x.active
        self.human_wait += x.human_wait
        self.prompts.update(x.prompts)
        self.marked.update(x.marked)
        self.interrupts += x.interrupts
        self.tool_denials += x.tool_denials
        self.tool_errors += x.tool_errors
        e = self.errors
        for i, v in enumerate(x.errors):
            e[i] += v
        for cls in classes:
            m = model_of(cls)
            self.models.add(m)
            tot = self.tokens.get(m)
            if tot is None:
                tot = self.tokens[m] = [0] * len(USAGE_COUNTS)
            for i, v in enumerate(x.usage[cls]):
                tot[i] += v
            if x.costs is not None:
                priced = x.costs.get(cls)
                if priced is None:
                    self.unpriced.add(cls)
                else:
                    cur, exact = priced
                    self.exact[cur] = self.exact.get(cur, 0) + exact

    def out(self, *, priced: bool) -> dict:
        body = {
            "runs": self.runs, "wall_seconds": self.wall, "active_seconds": self.active,
            "human_prompts": len(self.prompts), "marked_corrections": len(self.marked),
            "interrupts": self.interrupts, "tool_denials": self.tool_denials,
            "errors": {"tool_errors": self.tool_errors, **dict(zip(ERROR_COUNTERS, self.errors))},
            "models": sorted(self.models),
            # money-marked (billing only); zero counts left out (performance gate):
            "human_wait_seconds": self.human_wait,
            "tokens": {m: {k: v for k, v in zip(USAGE_COUNTS, self.tokens[m]) if v}
                       for m in sorted(self.tokens)},
        }
        if priced:
            body["cost"] = {"costs": MP.round_exact(self.exact),
                            "unpriced": sorted(self.unpriced)}
        return body


def _run_costs(run: dict, book) -> dict | None:
    if book is None:
        return None
    out = {}
    for cls, counts in (run.get("usage") or {}).items():
        row = book.at(cls, run["started_at"])
        exact = MP.class_cost_exact(counts, row)
        out[cls] = None if exact is None else (row.currency, exact)
    return out


def _keys(group_by: str, run: dict, epics: dict) -> list:
    """``[(key, classes)]``: the rows a run counts in, with the usage keys each
    counts. A run with no group value is in the ``None`` (unattributed) row."""
    classes = sorted(run.get("usage") or {})
    if group_by == GROUP_TASK:
        return [(run.get("task_id"), classes)]
    if group_by == GROUP_EPIC:
        tid = run.get("task_id")
        return [(epics.get(tid) if tid else None, classes)]
    if group_by == GROUP_AGENT:
        return [(run.get("agent_label"), classes)]
    if group_by == GROUP_DAY:
        return [(run["started_at"].date().isoformat(), classes)]
    by_model: dict = {}
    for c in classes:
        by_model.setdefault(model_of(c), []).append(c)
    return [(m, cs) for m, cs in sorted(by_model.items())] or [(None, [])]


def summarise(storage, slug: str, *, group_by: str, start=None, end=None, book=None,
              f: RunFilter | None = None) -> dict:
    """The summary body (``AgentRunSummaryOut``). Reads the range newest first
    with the summary projection, at most ``MAX_RUNS_READ`` runs (else 422),
    then one task -> epic map for ``group_by=epic`` or an epic filter. Human
    prompts are DISTINCT prompt ids per row, so parallel runs never multiply
    one prompt. With ``group_by=model`` a run counts in every model row it used
    (its durations in each), so model rows do not add up to the totals; every
    other grouping partitions the runs. ``totals`` count each run once.

    ``f`` (ff17a4e8) narrows the runs exactly as the list does (``RunFilter``,
    ``_accepts``): ``task`` at the index, so it also narrows the bound;
    ``agent``/``model``/``epic`` after the read, so the bound still counts
    every run in the range (never partial: over it is the 422, filtered or
    not). A chosen run counts whole: a ``model`` filter selects runs, it does
    not drop a run's other models. An unknown ``epic`` is an empty summary
    before any run is read, so never the 422 (as on the list).
    ``runs_read`` is the runs read, before those three filters."""
    f = f or RunFilter()
    from .storage.errors import NotFound
    runs: list = []
    # ``precount``: an over-bound range is refused from the index alone, before
    # any run is read (performance gate); ``max_rows`` keeps the read exact.
    stream = storage.iter_agent_runs(slug, task_id=f.task, start=start, end=end,
                                     chunk=SUMMARY_CHUNK, omit=AR.SUMMARY_OMIT,
                                     max_rows=MAX_RUNS_READ,
                                     precount=True)  # resolves the project
    if f.epic is not None:
        AR.check_deadline()
        try:
            storage.get_epic(slug, f.epic, consistent=True)  # parity: Postgres always is
        except NotFound:
            stream = ()
    for rows in stream:
        runs.extend(rows)
        if len(runs) > MAX_RUNS_READ:  # belt and braces: the adapter already refused
            raise _too_many()
    need_epics = group_by == GROUP_EPIC or f.epic is not None
    epics = (storage.agent_run_task_epics(slug, [r["task_id"] for r in runs], check_project=False)
             if need_epics else {})
    read = len(runs)
    if f.agent is not None or f.model is not None or f.epic is not None:
        runs = [r for r in runs if _accepts(f, r, epics)]
    groups: dict = {}
    totals = _Acc()
    for run in runs:
        x = _Facts(run, book)
        for key, classes in _keys(group_by, run, epics):
            acc = groups.get(key)
            if acc is None:
                acc = groups[key] = _Acc()
            acc.add(x, classes)
        totals.add(x, x.usage)
    priced = book is not None
    order = sorted(groups, key=lambda k: (k is None, k or ""))
    return {
        "group_by": group_by, "start": start, "end": end, "runs_read": read,
        "rows": [{"key": k, **groups[k].out(priced=priced)} for k in order],
        "totals": totals.out(priced=priced),
    }

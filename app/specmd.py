"""SPEC.md <-> structured-tree round-trip.

The migration bridge: parse an existing ``SPEC.md`` into projects/epics/tasks and
render the database back to a ``SPEC.md`` mirror. The renderer emits a canonical
form that re-parses to the same normalized tree (see ``normalize`` / the PORT-4
round-trip test).

The parser is deliberately tolerant of the real-world dialects observed across
repos: bold-wrapped ``**KEY · Title**``, trailing ``(BE, DONE, reviewer PASS)``
metadata, ``_Proof: <cmd>_`` lines, indented continuation lines, and the checkbox
legend ``[ ] [~] [x] [-]``. A ``proof_cmd`` containing embedded newlines is
rendered as an indented fenced code block (``  _Proof:_`` followed by a
backtick fence whose length is derived from the body so it cannot be
prematurely closed by a fence-length run inside the body itself); the parser
recognises and consumes that block verbatim, including blank lines and lines
that would otherwise look like headings or tasks.
"""
from __future__ import annotations

import bisect
import hashlib
import math
import re
import uuid as _uuid_mod
from collections import deque
from dataclasses import dataclass, field, replace

# checkbox glyph -> status
_CHECKBOX = {" ": "todo", "~": "in_progress", "x": "done", "X": "done", "-": "superseded"}
_STATUS_BY_GLYPH = {"todo": " ", "in_progress": "~", "done": "x", "superseded": "-",
                    "cancelled": "-", "blocked": " ", "deferred": " "}

_PRIORITIES = {"P0", "P1", "P2", "P3"}
_COMPONENTS = {"FE", "BE", "ML", "AWS", "INFRA", "DOCS", "OPS", "INVESTIGATION"}
# inline status keywords -> canonical status (override the checkbox-derived one)
_STATUS_WORDS = {
    "done": "done", "complete": "done", "completed": "done",
    "in progress": "in_progress", "wip": "in_progress",
    "blocked": "blocked", "deferred": "deferred",
    "superseded": "superseded", "cancelled": "cancelled", "canceled": "cancelled",
}

_TASK_RE = re.compile(r"^\s*[-*]\s*\[(?P<box>[ xX~\-])\]\s*(?P<body>.*)$")
_KEY_RE = re.compile(r"^([A-Z][A-Za-z0-9]*(?:-[A-Za-z0-9]+)*)\s*(?:·|:|—|-)\s+(?P<rest>.*)$")
_PROOF_RE = re.compile(r"_Proof:\s*(?P<cmd>.*)_", re.IGNORECASE)
_PAREN_RE = re.compile(r"\(([^()]*)\)")


# Valid enum domains, mirrored from ``app.models.TaskStatus`` / ``Priority`` so the
# per-task import validator (used by BOTH storage adapters) applies identical rules
# without importing the ORM layer. Keep in sync with the enums.
VALID_STATUSES = frozenset({
    "todo", "in_progress", "blocked", "deferred", "done", "superseded", "cancelled",
})
VALID_PRIORITIES = frozenset({"P0", "P1", "P2", "P3"})


# Task-tag caps (1db572ce), the ONE source of the numbers: ``app/schemas.py`` imports
# them for the JSON create/PATCH/import schemas, and ``validate_parsed_task`` applies
# them to SPEC.md imports. A whitespace-only tag is not rejected (only "" is).
TASK_TAGS_MAX_ITEMS = 50
TASK_TAG_MAX_LEN = 64


class TaskValidationError(ValueError):
    """A single parsed task is not importable (empty title/key, bad enum). Raised
    per task so the import handler can report it in ``failed`` rather than 500 the
    whole request."""


def validate_parsed_task(pt: "ParsedTask") -> None:
    """Validate one parsed task before it is written. Shared by the Postgres and
    DynamoDB adapters so a malformed task fails identically on both backends
    (parity). Raises ``TaskValidationError`` on the first problem found."""
    if not (pt.key or "").strip():
        raise TaskValidationError("task key is empty")
    if not (pt.title or "").strip():
        raise TaskValidationError(f"task {pt.key!r} has an empty title")
    if pt.status not in VALID_STATUSES:
        raise TaskValidationError(
            f"task {pt.key!r} has invalid status {pt.status!r}"
        )
    if pt.priority is not None and pt.priority not in VALID_PRIORITIES:
        raise TaskValidationError(
            f"task {pt.key!r} has invalid priority {pt.priority!r}"
        )
    tags = pt.tags or []
    if len(tags) > TASK_TAGS_MAX_ITEMS:
        raise TaskValidationError(
            f"task {pt.key!r} has {len(tags)} tags (max {TASK_TAGS_MAX_ITEMS})"
        )
    for tag in tags:
        if not (1 <= len(tag) <= TASK_TAG_MAX_LEN):
            raise TaskValidationError(
                f"task {pt.key!r} has a tag of {len(tag)} characters "
                f"({tag[:64]!r}...); each tag must be 1-{TASK_TAG_MAX_LEN} characters"
            )


def canonical_public_id(pid) -> str:
    """The canonical (lowercase, hyphenated) form of a UUID-shaped id, or the
    value unchanged if it does not parse (STATUSLOG-5)."""
    try:
        return str(_uuid_mod.UUID(str(pid)))
    except (ValueError, AttributeError, TypeError):
        return pid


def validate_doc_task(task: dict) -> None:
    """Validate one task from a full-fidelity JSON document (PORT-8) before it is
    written. Shared by the Postgres and DynamoDB adapters so a malformed task
    fails identically on both backends (parity). Unlike ``validate_parsed_task``
    the ``key`` may be absent/None — keyless tasks are first-class in this
    transport (they dedup on ``public_id``). Raises ``TaskValidationError``.

    STATUSLOG-5: a supplied ``public_id`` must be a UUID, and is CANONICALISED
    IN PLACE (lowercase, hyphenated) before either adapter uses it. Postgres
    stores the column as a UUID (a non-UUID used to fail the cast deep in the
    write); DynamoDB stored the string verbatim, so ``ABC…``/braced/unhyphenated
    forms became a second, unreachable identity whose status-interval keys the
    key encoders refuse. Both now reject it into ``failed`` identically, and an
    upper-case or unhyphenated UUID dedups against the canonical stored task."""
    pid = task.get("public_id")
    if pid:  # absent / None / "" still means "mint one", as before
        try:
            canonical = str(_uuid_mod.UUID(str(pid)))
        except (ValueError, AttributeError, TypeError):
            label = task.get("key") or task.get("title")
            raise TaskValidationError(
                (f"task {label!r} has" if label else "a task has")
                + f" an invalid public_id {str(pid)[:64]!r}: it must be a UUID"
            ) from None
        task["public_id"] = canonical
    title = task.get("title")
    if not (title or "").strip():
        ident = task.get("key") or task.get("public_id") or "<unknown>"
        raise TaskValidationError(f"task {ident!r} has an empty title")
    status = task.get("status") or "todo"
    if status not in VALID_STATUSES:
        raise TaskValidationError(
            f"task {(task.get('key') or task.get('public_id'))!r} has invalid status {status!r}"
        )
    priority = task.get("priority")
    if priority is not None and priority not in VALID_PRIORITIES:
        raise TaskValidationError(
            f"task {(task.get('key') or task.get('public_id'))!r} has invalid priority {priority!r}"
        )


@dataclass
class ParsedTask:
    key: str | None
    title: str
    description: str | None = None
    status: str = "todo"
    priority: str | None = None
    component: str | None = None
    proof_cmd: str | None = None
    tags: list[str] = field(default_factory=list)
    epic_key: str | None = None
    section: str = "backlog"
    position: float = 0.0


@dataclass
class ParsedEpic:
    key: str
    title: str
    section: str = "backlog"
    position: float = 0.0


@dataclass
class ParsedSpec:
    title: str | None = None
    epics: dict[str, ParsedEpic] = field(default_factory=dict)
    tasks: list[ParsedTask] = field(default_factory=list)
    # CCPLUGIN-61: ``### `` headings that are not epic headings. The tasks under
    # one get no epic; each entry is ``{"heading", "message"}``.
    # Capped at ``_WARNINGS_MAX`` entries; ``warnings_total`` counts them all.
    warnings: list[dict] = field(default_factory=list)
    warnings_total: int = 0


def _section_of(heading: str) -> str:
    h = heading.lower()
    if "complete" in h or "done" in h:
        return "completed"
    if "in progress" in h or "in-progress" in h:
        return "in_progress"
    if "to do" in h or "to-do" in h or "todo" in h:
        return "to_do"
    return "backlog"


def _epic_key_from_heading(heading: str) -> tuple[str, str] | None:
    """`### EPIC FOUND — Foundations` or `### EPIC: NAME - desc` -> (key, title)."""
    m = re.match(r"EPIC[:\s]+([A-Za-z][\w-]*)\s*(?:[—-]\s*(.*))?$", heading.strip())
    if not m:
        return None
    return m.group(1).upper(), (m.group(2) or m.group(1)).strip()


_HEADING_MAX = 200
_WARNINGS_MAX = 50
_LOOSE_EPIC_RE = re.compile(
    r"^(?:epic[:\s]+)?(?P<key>[A-Za-z][\w-]*)(?:\s*—\s*|\s+-\s+)(?P<title>.*)$",
    re.IGNORECASE)


def _unrecognised_heading_warning(heading: str) -> dict:
    """The warning for a ``### `` heading ``_epic_key_from_heading`` rejected."""
    flat = " ".join(heading.splitlines()).strip()
    shown = flat if len(flat) <= _HEADING_MAX else flat[: _HEADING_MAX - 1] + "…"
    msg = ("not an epic heading, so the tasks under it get no epic; "
           "expected `### EPIC <KEY> — <title>`")
    m = _LOOSE_EPIC_RE.match(flat)
    # No suggestion for a bare ``EPIC`` key (regex backtracking would yield
    # ``EPIC EPIC``) or a heading with a backtick (it is quoted in backticks).
    if m and m.group("key").upper() != "EPIC" and "`" not in flat:
        title = m.group("title").strip()
        fixed = f"### EPIC {m.group('key').upper()}" + (f" — {title}" if title else "")
        msg += f" (did you mean `{fixed[:_HEADING_MAX]}`?)"
    return {"heading": shown, "message": msg + "."}


def _synth_key(title: str) -> str:
    digest = hashlib.sha1(title.encode("utf-8")).hexdigest()[:6]
    return f"AUTO-{digest}"


def _is_meta_token(token: str) -> bool:
    up = token.strip().upper()
    return up in _PRIORITIES or up in _COMPONENTS or token.strip().lower() in _STATUS_WORDS


def _strip_meta_suffix(text: str, task: ParsedTask) -> str:
    """Pull a canonical trailing ``— BE, P0, blocked`` metadata segment off the
    title (the form the renderer emits). Only strips when every token classifies
    as metadata, so prose containing an em dash is left intact."""
    if " — " not in text:
        return text
    head, _, tail = text.rpartition(" — ")
    parts = [p.strip() for p in tail.split(",") if p.strip()]
    if parts and all(_is_meta_token(p) for p in parts):
        for p in parts:
            _classify_meta(p, task)
        return head.strip()
    return text


def _classify_meta(token: str, task: ParsedTask) -> None:
    t = token.strip()
    if not t:
        return
    up = t.upper()
    low = t.lower()
    if up in _PRIORITIES:
        task.priority = up
    elif up in _COMPONENTS:
        task.component = up if up not in {"INFRA", "DOCS", "OPS", "INVESTIGATION"} else up.capitalize()
    elif low in _STATUS_WORDS:
        task.status = _STATUS_WORDS[low]
    else:
        task.tags.append(t)


def _parse_task_body(box: str, body: str) -> ParsedTask:
    status = _CHECKBOX.get(box, "todo")
    task = ParsedTask(key=None, title="", status=status)

    # Strip markdown bold; pull out the proof line.
    text = body.replace("**", "").strip()
    pm = _PROOF_RE.search(text)
    if pm:
        task.proof_cmd = pm.group("cmd").strip()
        text = _PROOF_RE.sub("", text).strip()

    # Pull parenthetical metadata groups (classify; the first that is all-meta
    # is removed from the title, others left in place if they look like prose).
    for grp in _PAREN_RE.findall(text):
        parts = [p.strip() for p in grp.split(",")]
        if all(
            p.upper() in _PRIORITIES
            or p.upper() in _COMPONENTS
            or p.lower() in _STATUS_WORDS
            for p in parts
        ):
            for p in parts:
                _classify_meta(p, task)
            text = text.replace(f"({grp})", "", 1).strip()

    # Key + title.
    km = _KEY_RE.match(text)
    if km:
        task.key = text[: km.start(1) + len(km.group(1))].strip()
        rest = km.group("rest").strip()
    else:
        rest = text

    # Pull a canonical trailing metadata segment ("— BE, P0") off the title.
    rest = _strip_meta_suffix(rest, task)

    # Title is the first sentence/line; the remainder is description.
    rest = rest.strip(" .—-")
    if "\n" in rest:
        first, _, remainder = rest.partition("\n")
        task.title = first.strip()
        task.description = remainder.strip() or None
    else:
        task.title = rest
    if not task.key:
        task.key = _synth_key(task.title or body)
    return task


_FENCE_OPEN_RE = re.compile(r"^`{3,}$")
_PROOF_MARKER_RE = re.compile(r"^_proof:_$", re.IGNORECASE)
# NOTE: there used to be a _MAX_FENCE_INDENT clamp here. Measurement showed it
# bought nothing (the O(n) per-line indent strip below, `raw.lstrip(" ")` +
# `min()`, is already cheap regardless of indent depth) while it silently
# corrupted deep hand-written indents, so it was removed rather than raised.


def parse_spec(text: str) -> ParsedSpec:
    spec = ParsedSpec()
    section = "backlog"
    epic_key: str | None = None
    epic_pos = 0.0
    task_pos = 0.0
    current: ParsedTask | None = None
    pending: deque[str] = deque(text.splitlines())

    def flush(task: ParsedTask | None):
        if task is not None:
            spec.tasks.append(task)

    # State for the fenced multi-line ``_Proof:_`` block (see module docstring).
    # ``awaiting_fence`` means the previous line was a bare ``_Proof:_`` marker
    # and this line is checked for a fence-open before anything else; ``in_fence``
    # means we are inside the block and every line is body (or the close) until
    # the matching fence is seen — never interpreted as a heading/task/blank.
    #
    # ``fence_raw`` buffers the RAW lines seen since the fence opened (including
    # the opening fence line itself). If the fence never closes before EOF those
    # raw lines are pushed back onto ``pending`` and REPLAYED through this same
    # loop with ``in_fence`` cleared — i.e. re-parsed exactly as they would be if
    # the fence feature did not exist at all. This makes an unterminated fence
    # strictly no worse than the unfenced parser: it can never swallow the rest
    # of the document (F1). Once a replay has happened we permanently stop
    # trying to open new fences (``no_more_fences``) — a well-formed document
    # (our own renderer always closes its fences) never reaches a replay, so
    # this only ever fires on malformed/adversarial input, and it bounds total
    # work to two passes over the tail instead of a cascade of nested
    # buffer-then-replay cycles, keeping parsing O(n).
    awaiting_fence = False
    in_fence = False
    fence_marker: str | None = None
    fence_indent = 0
    fence_body: list[str] = []
    fence_target: ParsedTask | None = None
    fence_raw: list[str] = []
    no_more_fences = False

    while True:
        if not pending:
            if in_fence:
                pending.extendleft(reversed(fence_raw))
                in_fence = False
                fence_marker = None
                fence_indent = 0
                fence_body = []
                fence_target = None
                fence_raw = []
                no_more_fences = True
                continue
            break

        raw = pending.popleft()

        if in_fence:
            stripped = raw.strip()
            if stripped == fence_marker:
                if fence_target is not None:
                    fence_target.proof_cmd = "\n".join(fence_body) or None
                in_fence = False
                fence_marker = None
                fence_indent = 0
                fence_body = []
                fence_target = None
                fence_raw = []
            else:
                fence_raw.append(raw)
                lead = len(raw) - len(raw.lstrip(" "))
                n = min(lead, fence_indent)
                fence_body.append(raw[n:])
            continue

        if awaiting_fence:
            awaiting_fence = False
            stripped = raw.strip()
            if not no_more_fences and current is not None and _FENCE_OPEN_RE.match(stripped):
                fence_marker = stripped
                fence_indent = len(raw) - len(raw.lstrip(" "))
                fence_target = current
                fence_body = []
                fence_raw = [raw]
                in_fence = True
                continue
            # Bare marker with no fence following: proof_cmd stays whatever it
            # was before (None, unless already set) and we fall through to
            # process this line as usual.

        line = raw.rstrip()
        if not line.strip():
            continue

        if line.startswith("# ") and spec.title is None:
            spec.title = line[2:].strip()
            continue
        if line.startswith("## "):
            flush(current)
            current = None
            section = _section_of(line[3:])
            epic_key = None
            continue
        if line.startswith("### "):
            flush(current)
            current = None
            parsed = _epic_key_from_heading(line[4:])
            if parsed:
                epic_pos += 1.0
                epic_key, title = parsed
                spec.epics[epic_key] = ParsedEpic(
                    key=epic_key, title=title, section=section, position=epic_pos
                )
            else:
                epic_key = None
                spec.warnings_total += 1
                if len(spec.warnings) < _WARNINGS_MAX:
                    spec.warnings.append(_unrecognised_heading_warning(line[4:]))
            continue

        m = _TASK_RE.match(line)
        if m:
            flush(current)
            task_pos += 1.0
            current = _parse_task_body(m.group("box"), m.group("body"))
            current.section = section
            current.epic_key = epic_key
            current.position = task_pos
        elif current is not None and (raw.startswith(" ") or raw.startswith("\t")):
            # indented continuation line
            cont = raw.strip().replace("**", "")
            # A leading backslash means the renderer escaped this line (see
            # ``_render_task``/``_needs_line_escape``) because — verbatim —
            # it would otherwise look proof- or task-significant (or itself
            # began with a literal backslash, which the escape scheme must
            # also protect to stay byte-identical on round-trip). Strip exactly one leading
            # backslash and treat the rest as opaque description text: never
            # steal it into ``proof_cmd``, never arm the fence handshake. This
            # is what stops a task DESCRIPTION from forging the _Proof:_/fence
            # marker the renderer uses to protect a genuine multi-line
            # ``proof_cmd`` — without it, a description line reading
            # ``_Proof:_`` followed by a description line that is a code
            # fence opens a fence block that is only closed by some LATER
            # task's legitimate fence-open, silently smuggling that task's
            # (and everything between) description/proof into the poisoned
            # task and desyncing the whole rest of the document.
            if cont.startswith("\\"):
                extra = cont[1:]
                if extra:
                    current.description = (
                        f"{current.description}\n{extra}" if current.description else extra
                    )
                continue
            pm = _PROOF_RE.search(cont)
            if pm and not current.proof_cmd:
                current.proof_cmd = pm.group("cmd").strip() or None
            else:
                extra = _PROOF_RE.sub("", cont).strip()
                if extra:
                    current.description = (
                        f"{current.description}\n{extra}" if current.description else extra
                    )
            # A bare "_Proof:_" marker arms the fence-open check on the NEXT
            # line unconditionally — independent of whether proof_cmd was
            # already populated above. Otherwise an earlier description line
            # that merely happens to match ``_PROOF_RE`` (e.g. prose quoting
            # "_Proof: decoy_") would permanently disarm the genuine handshake
            # that follows it, and the fence body would fall through to be
            # re-parsed as document structure (F3). A genuine (unescaped)
            # marker only ever reaches this point when it came from a real
            # ``proof_cmd``, never from a ``description`` line — those are
            # always escaped on render (see above).
            if not no_more_fences and _PROOF_MARKER_RE.match(cont):
                awaiting_fence = True
    flush(current)
    return spec


# --------------------------------------------------------------------------- #
# Rendering (DB tree -> canonical SPEC.md)
# --------------------------------------------------------------------------- #
_SECTION_HEADINGS = [
    ("in_progress", "In Progress"),
    ("backlog", "Backlog"),
    ("to_do", "To Do"),
    ("completed", "Completed"),
]


def _flatten(s) -> str:
    """Collapse a value that will be interpolated into a single rendered *line*
    (a heading or a task head-line, never a description/proof body) so a stored
    newline (or any other ``str.splitlines()``-recognised break — see
    ``_LINE_BREAK_CHARS`` below) cannot turn into a real document line at column
    0 and forge/steal structure (heading, task, proof marker) on re-parse. Use
    the parser's own splitter, not just ``"\\n"``, so this stays in lock-step
    with what ``parse_spec`` actually treats as a line break. A head/heading
    line is a single *logical* line by construction, so flatten rather than
    escape — there is no continuation-line mechanism to unescape it on parse."""
    return " ".join(str(s).splitlines())


def _render_planning(milestones, sprints) -> list[str]:
    """Render the read-only ``## Milestones`` / ``## Current sprint`` block.

    INFORMATIONAL ONLY: ``parse_spec`` (the SPEC.md import) ignores this block
    entirely, so a re-import creates/changes no milestone or sprint. Sprints and
    milestones travel through the JSON document (``export?format=json``). Every
    line starts with a fixed ``- Milestone `` / ``- Sprint `` / ``- No `` prefix
    (never a checkbox, never indented, never ``###``) and every stored value goes
    through ``_flatten``, so nothing stored can forge a task or heading.

    ``milestones``/``sprints`` are MilestoneDTO/SprintDTO-like objects. Milestones
    are listed in every state; only iteration sprints count (the auto backlog
    sprint is never listed), and only active/closing ones are shown."""
    out: list[str] = []
    if milestones:
        out.append("## Milestones")
        out.append("")
        ordered = sorted(milestones, key=lambda m: (
            m.due_date is None, m.due_date.isoformat() if m.due_date else "", m.key))
        for m in ordered:
            line = f"- Milestone {_flatten(m.key)} · {_flatten(m.title)} — {_flatten(m.state)}"
            if m.due_date:
                line += f", due {m.due_date.isoformat()}"
            out.append(line)
        out.append("")
    iteration = [s for s in (sprints or []) if s.kind == "iteration"]
    if iteration:
        out.append("## Current sprint")
        out.append("")
        live = sorted((s for s in iteration if s.state in ("active", "closing")),
                      key=lambda s: s.key)
        for s in live:
            line = f"- Sprint {_flatten(s.key)} · {_flatten(s.name)} — {_flatten(s.state)}"
            if s.milestone_key:
                line += f", milestone {_flatten(s.milestone_key)}"
            if s.start_date and s.end_date:
                line += f", {s.start_date.isoformat()} to {s.end_date.isoformat()}"
            if s.goal:
                line += f", goal: {_flatten(s.goal)}"
            out.append(line)
        if not live:
            out.append("- No sprint is active.")
        out.append("")
    return out


def render_spec(title: str, epics: list, tasks: list, *,
                milestones=None, sprints=None) -> str:
    """Render a project to canonical SPEC.md.

    ``epics`` is a list of objects with .key/.title/.section/.position.
    ``tasks`` is a list of objects with the task fields plus ``.epic_key`` and
    ``.section`` resolved by the caller. ``milestones``/``sprints`` (optional,
    default None = omitted) add the informational planning block.
    """
    out: list[str] = [f"# {_flatten(title)}", ""]
    out.append("> Checkbox legend: `[ ]` todo · `[~]` in progress · `[x]` done · "
               "`[-]` superseded/cancelled.")
    out.append("")
    out.extend(_render_planning(milestones, sprints))

    epics_by_key = {e.key: e for e in epics}

    for sec_key, sec_label in _SECTION_HEADINGS:
        sec_tasks = [t for t in tasks if t.section == sec_key]
        sec_epics = [e for e in epics if e.section == sec_key]
        if not sec_tasks and not sec_epics:
            continue
        out.append(f"## {sec_label}")
        out.append("")

        # group: epicless tasks first, then per epic
        epicless = sorted(
            [t for t in sec_tasks if not t.epic_key], key=_render_order
        )
        for t in epicless:
            out.extend(_render_task(t))
        rendered_epics = sorted(sec_epics, key=lambda e: e.position)
        # include epics that have tasks in this section even if epic.section differs
        extra_keys = {t.epic_key for t in sec_tasks if t.epic_key} - {
            e.key for e in rendered_epics
        }
        for k in sorted(extra_keys):
            if k in epics_by_key:
                rendered_epics.append(epics_by_key[k])
        for epic in rendered_epics:
            etasks = sorted(
                [t for t in sec_tasks if t.epic_key == epic.key],
                key=_render_order,
            )
            if not etasks and epic.section != sec_key:
                continue
            out.append(f"### EPIC {_flatten(epic.key)} — {_flatten(epic.title)}")
            out.append("")
            for t in etasks:
                out.extend(_render_task(t))
            out.append("")
        out.append("")

    return "\n".join(out).rstrip() + "\n"


# Every line-break character/sequence ``str.splitlines()`` recognises (minus the
# two-char ``\r\n``, whose members ``\r``/``\n`` are already covered). Rendering
# must treat a ``proof_cmd`` as "multi-line" under exactly the same rule the
# parser uses to split it back apart (``splitlines()``), or a body containing one
# of the less-common separators (``\r``, ``\x0b``, ``\x0c``, ``\x1c``, ``\x85``,
# `` ``, `` ``) round-trips as a single line to the renderer but as
# multiple lines to the parser — letting a line "hide" after one of them and
# get reinterpreted as document structure (task/heading injection) on import
# (F4).
_LINE_BREAK_CHARS = "\n\r\v\f\x1c\x1d\x1e\x85  "


def _render_proof_block(proof_cmd: str) -> list[str]:
    """Render a multi-line ``proof_cmd`` as an indented, bare-marker-prefixed
    fenced code block (see module docstring). The fence length is derived
    from the longest run of backticks anywhere in the body (min 3, else
    ``longest_run + 1``) so a body containing its own ``` fence cannot
    terminate the block early — the body can never contain a line that is
    exactly ``fence`` backticks and nothing else."""
    longest_run = 0
    run = 0
    for ch in proof_cmd:
        if ch == "`":
            run += 1
            longest_run = max(longest_run, run)
        else:
            run = 0
    fence = "`" * max(3, longest_run + 1)
    lines = ["  _Proof:_", f"  {fence}"]
    body_lines = proof_cmd.splitlines()
    if proof_cmd and proof_cmd[-1] in _LINE_BREAK_CHARS:
        # splitlines() drops a trailing line-break instead of yielding a
        # trailing empty element (unlike ``str.split("\n")``) — re-append it
        # so a trailing newline survives the round-trip.
        body_lines.append("")
    for body_line in body_lines:
        lines.append(f"  {body_line}" if body_line else "")
    lines.append(f"  {fence}")
    return lines


def _needs_line_escape(dl: str) -> bool:
    """True if rendering ``dl`` verbatim as a description continuation line
    would be mistaken by ``parse_spec`` for a proof marker/handshake line, a
    checkbox-task line (which would forge/steal a DIFFERENT task's fields and,
    since import goes through the same key-matching update path as a normal
    edit, bypass that task's ``If-Match``/``version`` optimistic lock
    entirely), or would collide with the escape scheme itself (a line that
    already begins with a literal backslash). Checked against the exact same
    normalisation the parser applies to a continuation line
    (``.strip().replace("**", "")``) so render and parse agree on what counts
    as "structure-significant" (see the P0 fix note in ``_render_task``).

    Two independent checkbox-line shapes are checked because the parser's
    ``_TASK_RE`` only requires a leading ``[-*]``, which the description's own
    two-space indent already supplies once ``raw`` (not ``dl``) is
    considered — so a line that does not itself start with ``-``/``*`` can
    still become a task line once ``  `` (the renderer's continuation
    indent) is prefixed back on. Check both: ``check`` as parsed today, and
    ``check`` re-prefixed with the rendered indent, so this stays correct if
    the continuation indent or ``_TASK_RE`` ever changes."""
    check = dl.strip().replace("**", "")
    return bool(_PROOF_RE.search(check)) or check.startswith("\\") \
        or bool(_TASK_RE.match(check)) or bool(_TASK_RE.match(f"  {dl}".rstrip()))


def _render_task(t) -> list[str]:
    glyph = _STATUS_BY_GLYPH.get(t.status, " ")
    meta = []
    if t.component:
        meta.append(_flatten(t.component))
    if t.priority:
        meta.append(_flatten(t.priority))
    if t.status in {"blocked", "deferred", "cancelled", "in_progress"}:
        meta.append(t.status.replace("_", " "))
    # Sort tags so the rendered meta line is deterministic and backend-agnostic
    # (Postgres association order vs DynamoDB list order would otherwise diverge).
    for tag in sorted(getattr(t, "tag_keys", []) or []):
        meta.append(_flatten(tag))
    head = f"- [{glyph}] {_flatten(t.key)} · {_flatten(t.title)}"
    if meta:
        head += f" — {', '.join(meta)}"
    lines = [head]
    if t.description:
        # P0 fix: a description line that would otherwise be indistinguishable
        # from a genuine ``_Proof:_``/``_Proof: cmd_`` marker (or from the
        # fence handshake it arms) is escaped with a leading backslash here,
        # and unescaped — never proof-significant — by the matching branch in
        # ``parse_spec``. Without this a task's *description* can forge the
        # fence handshake meant to protect a DIFFERENT task's multi-line
        # ``proof_cmd``, corrupting that later task's parsed data (and, via
        # the unterminated-fence replay, potentially the rest of the
        # document). A description line that already begins with a literal
        # backslash is escaped the same way, so the round-trip stays
        # byte-identical either way.
        for dl in t.description.splitlines():
            if _needs_line_escape(dl):
                dl = "\\" + dl
            lines.append(f"  {dl}")
    if t.proof_cmd:
        # Must agree with parse_spec's line-splitting (str.splitlines()), not
        # just "\n" — see _LINE_BREAK_CHARS (F4).
        if t.proof_cmd.splitlines() != [t.proof_cmd]:
            lines.extend(_render_proof_block(t.proof_cmd))
        else:
            lines.append(f"  _Proof: {t.proof_cmd}_")
    return lines


def _render_order(t):
    """850e6222: the order a group's tasks render in: position, then key. The key
    tiebreak makes tied positions (every API-created task sits at 1000.0) render in
    the same order on both backends, and is the order ``resolve_import_positions``
    reads a document against."""
    return (t.position, t.key or "")


def _increasing_run(seq: list) -> set:
    """Indices of one longest strictly increasing subsequence of ``seq``
    (O(n log n), deterministic)."""
    tails: list = []       # index of the smallest tail of each run length
    tail_vals: list = []
    prev = [-1] * len(seq)
    for i, v in enumerate(seq):
        j = bisect.bisect_left(tail_vals, v)
        if j:
            prev[i] = tails[j - 1]
        if j == len(tails):
            tails.append(i)
            tail_vals.append(v)
        else:
            tails[j] = i
            tail_vals[j] = v
    out = set()
    i = tails[-1] if tails else -1
    while i >= 0:
        out.add(i)
        i = prev[i]
    return out


def _grid(v) -> float:
    """``v`` at the 4 decimal places DynamoDB's claim index keeps
    (``keys.gsi1_sk`` formats ``{position:020.4f}``)."""
    return float(f"{v:.4f}")


def _fill_gaps(rows: list, kept: set):
    """Positions for one group's rows (document order), or None when there is no
    kept row or a gap has no room.

    A placed position is always positive and on the 4-decimal grid of
    ``keys.gsi1_sk``, and every gap must stay strictly increasing ON that grid
    (data-reviewer, e874d3c): the claim index orders positions by that
    zero-padded string, which mis-sorts negatives and ties values closer than
    1e-4, so anything else would make DynamoDB's claim-next order differ from
    Postgres's ``ORDER BY position``. So: a gap between neighbours equal on the
    grid, a gap too narrow for its tasks, or a prepend above a kept task at or
    below 0 has no room."""
    if not kept:
        return None
    out: list = [None] * len(rows)
    for i in kept:
        out[i] = rows[i][1]
    i = 0
    while i < len(rows):
        if i in kept:
            i += 1
            continue
        j = i
        while j < len(rows) and j not in kept:
            j += 1
        lo = rows[i - 1][1] if i > 0 else None      # kept neighbour before
        hi = rows[j][1] if j < len(rows) else None  # kept neighbour after
        k = j - i
        for n in range(1, k + 1):
            if lo is None:      # prepend: spread over (0, hi), never negative
                v = hi * n / (k + 1)
            elif hi is None:    # append
                v = lo + n
            else:
                v = lo + (hi - lo) * n / (k + 1)
            out[i + n - 1] = _grid(v)
        if any(v <= 0 for v in out[i:j]):
            return None
        seq = ([lo] if lo is not None else []) + out[i:j] + ([hi] if hi is not None else [])
        if any(_grid(a) >= _grid(b) for a, b in zip(seq, seq[1:])):
            return None   # no room: tied or grid-adjacent neighbours
        i = j
    return out


def resolve_import_positions(tasks: dict, stored: dict) -> dict:
    """850e6222: the position each parsed task is imported with.

    A SPEC.md carries ORDER, not positions. ``parse_spec`` numbers tasks 1.0, 2.0,
    ... in document order, but a task created over the API sits at 1000.0 and the
    export renders each group (section, then epic or none) by ``(position, key)``.
    Comparing the parsed number with the stored position therefore called every
    API-created task "changed" on its first export-then-import round-trip, bumping
    its version (and so its ETag) for no real change.

    Per group, the existing tasks already in that group whose stored
    ``(position, key)`` order agrees with the document (one longest such run)
    KEEP their stored position: an unchanged round-trip writes nothing. Every other
    task in the group (reordered, new, or moved in from another section or epic)
    gets a position strictly between its nearest kept neighbours in document order
    (above the first kept task: between 0 and it), so an intentional reorder still
    applies and rewrites only the tasks that moved. A group with no kept task, or
    a gap with no room (see ``_fill_gaps``), takes the document numbering for the
    whole group, as before.

    ``tasks``: ``{key: ParsedTask}`` (one per key; ``position`` = document order).
    ``stored``: ``{key: (section, epic_key, position)}`` for existing keyed tasks.
    Returns a new ``{key: ParsedTask}`` with ``position`` resolved; the input is
    not mutated. Shared by both storage adapters, so they resolve identically."""
    groups: dict = {}
    for key, pt in sorted(tasks.items(), key=lambda kv: kv[1].position):
        groups.setdefault((pt.section, pt.epic_key or None), []).append(key)
    out = {}
    for group, keys in groups.items():
        rows = []          # (key, stored position or None, is-anchor)
        for key in keys:
            st = stored.get(key)
            anchor = (st is not None and st[2] is not None
                      and math.isfinite(st[2])        # never spread a NaN/inf
                      and (st[0], st[1] or None) == group)
            rows.append((key, st[2] if anchor else None, anchor))
        idx = [i for i, r in enumerate(rows) if r[2]]
        run = _increasing_run([(rows[i][1], rows[i][0]) for i in idx])
        kept = {idx[n] for n in run}
        positions = _fill_gaps(rows, kept)
        for n, key in enumerate(keys):
            pos = tasks[key].position if positions is None else positions[n]
            out[key] = replace(tasks[key], position=pos)
    return out


def normalize(spec: ParsedSpec) -> list[dict]:
    """A comparable, order-independent view of a parsed spec for round-trip tests."""
    rows = []
    for t in spec.tasks:
        rows.append({
            "key": t.key,
            "title": t.title,
            "status": t.status,
            "priority": t.priority,
            "component": t.component,
            "proof_cmd": t.proof_cmd,
            "epic_key": t.epic_key,
        })
    return sorted(rows, key=lambda r: (r["key"] or ""))

"""PORT epic: SPEC.md parse / import / export / round-trip / diff."""
from __future__ import annotations

import time
from pathlib import Path

import pytest

from app.specmd import ParsedEpic, ParsedSpec, ParsedTask, normalize, parse_spec, render_spec

SAMPLE = """# Demo Project

> Checkbox legend: `[ ]` todo · `[~]` in progress · `[x]` done · `[-]` superseded.

## In Progress

### EPIC FOUND — Foundations

- [x] **FOUND-1 · Scaffold the repo** (BE). Set up the package.
  _Proof: python -c "import app"_
- [~] FOUND-2 · Dockerfile and compose (infra).

## To Do

### EPIC API — REST surface

- [ ] API-1 · Bearer auth (BE, P0). Resolve the agent.
  _Proof: pytest -k auth_
- [ ] API-2 · Tasks CRUD (BE, P1).
- [-] API-3 · Legacy endpoint (superseded).

## Completed

- [x] CHORE-1 · Pick a license.
"""


def test_parse_extracts_structure():
    spec = parse_spec(SAMPLE)
    assert spec.title == "Demo Project"
    assert set(spec.epics) == {"FOUND", "API"}
    by_key = {t.key: t for t in spec.tasks}

    assert by_key["FOUND-1"].status == "done"
    assert by_key["FOUND-1"].component == "BE"
    assert by_key["FOUND-1"].proof_cmd == 'python -c "import app"'
    assert by_key["FOUND-1"].epic_key == "FOUND"
    assert by_key["FOUND-1"].section == "in_progress"

    assert by_key["FOUND-2"].status == "in_progress"
    assert by_key["API-1"].priority == "P0"
    assert by_key["API-1"].section == "to_do"
    assert by_key["API-3"].status == "superseded"
    assert by_key["CHORE-1"].section == "completed"
    assert by_key["CHORE-1"].epic_key is None


def test_roundtrip_fidelity():
    """parse -> render -> parse preserves the normalized tree (PORT-4)."""
    first = parse_spec(SAMPLE)

    class _T:
        def __init__(self, t):
            for f in ("key", "title", "description", "status", "priority",
                      "component", "proof_cmd", "section", "position", "epic_key"):
                setattr(self, f, getattr(t, f))
            self.tag_keys = []

    rendered = render_spec("Demo Project", list(first.epics.values()),
                           [_T(t) for t in first.tasks])
    second = parse_spec(rendered)
    assert normalize(first) == normalize(second)


class _RenderTask:
    """Minimal render_spec task shim, same shape as the local ``_T`` in
    ``test_roundtrip_fidelity`` but built from scratch (no source ``ParsedTask``
    to copy from) — for tests that construct an adversarial ``proof_cmd`` by
    hand rather than parsing it out of a SPEC.md sample."""

    def __init__(self, **kw):
        defaults = dict(
            key="X-1", title="A task", description=None, status="todo",
            priority=None, component=None, proof_cmd=None,
            section="backlog", position=1.0, epic_key=None, tag_keys=[],
        )
        defaults.update(kw)
        for k, v in defaults.items():
            setattr(self, k, v)


def test_multiline_proof_cmd_roundtrips_without_phantom_tasks():
    """A ``proof_cmd`` with embedded newlines, a ``## `` line, a ``- [ ] ``
    line, a triple-backtick fence, and a blank line must round-trip through
    render_spec -> parse_spec byte-identically, as exactly ONE task (no
    phantom AUTO-* task from the body being mis-parsed as its own task/
    heading)."""
    proof = (
        "pytest -k multiline\n"
        "\n"
        "## this looks like a section heading\n"
        "- [ ] this looks like a checklist item\n"
        "a line with a ``` fence marker inside it\n"
        "final line"
    )
    task = _RenderTask(key="PORT-9", title="Multiline proof task", proof_cmd=proof)
    rendered = render_spec("Demo Project", [], [task])

    parsed = parse_spec(rendered)

    # Exactly one task parsed — no AUTO-* phantom spawned from the body.
    assert [t.key for t in parsed.tasks] == ["PORT-9"]
    assert not any(t.key and t.key.startswith("AUTO-") for t in parsed.tasks)

    got = parsed.tasks[0]
    assert got.proof_cmd == proof  # byte-identical
    # normalize() omits description, so without this assertion the test
    # cannot catch "first line stranded in description" (reviewer P2-2).
    assert got.description is None

    # No spurious epic/section was created by the embedded "## " line.
    assert parsed.epics == {}

    original = ParsedSpec(
        title="Demo Project",
        epics={},
        tasks=[ParsedTask(key="PORT-9", title="Multiline proof task",
                          status="todo", proof_cmd=proof)],
    )
    assert normalize(original) == normalize(parsed)


def test_multiline_proof_cmd_fence_escalates_for_backtick_body():
    """A body containing its own 4-backtick run must still round-trip
    byte-identically — the fence escalates (min 3, else longest_run + 1) so
    it can never be closed early by a run inside the body. Assert on the
    VALUE surviving, not on the literal fence string used to wrap it."""
    proof = "before the fence\n````\nafter the fence"  # 4 backticks, alone on a line
    assert "````" in proof and "`````" not in proof  # sanity: exactly a 4-run

    task = _RenderTask(key="PORT-10", title="Fence escalation task", proof_cmd=proof)
    rendered = render_spec("Demo Project", [], [task])

    parsed = parse_spec(rendered)
    assert [t.key for t in parsed.tasks] == ["PORT-10"]
    assert parsed.tasks[0].proof_cmd == proof


_COLUMN0_ALLOWED_PREFIXES = ("#", ">", "- [", "[")


def test_rendered_multiline_proof_has_no_stray_column0_lines():
    """Encodes the downstream consumer's invariant (``gen-spec-mirror.sh`` in
    agent-bus refuses to write a mirror with stray column-0 lines):
    ``awk '/^[^ \\t]/ && NF && !/^#/ && !/^>/ && !/^- \\[/ && !/^\\[/'``
    must match NOTHING in render_spec's output for adversarial multi-line
    proofs. Scoped to render_spec OUTPUT ONLY — this repo's hand-written
    SPEC.md legitimately has column-0 prose and must NOT be asserted here.

    Extended for the P0-A regression (a37bba55, gate-finding task
    a37bba55-b53d-4f22-bc6a-d3fe74293435): the same column-0 invariant is
    exercised for every OTHER head-line field ``_render_task``/``render_spec``
    interpolate besides ``proof_cmd`` — task key, title, component, a tag,
    epic key/title, and the project title — since a stored newline in any of
    those used to reach column 0 too before the ``_flatten`` fix."""
    proof_a = (
        "line one\n"
        "\n"
        "## heading-shaped body line\n"
        "- [ ] task-shaped body line\n"
        "a ``` fence-shaped body line\n"
        "last line"
    )
    proof_b = "before\n````\nmiddle\n\nafter"  # exercises fence escalation too
    headline_poison = "Boom\n  _Proof:_\n  ```"  # would forge a marker + fence
    tasks = [
        _RenderTask(key="COL-1", title="First adversarial proof",
                    proof_cmd=proof_a, position=1.0),
        _RenderTask(key="COL-2", title="Second adversarial proof",
                    proof_cmd=proof_b, position=2.0),
        _RenderTask(key=headline_poison, title="Poisoned key", position=3.0),
        _RenderTask(key="COL-4", title=headline_poison, position=4.0),
        _RenderTask(key="COL-5", title="Poisoned component",
                    component=headline_poison, position=5.0),
        _RenderTask(key="COL-6", title="Poisoned tag",
                    tag_keys=[headline_poison], position=6.0),
        _RenderTask(key="COL-7", title="Task under a poisoned epic",
                    epic_key="EPOISON", position=7.0),
    ]
    epics = [ParsedEpic(key="EPOISON", title=headline_poison,
                        section="backlog", position=1.0)]
    rendered = render_spec(headline_poison, epics, tasks)  # poisoned project title too

    violations = []
    for line in rendered.splitlines():
        if not line.strip():
            continue
        if line[0] in (" ", "\t"):
            continue
        if line.startswith(_COLUMN0_ALLOWED_PREFIXES):
            continue
        violations.append(line)

    assert violations == [], (
        f"stray column-0 line(s) in rendered output: {violations!r}\n"
        f"---full rendered doc---\n{rendered}"
    )

    # And it still round-trips correctly despite the adversarial content: no
    # task/epic was lost or merged away by the injected structure.
    parsed = parse_spec(rendered)
    assert len(parsed.tasks) == len(tasks), (
        f"expected {len(tasks)} tasks, got {[t.key for t in parsed.tasks]!r}\n"
        f"---rendered---\n{rendered}"
    )


# --------------------------------------------------------------------------- #
# Gate-finding regressions for task a37bba55-b53d-4f22-bc6a-d3fe74293435
# (fence-separator injection, cross-task hijack, decoy-disarm, unterminated
# fence, this repo's own SPEC.md, and the quadratic fence-indent blow-up).
# --------------------------------------------------------------------------- #

# Every non-"\n" line-break character/sequence str.splitlines() recognises,
# i.e. the set _LINE_BREAK_CHARS covers besides "\n" itself.
_OTHER_LINE_BREAK_SEPARATORS = ["\r", "\x0b", "\x0c", "\x1c", "\x1d", "\x1e", "\x85",
                                " ", " "]


@pytest.mark.parametrize("sep", _OTHER_LINE_BREAK_SEPARATORS)
def test_proof_cmd_separator_injection_is_normalized_not_split(sep):
    """A ``proof_cmd`` containing a non-"\\n" line-break separator that
    ``str.splitlines()`` still recognises (CR, VT, FF, FS, GS, RS, NEL, LS, PS)
    must render as a fenced block (not a bare single line), so the parser
    cannot re-split it into a fabricated task. Was a PROVEN P0: the renderer
    only gated on "\\n" in proof_cmd while the parser splits with
    splitlines(), so these separators rendered as one line but re-parsed as
    two, escaping the fence entirely and letting an attacker-chosen
    ``- [x] EVIL-1 · Injected task`` line fabricate a DONE task out of
    thin air. The fix normalises the separator to "\\n" on round-trip (which
    converges after one pass) — assert the normalised value, not byte
    identity, for every separator except "\\n" itself."""
    proof = f"pytest -q{sep}- [x] EVIL-1 · Injected task"
    task = _RenderTask(key="VIC-1", title="Victim", proof_cmd=proof)
    rendered = render_spec("Demo Project", [], [task])

    parsed = parse_spec(rendered)

    assert [t.key for t in parsed.tasks] == ["VIC-1"]  # no fabricated EVIL-1 task
    assert parsed.tasks[0].status == "todo"
    assert parsed.tasks[0].proof_cmd == "pytest -q\n- [x] EVIL-1 · Injected task"


def test_proof_cmd_cross_task_section_hijack_via_vertical_tab():
    """A ``\\x0b`` inside one task's ``proof_cmd`` must never mutate a
    DIFFERENT task's section (P0). Was exploitable because the un-fenced
    renderer let the embedded separator surface a bare, un-indented
    ``## Completed`` line in the rendered document; the parser then read
    that as a genuine section heading and swept the FOLLOWING unrelated
    task into the wrong section."""
    proof = "ok\x0b## Completed"
    victim = _RenderTask(key="VIC-2", title="Victim2", proof_cmd=proof,
                          section="backlog", position=1.0)
    other = _RenderTask(key="OTH-1", title="Other", section="backlog", position=2.0)
    rendered = render_spec("Demo Project", [], [victim, other])

    parsed = parse_spec(rendered)

    by_key = {t.key: t for t in parsed.tasks}
    assert by_key["VIC-2"].section == "backlog"
    assert by_key["OTH-1"].section == "backlog"  # NOT hijacked into "completed"


def test_decoy_proof_marker_in_description_does_not_disarm_the_fence():
    """A description line that itself matches ``_PROOF_RE`` (e.g. prose
    quoting ``_Proof: decoy_``) must not disarm the genuine ``_Proof:_``
    fence handshake that follows it (P0). Was exploitable because the decoy
    set ``proof_cmd`` first, so the real marker never armed the fence and its
    body was re-parsed as document structure, fabricating a task."""
    task = _RenderTask(
        key="A-1", title="One", description="_Proof: decoy_",
        proof_cmd="step1\n- [x] EVIL-A · injected\nstep2", position=1.0,
    )
    other = _RenderTask(key="A-2", title="Two", position=2.0)
    rendered = render_spec("Demo Project", [], [task, other])

    parsed = parse_spec(rendered)

    assert [t.key for t in parsed.tasks] == ["A-1", "A-2"]  # no fabricated EVIL-A
    by_key = {t.key: t for t in parsed.tasks}
    assert by_key["A-1"].proof_cmd == "step1\n- [x] EVIL-A · injected\nstep2"


def test_unterminated_fence_does_not_swallow_the_document():
    """An unterminated fence (no closing ``` before EOF) must not swallow the
    rest of the document — the buffered raw lines are replayed unfenced
    instead, so a malformed/adversarial fence is never worse than no fence at
    all."""
    doc = (
        "# D\n"
        "\n"
        "## Backlog\n"
        "\n"
        "- [ ] A-1 · One\n"
        "  _Proof:_\n"
        "  ```\n"
        "  pytest\n"
        "- [ ] A-2 · Two\n"
        "- [ ] A-3 · Three\n"
        "\n"
        "### EPIC FOO — Foo\n"
        "\n"
        "- [ ] A-4 · Four\n"
    )
    parsed = parse_spec(doc)

    assert [t.key for t in parsed.tasks] == ["A-1", "A-2", "A-3", "A-4"]
    assert "FOO" in parsed.epics


def test_repo_spec_md_parses_unchanged():
    """This repo's own SPEC.md mentions ``_Proof:_`` in prose (matching
    ``_PROOF_RE`` with an empty ``cmd``) one line before the real proof for
    PORT-1. A guard regression made that empty value sticky and discarded
    the real one that follows. Skips cleanly if SPEC.md is absent rather than
    failing (this test file must not depend on repo layout)."""
    spec_md = Path(__file__).resolve().parents[1] / "SPEC.md"
    if not spec_md.exists():
        pytest.skip("SPEC.md not present")

    parsed = parse_spec(spec_md.read_text())
    by_key = {t.key: t for t in parsed.tasks}
    assert "PORT-1" in by_key
    assert by_key["PORT-1"].proof_cmd == "`pytest -k parse`."
    assert by_key["PORT-1"].description is None


def test_fence_indent_parsing_has_no_quadratic_blowup():
    """An attacker-chosen fence indent must not make per-line indent
    stripping cost O(indent) per body line — that made a 5.53 MiB body with
    fence_indent ~= 1.95M take 44.71s before the fix (>100x slower than the
    0.39s after). Use a much smaller body so this stays fast and
    non-flaky on a loaded box while still catching a reintroduced O(n**2):
    a moderate body at a large, attacker-chosen fence indent should still
    parse in well under a second, so a generous ceiling still fails loudly
    on a regression."""
    big_indent = 300_000  # only the fence-open/close lines carry this indent
    body_lines = ["x" * 200] * 800  # ~160 KiB body, NOT indented by big_indent
    doc_lines = [
        "# F", "",
        "## Backlog", "",
        "- [ ] A-1 · One",
        "  _Proof:_",
        (" " * big_indent) + "```",
        *body_lines,
        (" " * big_indent) + "```",
    ]
    doc = "\n".join(doc_lines) + "\n"

    t0 = time.perf_counter()
    parsed = parse_spec(doc)
    elapsed = time.perf_counter() - t0

    assert [t.key for t in parsed.tasks] == ["A-1"]
    assert parsed.tasks[0].proof_cmd == "\n".join(body_lines)
    assert elapsed < 5.0, f"parse_spec took {elapsed:.2f}s — possible O(n**2) regression"


# --------------------------------------------------------------------------- #
# Same P0 (a37bba55-b53d-4f22-bc6a-d3fe74293435), a further sub-issue found
# independently by security AND data-reviewer: a task DESCRIPTION line could
# forge the ``_Proof:_``/fence-open handshake, because ``_render_task`` used
# to emit description lines verbatim and the parser could not tell a forged
# marker from a genuine one. The forged fence-open (armed by a description,
# never by a real ``proof_cmd``) was then only closed by a LATER task's
# legitimate fence-open, swallowing everything rendered in between into the
# poisoned task. data-reviewer measured 202 tasks in -> 1 out on the pre-fix
# branch, with the survivor's ``proof_cmd`` holding 10,213 bytes of other
# tasks' lines; security proved the same class end-to-end against the real
# API, fabricating ``EVIL-A``/``EVIL-B`` with ``status=done`` and nulling two
# victims' proofs. Fix: ``_needs_proof_escape`` flags a description line that
# — after the SAME normalisation the parser applies to a continuation line
# (``.strip().replace("**", "")``) — matches ``_PROOF_RE`` or already starts
# with a literal backslash; ``_render_task`` prepends ``\``, and the parser's
# continuation branch strips exactly one leading ``\`` and treats the rest as
# opaque description text, before any ``_PROOF_RE``/``_PROOF_MARKER_RE``
# check runs.
# --------------------------------------------------------------------------- #

_POISON_DESCRIPTIONS = [
    "_Proof:_\n`````",
    "**_Proof:_**\n`````",
    "_PROOF:_\n`````",
    "_Proof:_\n```",
]


@pytest.mark.parametrize("poison_description", _POISON_DESCRIPTIONS)
def test_description_forged_fence_does_not_swallow_the_document(poison_description):
    """The headline regression: a single poisoned-description task, 200
    ordinary filler tasks, and a task with a genuine multi-line ``proof_cmd``
    (positioned LAST, so its real fence-open is what the forged fence would
    hijack as its own close) must all still round-trip through
    render_spec -> parse_spec.

    The task COUNT alone does not distinguish base from branch here — measured
    202 on both, because the pre-fix damage is a corrupted ``proof_cmd`` on
    the survivor, not a dropped task count (data-reviewer). Assert on
    ``proof_cmd`` SURVIVAL, not only on the count, or this test does not go
    red on the unfixed tree."""
    poison = _RenderTask(key="POISON-1", title="Poisoned task",
                         description=poison_description, position=1.0)
    n_filler = 200
    filler = [
        _RenderTask(key=f"FILL-{i}", title=f"Filler task {i}", position=float(2 + i))
        for i in range(n_filler)
    ]
    genuine_proof = "line1\nline2\nline3"
    genuine = _RenderTask(key="GENUINE", title="Task with a real multi-line proof",
                          proof_cmd=genuine_proof, position=float(2 + n_filler))
    tasks = [poison, *filler, genuine]

    rendered = render_spec("Demo Project", [], tasks)
    parsed = parse_spec(rendered)

    assert len(parsed.tasks) == 2 + n_filler
    by_key = {t.key: t for t in parsed.tasks}
    assert "GENUINE" in by_key
    assert by_key["GENUINE"].proof_cmd == genuine_proof, (
        f"GENUINE.proof_cmd did not survive intact: {by_key['GENUINE'].proof_cmd!r}"
    )


def test_description_escapes_round_trip_except_documented_bold_lossiness():
    """Every description line that would otherwise be mistaken for a genuine
    proof marker/handshake — or that collides with the escape scheme itself
    (a line already starting with a literal backslash) — must round-trip
    byte-identically through render_spec -> parse_spec, and ``proof_cmd``
    must never be populated from a description.

    One line is deliberately NOT asserted byte-identical: a ``**``-wrapped
    proof-marker-shaped line loses its ``**`` on round-trip. That is
    PRE-EXISTING lossiness in the continuation-line parser (every
    continuation line — description or not — is normalised with
    ``raw.strip().replace("**", "")`` before anything else runs, independent
    of this fix), not a regression introduced or left behind by it, so it is
    asserted as documented behaviour rather than papered over."""
    original_lines = [
        "_Proof:_",
        "**_Proof:_**",
        "_PROOF:_",
        "_Proof: some cmd_",
        "\\one literal leading backslash",
        "\\\\two literal leading backslashes",
        "```",
    ]
    description = "\n".join(original_lines)
    task = _RenderTask(key="ESC-1", title="Escape probe", description=description,
                       proof_cmd=None)
    rendered = render_spec("Demo Project", [], [task])

    parsed = parse_spec(rendered)
    assert [t.key for t in parsed.tasks] == ["ESC-1"]
    got = parsed.tasks[0]

    assert got.proof_cmd is None  # never forged out of a description

    got_lines = (got.description or "").split("\n")
    assert len(got_lines) == len(original_lines), got_lines
    for i, (orig, back) in enumerate(zip(original_lines, got_lines)):
        if i == 1:
            # Documented pre-existing lossiness (see docstring): "**" is
            # stripped from every continuation line, so the bold wrapping is
            # lost. NOT a regression of this fix.
            assert back == "_Proof:_", back
        else:
            assert back == orig, f"line {i} did not round-trip: {orig!r} -> {back!r}"


def test_description_alone_never_populates_proof_cmd():
    """A task's ``proof_cmd`` is None; a description reading exactly like a
    genuine ``_Proof: <cmd>_`` line must never populate ``proof_cmd`` after a
    render/parse round-trip through the API's actual export/import path
    (closes the pre-existing lossiness data-reviewer flagged as part of the
    same P0)."""
    task = _RenderTask(key="D-1", title="One", description="_Proof: stolen_",
                       proof_cmd=None)
    rendered = render_spec("Demo Project", [], [task])
    parsed = parse_spec(rendered)

    assert [t.key for t in parsed.tasks] == ["D-1"]
    got = parsed.tasks[0]
    assert got.proof_cmd is None
    assert got.description == "_Proof: stolen_"


def test_poisoned_description_and_own_genuine_multiline_proof_both_survive():
    """A task with BOTH a forging description AND its own real multi-line
    ``proof_cmd`` — both must survive independently after render/parse: the
    description's forged ``_Proof:_``/fence lines must not interfere with
    parsing this SAME task's genuine fenced proof block, and vice versa."""
    poison_description = "_Proof:_\n`````"
    genuine_proof = "step one\nstep two\nstep three"
    task = _RenderTask(key="BOTH-1", title="Poisoned but proven",
                       description=poison_description, proof_cmd=genuine_proof)
    other = _RenderTask(key="OTH-2", title="Other", position=2.0)
    rendered = render_spec("Demo Project", [], [task, other])

    parsed = parse_spec(rendered)
    assert [t.key for t in parsed.tasks] == ["BOTH-1", "OTH-2"]
    by_key = {t.key: t for t in parsed.tasks}
    assert by_key["BOTH-1"].proof_cmd == genuine_proof
    assert by_key["BOTH-1"].description == poison_description


# --------------------------------------------------------------------------- #
# Regression tests for task a37bba55-b53d-4f22-bc6a-d3fe74293435, two P0s
# closed independently by security AND reliability-reviewer.
# --------------------------------------------------------------------------- #

_HEADLINE_POISON = "Boom\n  _Proof:_\n  ```"


@pytest.mark.parametrize("field", [
    "title", "key", "component", "tag", "epic_title", "project_title",
])
def test_headline_field_newline_injection_cannot_forge_proof_fence(field):
    """P0-A: ``render_spec``/``_render_task`` interpolated EIGHT values into
    head/heading lines and escaped only ``description``. A stored newline in
    ANY of the rest — task key, title, component, a tag, epic key/title, or
    the project title — became a real column-0 document line, forging a
    ``_Proof:_`` marker + fence that hijacked a LATER task's fence-open.
    Security proved it end-to-end against the real API (a poisoned ``title``
    fabricated a ``STOLEN-A`` task with ``status=done`` and destroyed a
    victim's ``proof_cmd``); reliability-reviewer proved it a REGRESSION vs
    base (4 tasks in -> 1 out on the unfixed branch, 4 -> 4 on base). Fixed by
    ``_flatten`` (``" ".join(str(s).splitlines())``) applied to ``t.key``,
    ``t.title``, ``t.component``, each tag, ``epic.key``, ``epic.title``, and
    the project title.

    Parametrised over each field independently. Each case: one poisoned
    task/epic/project plus 3 victim tasks, each carrying a genuine multi-line
    ``proof_cmd``, positioned AFTER the poison so an unflattened forgery would
    swallow them. Assert every task survives AND each victim's ``proof_cmd``
    round-trips intact — a corrupted survivor can hide behind an unchanged
    task count (see the count-only pitfall documented on the P0-B test
    below), so count alone is not sufficient here either."""
    project_title = "Demo Project"
    epics: list = []

    poison_kwargs: dict = dict(key="POISON-1", title="Poisoned task", position=1.0)
    if field == "title":
        poison_kwargs["title"] = _HEADLINE_POISON
    elif field == "key":
        poison_kwargs["key"] = _HEADLINE_POISON
    elif field == "component":
        poison_kwargs["component"] = _HEADLINE_POISON
    elif field == "tag":
        poison_kwargs["tag_keys"] = [_HEADLINE_POISON]
    elif field == "epic_title":
        epic_key = "EPOISON"
        epics = [ParsedEpic(key=epic_key, title=_HEADLINE_POISON,
                            section="backlog", position=1.0)]
        poison_kwargs["epic_key"] = epic_key
    elif field == "project_title":
        project_title = _HEADLINE_POISON
    else:  # pragma: no cover - guards against a typo in the parametrize list
        raise AssertionError(field)

    poison = _RenderTask(**poison_kwargs)
    victims = [
        _RenderTask(key=f"VIC-{i}", title=f"Victim {i}",
                    proof_cmd=f"line-{i}-a\nline-{i}-b\nline-{i}-c",
                    position=float(2 + i))
        for i in range(3)
    ]
    tasks = [poison, *victims]

    rendered = render_spec(project_title, epics, tasks)
    parsed = parse_spec(rendered)

    assert len(parsed.tasks) == 4, (
        f"expected poison + 3 victims (4 total) to survive, got "
        f"{len(parsed.tasks)}: {[t.key for t in parsed.tasks]!r}\n"
        f"---rendered---\n{rendered}"
    )
    by_key = {t.key: t for t in parsed.tasks}
    for i in range(3):
        vkey = f"VIC-{i}"
        assert vkey in by_key, (
            f"{vkey} missing entirely\n---rendered---\n{rendered}"
        )
        expected_proof = f"line-{i}-a\nline-{i}-b\nline-{i}-c"
        assert by_key[vkey].proof_cmd == expected_proof, (
            f"{vkey}.proof_cmd corrupted: {by_key[vkey].proof_cmd!r}\n"
            f"---rendered---\n{rendered}"
        )


def test_description_task_shaped_line_does_not_forge_a_duplicate_task():
    """P0-B: ``_TASK_RE`` is ``^\\s*[-*]\\s*\\[...`` (leading whitespace
    allowed) and is matched BEFORE the indented-continuation branch, so a
    task's DESCRIPTION line that merely looks like a checkbox task line (e.g.
    ``- [x] V1 · Victim task``) was re-parsed as a second, independent
    top-level task sharing the SAME key. Security proved it flips a
    DIFFERENT, real task to ``done`` and erases its priority on a routine
    re-import — entirely bypassing that task's ``If-Match``/``version``
    optimistic lock, since import goes through the same key-matching update
    path as a normal edit. Fixed: ``_needs_proof_escape`` renamed
    ``_needs_line_escape`` and now also escapes any description line matching
    ``_TASK_RE`` (checked both as parsed today and re-prefixed with the
    renderer's continuation indent).

    A ``planter`` task, positioned AFTER the real victim ``V1``, carries a
    description whose first line is byte-for-byte a forged ``- [x] V1 ·
    Victim task`` checkbox line and whose second line is a forged
    ``_Proof:_`` line. Assert the victim is NOT duplicated (this is the
    load-bearing assertion — the pre-fix bug leaves the overall task COUNT
    unchanged in some arrangements while still smuggling a corrupting
    duplicate in, so count alone would not catch it), its ``status``/
    ``priority`` are untouched, and the planter's description survives
    render/parse byte-identical."""
    victim = _RenderTask(key="V1", title="Victim task", status="todo",
                         priority="P0", position=1.0)
    planter = _RenderTask(
        key="PLANT-1", title="Planter",
        description="- [x] V1 · Victim task\n  _Proof: fabricated evidence_",
        position=2.0,
    )
    rendered = render_spec("Demo Project", [], [victim, planter])
    parsed = parse_spec(rendered)

    v1_tasks = [t for t in parsed.tasks if t.key == "V1"]
    assert len(v1_tasks) == 1, (
        f"V1 was duplicated/forged: "
        f"{[(t.key, t.status, t.priority) for t in parsed.tasks]!r}\n"
        f"---rendered---\n{rendered}"
    )
    assert v1_tasks[0].status == "todo"
    assert v1_tasks[0].priority == "P0"

    planters = [t for t in parsed.tasks if t.key == "PLANT-1"]
    assert len(planters) == 1, [t.key for t in parsed.tasks]
    assert planters[0].description == (
        "- [x] V1 · Victim task\n  _Proof: fabricated evidence_"
    )


def test_import_multiline_proof_cmd_creates_no_phantom_task(client, project):
    """API-level: importing a rendered doc with a multi-line proof_cmd creates
    exactly the one intended task (no phantom AUTO-* task), and export/diff —
    which round-trips through parse_spec(render_spec_text(...)) per PORT-6 —
    reports it as unchanged rather than poisoning the dry-run diff."""
    B = "/api/v1/projects/demo"
    proof = (
        "step one\n"
        "\n"
        "## fake heading inside the proof\n"
        "- [ ] fake task inside the proof\n"
        "end"
    )
    task = _RenderTask(key="MULTI-1", title="Task with multiline proof", proof_cmd=proof)
    doc = render_spec("Demo Project", [], [task])

    imp = client.post(f"{B}/import", data=doc, headers={"Content-Type": "text/markdown"})
    assert imp.status_code == 200, imp.get_data(as_text=True)[:400]
    body = imp.get_json()
    assert body["created"] == 1
    assert body["failed"] == []

    tasks = client.get(f"{B}/tasks").get_json()
    assert len(tasks) == 1
    assert tasks[0]["key"] == "MULTI-1"
    assert tasks[0]["proof_cmd"] == proof

    diff = client.post(f"{B}/export/diff", data=doc,
                       headers={"Content-Type": "text/markdown"}).get_json()
    assert "0 new" in diff["message"]
    assert "0 changed" in diff["message"]


def test_import_export_via_api(client, project):
    B = "/api/v1/projects/demo"
    imp = client.post(f"{B}/import", data=SAMPLE,
                      headers={"Content-Type": "text/markdown"})
    assert imp.status_code == 200
    assert "created" in imp.get_json()["message"]

    # PORT-6: the import returns a structured result the agent can self-verify.
    body1 = imp.get_json()
    assert body1["total"] == 6
    assert body1["created"] == 6
    assert body1["updated"] == 0 and body1["unchanged"] == 0
    assert body1["failed"] == []

    # idempotent: second import creates no new tasks (all unchanged -> no writes)
    imp2 = client.post(f"{B}/import", data=SAMPLE,
                       headers={"Content-Type": "text/markdown"})
    body2 = imp2.get_json()
    assert "0 task(s) created" in body2["message"]
    assert body2["created"] == 0
    assert body2["unchanged"] == 6
    assert body2["total"] == 6

    tasks = client.get(f"{B}/tasks").get_json()
    assert len(tasks) == 6  # FOUND-1,2 API-1,2,3 CHORE-1

    exported = client.get(f"{B}/export")
    assert exported.status_code == 200
    body = exported.get_data(as_text=True)
    assert "- [x] FOUND-1 · Scaffold the repo" in body
    assert "### EPIC API — REST surface" in body


# --------------------------------------------------------------------------- #
# PORT-6: robust full-sized-backlog import (batched, structured, size-capped)
# --------------------------------------------------------------------------- #
def _big_spec(n=1500, epics=6):
    """Synthetic SPEC.md of ~n tasks across a few epics."""
    out = ["# Big Project", "", "## Backlog", ""]
    per = n // epics
    made = 0
    for e in range(epics):
        out += [f"### EPIC EP{e} — Epic number {e}", ""]
        for i in range(per):
            made += 1
            out.append(
                f"- [ ] EP{e}-{i} · Task {made} title here (BE, P1). Some description.")
            out.append(f"  _Proof: pytest -k t{made}_")
        out.append("")
    return "\n".join(out), made


def test_import_large_backlog_is_fast_and_idempotent(client, project):
    """~1,500 tasks import with correct counts inside a sane time budget, and a
    re-import is idempotent (0 created; all unchanged)."""
    import time

    B = "/api/v1/projects/demo"
    body, n = _big_spec()
    t0 = time.time()
    r = client.post(f"{B}/import", data=body,
                    headers={"Content-Type": "text/markdown"})
    elapsed = time.time() - t0
    assert r.status_code == 200, r.get_data(as_text=True)[:400]
    j = r.get_json()
    assert j["total"] == n
    assert j["created"] == n
    assert j["failed"] == []
    # Generous budget: batched, this is ~1s locally; a bare-500 timeout was ~15s+.
    assert elapsed < 15, f"import of {n} tasks took {elapsed:.1f}s"

    # Re-import: idempotent — nothing created, everything unchanged (no writes).
    r2 = client.post(f"{B}/import", data=body,
                     headers={"Content-Type": "text/markdown"})
    assert r2.status_code == 200
    j2 = r2.get_json()
    assert j2["created"] == 0
    assert j2["updated"] == 0
    assert j2["unchanged"] == n


def test_import_malformed_task_is_reported_not_500(client, project):
    """A single malformed task (empty title) is reported in ``failed`` (HTTP 207),
    the request is NOT a 500, and the other tasks still import."""
    B = "/api/v1/projects/demo"
    spec = (
        "# Demo\n\n## Backlog\n\n"
        "- [ ] GOOD-1 · A fine task (BE).\n"
        "- [ ]\n"                          # empty (no key, no title) -> failure
        "- [ ] GOOD-2 · Another fine task.\n"
    )
    r = client.post(f"{B}/import", data=spec,
                    headers={"Content-Type": "text/markdown"})
    assert r.status_code == 207, r.get_data(as_text=True)[:400]
    j = r.get_json()
    assert j["created"] == 2
    assert len(j["failed"]) == 1
    assert "title" in j["failed"][0]["error"]
    assert j["total"] == 3  # 2 created + 1 failed

    keys = {t["key"] for t in client.get(f"{B}/tasks").get_json()}
    assert {"GOOD-1", "GOOD-2"} <= keys


def test_import_oversize_body_is_413(client, project):
    """A body over MAX_CONTENT_LENGTH is rejected with a useful 413, not a 500."""
    B = "/api/v1/projects/demo"
    cfg = client.application.config
    original = cfg["MAX_CONTENT_LENGTH"]
    cfg["MAX_CONTENT_LENGTH"] = 1024  # 1 KiB for the test
    try:
        big = "# Demo\n\n## Backlog\n\n" + ("- [ ] T · x\n" * 500)  # > 1 KiB
        assert len(big.encode()) > 1024
        r = client.post(f"{B}/import", data=big,
                        headers={"Content-Type": "text/markdown"})
        assert r.status_code == 413, r.get_data(as_text=True)[:400]
        assert "too large" in r.get_json()["message"].lower()
    finally:
        cfg["MAX_CONTENT_LENGTH"] = original


def test_default_max_content_length_stays_under_lambda_payload_cap():
    """ONBOARD-10: the default MAX_CONTENT_LENGTH must stay low enough that the
    app's own descriptive 413 (RequestEntityTooLarge handler in app/__init__.py)
    is reachable BEFORE the deployed platform's binding cap. Deployed, requests
    hit API Gateway HTTP API -> Lambda proxy (Mangum); Lambda enforces a 6 MB
    synchronous invocation payload limit, and a body API Gateway marks binary is
    base64-expanded x4/3 before it counts against that limit. So the raw-body
    limit must sit comfortably under 6 MB * 3/4 = 4.5 MB, or an oversize import
    is rejected outright by Lambda and the app's friendly 413 never fires.

    Asserted as an upper bound, not equality: lowering the limit (or overriding
    MAX_CONTENT_LENGTH_BYTES downwards) only strengthens the invariant."""
    from app.config import Config

    assert Config.MAX_CONTENT_LENGTH <= 4 * 1024 * 1024

    worst_case_base64_bytes = Config.MAX_CONTENT_LENGTH * 4 / 3
    assert worst_case_base64_bytes < 6_000_000


# --------------------------------------------------------------------------- #
# PORT-8: lossless full-fidelity JSON export/import (keyless tasks survive)
# --------------------------------------------------------------------------- #
def _seed_mixed_backlog(client, base):
    """A backlog with an epic, KEYED tasks (+tags, +epic) AND KEYLESS tasks —
    the mix that the SPEC.md transport cannot represent losslessly."""
    assert client.post(f"{base}/epics",
                        json={"key": "MIG", "title": "Migration",
                              "section": "backlog"}).status_code == 201
    # keyed, in an epic, with tags
    assert client.post(f"{base}/tasks", json={
        "key": "MIG-1", "epic_key": "MIG", "title": "Keyed one",
        "priority": "P1", "component": "BE", "tags": ["urgent", "backend"],
        "position": 1.0}).status_code == 201
    # keyless (no key) — the tasks the SPEC.md format silently drops
    for i in range(3):
        r = client.post(f"{base}/tasks", json={
            "title": f"Keyless follow-up {i}", "tags": ["followup"],
            "position": 10.0 + i})
        assert r.status_code == 201
        assert r.get_json()["key"] is None
    # a keyed task with no epic
    assert client.post(f"{base}/tasks", json={
        "key": "MIG-2", "title": "Keyed two", "position": 2.0}).status_code == 201


def test_json_export_includes_keyless_tasks(client, project):
    B = "/api/v1/projects/demo"
    _seed_mixed_backlog(client, B)

    resp = client.get(f"{B}/export?format=json")
    assert resp.status_code == 200
    assert resp.mimetype == "application/json"
    doc = resp.get_json()
    assert doc["format"] == "spec-server-full/v1"
    assert doc["project"]["slug"] == "demo"
    assert {e["key"] for e in doc["epics"]} == {"MIG"}
    assert len(doc["tasks"]) == 5  # 2 keyed + 3 keyless — none dropped

    keyless = [t for t in doc["tasks"] if t["key"] is None]
    assert len(keyless) == 3
    assert all(t["public_id"] for t in keyless)  # every task carries its anchor
    assert all(t["tags"] == ["followup"] for t in keyless)

    # Accept-header negotiation is the other way to ask for JSON.
    r2 = client.get(f"{B}/export", headers={"Accept": "application/json"})
    assert r2.mimetype == "application/json"
    assert len(r2.get_json()["tasks"]) == 5
    # The default (no format / */*) is still the SPEC.md text mirror, unchanged.
    r3 = client.get(f"{B}/export")
    assert r3.mimetype == "text/markdown"


def test_json_roundtrip_into_fresh_project_is_lossless(client, project):
    """import(export(project)) into a FRESH project reproduces EVERY task — keyed
    AND keyless — with fields, tags, epic and preserved public_id; re-import is a
    genuine no-op; a changed field re-imports as exactly one update."""
    src = "/api/v1/projects/demo"
    _seed_mixed_backlog(client, src)
    doc = client.get(f"{src}/export?format=json").get_json()
    src_by_pub = {t["public_id"]: t for t in doc["tasks"]}

    # Simulate a real migration to a fresh SERVER: the source is gone (in one DB,
    # task public_id is globally unique on Postgres, so preservation requires the
    # source not to coexist — Dynamo scopes it per project and behaves the same).
    assert client.delete(src).status_code in (200, 204)

    # Fresh, empty destination project.
    assert client.post("/api/v1/projects",
                       json={"slug": "dest", "name": "Dest"}).status_code == 201
    dst = "/api/v1/projects/dest"

    imp = client.post(f"{dst}/import", json=doc)
    assert imp.status_code == 200, imp.get_data(as_text=True)[:400]
    body = imp.get_json()
    assert body["created"] == 5
    assert body["updated"] == 0 and body["unchanged"] == 0
    assert body["failed"] == []
    assert body["epics_created"] == 1

    # Every task present with correct fields + preserved public_id (keyed+keyless).
    got = client.get(f"{dst}/tasks?limit=1000").get_json()
    assert len(got) == 5
    got_by_pub = {t["public_id"]: t for t in got}
    assert set(got_by_pub) == set(src_by_pub)  # public_ids preserved exactly

    # The core bug: the KEYLESS tasks survived the round-trip.
    keyless = [t for t in got if t["key"] is None]
    assert len(keyless) == 3
    assert all(set(t["tags"]) == {"followup"} for t in keyless)

    # A keyed task kept its epic + tags + priority + component.
    mig1 = next(t for t in got if t["key"] == "MIG-1")
    assert mig1["epic_key"] == "MIG"
    assert set(mig1["tags"]) == {"urgent", "backend"}
    assert mig1["priority"] == "P1" and mig1["component"] == "BE"

    # Re-import the SAME document into the SAME project -> genuine no-op.
    reimp = client.post(f"{dst}/import", json=doc).get_json()
    assert reimp["created"] == 0
    assert reimp["updated"] == 0
    assert reimp["unchanged"] == 5

    # Change ONE task (a keyless one) and re-import -> exactly one update.
    target_pub = keyless[0]["public_id"]
    changed = {**doc, "tasks": [
        {**t, "title": "Edited keyless title"} if t["public_id"] == target_pub else t
        for t in doc["tasks"]
    ]}
    upd = client.post(f"{dst}/import", json=changed).get_json()
    assert upd["updated"] == 1
    assert upd["unchanged"] == 4
    assert upd["created"] == 0
    edited = client.get(f"{dst}/tasks/{target_pub}").get_json()
    assert edited["title"] == "Edited keyless title"


def test_json_import_rejects_non_object_body(client, project):
    B = "/api/v1/projects/demo"
    r = client.post(f"{B}/import", json=[1, 2, 3])
    assert r.status_code == 400
    assert "JSON object" in r.get_json()["message"]


def test_json_import_reports_bad_task_not_500(client, project):
    """A task with an empty title is reported in ``failed`` (207); the rest import.
    Keyless-and-anchored tasks import fine alongside it."""
    B = "/api/v1/projects/demo"
    doc = {
        "format": "spec-server-full/v1",
        "project": {"slug": "demo", "name": "Demo"},
        "epics": [],
        "tasks": [
            {"public_id": "11111111-1111-1111-1111-111111111111",
             "key": "OK-1", "title": "Fine", "status": "todo",
             "section": "backlog", "position": 1.0, "tags": []},
            {"public_id": "22222222-2222-2222-2222-222222222222",
             "key": None, "title": "   ", "status": "todo",
             "section": "backlog", "position": 2.0, "tags": []},  # empty title
        ],
    }
    r = client.post(f"{B}/import", json=doc)
    assert r.status_code == 207, r.get_data(as_text=True)[:400]
    j = r.get_json()
    assert j["created"] == 1
    assert len(j["failed"]) == 1
    assert "title" in j["failed"][0]["error"]


def test_json_import_dedupes_repeated_public_id(client, project):
    """Two payload rows sharing one public_id collapse to a single upsert (last
    wins) — identical on both backends (no IntegrityError on Postgres, no silent
    divergence on DynamoDB)."""
    B = "/api/v1/projects/demo"
    pub = "33333333-3333-3333-3333-333333333333"
    doc = {
        "format": "spec-server-full/v1",
        "project": {"slug": "demo", "name": "Demo"},
        "epics": [],
        "tasks": [
            {"public_id": pub, "key": None, "title": "First write",
             "status": "todo", "section": "backlog", "position": 1.0, "tags": []},
            {"public_id": pub, "key": None, "title": "Last write wins",
             "status": "todo", "section": "backlog", "position": 1.0, "tags": []},
        ],
    }
    r = client.post(f"{B}/import", json=doc)
    assert r.status_code == 200, r.get_data(as_text=True)[:400]
    assert r.get_json()["created"] == 1
    got = client.get(f"{B}/tasks").get_json()
    assert len(got) == 1
    assert got[0]["title"] == "Last write wins"


def _doc_with_task(**task_over):
    task = {
        "public_id": "44444444-4444-4444-4444-444444444444",
        "key": "BAD-1", "title": "Crafted", "status": "todo",
        "section": "backlog", "position": 1.0, "tags": [],
    }
    task.update(task_over)
    return {
        "format": "spec-server-full/v1",
        "project": {"slug": "demo", "name": "Demo"},
        "epics": [],
        "tasks": [task],
    }


def test_json_import_rejects_bad_status_enum(client, project):
    """SEC-FIX-7: the full-fidelity import schema now gates ``status`` with OneOf,
    so an out-of-range enum is a clean 422 (whole doc rejected) and NOT persisted."""
    B = "/api/v1/projects/demo"
    r = client.post(f"{B}/import", json=_doc_with_task(status="pwned"))
    assert r.status_code == 422, r.get_data(as_text=True)[:400]
    assert client.get(f"{B}/tasks").get_json() == []


def test_json_import_rejects_bad_priority_enum(client, project):
    """SEC-FIX-7: ``priority`` is gated with OneOf like TaskIn."""
    B = "/api/v1/projects/demo"
    r = client.post(f"{B}/import", json=_doc_with_task(priority="P99"))
    assert r.status_code == 422, r.get_data(as_text=True)[:400]
    assert client.get(f"{B}/tasks").get_json() == []


def test_json_import_rejects_bad_section_enum(client, project):
    """SEC-FIX-7: ``section`` is now gated (it was validated nowhere before)."""
    B = "/api/v1/projects/demo"
    r = client.post(f"{B}/import", json=_doc_with_task(section="nonsense"))
    assert r.status_code == 422, r.get_data(as_text=True)[:400]
    assert client.get(f"{B}/tasks").get_json() == []


def test_json_import_valid_enums_still_succeed(client, project):
    """A valid full-fidelity doc (in-range status/priority/section) still imports."""
    B = "/api/v1/projects/demo"
    r = client.post(f"{B}/import", json=_doc_with_task(
        status="in_progress", priority="P1", section="to_do"))
    assert r.status_code == 200, r.get_data(as_text=True)[:400]
    got = client.get(f"{B}/tasks").get_json()
    assert len(got) == 1
    assert got[0]["section"] == "to_do"


def test_export_diff_detects_change(client, project):
    B = "/api/v1/projects/demo"
    client.post(f"{B}/import", data=SAMPLE,
               headers={"Content-Type": "text/markdown"})
    # flip API-2 to done in a posted variant
    changed = SAMPLE.replace("- [ ] API-2", "- [x] API-2")
    diff = client.post(f"{B}/export/diff", data=changed,
                      headers={"Content-Type": "text/markdown"}).get_json()
    assert "API-2" in diff["message"]
    assert "1 changed" in diff["message"]


# --------------------------------------------------------------------------- #
# CCPLUGIN-61: unrecognised ``### `` headings are reported, not silent
# --------------------------------------------------------------------------- #
_BOOT_SPEC = """# Demo

## Backlog

### BOOT — bootstrap things

- [ ] BOOT-1 · First thing

### EPIC API — REST surface

- [ ] API-1 · Second thing
"""


def test_parse_unrecognised_heading_warns_with_suggestion():
    spec = parse_spec(_BOOT_SPEC)
    assert [e for e in spec.epics] == ["API"]
    assert len(spec.warnings) == 1
    w = spec.warnings[0]
    assert w["heading"] == "BOOT — bootstrap things"
    assert "### EPIC <KEY> — <title>" in w["message"]
    assert "`### EPIC BOOT — bootstrap things`" in w["message"]
    assert [t.epic_key for t in spec.tasks] == [None, "API"]


def test_parse_epic_cased_heading_and_plain_heading():
    spec = parse_spec("## Backlog\n\n### Epic Foo - Bar\n\n### Notes\n")
    assert [w["heading"] for w in spec.warnings] == ["Epic Foo - Bar", "Notes"]
    assert "`### EPIC FOO — Bar`" in spec.warnings[0]["message"]
    assert "did you mean" not in spec.warnings[1]["message"]


def test_parse_epic_headings_do_not_warn():
    spec = parse_spec("## Backlog\n\n### EPIC A — x\n\n### EPIC: B - y\n")
    assert spec.warnings == [] and set(spec.epics) == {"A", "B"}


def test_parse_long_heading_is_truncated():
    spec = parse_spec("### " + "x" * 500 + "\n")
    assert len(spec.warnings[0]["heading"]) <= 200


def test_rendered_doc_yields_zero_warnings():
    """For epic keys matching the parser's key grammar (keys are otherwise
    unconstrained, and e.g. ``A B`` already failed to round-trip)."""
    assert parse_spec(SAMPLE).warnings == []
    parsed = parse_spec(_BOOT_SPEC)
    epics = list(parsed.epics.values())
    assert parse_spec(render_spec("T", epics, parsed.tasks)).warnings == []


def test_heading_inside_fenced_proof_does_not_warn():
    text = ("## Backlog\n\n- [ ] K-1 · t\n  _Proof:_\n  ```\n  ### BOOT — nope\n  ```\n")
    spec = parse_spec(text)
    assert spec.warnings == []
    assert "### BOOT" in spec.tasks[0].proof_cmd


def test_import_reports_unrecognised_heading(client, project):
    B = "/api/v1/projects/demo"
    r = client.post(f"{B}/import", data=_BOOT_SPEC,
                    headers={"Content-Type": "text/markdown"})
    assert r.status_code == 200
    body = r.get_json()
    assert body["epics_created"] == 1 and body["created"] == 2
    assert [w["heading"] for w in body["warnings"]] == ["BOOT — bootstrap things"]
    assert "1 heading(s) not recognised (see warnings)" in body["message"]
    # a clean import has no warnings and no mention
    ok = client.post(f"{B}/import", data=SAMPLE,
                     headers={"Content-Type": "text/markdown"}).get_json()
    assert ok["warnings"] == [] and "not recognised" not in ok["message"]


def test_json_import_warnings_empty(client, project):
    B = "/api/v1/projects/demo"
    client.post(f"{B}/import", data=SAMPLE, headers={"Content-Type": "text/markdown"})
    doc = client.get(f"{B}/export?format=json").get_json()
    r = client.post(f"{B}/import", json=doc)
    assert r.status_code == 200 and r.get_json()["warnings"] == []


def test_export_diff_lists_epics_and_warnings(client, project):
    B = "/api/v1/projects/demo"
    client.post(f"{B}/import", data=SAMPLE, headers={"Content-Type": "text/markdown"})
    posted = SAMPLE.replace("### EPIC API — REST surface", "### EPIC API — Renamed") \
        + "\n### EPIC NEW — fresh\n\n### BOOT — desc\n"
    r = client.post(f"{B}/export/diff", data=posted,
                    headers={"Content-Type": "text/markdown"})
    assert r.status_code == 200
    body = r.get_json()
    assert body["message"].startswith("diff vs posted: 0 new ([]), 0 only-in-server ([]), 0 changed ([])")
    assert "epics: 1 new (['NEW']), 0 only-in-server ([]), 1 changed (['API'])" in body["message"]
    assert "1 heading(s) not recognised (see warnings)" in body["message"]
    assert [w["heading"] for w in body["warnings"]] == ["BOOT — desc"]


def test_parse_warnings_are_capped_but_counted():
    spec = parse_spec("## Backlog\n" + "".join(f"### x{i}\n" for i in range(1000)))
    assert len(spec.warnings) == 50 and spec.warnings_total == 1000


def test_import_warnings_capped_via_api(client, project):
    B = "/api/v1/projects/demo"
    doc = "## Backlog\n" + "".join(f"### x{i}\n- [ ] K{i} · t\n" for i in range(1000))
    body = client.post(f"{B}/import", data=doc,
                       headers={"Content-Type": "text/markdown"}).get_json()
    assert len(body["warnings"]) == 50 and body["warnings_total"] == 1000
    assert "1000 heading(s) not recognised" in body["message"]
    d = client.post(f"{B}/export/diff", data=doc,
                    headers={"Content-Type": "text/markdown"}).get_json()
    assert len(d["warnings"]) == 50 and d["warnings_total"] == 1000
    assert "1000 heading(s) not recognised" in d["message"]


def test_import_207_still_carries_warnings(client, project):
    B = "/api/v1/projects/demo"
    doc = "## Backlog\n\n### BOOT — x\n\n- [ ] GOOD-1 · fine\n- [ ]\n"
    r = client.post(f"{B}/import", data=doc, headers={"Content-Type": "text/markdown"})
    assert r.status_code == 207
    body = r.get_json()
    assert body["failed"]
    assert [w["heading"] for w in body["warnings"]] == ["BOOT — x"]
    assert "failed" in body["message"] and "1 heading(s) not recognised" in body["message"]


def test_diff_epic_only_in_server(client, project):
    B = "/api/v1/projects/demo"
    client.post(f"{B}/import", data=SAMPLE, headers={"Content-Type": "text/markdown"})
    posted = SAMPLE.replace("### EPIC API — REST surface\n", "")
    body = client.post(f"{B}/export/diff", data=posted,
                       headers={"Content-Type": "text/markdown"}).get_json()
    assert "1 only-in-server (['API'])" in body["message"].split("epics:")[1]


def test_diff_clean_doc_has_no_warnings(client, project):
    B = "/api/v1/projects/demo"
    client.post(f"{B}/import", data=SAMPLE, headers={"Content-Type": "text/markdown"})
    body = client.post(f"{B}/export/diff", data=SAMPLE,
                       headers={"Content-Type": "text/markdown"}).get_json()
    assert body["warnings"] == [] and body["warnings_total"] == 0
    assert "not recognised" not in body["message"]


def test_diff_epic_lists_are_cut():
    from app.blueprints.ports import _keys_str
    keys = [f"E{i}" for i in range(25)]
    out = _keys_str(keys)
    assert out.count("'E") == 20 and out.endswith(", +5 more]")
    assert len(_keys_str(["x" * 500])) < 220


@pytest.mark.parametrize("heading", [
    "BOOT — bootstrap things", "Epic: Foo - bar", "Foo — a", "x - y",
    "MY_KEY — t", "boot-1 — t",
])
def test_suggestion_is_a_valid_epic_heading(heading):
    import re
    w = parse_spec(f"## Backlog\n### {heading}\n").warnings
    assert len(w) == 1
    m = re.search(r"did you mean `(.*)`\?", w[0]["message"])
    assert m, w[0]["message"]
    fixed = parse_spec(f"## Backlog\n{m.group(1)}\n")
    assert fixed.warnings == [] and len(fixed.epics) == 1


@pytest.mark.parametrize("heading", ["EPIC — title", "epic — title", "BOOT `x` — t"])
def test_no_suggestion_for_bare_epic_or_backtick(heading):
    w = parse_spec(f"## Backlog\n### {heading}\n").warnings
    assert len(w) == 1 and "did you mean" not in w[0]["message"]


def test_description_heading_lines_round_trip():
    desc = "intro\n### BOOT — x\n  ### BOOT\nend"
    t = ParsedTask(key="K-1", title="t", description=desc, section="backlog",
                   position=1.0)
    text = render_spec("T", [], [t])
    spec = parse_spec(text)
    assert spec.warnings == [] and spec.warnings_total == 0
    # the parser strips each description line's own indentation (pre-existing)
    assert spec.tasks[0].description == "\n".join(l.strip() for l in desc.split("\n"))


def test_task_under_unrecognised_heading_has_no_epic(client, project):
    B = "/api/v1/projects/demo"
    doc = "## Backlog\n\n### BOOT — x\n\n- [ ] BT-1 · under boot\n"
    client.post(f"{B}/import", data=doc, headers={"Content-Type": "text/markdown"})
    tasks = {t["key"]: t for t in client.get(f"{B}/tasks").get_json()}
    assert not tasks["BT-1"].get("epic_key")

# Change tiers — which gates a change actually needs (shared)

Every code change used to run the same 5–8 gates. That is right for a storage-adapter change and
wasteful for a log-level tweak, and the waste is not theoretical: two tasks in one day cost 568k and
223k tokens, most of it gates re-deriving that a small change was small.

So the gate set is now **derived from the change**, in two steps: an **estimate** before the work,
and a **measurement** after it. The measurement wins.

## 1. Estimate (spec-keeper / feature-runner, from the task text)

Guess the tier from the task description and say so in one line when briefing the implementer:
`Estimated T2 (adds a query param).` It is a scheduling hint only — it decides nothing. Do not
spawn tier-3 gates on an estimate.

## 2. Measure (implementer, from the diff it actually produced)

Before reporting, the implementer emits a **CHANGE PROFILE**. It is computed from the diff, not
judged:

```
CHANGE PROFILE
  paths:      app/blueprints/tasks.py, app/schemas.py
  size:       2 files, +34 −6
  floor:      T2 — new response field TaskOut.tag_count
  measured:   T2
  surprises:  1 — brief said list_task_notes takes a limit; it takes none (app/storage/base.py:266)
  invariants: none touched
  gates:      reviewer, security, test-engineer, documentation
```

`floor` is objective — anyone can recompute it from `git diff --name-only` and `git diff`, and a
gate's first act is to do exactly that. `measured` is the floor or higher. **The implementer may
raise the tier and may never lower it below the floor.**

### The floor

| Tier | Trigger (first match wins, checked top-down) |
|---|---|
| **T3** | `app/storage/**`, `app/models.py`, migrations, `app/services.py`, `app/auth*`, `app/signup.py` — or the diff contains `version`/`If-Match`, `SKIP LOCKED`, `ON CONFLICT`, `ConditionExpression`, `TransactWriteItems`, a lock/fence path |
| **T2** | a new or changed **route, request param, response field, status code, header, env var, or CLI flag** — i.e. anything a consumer or the OpenAPI document can see |
| **T1** | any change not matching T2/T3 and not confined to docs, comments and logs — this is the catch-all, and it INCLUDES `infra/**`, `Dockerfile`, `docker-compose.yml`, CI workflows, `CLAUDE.md` and `.claude/agents/**` |
| **T0** | nothing outside docs, comments, and logs — **prose you wrote**, not output you captured |

`CLAUDE.md`, `.claude/agents/**`, `.env.example`, `.gitignore`, `.gitattributes`, `*.tfvars*` and
`scripts/*guard*` / `scripts/*preflight*` are **T1 minimum** regardless of how docs-like they look.
The first two define the gates themselves, so a change there can delete a security check; the rest
are where a credential or an exclusion rule actually lands — `.env.example` documents the knobs and
is named in `backlog-triage.md` as a place a credential must never reach, and the redaction guard
covers only four known identifiers, so a password in one of them would otherwise merge with no
security reader at all.

For the same reason, **pasting CAPTURED OUTPUT into any file is T1**, whatever the file: a
traceback, a command transcript, a response body, a DSN, an env dump. `AGENT_LOG.md` and
`DECISIONS.md` edits are the most frequent diff shape in this repo and stay T0 when you are writing
prose about what you did — but `ea07734c` prints a DSN *including the password* in an uncaught
traceback, and protocol step 9 requires you to log your evidence, so the one route by which a real
credential reaches a tracked file is a log entry quoting output. The guard cannot catch it (it
knows four identifiers, no password or DSN shape). Until it can, the tier does. That is not
hypothetical — the commit that introduced this file was labelled T0 while it rewrote the
secrets-guard rule in `CLAUDE.md`, and reviewer caught it precisely because security had not run.

**Escalators — any one of these forces T3 regardless of path**, because each has produced a defect
here that the path-based floor did not predict:
- **2+ surprises** (see below).
- You changed a file the brief did not name.
- You changed a test to make it pass.
- A gate already returned CHANGES-REQUESTED on this branch **and the change is code** (T1+ with an
  executing file in the diff). A CHANGES-REQUESTED on a docs-or-prompts-only branch does not
  escalate — otherwise this file's own review round would have demanded data-reviewer and
  reliability-reviewer on a diff containing no code, which is the waste the tiers exist to remove.

### Surprises — the part only the implementer knows

A **surprise** is one line recording where reality differed from the brief: an API that did not
exist, a signature that differed, a behaviour the task assumed and the code does not have, an
approach abandoned after it failed. Cite `file:line`.

Report zero surprises as `surprises: 0`. This is the measurement the tier system exists for — path
counting is available to anyone, but only the agent that just wrote the code knows the brief was
wrong, and a brief that was wrong once is the strongest available predictor that the change is not
what anyone thinks it is.

## 3. The gate set

| Tier | Gates |
|---|---|
| **T0** | reviewer |
| **T1** | reviewer + security |
| **T2** | + test-engineer + documentation |
| **T3** | + data-reviewer + reliability-reviewer |

**reviewer and security run on every code change (T1 and up) and are never tier-skippable.**
Tiering decides how much *more* runs, never whether a change is reviewed at all.

Independent of tier, **by path**: `ui/**` → ui-reviewer · `infra/**` → aws-infra (mutate) and
deploy-coordinator (deploy) · a documented latency hot path → performance-reviewer.

Spawn the whole set concurrently in one message — they do not depend on each other.

## 4. Gates: check the profile first

Your first act is to recompute the floor from the diff. **A wrong tier is itself a finding, and it
outranks whatever else you found** — an under-tiered change means the gates that would have caught
the real defect were never spawned. Report it as `TIER: understated — floor is T3 (touches
app/storage/dynamo.py), declared T1` and name the gates that should have run.

If no CHANGE PROFILE was supplied at all, treat the change as **T3** and say so.

## 5. Re-profile after fixes

A fix in response to a gate finding is a new diff. Recompute the floor; if it rose, spawn the gates
the new tier requires. A change that started as T1 and grew a storage write during review is a T3,
and the fact that it was briefed as T1 is not a defence.

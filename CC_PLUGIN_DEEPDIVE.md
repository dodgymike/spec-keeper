# CC_PLUGIN_DEEPDIVE — a Claude Code plugin for Spec Server interactions and per-task agent metrics

Status: **DESIGN ONLY. Nothing is implemented.** Written 2026-11-21 by `deep-diver`, from `main@6ff4a9f`.
`file:line` references are against that commit. **(H)** marks a hypothesis that has not been verified in code or
by observation. Every number quoted as evidence was measured as described next to it. Where I sampled, the sample
size is stated.

> **Before implementation starts, a human must confirm the decisions in §8 (H-P1 … H-P11).** Tasks that depend on
> an undecided decision are filed `blocked` with a `status_note` naming it. Tasks that wait only on other tasks are
> also filed `blocked`, with a `waits-dep:` note, because `claim-next` ignores relations (the convention TELEM-2
> already uses). Tasks that can start now are filed `todo`.

---

## 1. The request

The request, verbatim:

> Start another epic to create a claude code plugin that handles spec keeper interactions. Agents should send
> metrics to spec keeper for every task started and completed, or blocked. I want to know how long the task took,
> how many tokens it consumed to create it (with full breakdown), which model it used, the prompt, any errors or
> issues. I also want to know how many times the human had to correct or change what was done through prompting.

Constraints from the orchestrator:
- reuse or extend the TELEM ingestion contract (`BOARDS_DEEPDIVE.md` §9), and do not invent a second one;
- build on the agent-bus Claude Code plugin, and do not duplicate it.

**Short answer.**
- The plugin is a thin Python CLI with hooks. It reads token usage from the session transcript that Claude Code
  already writes, so agents do not have to report it themselves.
- It binds a session (or subagent) to a task when the agent claims that task through the plugin's own CLI.
- It posts **one cumulative, idempotent run summary per (agent context, task)** to the TELEM `agent_run` endpoint,
  extended with a token breakdown, human-prompt counts and error counts. This document proposes that extension as
  **agent-run contract v1**.
- Prompt bodies are not stored by default; only a hash and a length are. Storing bodies is a per-project opt-in.
- Opted-in bodies travel as gzip + base64url, a format no WAF shell-injection signature can match. So the blocked
  WAF fix `5582e608` is not a prerequisite.

---

## 2. Current state (evidence)

### 2.1 How agents report "model and tokens" today: manual `kind=model` notes, which mostly carry no numbers

Every agent definition asks for a note of the form
`kind=model — model=<exact-id>; tokens_in=<N>; tokens_out=<N>; tokens_total=<N>`. Examples:
`.claude/agents/deploy-coordinator.md:95`, `.claude/agents/deep-diver.md:69`,
`.claude/agents/architecture-reviewer.md:47`. `deploy-coordinator.md:104-106` adds: "If you cannot read your own
token meter, post `model` only; the orchestrator fills tokens from the Task-tool run usage."

**Measured.** I read the project notes feed, `GET /api/v1/projects/spec-server/notes?limit=1000&offset=…`, against
the deployed server on 2026-11-21. It returned 996 rows in one page. Only the body was inspected, and I did not
check `X-Has-More`, so treat this as a sample of at most 996 notes, not proof of completeness. Results:

| Measure | Value |
|---|---|
| `kind=model` notes | 165 |
| …with a numeric `tokens_in` | **8 (4.8 %)** |
| …of those 8, all zeros | 3 (`ui-reviewer`, HA-4, UI-9, 2026-07-22) |
| …of those 8, a round estimate | at least 1 (`reliability-reviewer`, LOCK-7: `tokens_in=181000; tokens_out=25000`) |
| …with no parseable `model=` | 15 |
| Model strings seen | `claude-opus-5-5` 59, `claude-opus-4-8` 54, `claude-opus-5` 22, `claude-sonnet-5` 14, `claude-opus-4-8-1m` 1 |
| Top authors | `deploy-coordinator` 76, `aws-infra` 38, `feature-runner` 17 |

The 2026-11-21 BILLING-3/5/6/7 notes from `deploy-coordinator` read `kind=model; model=claude-opus-5-5` and carry no
token fields at all. The orchestrator back-fill promised in `deploy-coordinator.md:104` did not happen in this
sample, and §2.3 shows why it cannot: an async subagent's tool result carries no usage.

**Conclusion (confirmed).** Self-reporting gives no usable token data. Agents cannot read their own meter. The free
text is unverified: `author` is not authenticated, and `claude-opus-5` versus `claude-opus-5-5` cannot be
reconciled. The text also cannot back billing (`BOARDS_DEEPDIVE.md` §9, "Neither can back billing").

### 2.2 What TELEM already specifies

- `BOARDS_DEEPDIVE.md` §9 is a **requirements list, not a contract**. It covers:
  - a producer `run_id`;
  - the task `public_id`;
  - agent identity from the verified `sub`;
  - cumulative SET semantics with a monotonic `seq`;
  - server clamps;
  - a terminal post that freezes the run;
  - a reaper;
  - server-priced tokens;
  - no per-heartbeat items;
  - writes only by agents;
  - a ~1 KB summary with no TTL;
  - batches of at most 25.

  Open questions O-T1 … O-T5 remain.
- Backlog, read 2026-11-21 (911 tasks, paged at `limit=1000`):
  - **TELEM-1** `b8024dfd` (blocked, P2): "Telemetry contract agreed with the telemetry agent";
  - **TELEM-2** `98603ad7` (blocked, P2): "Agent run ingestion: storage and endpoint";
  - **TELEM-3** `22b3d6ce` (blocked, P3): "Model price table and run reaper".

  All three are blocked on "the telemetry contract negotiated by the orchestrator".
- Per the orchestrator's relay of 2026-11-21, the agent-bus session "deferred its own push telemetry on 2026-10-10".
  So the counterparty TELEM-1 was waiting for is not building a producer. **This epic's plugin becomes the first
  producer, and its contract (§5) is the proposed answer to TELEM-1.**

Related code that already exists:
- `ChainRun`/`ChainStep` (`app/models.py:1377-1430`): steps have no timestamps or tokens. §9 says to reference them,
  not overload them.
- The `x-money` marker:
  - defined at `app/schemas.py:261-320`;
  - `BillingGatedSchema` strips money keys unless `helpers.response_may_carry_money()` (`app/helpers.py:836`) allows
    them, which needs billing on the URL's project, from human callers only, with no global-admin bypass;
  - `EventOut.payload`, change snapshots and exports are NOT covered (`app/schemas.py:276-280`), so **money must
    never go into the event stream or notes**.
- `rate_kind="agent"` already exists in storage (`app/storage/rates.py:47`). The reports `include` takes only
  `tracked` and `status` (`app/blueprints/reports.py:9`). H8, decided 2026-11-15 (`DECISIONS.md:2886`): agent time
  goes in its own column with its own rate (default 0), and model-cost passthrough is off.
- Human and client markers: `caller_is_human()` (`app/helpers.py:422`, group `spec-humans`) and `caller_is_client()`
  (`app/helpers.py:471`, group `spec-clients`). There is no agent group; "agent" today means "a writer that is
  neither human nor client".
- Idempotency (`app/idempotency.py`): there is one stored response per `(project, endpoint, Idempotency-Key)`, and
  keys are capped at 255 bytes. Telemetry should NOT rely on it: a cumulative SET with `seq` is idempotent by
  construction and needs no response cache.
- Request limits: `MAX_CONTENT_LENGTH` is 4 MiB (`app/config.py:86`) and `MAX_TEXT_LEN` is 16384
  (`app/schemas.py:88`).

### 2.3 What Claude Code actually records (observed on this machine)

**Versions.** The installed CLI is `2.1.329`. The transcripts I inspected were written by `2.1.319`–`2.1.325`. The
agent-bus spike observed `2.1.316` (agent-bus `DECISIONS.md`, "2026-11-02 — PLUGIN-9 spike"). The transcript format
is **undocumented and versioned by Claude Code, not by us**, so the parser must tolerate unknown keys and record
`cc_version` on every run.

**Method.** I read one main transcript (`~/.claude/projects/<cwd-slug>/<session-id>.jsonl`) and one of its 816
subagent transcripts. I printed **keys, types and counts only**, never content. The sample is one session plus one
subagent; the version spread comes from a scan of at most 200 subagent files plus all top-level files.

| Fact | Evidence |
|---|---|
| Per-message usage is on `type=assistant` rows: `message.usage` has `input_tokens`, `output_tokens`, `cache_creation_input_tokens`, `cache_read_input_tokens`, `cache_creation.{ephemeral_5m_input_tokens, ephemeral_1h_input_tokens}`, `output_tokens_details.thinking_tokens`, `server_tool_use.{web_search_requests, web_fetch_requests}`, `service_tier`, `speed`, `inference_geo`, `iterations`; `message.model` is the exact model id | key dump of both files |
| **One API message is split across several JSONL rows, and each row repeats the same `usage`** | main transcript: 355 assistant rows, **218 unique `message.id`**, 137 repeats; subagent: 198 rows, 114 unique. **A naive sum over-counts by about 63 % (main) and 74 % (subagent).** Dedupe by `message.id`. |
| Subagent transcripts live at `<session-id>/subagents/agent-<agentId>.jsonl` with `agent-<agentId>.meta.json` (`agentType`, `toolUseId`, `spawnDepth`, `finished`, …) | directory listing. The relayed agent-bus note said `tasks/`, which is **not** what this machine shows. |
| **Subagent usage is NOT in the parent transcript.** The parent's `Agent` tool result (`toolUseResult`) has `isAsync, status, agentId, description, resolvedModel, prompt, outputFile, …` and **no token counts** | shape dump |
| Rollup key: parent `toolUseResult.agentId` = the subagent file name = `meta.agentId`; `meta.toolUseId` = the parent's `tool_use` id | shape dump |
| **Human prompts are distinguishable**: user rows carry `origin.kind` ∈ {`human`, `task-notification`, `peer`}, plus `isMeta`, `promptId`, `permissionMode` | main transcript: 18 `origin.kind=human` (not meta), 100 `task-notification`, 15 `peer`, 59 meta rows |
| Tool errors: `tool_result` blocks with `is_error: true` | 7 in main, 2 in subagent |
| A `type=cost-state` row carries `totalCostUSD`, `totalAPIDuration`, `totalToolDuration`, `totalDuration`, `startTime`, lines added and removed, and `modelUsage{<model>: {inputTokens, outputTokens, cacheRead…, cacheCreationEphemeral5m/1h…, thinkingTokens, webSearchRequests, costUSD}}` | 8 rows in main |
| **`cost-state.modelUsage` includes a model that never appears on an assistant row** (`claude-haiku-5-5`). This is internal usage (H: titles, the permission classifier) that the transcript rows do not show | shape dump |

**Hook payloads** (agent-bus fixtures in `tests/plugin/fixtures/`, read-only):
- every hook gets `session_id`, `transcript_path`, `cwd` and `hook_event_name`;
- every hook except `SessionStart` also gets `permission_mode`;
- `Stop` adds `stop_hook_active` and `last_assistant_message`;
- **`UserPromptSubmit` carries `prompt` in `default`, `bypassPermissions` and `dontAsk` alike**
  (`stdin-UserPromptSubmit-bypassPermissions.json`, `-dontAsk.json`).

The orchestrator's relay said that bypass, dontAsk and auto modes "expose only counts and ids, not prompt bodies".
That rule is **agent-bus's own delivery policy for bus-message bodies** (agent-bus `AGENT_PROTOCOL.md` ~line 3059,
PLUGIN-74). It is not a Claude Code limitation. Either way this design reads prompts from the transcript, not from
the hook.

**From the agent-bus PLUGIN-9 spike (observed on 2.1.316):**
- `SessionStart` does **not** fire for subagents; `SubagentStart` does, with no `CLAUDE_ENV_FILE`;
- values written to `CLAUDE_ENV_FILE` at `SessionStart` **are** visible in subagent Bash;
- `CLAUDE_PROJECT_DIR` is the worktree path under `--worktree`;
- monitors do not run under `-p`.

**From my own knowledge of Claude Code (H, to be confirmed by CCPLUGIN spike task 2):**
- hooks fired inside a subagent carry `agent_id` and `agent_type`;
- `SubagentStop` carries `agent_transcript_path`;
- `PostToolUse` carries `tool_use_id`, `tool_input` and `tool_response`;
- a `SessionEnd` event exists, with a `reason`.

The design does not depend on the first two. §4.3 gives a fallback that attributes a tool call to a context by
finding its `tool_use_id` in that context's transcript.

### 2.4 The agent-bus plugin (read-only; what exists)

Repository `/mnt/sdb4/mike/mike/source/agent-bus`, HEAD `0bc750d`. Read for this design:
- `.claude-plugin/marketplace.json`;
- `plugins/agent-bus/.claude-plugin/plugin.json` (v0.1.0);
- `hooks/hooks.json`, `hooks/env.sh` and `hooks/store-guard.sh`;
- `bin/agent-busctl` (a `sh` shim that execs `libexec/agent-busctl-<os>-<arch>`);
- `monitors/monitors.json`;
- `skills/*/SKILL.md`;
- `tests/plugin/*_test.go`;
- `scripts/spec-cloud.sh` (the agent-bus project's own authenticated `curl` shim for this Spec Server).

The orchestrator relayed that it has **no telemetry, no token capture and no Spec Server integration**, and the code
confirms this: the hooks only deliver bus messages and guard the credential store.

---

## 3. What this design reuses from agent-bus (exactly)

| Reused | From | How |
|---|---|---|
| Marketplace layout | `.claude-plugin/marketplace.json` → `./plugins/<name>` + `.claude-plugin/plugin.json` | Same layout in THIS repo: `plugins/spec-keeper/` (H-P8). |
| Thin hooks over one testable CLI | all of `hooks.json` calls `agent-busctl … --hook-context` | Every hook is `speckeeper hook <event>`; all logic is in the CLI and is unit-tested offline. |
| `SessionStart` → `CLAUDE_ENV_FILE` export, idempotent append, silent when unset | `hooks/env.sh` | Same technique, exporting `SPECKEEPER_SESSION_ID` and the project config path. |
| Best-effort PreToolUse credential guard | `hooks/store-guard.sh` (documented as NOT a security boundary) | Same approach and the same disclaimer, guarding the token cache and credentials file. A Python port, not the awk. |
| "Always exit 0, never write stdout, never read a TTY, stay inside the timeout" | `AGENT_PROTOCOL.md` ~3032; hook lessons relayed 2026-11-21 | Hard rules H-1 … H-6 in §4.5. |
| A 5 s hook timeout with a shorter network deadline, and spool-then-send | relayed lesson | 2 s network deadline; local spool; detached sender. |
| Static version means `claude plugin update` may not pick up a rebuild | relayed lesson | Bump `plugin.json` `version` on every release (CCPLUGIN-5 acceptance). |
| Hook fixture harness (stdin JSON fixtures per event) | `tests/plugin/fixtures/stdin-*.json`, `harness_test.go` | Same idea in pytest. Fixtures are synthetic; **no real transcript is ever committed**. |
| Recommendation to **count** human prompts rather than classify them, and to default to hash + length for prompts | agent-bus reply, 2026-11-21 | H-P2 and H-P1 recommendations. |
| Idempotency key shape `(session_id, task_id, event, transcript message uuid or hook invocation)` | agent-bus reply | Refined into a deterministic `run_id` + `seq` (§5.2). |

**Not reused, and why:**
- **the Go binary and per-arch `libexec` build:** this repo is Python, the token logic already exists in Python
  (`scripts/agent_token.py`), and agent-bus's hosting decision for the binaries (their D6) is still open (H-P7);
- **monitors:** this plugin never needs to wake a session;
- **`UserPromptSubmit` context injection:** this plugin writes nothing to the model.

---

## 4. The plugin

### 4.1 What it ships

```
.claude-plugin/marketplace.json          # this repo is the marketplace (H-P8)
plugins/spec-keeper/
  .claude-plugin/plugin.json             # name "spec-keeper", semver, bumped every release
  bin/speckeeper                         # sh shim: python3 -I <root>/lib/speckeeper/__main__.py "$@"
  lib/speckeeper/                        # stdlib-only package (H-P7)
    api.py        # Spec Server client: claim/renew/complete/release/status/notes/reservations/locks
    auth.py       # Cognito USER_PASSWORD_AUTH over HTTPS (no boto3 needed), 0600 token cache
    transcript.py # incremental JSONL parser: usage, prompts, errors, active time
    redact.py     # redaction + hashing + gzip/base64url
    binding.py    # (session, agent context) -> task bindings, file-locked
    spool.py      # durable local outbox, coalesced by run_id, batched sender
    hooks.py      # one entry per hook event; never prints to stdout
  hooks/hooks.json
  skills/spec-keeper/SKILL.md            # how to claim/complete/release through the CLI; never curl
  skills/bind/SKILL.md                   # /spec-keeper:bind <task> (explicit binding fallback)
  (phase 2) .mcp.json -> `speckeeper mcp` (H-P10)
```

**Configuration.**
- A project opts in with a tracked file `.claude/speckeeper.json` containing `{"project": "spec-server",
  "api": "https://api.spec.elasticninja.com", "agent_username_env": "AGENT_USERNAME"}`. It holds **no ids and no
  secrets**.
- With no config file, every hook exits 0 silently. This matters because a user-scope install runs in every
  project.
- Credentials resolve in the same order as `scripts/agent_token.py:64-118`:
  1. the Secrets Manager secret named by `AGENT_CREDENTIALS_SECRET_ARN`, used only if `boto3` is importable;
  2. otherwise a `0600` credentials file outside the repo (the `spec-cloud.sh` pattern);
  3. otherwise env.

  The Cognito `InitiateAuth` call is an unsigned JSON POST, so it needs no AWS credentials and no boto3.

### 4.2 CLI verbs (wrapping the API)

`speckeeper claim-next [--epic E] [--priority-max P1]` · `renew <task>` · `complete <task> --commit SHA --tests
"…" --proof "…"` · `release <task> [--to todo]` · `block <task> --note "…"` · `note <task> --kind report --body-file F` ·
`reserve <namespace>` · `lock acquire|renew|release <resource>` · `gate <task> <step> approved|changes-requested` ·
`bind <task>` · `whoami`.

- **It always sends `agent`.** `AGENTS_API.md` → "Complete a task" explains why: the verified identity is a
  namespaced alias, never the slug.
- It builds JSON in-process. Free text comes from `--body-file` or stdin, never from shell-quoted arguments, so
  quoting bugs do not arise. WAF exposure is no different from today's notes; §6.4 covers it.
- Every task-scoped verb prints one machine line on stdout, `speckeeper-event: <nonce>`, for the binder (§4.3). It
  carries no task id and no path.

### 4.3 Linking a session or subagent to a task

**The rule: the CLI is the actor, the hook is the binder.**
- The CLI knows the API response (the task `public_id`, the event, the lease) but not which agent context ran it,
  because a subagent's Bash inherits the parent's env (PLUGIN-9 spike).
- The `PostToolUse` hook knows the context (`session_id`, plus `agent_id` (H) or the `tool_use_id`) but should not
  parse API responses.

The sequence:
1. The CLI writes an intent record to `${CLAUDE_PLUGIN_DATA}/pending/<nonce>.json`:
   `{event: started|blocked|unblocked|completed|released|note, task_public_id, project, at, lease_expires_at}`.
   It then prints the nonce line.
2. A `PostToolUse` hook (matcher `Bash`, and later `mcp__spec-keeper__.*`) finds the nonce in `tool_response`,
   claims the pending record, and resolves the **agent context**, in this order:
   1. the hook payload's `agent_id`, if present (H);
   2. otherwise, the context whose transcript contains the payload's `tool_use_id`: the main transcript, or
      `<session>/subagents/agent-*.jsonl`. This is deterministic, and is the fallback if 2.1.x does not send
      `agent_id`;
   3. otherwise, `main`.
3. It writes the binding `(session_id, context_id) → task` with `bound_at`, under a file lock.
   - `completed` and `released` end the binding.
   - `blocked` records an event and keeps the binding.
4. Explicit fallback for flows that never run the CLI: `/spec-keeper:bind <task>` (a skill), or
   `SPECKEEPER_TASK=<public_id>` in the environment of a headless `claude -p` run. Explicit bindings are marked
   `binding_source=explicit` and are less trusted in reports.

**One run per (agent context, task binding).**
`run_id = uuid5(NS_SPECKEEPER, "<session_id>|<context_id>|<task_public_id>|<nth binding of this task in this context>")`.
- It is deterministic, so a re-fired hook or a crashed and restarted sender reproduces the same id.
- It answers **O-T2**: a claim worked across several sessions produces several runs linked by `task_id`, and the
  task total is their sum.

**Subagents.** A subagent that binds its own task gets its own run for that task. A subagent that binds nothing,
spawned while its parent context is bound to task T, gets a **child run**: `task_id = T` and
`parent_run_id = <parent's run>`.
- Every assistant message is in exactly one transcript, and is attributed to at most one run. A task's total is
  `SUM(runs WHERE task_id = T)`, and nothing is counted twice.
- **The producer never adds child usage into the parent.** The server rolls up.

**Parallel tasks in one context.** While a context is bound to more than one task, its usage cannot be split
honestly. It goes to an **unattributed session run** (`task_id = null`), which is never billable, and its counts are
reported as "unattributed". The orchestrator pattern (main thread unbound, one feature-runner per task) never hits
this case. A single agent that claims two tasks at once does, and the report says so rather than guessing.

### 4.4 Hooks

| Event | Does | Network |
|---|---|---|
| `SessionStart` | Exports `SPECKEEPER_SESSION_ID` into `CLAUDE_ENV_FILE` (idempotent, as agent-bus `env.sh`), flushes the spool. | sender detached |
| `PostToolUse` (`Bash`, later MCP) | Binder (§4.3). On a task event it also builds that run's summary and spools it (task events are the "started/completed/blocked" posts the user asked for). | sender detached |
| `Stop`, `SubagentStop` | Incrementally parses the context's transcript from its saved byte offset; updates every open run in that context; spools a summary at most once per run per 60 s (§9 item 9), always on a terminal event. | sender detached |
| `SessionEnd` (H) | Final parse and flush; runs still open become `aborted` (task may still be leased; the server's reaper and the lease decide the task, not us). | bounded 2 s, then spool |
| `PreToolUse` (`Bash`, `Read`, `Edit`, `Write`, `Grep`) | Best-effort deny of model access to the token cache / credentials file (agent-bus store-guard approach and disclaimer). | none |

No `UserPromptSubmit` hook: the transcript already records prompts with `origin.kind`, and a hook there would be an
unnecessary place to accidentally inject context.

### 4.5 Hook hard rules (each is a CCPLUGIN-9 acceptance test)

- **H-1.** Exit 0 on every path: no config, no credentials, a 5xx, a timeout, or a parse error. Report through the
  local log `${CLAUDE_PLUGIN_DATA}/log` (no paths and no bodies), never through the exit code.
- **H-2.** Write nothing to stdout. Hook stdout becomes model context, and a `Stop` hook that writes output can
  cause wake loops (agent-bus lesson).
- **H-3.** Never read a TTY and never prompt.
- **H-4.** Run within a 5 s hook timeout. A network call gets its own 2 s deadline, and anything slower stays in the
  spool for a detached sender.
- **H-5.** Spool writes are atomic (temp file then rename). Parallel subagents fire hooks concurrently, so the
  binding store and the per-transcript offset files are protected by `flock`.
- **H-6.** Never send file paths, `cwd`, commands, tool inputs or tool outputs. Errors are sent as counts and codes
  only.

### 4.6 Distribution

- The plugin ships from **this repo**: `claude plugin marketplace add <repo>` followed by
  `claude plugin install spec-keeper@spec-server`.
- The repo is public. That is fine because the plugin holds no ids or secrets, and the project config is the only
  per-project file (H-P8).
- Users who already run the agent-bus plugin are unaffected. The two plugins share no files and no hook state.

---

## 5. One contract: agent-run v1 (proposed answer to TELEM-1)

**Overlap with TELEM (`BOARDS_DEEPDIVE.md` §9).**
- **The same contract.** These are all kept exactly:
  - run identity;
  - task linkage by full `public_id`;
  - identity from the verified `sub`;
  - SET-not-ADD with a monotonic `seq`;
  - server clamps;
  - the terminal freeze plus a reaper;
  - server pricing;
  - no per-heartbeat items;
  - writes only by agents;
  - batches of at most 25;
  - a summary with no TTL.
- **This epic EXTENDS it** with:
  - a per-model token breakdown;
  - task events;
  - `parent_run_id`;
  - human-prompt counters;
  - error counters;
  - a prompt hash;
  - an optional prompt blob.
- **Nothing in §9 is contradicted.**
- **TELEM-2 implements the endpoint. This epic does not build a second one.**

### 5.1 Write

`POST /api/v1/projects/{slug}/agent-runs` (one run) and `POST /api/v1/projects/{slug}/agent-runs/batch`
(`{"runs":[…]}`, at most 25, at most 256 KiB, per-run outcomes).

```json
{
  "contract": "agent-run/1",
  "run_id": "uuid (deterministic, §4.3)",
  "seq": 2049,
  "task_id": "<full task public_id> | null",
  "parent_run_id": "uuid | null",
  "chain_run_id": null, "chain_step": null,
  "agent_label": "feature-runner",
  "binding_source": "cli | explicit",
  "producer": {"name": "spec-keeper-cc-plugin", "version": "0.1.0", "cc_version": "2.1.329"},
  "session_ref": "sha256(session_id) hex",
  "status": "running | completed | released | blocked | aborted",
  "events": [{"event": "started", "at": "…Z", "event_id": "<nonce>"}, {"event": "blocked", "at": "…Z", "event_id": "…"}],
  "started_at": "…Z", "ended_at": null, "last_activity_at": "…Z",
  "wall_seconds": 1834, "active_seconds": 1210, "human_wait_seconds": 420,
  "usage": {
    "claude-opus-5-5": {"input": 1200, "output": 48000, "thinking": 21000,
                        "cache_write_5m": 9000, "cache_write_1h": 310000, "cache_read": 4100000,
                        "web_search_requests": 0, "web_fetch_requests": 0, "api_calls": 114,
                        "tiers": {"standard": 114}, "speeds": {"normal": 114}}
  },
  "human": {"prompt_ids": ["<promptId uuid>", "…"], "prompt_count": 2, "interrupts": 0, "tool_denials": 1},
  "errors": {"tool_errors": {"Bash": 2, "Edit": 1}, "api_errors": 0, "refusals": 0,
             "test_failures": 1, "gate_rounds": {"reviewer": {"changes_requested": 1, "approved": 1}}},
  "prompt": {"sha256": "hex", "length": 5321, "redactions": 2},
  "producer_cost": {"usd_micros": 1834000, "source": "cc-cost-state"}
}
```

Field notes:
- **`seq`** = `2 × (bytes of this context's transcript consumed) + (1 if terminal)`.
  - It is deterministic, so a re-fired hook sends an identical `(run_id, seq, body)`.
  - It is monotonic, because the transcript is append-only.
  - The server keeps the highest `seq`, and an equal `seq` is a no-op 200.
- **`usage`** counts this context's assistant messages, deduped by `message.id`, with
  `bound_at ≤ timestamp ≤ unbound_at`.
  - `thinking` is a subset of `output`, not an addition to it.
  - `tiers` and `speeds` exist because price can depend on them (§7.2).
  - Unknown future usage keys are dropped by the producer and logged locally.
- **`human.prompt_ids`** are the transcript `promptId` values of human prompts, at most 200 per run. They are ids,
  never text. They let rollups count **distinct** prompts across parallel runs (§6.2).
- **`errors.gate_rounds`** come from the explicit `speckeeper gate` verb (§4.2), which feature-runner calls after
  each gate returns.
  - The heuristic fallback scans the final assistant text of a subagent whose `meta.agentType` is a gate role for
    the literal verdict token. Its counts are tagged `"source": "heuristic"`.
  - `test_failures` counts a `Bash` tool result with `is_error` whose command starts with a known test runner
    (`pytest`, `npm test`, `go test`). The command itself is never sent.
- **`prompt.body_gz_b64`** is sent only when the project opted in (H-P1). It is gzip then base64url (§6.4), and the
  server stores it in a separate blob item.
- **`producer_cost`** is informational only. It comes from the undocumented `cost-state` row, and it never drives
  billing (H-P4, O-T3).

**Server behaviour (both backends, identical):**
- **Upsert by `run_id`.**
  - *Postgres:* `INSERT … ON CONFLICT (run_id) DO UPDATE … WHERE agent_runs.seq < EXCLUDED.seq AND
    agent_runs.status = 'running' RETURNING`. Zero rows returned means either a stale or equal `seq`, so return 200
    `applied:false`, or a frozen run, so return 409 `run_frozen`. Re-read to tell the two apart.
  - *DynamoDB:* `PutItem`, `SK=RUN#<run_id>`, `ConditionExpression attribute_not_exists(PK) OR (#seq < :seq AND
    #status = :running)`. On `ConditionalCheckFailed`, do the same re-read. This is the lock-upsert pattern of the
    resource lease, not read-then-write.
- **Ownership.** A run's `agent_sub` is fixed at first write, from the verified token. A later post from a different
  `sub` is **404** (oracle-safe), so a principal can never overwrite another's run.
- **Clamps** (§9 item 5):
  - `ended_at ≤ receive time + 120 s`;
  - `active_seconds ≤ wall_seconds ≤ RUN_MAX_HOURS × 3600`;
  - every token count ≥ 0;
  - at most 16 models.
- **Who may write:** callers with project `write` who are neither human nor client (§9 item 10). The first
  write records whether the task existed. An unknown `task_id` is stored as `task_missing=true` and is never
  billable. It is not an error, so the producer's spool drains.
- **Events.** A run's `events` never change task status (§9 item 8). The task API is the only source of status, and
  the plugin's CLI already called it.
- **Size.** The summary is about 2–3 KB with one model. It is never inlined into task list rows, which protects the
  6 MB response cap.

### 5.2 Answers to the open questions

| Question | Answer |
|---|---|
| O-T1 (is `active_seconds` measurable?) | **Yes, derivable.** Active time = wall time minus human-wait (from the last assistant row of a turn to the next `origin.kind=human` prompt) minus idle gaps of more than 5 min between consecutive rows. This is deterministic from the transcript. |
| O-T2 (one run per claim, or many sessions?) | One run per (agent context, task binding). Many runs per claim are possible and are summed by `task_id`. |
| O-T3 (server-priced or producer-reported cost?) | Server-priced is authoritative. Producer cost is stored for reconciliation only. |
| O-T4 (producer read-back?) | Yes, minimal: `GET …/agent-runs/{run_id}/ack` returns `{seq, status}` only, with no tokens and no money (agents never see money, ACCESS-11). |
| O-T5 (link to chain runs from day one?) | Optional fields from day one, filled when feature-runner passes `--chain-step`. |

---

## 6. Metrics definitions

### 6.1 Per task event

- **Started:** the first binding, which comes from the claim.
- **Blocked:** `speckeeper block`. It is an event, and the run continues.
- **Completed / released:** terminal events. The run freezes.
- **Aborted:** the session ended while the run was still open.

The run summary is posted on every one of these events, and periodically in between.

### 6.2 Human corrections

This is a definition, so it is H-P2. The recommended version is the counting rule below.

**A human correction is a transcript `user` row with `origin.kind == "human"` and `isMeta != true`, in the main
transcript of the session, with a timestamp strictly after the run's `bound_at` and at or before its end.**

- The initiating prompt is excluded automatically, because it comes before the claim that creates the binding.
- `task-notification` and `peer` rows are excluded because they are not human (§2.3).
- Slash commands typed by the human count, because they are human-origin.
- An interrupt (Esc) and a denied tool permission are counted **separately**, as `interrupts` and `tool_denials`,
  not as corrections.
- Subagents never receive human prompts directly. A human prompt counts toward **every run open in that session at
  that moment**, including subagent runs.
  - Each such run stores the `promptId`.
  - A run open alongside others is flagged `shared_prompts=true`.
  - Epic, project, agent and model rollups count **distinct** `promptId`s, so three parallel feature-runners do not
    turn one correction into three.
  - The per-task figure is "prompts during this task", and the UI labels it that way. It is not "prompts about this
    task".
- Optional precision (H-P2 option b): `/spec-keeper:correction [task]` marks the next or last human prompt
  explicitly as a correction of a named task. When marked prompts exist, they are reported alongside the count.
  They never replace it.

**Recommendation: count, do not classify.** An LLM classifier costs tokens on every prompt, and it would need to
read prompt text, which collides with H-P1. Its error rate would also be unmeasured.

### 6.3 Errors and issues

Errors are reported as counts and codes only:
- tool errors by tool name;
- API errors: assistant rows flagged as API errors, plus `system` error rows (H, the exact flag is confirmed by the
  spike);
- refusals (`stop_reason == "refusal"`);
- test failures (§5.1);
- gate rounds (§5.1);
- plugin-side failures (`hook_errors`, `spool_dropped`).

No error **message** text is sent in v1. Messages can carry paths, commands and secrets. Opt-in text could come later
under the same blob and redaction regime as prompts.

### 6.4 The prompt

**Which prompt.**
- For a subagent run, the prompt is the `Agent` call's prompt (`toolUseResult.prompt`, and the first user row of the
  subagent transcript).
- For a main-context run, it is the last human prompt before `bound_at`.

**Default (H-P1 a):** send `sha256`, `length` and the redaction count, but no text. Identical prompts still line
up by hash.

**Opt-in (H-P1 b):** the text is redacted on the client and then on the server, capped at 16 KiB **after**
redaction, gzipped, and sent base64url in `prompt.body_gz_b64`.
- The server decompresses with a hard 64 KiB output cap, to defeat zip bombs.
- It runs its own redaction pass with the same rule set, versioned and shared (CCPLUGIN-4).
- It stores the text as a separate blob item with a **90-day TTL**, outside the run summary and outside
  `TASK#` (§9 item 11).

**Redaction rules**, which generalise `scripts/redaction_guard.sh`:
1. A **denylist of literal values** read at runtime from the gitignored `.env`:
   - `AWS_ACCOUNT_ID`, `COGNITO_USER_POOL_ID` (and its bare suffix, as the guard does), and the Cognito client ids;
   - any extra `SPECKEEPER_REDACT_*` values.

   If the file is absent, the plugin **fails closed**: no body is sent, only the hash. This mirrors the guard's
   exit 2.
2. **Patterns:**
   - AWS access key ids;
   - 12-digit numbers adjacent to `arn:`/`account`;
   - JWTs (three base64url segments starting `eyJ`);
   - PEM blocks;
   - `Bearer …`;
   - `password=`/`secret=`/`token=` assignments;
   - URLs with userinfo;
   - email addresses (on by default, because the lookhere tenancy holds client PII).
3. Each match is replaced with `[REDACTED:<rule>]`, and the count is reported. The rules are named in output, but
   matched values never are, as in the guard.

**The WAF (`5582e608`).** Today's 403s fire on shell-shaped plain text in a JSON body, for example the
punctuation-then-interpreter sequence described in that task.
- base64url uses only `A–Z a–z 0–9 - _`. It cannot contain the quotes, parentheses, semicolons or spaces those
  signatures need. So an encoded field is structurally immune, and a JSON `\u` escape is **not** (Cloudflare may
  decode it).
- **Every other field in the contract is enums, numbers, uuids, hex, or the agent label** (validated as a slug). So
  the summary itself never carries shell-shaped text.
- **The WAF fix is therefore not a prerequisite** (H-P6). It is still needed for `proof_cmd`/`test_summary` and for
  the CLI's `complete --proof`, which this plugin will make more common. CCPLUGIN-7's acceptance says that a
  Cloudflare HTML 403 must be reported as "possible WAF block (5582e608)", not as an auth failure.
- **Is the encoding acceptable?** It deliberately makes one field opaque to the WAF.
  - That is acceptable only because the server treats it as inert data. It never evaluates it, never passes it to
    a shell, never interpolates it into a query (bound parameters as everywhere), and serves it only as JSON to a
    billing-gated reader. The React UI renders it as text, never as HTML.
  - Security must sign this off (CCPLUGIN-11 gate).
  - Encoding a field to hide it from the WAF is a policy choice, so it is H-P6.

---

## 7. Server side

### 7.1 Storage (both backends; parity tests on Postgres and DynamoDB Local)

| Entity | Postgres | DynamoDB |
|---|---|---|
| Run summary (TELEM-2, extended) | `agent_runs` (`run_id` UNIQUE, `project_id`, `task_id` nullable, `parent_run_id`, `agent_sub`, `agent_label`, `status`, `seq`, times, `usage` JSONB, `human` JSONB, `errors` JSONB, `prompt_sha256`, `prompt_len`) + `agent_run_prompts(run_id, prompt_id)` UNIQUE for distinct counting | `P#<slug>` / `RUN#<run_id>` (deterministic SK, so the upsert needs no lookup; §9's `RUN#<started_at>#<run_id>` cannot be upserted before `started_at` is known); GSI1 `P#<slug>#RUNTASK#<task>` / `<started_at>#<run_id>`; GSI4 `P#<slug>#FEED#RUN` / `<started_at>` for date ranges; `prompt_ids` as a string set on the item |
| Prompt blob (opt-in) | `agent_run_blobs(run_id, kind, body, expires_at)` + a purge in the reaper | `P#<slug>` / `RUNBLOB#<run_id>#prompt` with the `ttl` attribute (garbage collection only) **and** a read-time `expires_at` check, because TTL deletion can lag about 48 h (CLAUDE.md) |
| Model prices (TELEM-3, extended) | `model_prices` (append-only, effective-dated like `rates`) | `PRICES` / `MPRICE#<model>#<effective_from>#<created_at>#<id>` |
| Project telemetry settings | `projects.telemetry_settings` JSONB (`prompt_capture: off\|redacted`) | attribute on the project META |

Rules:
- Migration numbers are **reserved** through spec-keeper (`POST /reservations`, namespace `migration`) at
  implementation time, never chosen by hand.
- Every storage task is implemented in both adapters in the same task.

### 7.2 Pricing (H-P4)

- **Not hard-coded.** Prices are `model_prices` rows written through a billing-gated API, or seeded once from a JSON
  file by an operator script. Each row holds `(model, currency, effective_from, per_mtok_minor: {input, output,
  cache_write_5m, cache_write_1h, cache_read}, per_request_minor: {web_search}, modifiers: {speed:{fast: x},
  service_tier:{…}, long_context_threshold, long_context_multiplier})`.
- **Pricing runs once, in shared service code** (the BILLING-5 pattern), so the backends cannot round differently:
  integer minor units, half-even rounding once per output row, totals from exact sums, never floats.
- **An unknown model** gives `cost = null` and `unpriced = true`. It never prices at 0.
- **Cost is money.** It is a `money_field` on a `BillingGatedSchema`, published as `x-money: true`. It is absent
  (not null) for callers without billing. Agents never see it, because `response_may_carry_money` is human-only. It
  never appears in `EventOut.payload` or notes.

### 7.3 Read and aggregation API

- **`GET /projects/{slug}/agent-runs`** takes `task`, `epic`, `agent`, `model`, `from` and `to`, and returns paged
  summaries through `list_page_response` (`Link`/`X-Has-More`). Prompt blobs never appear in it.
- **`GET /projects/{slug}/agent-runs/{run_id}`** is the detail view. It adds the prompt blob for billing callers
  only (H-P3).
- **`GET /projects/{slug}/agent-runs/summary?group_by=task|epic|agent|model|day&from&to`** does server-side
  aggregation from bounded range reads (GSI4 by date; never a Scan).
  - **Epic** is the task's epic at report time.
  - **Agent** is `agent_label`, with `agent_sub` for billing callers.
  - **Model** is the usage map key.
  - **Human corrections** are `COUNT(DISTINCT prompt_id)` per group.
  - Unattributed runs get their own row, so totals reconcile.
  - The bounds follow `report.MAX_SOURCE_ITEMS`; exceeding them returns 422, never a partial result.
- **Sprint aggregation.** Another deep-dive is designing sprints now, and nothing about it is on `main` (I checked
  the `docs/sprints-deepdive` worktree: it is still at `main@6ff4a9f` with no doc). The summary endpoint takes a
  task set, so `group_by=sprint` becomes "the tasks in sprint S" once that design defines membership. It is filed
  `blocked` on that design.
- **Reports (BILLING-5).** `include=agent` adds `agent_seconds` (the sum of `active_seconds` over billable runs, by
  effective client from the task cascade at report time, §9 item 2), priced by the existing `agent` rate kind
  (default absent, which means 0, per H8).
  - `include=agent_model_cost` adds the model-cost line, which needs billing and is **off by default** (H8, H-P4).
  - Clients see agent work only as the optional "Studio automation" aggregate (H8), never tokens, model or
    identity.

### 7.4 Visibility (H-P3, recommended matrix)

| Field group | Project staff (read, non-client) | Billing (human, membership) | Agents | Clients |
|---|---|---|---|---|
| Run exists, status, events, wall/active seconds, model ids, human-prompt counts, error counts | yes | yes | own run `{seq,status}` only | **never** (404) |
| Token counts per model | no | yes | no | never |
| Cost, producer cost | no | yes (`x-money`) | **never** (ACCESS-11) | never |
| Prompt hash and length | no | yes | no | never |
| Prompt text (opt-in) | no | yes | no | never |

The client portal allow-list (`CLIENT_ALLOWED_ENDPOINTS`, ACCESS-5) must not gain any `agent-runs` route.
CCPLUGIN-12 adds a test for that.

### 7.5 Dashboard

- **Task detail modal:** an "Agent runs" panel. It shows a timeline of events, duration and active time, the
  model(s), "human prompts during this task", and error counts. Tokens and cost appear for billing callers.
- **Project page:** a "Telemetry" tab. It shows the summary endpoint grouped by epic, agent, model or day, with CSV
  export.
- **Reports page:** the new `include=agent` columns.
- The UI is CSP-clean and treats unknown fields as optional.

---

## 8. Decisions for the human

| # | Decision | Options | Recommendation |
|---|---|---|---|
| **H-P1** | Prompt storage and retention | (a) hash + length only; (b) (a) by default, plus a per-project opt-in to store redacted text with a 90-day TTL and a 16 KiB cap; (c) always store full text | **(b).** Run summaries are kept forever (a billing record). |
| **H-P2** | Definition of a human correction | (a) count every human-origin prompt after the run started, deduped by prompt id in rollups; (b) (a) plus an explicit `/spec-keeper:correction` marker reported alongside; (c) LLM classifier | **(b).** (c) is deferred: it costs tokens and must read prompt text. |
| **H-P3** | Who can read metrics | (a) staff see durations, counts, models and errors; billing sees tokens, cost and prompts; clients never; (b) everything billing-only; (c) everything project-read | **(a)** (matrix in §7.4). |
| **H-P4** | Compute cost? | (a) server-priced from an effective-dated `model_prices` table, `x-money`, passthrough off; (b) store the producer's USD only; (c) no cost | **(a)**, with the producer cost kept for reconciliation. |
| **H-P5** | Relationship to the TELEM contract | (a) one contract: agent-run v1 (§5) answers TELEM-1, TELEM-2 builds it, TELEM-3 prices it; (b) a separate plugin-metrics endpoint | **(a).** |
| **H-P6** | Sending opted-in prompt text past the WAF | (a) a gzip + base64url field, security sign-off, no WAF change; (b) wait for the WAF rule change `5582e608`; (c) never send text | **(a).** Only matters if H-P1 is (b). |
| **H-P7** | Plugin runtime | (a) a Python stdlib CLI (boto3 optional, only for Secrets Manager); (b) a Go binary with a per-arch shim, as agent-bus | **(a).** |
| **H-P8** | Distribution | (a) this repo as the marketplace, `plugins/spec-keeper/`; (b) one marketplace shared with agent-bus; (c) a separate repo | **(a).** |
| **H-P9** | When telemetry is on | (a) on whenever the plugin is installed **and** the project has `.claude/speckeeper.json`, silent otherwise; (b) a separate explicit opt-in flag | **(a).** Prompt text has its own opt-in (H-P1). |
| **H-P10** | MCP server | (a) CLI only for v1, MCP tools in phase 2 sharing the client library; (b) MCP from day one; (c) never | **(a).** |
| **H-P11** | The manual `kind=model` notes | (a) retire them for Claude Code agents once the plugin is live, keep them for other runtimes; (b) keep both; (c) retire everywhere | **(a).** |

Already decided and relied on here:
- **H8:** agent time has its own column and its own `agent` rate, default 0; model-cost passthrough is off.
- **H1 update (2026-11-15):** money needs billing through project membership; a global admin does not imply it.
- **ACCESS-11:** agents never see money.

---

## 9. Latent landmines found along the way

- **L1. Transcript usage is duplicated across rows** (§2.3). 355 rows carry 218 unique message ids. Any summing
  parser that does not dedupe by `message.id` over-counts tokens by about 60–75 %. This is a CCPLUGIN-3 acceptance
  test.
- **L2. The `kind=model` notes are not data** (§2.1). 4.8 % carry numbers, some of which are zeros or estimates.
  Nothing should aggregate them. H-P11 retires them.
- **L3. The relayed claim that UserPromptSubmit has no prompt body in bypass/dontAsk/auto modes is wrong for Claude
  Code.** It is agent-bus's PLUGIN-74 delivery policy. The fixtures show `prompt` present. This design does not
  depend on either reading.
- **L4. The subagent transcript path is `<session>/subagents/agent-<id>.jsonl`, not `tasks/`.** The format is
  undocumented and has changed across 2.1.x. The parser must be tolerant and must record `cc_version`.
- **L5. Transcript rows do not show all usage.** `cost-state.modelUsage` lists a model, `claude-haiku-5-5`, that is
  absent from every assistant row. Transcript-derived totals will undercount the session's real spend.
  - Report the difference as session overhead from `cost-state` when present (H: undocumented, may disappear).
  - Never bill it per task.
- **L6. One Cognito principal per session.** All subagents in a session post as the session's agent user. So
  `agent_label` (from `meta.agentType`) is asserted, not verified, which is the same trust level as the task
  `owner` slug today. Reports must label it that way.
- **L7. Notes and events are the wrong carrier for any of this.**
  - Notes can be client-visible (`task_notes.visibility`).
  - `EventOut.payload` is not money-gated (`app/schemas.py:276-280`).
  - So no part of this design writes tokens, cost or prompts into a note or an event.
- **L8. The `Agent` tool result for async subagents carries no usage** (§2.3). The orchestrator back-fill promised
  in `deploy-coordinator.md:104` cannot work from tool results. Only the subagent's own transcript has the numbers.

---

## 10. Backlog (epic `CCPLUGIN`)

The full gate chain is spec-keeper → implementer → test-engineer → reviewer → security → documentation →
integrator. Extra gates are listed per task. "Blocked" names the H-decision or the dependency.

| Key | Title | P | Status | Depends on | Extra gates |
|---|---|---|---|---|---|
| CCPLUGIN-1 | DECISION: confirm H-P1 … H-P11 | P1 | blocked (needs-human) | – | architecture-reviewer, security |
| CCPLUGIN-2 | Spike: verify hook payloads and transcript invariants on the current Claude Code | P1 | todo | – | reliability-reviewer |
| CCPLUGIN-3 | Transcript parser library (usage dedupe, per-model breakdown, human prompts, errors, active time) | P1 | todo | (uses CCPLUGIN-2 findings; fixtures can start now) | performance-reviewer |
| CCPLUGIN-4 | Redaction, hashing and blob-encoding library, shared by plugin and server | P1 | todo | – | security |
| CCPLUGIN-5 | Plugin skeleton, marketplace, config discovery, SessionStart env export | P2 | blocked | H-P7, H-P8, H-P9 | reliability-reviewer |
| CCPLUGIN-6 | Plugin auth: token minting, 0600 token cache, credential guard | P2 | blocked | H-P7; CCPLUGIN-5 | security |
| CCPLUGIN-7 | CLI verbs wrapping the Spec Server API, with WAF-aware error reporting | P2 | blocked | CCPLUGIN-6 | security |
| CCPLUGIN-8 | Session/subagent → task binder (PostToolUse) and deterministic run ids | P2 | blocked | CCPLUGIN-2, CCPLUGIN-7 | reliability-reviewer |
| CCPLUGIN-9 | Metrics hooks: Stop/SubagentStop/SessionEnd/task-event summaries | P2 | blocked | CCPLUGIN-3, CCPLUGIN-8, TELEM-2 | reliability-reviewer, performance-reviewer |
| CCPLUGIN-10 | Durable local spool and batched sender | P2 | blocked | CCPLUGIN-6 | reliability-reviewer |
| CCPLUGIN-11 | Server: opt-in prompt blob store and per-project telemetry settings | P2 | blocked | H-P1, H-P6; TELEM-2 | data-reviewer, reliability-reviewer, security |
| CCPLUGIN-12 | Server: agent-run read API with visibility gating | P2 | blocked | H-P3; TELEM-2 | data-reviewer, security |
| CCPLUGIN-13 | Server: aggregation summary endpoint (task/epic/agent/model/day) | P2 | blocked | H-P3; TELEM-2 | data-reviewer, performance-reviewer |
| CCPLUGIN-14 | Server: sprint rollup | P3 | blocked | sprints design; CCPLUGIN-13 | data-reviewer |
| CCPLUGIN-15 | Reports: include=agent seconds and optional model-cost line | P2 | blocked | H-P4; TELEM-3; CCPLUGIN-13 | performance-reviewer, security |
| CCPLUGIN-16 | Dashboard: task Agent-runs panel and project Telemetry tab | P3 | blocked | H-P3; CCPLUGIN-12, CCPLUGIN-13 | ui-reviewer |
| CCPLUGIN-17 | Gate-verdict capture (`speckeeper gate`) and feature-runner wiring | P2 | blocked | CCPLUGIN-7 | reviewer |
| CCPLUGIN-18 | Retire manual kind=model notes for Claude Code agents | P3 | blocked | H-P11; CCPLUGIN-21 | documentation |
| CCPLUGIN-19 | Phase 2: MCP server exposing the CLI verbs | P3 | blocked | H-P10; CCPLUGIN-8 | security, reliability-reviewer |
| CCPLUGIN-20 | Threat model and security review of the plugin | P2 | blocked | CCPLUGIN-9, CCPLUGIN-11 | security |
| CCPLUGIN-21 | End-to-end proof in a real Claude Code session, both backends | P2 | blocked | CCPLUGIN-9, CCPLUGIN-10, CCPLUGIN-12 | reliability-reviewer |
| CCPLUGIN-22 | Docs: install the plugin and report telemetry (AGENTS_API.md, README) | P2 | blocked | CCPLUGIN-21 | documentation |

TELEM tasks that change because of this epic (spec-keeper adds a note to each; their status stays the same):
- **TELEM-1:** the proposed answer is agent-run v1 (§5, §5.2). It is waiting on H-P5.
- **TELEM-2:** the acceptance gains the v1 fields (`usage` map, `human`, `errors`, `events`, `parent_run_id`,
  `prompt` hash), the deterministic `RUN#<run_id>` key, sub-ownership (404), and batch.
- **TELEM-3:** prices gain cache-write 5m/1h, cache-read, web-search and the speed/tier/long-context modifiers.
  Unknown models are unpriced, never 0.

Filed 2026-11-21 by spec-keeper. Epic `CCPLUGIN` is `b78a842a-6067-4589-b763-05be0c2ec254`. It has 35 relations, and
notes were added to TELEM-1, TELEM-2 and TELEM-3. Task `public_id`s:
1 `818732a0-3374-4598-9c2a-9567bfbd1c60` · 2 `8b2c43f0-8037-47ee-bc53-f799761c6049` ·
3 `e62c602a-e010-4a31-8aa4-85e2dd64fb28` · 4 `31eda3fc-caa6-429f-8fea-e68325942c89` ·
5 `63f661f7-9386-411f-ab7f-c99da58a1d48` · 6 `f443f91c-68fe-46a9-bde3-38686f1a5188` ·
7 `104c57ac-c748-464e-bd23-a7c836298c20` · 8 `0cdf378f-55ce-4411-a00d-f13287624bd7` ·
9 `563ca0b3-804e-4e6c-aa33-65a5e8002f88` · 10 `955947b7-cb36-4987-9351-d2a339bf52e0` ·
11 `d31c6020-4846-4895-918f-903e734c5725` · 12 `2a50237a-84b8-46f8-852c-ab4b934db7f2` ·
13 `a46566c4-bbd7-49d2-9317-2476a7b2e41c` · 14 `5dbf5566-de31-4275-a58d-052029b0828b` ·
15 `71da2348-bf10-4b78-b34e-5514c63d1910` · 16 `e5bcb053-e354-4309-8429-a4127ec8bf37` ·
17 `e552edd1-09cb-4d07-bb95-823cff790891` · 18 `24b33f63-90c0-4eec-88b5-528f32a55da4` ·
19 `777cc13c-8619-48a7-961b-c7132f13821a` · 20 `9fd78ccf-49f3-4dd6-a7a1-6e489682cddd` ·
21 `ba4c5536-d96a-4b6b-a057-f2cd417616fa` · 22 `0c97209a-61a6-41aa-ae49-473fdd69005d`.

The keys were given explicitly. No `task-key-CCPLUGIN` reservation exists yet, so the first reservation in that
namespace must return 23.

---

## 11. Cost, risk and rollback

**Cost.**
- With coalescing (at most one post per run per 60 s, plus events), a busy day of about 200 runs at 10 posts each
  is about 2,000 writes. At about 3 KB that is about 3 WRU each, so about 6,000 WRU/day.
- That is fractions of a cent on on-demand DynamoDB, and about 2,000 Lambda invocations. **(H, not measured.)**
- Prompt blobs are opt-in, capped at 16 KiB and expire after 90 days.
- The hooks spend no model tokens, because they write nothing to context.

**Risk.**
- *Prompt leakage.* Defaults to hash only. Opt-in text is redacted twice, fails closed without `.env`, is
  billing-only, and has a TTL.
- *Hooks slowing sessions.* A 5 s cap, a 2 s network deadline, a spool, and no stdout.
- *Format drift in the undocumented transcript.* A tolerant parser, `cc_version` on every run, and a spike task to
  re-verify.
- *Double counting.* Deterministic `run_id` and `seq`, `message.id` dedupe, distinct prompt ids, and child runs
  instead of producer-side rollup.
- *Token-cache theft.* A 0600 file, a best-effort guard, and a 40-min lifetime. This is the same accepted limit as
  agent-bus PLUGIN-21.

**Rollback.**
- Uninstall or disable the plugin, or delete the project's `.claude/speckeeper.json`.
- Server routes are additive, behind a `TELEMETRY_INGEST_ENABLED` flag that defaults to off until CCPLUGIN-21
  passes.
- Disabling ingestion leaves existing runs readable.
- No existing response shape changes.

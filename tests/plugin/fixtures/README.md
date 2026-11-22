# Claude Code plugin fixtures (CCPLUGIN-2)

Synthetic stdin payloads and transcripts for the spec-keeper Claude Code plugin (epic CCPLUGIN, design
`CC_PLUGIN_DEEPDIVE.md`). The **shapes** (key names, value types and enum values) are what Claude Code **2.1.329**
was observed to send and write. The observations are recorded in `DECISIONS.md`, in the entry "2026-11-21 — CCPLUGIN-2".
Every **value** is invented.

**Rules for anything added here.** `tests/plugin/test_fixtures.py` enforces them **default-deny**: every string
value and key must match its explicit allowlist, so a value that is not listed fails even if no deny pattern
catches it. Add to the allowlist only after checking the value is invented.
- Never copy a real transcript or hook payload, not even redacted.
- No prompt text, commands or tool output. Use `<synthetic …>` placeholders.
- No real paths. Use `/fixture/...`.
- No e-mail addresses, AWS account ids, Cognito ids, hostnames, IP addresses, or 12-digit numbers.
- No real API ids (`toolu_…`, `msg_…`, `req_…`), and no encoded project directory names (Claude Code writes a home path with its slashes turned into dashes).
- Session ids are `00000000-0000-4000-8000-00000000a00N`, where `a001` is main, `a002` a fork, `a003` torn and
  `a004` has no prompt. Prompt ids end `…b1/b2/b3`. Tool-use ids are
  `toolu_fixture_NNNN`.

## `hooks/` — one stdin JSON per hook event and case

| File | What it shows |
|---|---|
| `stdin-SessionStart-{startup,resume,fork,compact}.json` | The four observed sources. `resume`/`fork` add the cache keys. `fork` has a new session id. `compact` adds `model`, `prompt_id`. (`clear` was not observed and has no fixture.) |
| `stdin-UserPromptSubmit.json`, `…-task-notification.json`, `…-task-notification-shell.json` | A typed prompt. A subagent's completion arrives as a prompt, with a new `prompt_id` and `<tool-use-id>` and `<usage>` tags. A background shell's completion **reuses the current turn's `prompt_id`** and has no `<usage>`. |
| `stdin-PreToolUse-Bash.json`, `stdin-PostToolUse-Bash.json` | Main context: **no `agent_id`**. **stderr is merged into `tool_response.stdout`.** The `stderr` key is present but empty. |
| `stdin-PostToolUse-Bash-stdout-redirected.json` | `>/dev/null`: only the stderr text is left, and it is in `stdout`. |
| `stdin-PostToolUseFailure-Bash.json` | A non-zero exit fires `PostToolUseFailure`, not `PostToolUse`. There is no `tool_response`. `error` holds `Exit code N` plus the output, and `is_interrupt` is set. |
| `stdin-PostToolUse-Bash-background.json` | `run_in_background`: fires at launch, empty output, `backgroundTaskId`. |
| `stdin-PreToolUse-Agent.json`, `stdin-PostToolUse-Agent.json` | Spawning an async subagent. The response has `agentId`, `isAsync`, `status: async_launched`, no usage. |
| `stdin-SubagentStart.json` | `agent_id`, `agent_type`, no transcript path. |
| `stdin-PreToolUse-Bash-subagent.json`, `stdin-PostToolUse-Bash-subagent.json` | Inside a subagent: **`agent_id` + `agent_type` present**. |
| `stdin-Stop.json`, `stdin-Stop-final.json`, `stdin-SubagentStop.json` | The first `Stop` fires **while a subagent still runs** (`background_tasks` is non-empty). `Stop-final` has an empty `background_tasks`: nothing is running, though a queued notification can still start another turn. `stdin-Stop-shell.json` is a `Stop` with a background shell still running. |
| `stdin-SubagentStop.json` | `SubagentStop` has `agent_transcript_path` = `<session>/subagents/agent-<agent_id>.jsonl`. |
| `stdin-SubagentStop-compaction.json` | `/compact`'s internal agent: no `SubagentStart`, `agent_type: ""`, and its transcript path does not exist. Skip it on `agent_type`, not on the path. |
| `stdin-PreCompact-manual.json`, `stdin-SessionEnd.json`, `stdin-SessionEnd-noprompt.json` | `SessionEnd` has `reason: "other"` (`-p`, and also on SIGTERM/SIGHUP sent after `Stop`; a signal sent mid-tool was not observed). It never fires on SIGKILL. `prompt_id` is absent when no prompt was submitted. |

## `sequences/` — hook orders (lists of `hooks/` file names), observed unless marked synthetic

| File | What it shows |
|---|---|
| `main-with-async-subagent.json` | The first `Stop` comes before the subagent's `SubagentStop`. The notification then starts a turn that ends in `Stop-final`. Hooks of different contexts overlap and interleave. |
| `sigkill.json` | Killed with SIGKILL after `Stop` (`Stop-shell`) while a background shell ran. There is no `SessionEnd`. |
| `killed-mid-tool.json` | **Synthetic, not observed:** a `PreToolUse` with no `PostToolUse`, the shape a kill during a tool call would leave. |
| `compaction.json` | `PreCompact`, then a `SubagentStop` with no start, then `SessionStart` with `source: compact`. |
| `fork.json` | A fork is a new session with no link to its parent. Its transcript does not exist yet at `SessionStart`. |
| `failing-bash.json` | `PostToolUseFailure` in place of `PostToolUse`. |

## `transcripts/` — session layout as Claude Code writes it

- `00000000-0000-4000-8000-00000000a001.jsonl`: the main transcript. It contains:
  - a headless (`promptSource: sdk`, **no `origin`**) initiating prompt;
  - messages split across rows with identical `usage`: 10 assistant rows, 6 unique `message.id`s;
  - a tool error;
  - a denied tool, which has **both** `toolDenialKind` and `is_error`;
  - an interrupt row;
  - one `origin.kind=human` correction, about 10 minutes after the previous turn;
  - a meta row, a `task-notification` row and a `peer` row;
  - an API-error row (`isApiErrorMessage`, `model: <synthetic>`, carrying a `usage` that must not be counted);
  - a refusal on a second model;
  - a compact boundary and summary row;
  - a `cost-state` row;
  - an unknown future row type.
- `00000000-0000-4000-8000-00000000a001/subagents/agent-a0f0f0f0f0f0f0f01.jsonl` and `.meta.json`: one subagent
  (`isSidechain`, `agentId`, its own split message, a tool error).
- `00000000-0000-4000-8000-00000000a002.jsonl`: a **fork**. A new session file replays the parent's first rows as a
  prefix, with the **same `message.id`s, `uuid`s and `timestamp`s**, then adds one new message. A parser that
  dedupes per file double-counts it. A run windowed by its own `bound_at` excludes the replay.
- `00000000-0000-4000-8000-00000000a003.jsonl`: **torn**. Its last line is truncated JSON with no trailing newline,
  as when Claude Code is mid-write. An incremental reader must not advance its offset past that line.

**Paths.** A fixture path `/fixture/.claude/projects/-fixture-project/<x>` maps to `transcripts/<x>`. The main and
subagent files exist there. The compaction agent's `agent-a1c1c1c1c1c1c1c1c.jsonl` deliberately does not.

---
name: spec-keeper
description: How to take, work and finish Spec Server tasks safely from Claude Code — claim exactly one task with claim-next, keep its lease alive, complete it with your agent slug, and reserve numbers instead of choosing them. Use when the user asks to claim, work, complete, release or block a Spec Server task, or to reserve a migration or task-key number.
---

# spec-keeper

The Spec Server is a shared backlog for many concurrent agents. It solves two problems you must rely on rather
than work around. The server's own API reference is at `<api>/docs` (Swagger UI) and `<api>/openapi.json`, where
`<api>` is the `api` value in this project's `.claude/speckeeper.json`.

## Rules

- **Claim with `claim-next`, never by choosing.** `POST /projects/{slug}/tasks/claim-next` hands each caller a
  different task. Never list tasks and pick one yourself; two agents would race onto the same task. To work the
  current sprint, claim with `sprint: "active"` (`speckeeper claim-next --sprint active`).
- **Always set a sprint when you create a task**: `"sprint": "<the active sprint's key>"` or `"backlog"`. Read
  `advisories` in the response (`sprint_missing` means you forgot); a 422 with `code: "sprint_required"` means the
  project enforces it, so add the sprint and retry once. Only a server deployed in wave 28 or later accepts
  `sprint`; an older one rejects the field with a 422.
- **Never choose a number.** Migration numbers, task keys and other sequence numbers come from
  `POST /projects/{slug}/reservations` with a `namespace`. Never read the highest number and add one.
- **Always send your agent slug** as `agent` on every task mutation: `claim-next`, `renew`, `complete`, `release`
  and `status`. On the deployed server your verified identity is a namespaced alias, never your slug, so a change
  to an owned task that names no agent is refused with 409 `lease_not_held`.
- **Keep the lease alive.** If the work takes longer than about a third of the lease (10 minutes by default), call
  `renew` that often. A 409 on renew means you lost the task: stop working on it.
- **412 means someone else changed the task.** Re-read it and retry with the new `If-Match` version; do not force.
- **Notes are prose.** Put commands, logs and secrets nowhere in a note. A Cloudflare HTML 403 on a write whose
  body contains shell-shaped text is the WAF (task 5582e608), not your token.
- **Finish properly.** Complete with `commit_sha`, `test_summary` and `proof_cmd`, or release the task (`release`)
  or mark it `blocked` with a reason. Never leave a claimed task silently.

## The plugin

This plugin is installed for the project when it has a tracked `.claude/speckeeper.json`
(`{"project": "<slug>", "api": "<base url>"}`); in any other project it does nothing, except its credential
guard, which denies a tool call naming the plugin's token cache, credentials file or approved-origins file in
every project (2cf2a6f2). Its hooks never write into
your context. The `speckeeper` command's task verbs (claim, renew, complete, release, block, note, reserve) are
not built yet: until `speckeeper --help` lists them, make the calls with an authenticated client (the Spec Server
repository's `scripts/agent_token.py`), never with an unauthenticated `curl`.

---
name: bind
description: Bind this Claude Code session or subagent to a Spec Server task that was claimed elsewhere, so its usage is reported against that task. Use as the first step of a worker whose task a spec-keeper agent claimed.
---

# Bind this context to a task

Run, with the task's full public id:

```
speckeeper bind <task-public-id>
```

- It reads the task, then records an explicit binding for the context that ran it (the binder hook picks up the
  `speckeeper-event` line it prints). It changes nothing on the server.
- It takes over a binding that was waiting for your agent type, so it is safe to run even when the claim already
  named you.
- Never print, read or copy the plugin's token cache or credentials file; the CLI authenticates for you.

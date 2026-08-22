# Resource-lease protocol (shared)

Read this before acquiring a lease. It is the part that is identical for every role; your own
agent definition states which resource you lease, its TTL, and when NOT to. Full design:
`AGENT_MUTEX_DEEPDIVE.md` §4.

## Acquire

```bash
API="http://localhost:8080"     # LOCAL, auth off
curl -s -X POST "$API/api/v1/projects/spec-server/locks" -H 'Content-Type: application/json' \
  -d '{"resource":"<resource>","ttl_seconds":<ttl>,"note":"<what/why>","holder":"<your-slug>"}'
# 201 {"resource","holder","fence","expires_at","ttl_seconds","state":"active", ...}
# 200 = you ALREADY held it: same fence, later expires_at. Also success — never treat it as failure.
```

Against the **deployed** server use the sanctioned in-process helper and **drop `holder`**:
`from scripts.agent_token import authorized_request` →
`authorized_request("POST", f"{API}/api/v1/projects/spec-server/locks", json={...})`, which
refreshes the token itself. Never shell out to print a token into your transcript, shell history or
`ps` argv — `scripts/agent_token.py` deliberately never prints one.

**The resource string IS the lock identity — the server does no normalisation.** `triage:backlog`
and `Sweep:Backlog-Triage` are *different* locks that coordinate nothing, and both acquires return
201. Copy the key from your role definition byte-for-byte; never invent, re-prefix or re-case one.
(`AGENTS_API.md:425-431`.) This is not hypothetical: the commit that extracted this file silently
rewrote three keys, and two agents would have swept the same backlog concurrently with both leases
reporting success.

Keep the `fence` from the response: `renew` and `release` both require it, and it is what stops a
stale holder extending or dropping a lease somebody else already took.

## The five rules that never change

Getting these wrong is worse than not leasing at all.

1. **The lease is ADVISORY.** It stops *cooperating* agents — ones that call the API before
   touching the resource — from starting at the same time. It cannot stop an agent that never
   calls the API, nor a paused holder that resumes after expiry and writes anyway. Nothing
   intercepts `terraform apply`, `aws s3 sync`, `git commit` or an editor. Holding it means "you
   may proceed", never "this is safe".
2. **Partition first, idempotency second, queue third, lease last.** Do not add mutexes where the
   problem is already solved: terraform state (already locked by `infra/terraform/backend.tf:86-105`
   — a second mutex buys nothing and adds lock-ordering hazard), data migrations (idempotent
   conditional writes dominate a lease: they survive a crash mid-run, a lease does not),
   `AGENT_LOG.md` / `DECISIONS.md` / `*_DEEPDIVE.md` (`merge=union` makes appends commutative), and
   the backlog itself (`claim-next` already gives exactly one winner). **Per-file `path:` locks are
   unsound** — a `git checkout` or `git stash` touches every file at once, so a per-file lease gives
   false confidence; use one worktree per agent instead. (`path` still has a rank in rule 3 for the
   rare non-git resource, not as licence to lock source files.) `AGENT_MUTEX_DEEPDIVE.md`
   §6.3 covers where a lease is the WRONG answer.
3. **Hold at most ONE lease at a time** — with one lease, deadlock is impossible. If two are
   genuinely unavoidable, acquire in ascending rank (`deploy` 0 · `infra` 1 · `migration` 2 ·
   `worktree` 3 · `path` 4) and release in descending. That ordering is a convention; the server
   does not enforce it.
4. **Heartbeat at TTL/3.** Default TTL is 900 s (`LOCK_DEFAULT_TTL`); the server **clamps** anything
   above `LOCK_MAX_TTL` (3600 s) rather than rejecting it, so read the granted `ttl_seconds` and
   `expires_at` back from every response and never compute expiry locally (clock skew).
5. **`holder` is derived server-side from your token** — you do not send it. On the deployed server
   you cannot acquire, renew or release as another agent, and no one can as you. (A body `holder`
   is a fallback only where the server has no per-principal identity at all: auth off locally, or
   the legacy shared-`API_KEYS` mode — not a trust boundary either way.)

## Hold, renew, release

- **Renew** every TTL/3: `POST .../locks/<resource>/renew -d '{"fence":<fence>,"ttl_seconds":<ttl>}'`.
- **A 409 on renew means you LOST the lease.** Stop touching the resource, report, and do NOT
  re-acquire and carry on as if nothing happened.
- **Release in a finally-equivalent path**, success or failure:
  `POST .../locks/<resource>/release -d '{"fence":<fence>}'` → 204 whether it was live or already
  gone. If you failed mid-flight, release anyway — but first POST a `kind=report` task note naming
  the last step that completed and the state things are in, because your report reaches the
  orchestrator, not the next agent to acquire.
- **Never hold a lease across an interactive or human-review pause.** It blocks every other agent
  and the TTL expires regardless. Before resuming after ANY pause, re-read the lease
  (`GET .../locks/<resource>`): if it expired or shows a different holder, STOP and mutate nothing;
  re-acquire and re-verify actual state first.

## When you cannot get it — fail fast, never force-break

1. Read the 409 body `{"code":"lock_held", "holder", "expires_at", "fence"}` and **log it**: naming
   who holds it and until when is the whole observability win.
2. If `expires_at` is already past, retry ONCE immediately — you will steal it. Acquire enforces
   expiry inline.
3. Otherwise back off: honour `Retry-After` if present, else jittered exponential from 5 s capped
   at 60 s. **Never poll faster than once per 5 s** (the per-principal throttle is 120 req / 10 s),
   and cap the total wait at `min(time until expires_at, 10 minutes)`. Then report and stop rather
   than looping forever:
   ``BLOCKED on resource lease `<resource>`, held by `<holder>` until `<expires_at>`.``
4. **Force-break is admin-only and is not yours.** Escalate to the user instead.
5. **Never proceed without the lease "just this once"** — that is exactly the behaviour it prevents.

## If `/locks` appears to be missing

Treat "not deployed yet" as proven only by the OpenAPI document —
`curl -s "$API/openapi.json" | grep -q '/locks'`. A 404 from the `/locks` call itself is far more
likely a wrong project slug or base URL: fix that and retry. Only if `/locks` is genuinely absent
do you fall back to convention (confirm no other agent is in flight) and state in your report that
you proceeded **unleased**.

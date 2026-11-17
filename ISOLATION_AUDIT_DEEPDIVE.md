# Isolation audit: who loses access under `PROJECT_ISOLATION_ENFORCED`

Task `b405a9ac-3eee-447d-8b0a-d0fc43f6f712` · project `spec-server` · audit run 2026-11-17 (~16:00–16:30Z) ·
**read-only**: no flag change, no membership writes, no Cognito changes.

Redaction: no emails, account id, pool id or client ids appear here. Humans are labelled `human-<first 8 of sub>`.
Project-enrolled agents are labelled `name (project)`; their Cognito username also carries a random suffix, which is
left out. Roster agents appear under their roster slug.

---

## 1. Symptom / question, and the headline finding

The question was: "Who would lose access if `PROJECT_ISOLATION_ENFORCED` were turned on in production?"

**Finding 0: the flag is already ON in production, and has been since the ISO-6 deploy.** So the question is not
"who would lose access" but "who has already lost access, and does anyone active need a membership?"

| Evidence | Value |
|---|---|
| `aws lambda get-function-configuration --function-name spec-server-dev-api --query Environment.Variables.PROJECT_ISOLATION_ENFORCED` | `true` (Lambda `LastModified` 2026-11-17T15:13:43Z) |
| `infra/terraform/lambda.tf:185` | `PROJECT_ISOLATION_ENFORCED = "true"` |
| `git log -S` on that line | introduced by `3875307` (2026-07-22, "ISO-6 + enroll client-id: flip isolation ON") |
| `scripts/enrol_agents.py:33`, `DECISIONS.md:1712` | both already state "`true` in prod" |

Caveat (unproven): continuity. CloudTrail lookups bounded to 50 events / 35 days show only `UpdateFunctionCode`
events. CloudTrail hides environment values anyway, so I cannot prove the variable never went `false` at some point
since July. Terraform has declared `true` throughout.

## 2. The rule (how access is decided today)

Line refs are against `main` @ `f73f8d9`, from `app/helpers.py:447-497` (`require_project_perm`,
`_deny_project_access`), `app/blueprints/projects.py:22-40` (`_visible_projects`) and `app/helpers.py:67-73`
(`_ROLE_PERMISSIONS`). The deployed API returns the ACCESS-era `billing` field on members, so the roles below are
live.

1. **Global group gate (always applied).** `require_api_key(required=perm)`:
   - `spec-readers` grants `read`;
   - `spec-writers` grants `read+write`;
   - `spec-admins` grants `read+write+admin`.
   - In production `COGNITO_ISSUER` is set, so the JWT path is taken. `API_KEYS` is **never consulted** when
     `COGNITO_ISSUER` is set (`app/helpers.py:95-98`), so API keys grant no route around isolation in production.
2. **Membership gate (only when the flag is on).**
   - Global `spec-admins` **bypass** it (`caller_is_global_admin`, `app/helpers.py:477`).
   - Everyone else needs a `memberships` row for `(project, token sub)` whose role grants `perm`:
     `reader` = read; `writer` = `staff` = `manager` = read+write; `admin` = read+write+admin.
   - A missing identity fails closed.
   - Denial: reads get **404**, identical to a missing project. Writes and admin actions get **403**.
3. `GET /projects` is filtered to member projects for non-admins (`_visible_projects`).
4. **Nothing else grants access.** The roster (`agent-credentials` secret) is only a credential store. A roster
   entry carries no access of its own: access comes from the Cognito group plus a membership row.
   - The `agents` blueprint is gated by `require_project_perm` like every other project-scoped blueprint.
   - Gate coverage was checked per blueprint on `main`: every `/projects/<slug>/...` blueprint calls
     `require_project_perm` or the billing variant. `clients` is gated too.
   - The only ungated blueprints are not project-scoped: `enroll`, `signup`, `me` and `health`.
   - `members` is global-admin-gated, plus project `manager`s for `staff`-without-billing rows (ACCESS-4).
5. **Role vocabulary.** The valid membership roles are `reader`, `writer`, `admin`, `staff` and `manager`
   (`app/schemas.py:71-75`, `MEMBER_ROLE_VALUES`). For the isolation gate:
   - `staff` and `manager` grant exactly what `writer` grants (`app/helpers.py:71-72`).
   - `manager` additionally carries **billing** and may manage `staff` members.
   - `admin` adds the project-admin permission.
6. **Money-bearing grants have a separate gate** (`app/blueprints/members.py:31-34,131-132`). Writing
   `role=manager` or `billing:true` requires the caller's sub to be in `BILLING_GRANTOR_SUBS`; **a global
   spec-admin token is not enough**. Separately, an upsert *replaces the row whole*, so a POST that omits `billing`
   resets it to false (`members.py:120`).
7. **Billing is independent of this flag.** It is enforced whether `PROJECT_ISOLATION_ENFORCED` is on or off,
   and global admins do **not** imply it (`AGENTS_API.md` "Project membership roles and the billing
   permission"). Flipping the flag therefore changes nothing about billing access.

## 3. Method (all read-only)

| Source | Call | Notes |
|---|---|---|
| Lambda env | `get-function-configuration --query Environment.Variables.PROJECT_ISOLATION_ENFORCED` | Only that variable was read. The `spec-server-readonly` / `spec-server-infra` profiles do not exist on this host, so the `default` profile was used, for reads only. |
| Cognito | `ListUsers` (sub attribute; email was read in memory only, to classify agent vs human, never stored or printed) + `AdminListGroupsForUser` | 40 users |
| Roster | `GetSecretValue` on `agent-credentials`; only `users.<key>.username` / `groups` were kept, passwords discarded in-process | 20 roster keys |
| API (admin token, `AGENT_USERNAME=spec-keeper`) | `GET /projects`, `GET /projects/{slug}/members`, `GET .../tasks` (all pages), `GET .../notes?since=<now-30d>` (all pages), `GET .../events` (paged newest-first until older than 30 d), `GET .../locks?include_expired=true` | 8 projects |
| API Gateway access logs | Logs Insights over `/aws/apigateway/spec-server-dev-api`, last 30 d (retention is 30 d; 67,742 records, 2026-10-18 → 2026-11-17) | Status code by project / collection / method |

The 30-day window is `since = 2026-10-18T16:2xZ`. Event coverage per project reached back past that cutoff in every
project, so no project was truncated.

**What the data can and cannot prove:**
- Note `author`, event `agent` and task `owner` are **self-reported strings** taken from the request body. They are
  not the authenticated principal.
- Lock `holder` **is** server-derived from the verified token (`app/blueprints/locks.py:101`).
- The access logs have no principal field (`infra/terraform/apigw.tf:240-252`). They do show status codes, and with
  the flag on a membership denial is a **403 on a write** or a **404 on a read**.

## 4. Evidence

### 4.1 Principals (Cognito, 40)

| Kind | Count | Groups |
|---|---|---|
| Global admins | 4 | `spec-keeper`, `aws-infra` (`spec-admins`); `human-b23594f4`, `human-c28594f4` (`spec-admins,spec-readers`) |
| Roster agents, non-admin | 18 | `spec-writers` |
| Project-enrolled agents | 18 | `spec-writers` |
| `spec-readers` only | 0 | — |

All 40 are enabled and `CONFIRMED`. **Every one of the 36 non-admin principals has exactly one membership, as
`writer`.** The 18 roster agents are writers on `spec-server`; each enrolled agent is a writer on its own project.

### 4.2 Memberships (45 rows across 8 projects)

| Project | Members | Non-admin members |
|---|---|---|
| agent-bus | 7 | 6 writers: bob, codex, github-copilot, elastic-agent-2, elastic-agent-3, elastic-agent99 + `human-b23594f4` (admin) |
| bird-song | 4 | 3 writers: birds2, bird5, bird6 + `human-b23594f4` (admin) |
| elastic-agent | 5 | 4 writers: bootstrap2-5 + `human-b23594f4` (admin) |
| elasticninja-blog | 2 | 1 writer: melk-elasticninja-blog + `human-b23594f4` (admin) |
| microphone-array | 2 | 1 writer: microphone-array + `human-b23594f4` (admin) |
| penny-temp | 2 | 1 writer: penny-laptop + `human-b23594f4` (admin) |
| spec-server | 21 | 19 writers: the 18 roster writers + birds2 (spec-server) + `spec-keeper`, `aws-infra` (admin) |
| wtf | 2 | 1 writer: wtf + `human-b23594f4` (admin) |

### 4.3 Denials actually happening (access logs, 30 d)

- **Writes:** 0 × 403 on any `POST`/`PATCH`/`PUT`.
  - The only 403s are 22 × `DELETE .../microphone-array/locks/...` (lock release or force-break by a non-holder,
    which is a lease-semantics 403, not membership) and 1 × `GET` on a non-project route.
  - So **no write has been denied by membership in 30 days. (Confirmed.)**
- **Reads:** 1,591 × 404 on project paths, mostly `GET .../tasks/...`. This matches the known 8-character task id
  404 (prefix resolution is not shipped) and lock-not-found. A membership-denied read is byte-identical to these, so
  **read denials can be neither confirmed nor excluded** from logs.

### 4.4 Who acts where (30 d)

The two verified signals agree that only members are acting:

- **Verified lock holders:**
  - `microphone-array (microphone-array)`: 242 leases, last 2026-11-16T22:37Z. Member.
  - `deploy-coordinator` on spec-server: last 2026-11-17T15:24Z. Member.
- **Events carrying a raw sub as `agent`:**
  - `bob (agent-bus)`: member.
  - `microphone-array (microphone-array)`: member.

The self-reported labels, however, show roster role names writing heavily in projects where the **Cognito user of
that name is not a member** (§5, Table A). For example, `reviewer` has 2,232 notes in bird-song.

## 5. Root cause / analysis

### Confirmed

1. **The flag is on**, and every project-scoped write route is membership-gated.
2. **No membership 403 on any write in 30 days.**
3. **Every non-admin principal holds exactly one membership.** Every other (principal, project) pair is already
   denied today.

### Ranked explanation of Table A (label active, principal not a member)

1. **(Most likely) The labels are role names, not principals.**
   - The bird-song, agent-bus, wtf, elasticninja-blog and microphone-array harnesses run their own copies of the
     same agent roster (`reviewer`, `security`, `feature-runner` …). They authenticate as a credential that passes
     the gate and stamp the role name into `author`/`agent`/`owner`. That credential is either the project's
     enrolled member (`birds2/bird5/bird6`, `bob/codex/...`, `wtf`, `melk-...`, `microphone-array`) or a global
     admin.
   - *Support:* if a write had arrived under the roster Cognito user `reviewer`, it would have been a 403, and
     there are zero. Every verified-identity signal maps to a member.
   - *Disproof test:* any 403 on a write to one of these projects. Or a temporary access-log field
     `$context.authorizer`; this is not available because auth is in-Lambda. Or an app log line recording `sub`
     per write. None of these exist today.
2. **(Less likely) Some roster agent is genuinely trying, and failing, to read those projects.**
   - Read 404s are indistinguishable from not-found, so this cannot be excluded.
   - *Disproof test:* temporarily log `(sub, slug, decision)` inside `_deny_project_access`. That is a code change
     (see §8) and is not done here.

**Conclusion:** the confirmed number of active principals locked out by enforcement is **0**. Table A lists the
pairs that look locked out by label. Backfilling them would **widen** access without fixing any observed failure.

## 6. Tables

### Table A: active in the project (by label, last 30 d), principal is not a member and not a global admin

26 pairs · 15 principals · 5 projects. Every principal is in `spec-writers`. Under the requested rubric every row
is **writer**: each one wrote notes and/or events, and `feature-runner` owns open tasks.

**Status for all rows:** not observed denied. The writes succeeded, so the label is almost certainly not the
authenticated principal (§5).

| Principal | Group | Project | Last activity (UTC) | Activity (notes / events / open tasks owned) | Rec. role |
|---|---|---|---|---|---|
| documentation | spec-writers | agent-bus | 2026-11-16 21:34 | 96 / 96 / 0 | writer |
| feature-runner | spec-writers | agent-bus | 2026-11-16 21:35 | 239 / 240 / 5 | writer |
| planner | spec-writers | agent-bus | 2026-11-15 23:11 | 6 / 6 / 0 | writer |
| reviewer | spec-writers | agent-bus | 2026-11-16 21:35 | 381 / 381 / 0 | writer |
| security | spec-writers | agent-bus | 2026-11-16 21:33 | 324 / 324 / 0 | writer |
| test-engineer | spec-writers | agent-bus | 2026-11-15 22:55 | 1 / 1 / 0 | writer |
| architecture-reviewer | spec-writers | bird-song | 2026-11-08 10:44 | 6 / 6 / 0 | writer |
| data-reviewer | spec-writers | bird-song | 2026-11-17 13:41 | 500 / 500 / 0 | writer |
| deep-diver | spec-writers | bird-song | 2026-11-13 09:07 | 39 / 39 / 0 | writer |
| deploy-coordinator | spec-writers | bird-song | 2026-11-17 15:11 | 756 / 756 / 0 | writer |
| documentation | spec-writers | bird-song | 2026-11-17 10:42 | 113 / 113 / 0 | writer |
| feature-runner | spec-writers | bird-song | 2026-11-17 14:08 | 2212 / 2238 / 76 | writer |
| implementer | spec-writers | bird-song | 2026-11-08 10:58 | 286 / 286 / 0 | writer |
| performance-reviewer | spec-writers | bird-song | 2026-11-17 13:43 | 67 / 67 / 0 | writer |
| planner | spec-writers | bird-song | 2026-11-13 17:23 | 13 / 13 / 0 | writer |
| reliability-reviewer | spec-writers | bird-song | 2026-11-13 18:53 | 160 / 160 / 0 | writer |
| report-writer | spec-writers | bird-song | 2026-11-16 09:28 | 176 / 176 / 0 | writer |
| reviewer | spec-writers | bird-song | 2026-11-17 13:44 | 2232 / 2232 / 0 | writer |
| security | spec-writers | bird-song | 2026-11-17 13:40 | 1585 / 1585 / 0 | writer |
| test-engineer | spec-writers | bird-song | 2026-11-16 23:22 | 281 / 281 / 0 | writer |
| ui-reviewer | spec-writers | bird-song | 2026-11-17 13:32 | 348 / 348 / 0 | writer |
| reviewer | spec-writers | elasticninja-blog | 2026-11-15 20:49 | 4 / 4 / 0 | writer |
| security | spec-writers | elasticninja-blog | 2026-11-15 20:23 | 3 / 3 / 0 | writer |
| implementer | spec-writers | microphone-array | 2026-11-12 21:45 | 0 / 1 / 0 (1 task touched) | writer |
| deploy-coordinator | spec-writers | wtf | 2026-11-15 17:37 | 2 / 2 / 0 | writer |
| feature-runner | spec-writers | wtf | 2026-11-15 16:47 | 1 / 1 / 0 | writer |

**Activity labels that map to no Cognito principal** (not principals, so they cannot be granted anything):
- `main`, `orchestrator`, `integrator`, `coordinator`, `general-purpose`, `<none>`;
- `spotter-*`, `pcb-*`, `birds`, `bfl-coordinator`, `cam1-spotter-lead`, `claude-site-geo`;
- `feature-runner-idem`, `feature-runner-a94gates`, `implementer-runtime`, `/root`, `github-copilot-1`,
  `bus-…claude-main-1`;
- about 60 free-text strings such as `feature-runner <TASK-KEY> …` in bird-song event `agent` fields.

`integrator` and `orchestrator` in particular have **no Cognito user at all**. Their writes go out under somebody
else's token.

### Table B: holds a global write/read group, no membership, not active there

**252 pairs**, which is 36 non-admin principals × 8 projects − 36 memberships. Each principal is denied on the
7 projects it is not a member of:

- **18 roster agents.** Member of `spec-server` only; denied on agent-bus, bird-song, elastic-agent,
  elasticninja-blog, microphone-array, penny-temp, wtf. The roster agents are architecture-reviewer,
  aws-cost-optimizer, aws-teardown-enforcer, backlog-triage, data-reviewer, deep-diver, deploy-coordinator,
  documentation, feature-runner, implementer, performance-reviewer, planner, reliability-reviewer, report-writer,
  reviewer, security, test-engineer, ui-reviewer.
- **18 enrolled agents.** Each is a member of its own project only and denied on the other 7:
  - bird5, bird6, birds2 (bird-song); birds2 (spec-server);
  - bob, codex, github-copilot, elastic-agent-2, elastic-agent-3, elastic-agent99 (agent-bus);
  - bootstrap2-5 (elastic-agent);
  - melk-elasticninja-blog (elasticninja-blog); microphone-array (microphone-array); penny-laptop (penny-temp);
    wtf (wtf).

**Recommended role: none.** This is the intended per-project scoping that ISO-6 exists to create, and there is no
activity to justify a grant.

### Projects with zero members other than admins

**None.** Every project has at least one non-admin `writer` member. Thinner cases worth a human look:
- **Exactly one non-admin member:**
  - elasticninja-blog, microphone-array, penny-temp and wtf.
  - Each is admin'd only by `human-b23594f4`.
  - If that one credential is lost, each project is reachable only by global admins.
- **`penny-temp`** has 0 tasks and 0 events. Its single writer, `penny-laptop`, shows no activity. It is a
  candidate for archival, not for backfill.
- **Nobody holds billing anywhere** (independent of this flag). All 45 membership rows have `billing=false`, and
  none has role `manager` or `staff`. Since global admins do not imply billing, every billing-gated read is
  currently a 404 for every principal, admins included. That may be intended (no money data yet), but it is worth
  confirming before the lookhere roles are relied on.
- **`human-c28594f4`** is a global admin with **zero** memberships. That is harmless, since admins bypass, but the
  principal would lose everything if it were ever demoted from `spec-admins`.
- **`human-b23594f4`** is an `admin` member of the 7 non-spec-server projects, but **not** of `spec-server`. It is
  covered today only by the `spec-admins` bypass.

## 7. Proposed membership backfill (NOT executed)

**Tier 0: required to avoid an observed lockout: none.**

**Tier 1: conditional.** Apply a row only if the operator decides that the *roster* Cognito user of that name should
itself work in that project, for example if the bird-song harness is to switch to the shared roster credentials.
Otherwise applying these rows widens a `spec-server` writer into five more backlogs for no observed benefit.
Requires a global-admin token (`members` is admin-gated). The upsert is idempotent (201 create / 200 update), and
`DELETE .../members/<sub>` reverses it.

First, resolve the subs, read-only:

```sh
# Prints <roster-slug> <sub> for the 15 roster principals in Table A. No emails are printed.
set -a; . ./.env; set +a
for s in documentation feature-runner planner reviewer security test-engineer architecture-reviewer \
         data-reviewer deep-diver deploy-coordinator implementer performance-reviewer \
         reliability-reviewer report-writer ui-reviewer; do
  printf '%s ' "$s"
  aws cognito-idp list-users --user-pool-id "$COGNITO_USER_POOL_ID" \
    --filter "email = \"$s@agents.spec-server.internal\"" --query 'Users[0].Username' --output text
done
```

Then, per row (`$TOKEN` = admin bearer from `scripts/agent_token.py`, `AGENT_USERNAME=spec-keeper`):

```sh
API=https://api.spec.elasticninja.com/api/v1/projects
m() { curl -s -X POST "$API/$1/members" -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
        -d "{\"principal_sub\":\"$2\",\"principal_name\":\"$3\",\"role\":\"$4\"}"; }
# agent-bus (6)
m agent-bus "$SUB_documentation"         documentation         writer
m agent-bus "$SUB_feature_runner"        feature-runner        writer
m agent-bus "$SUB_planner"               planner               writer
m agent-bus "$SUB_reviewer"              reviewer              writer
m agent-bus "$SUB_security"              security              writer
m agent-bus "$SUB_test_engineer"         test-engineer         writer
# bird-song (15)
m bird-song "$SUB_architecture_reviewer" architecture-reviewer writer
m bird-song "$SUB_data_reviewer"         data-reviewer         writer
m bird-song "$SUB_deep_diver"            deep-diver            writer
m bird-song "$SUB_deploy_coordinator"    deploy-coordinator    writer
m bird-song "$SUB_documentation"         documentation         writer
m bird-song "$SUB_feature_runner"        feature-runner        writer
m bird-song "$SUB_implementer"           implementer           writer
m bird-song "$SUB_performance_reviewer"  performance-reviewer  writer
m bird-song "$SUB_planner"               planner               writer
m bird-song "$SUB_reliability_reviewer"  reliability-reviewer  writer
m bird-song "$SUB_report_writer"         report-writer         writer
m bird-song "$SUB_reviewer"              reviewer              writer
m bird-song "$SUB_security"              security              writer
m bird-song "$SUB_test_engineer"         test-engineer         writer
m bird-song "$SUB_ui_reviewer"           ui-reviewer           writer
# elasticninja-blog (2)
m elasticninja-blog "$SUB_reviewer"      reviewer              writer
m elasticninja-blog "$SUB_security"      security              writer
# microphone-array (1)
m microphone-array "$SUB_implementer"    implementer           writer
# wtf (2)
m wtf "$SUB_deploy_coordinator"          deploy-coordinator    writer
m wtf "$SUB_feature_runner"              feature-runner        writer
```

Why `writer` and not the other roles:
- `reader`: no row qualified. Every Table A principal wrote.
- `staff`: grants the same isolation permissions as `writer`, but it is a lookhere-studio role and makes the row
  manageable by a project `manager`. Not appropriate for platform agents.
- `manager`: would add **billing**. It is not warranted by any activity here. It also cannot be granted with the
  spec-keeper/aws-infra admin token: it needs a `BILLING_GRANTOR_SUBS` caller.
- Every call above omits `billing`, so it lands as `false`. That is safe only because none of these rows exist
  today, and an upsert replaces the row whole.

Not proposed:
- `spec-server` membership for `human-b23594f4` / `human-c28594f4`: both bypass as global admins.
- Any Table B row.

## 8. SPEC-ready follow-ups (for spec-keeper to file; not filed by this audit)

1. **ISO-AUDIT-LOG: log `(sub, slug, perm, decision)` on every `_deny_project_access`.** This makes read denials
   observable; today they are indistinguishable from a missing project. P2, app code only, no storage change.
2. **ISO-ACTOR: record the verified `sub` alongside self-reported `author`/`agent`/`owner` on notes, events and
   claims.** This makes "who writes where" auditable. P2. It touches storage (both adapters, so data-reviewer and
   reliability-reviewer apply).
3. **Docs: say plainly that the flag is ON.** `scripts/README-backfill-memberships.md` and the `backfill_memberships`
   docstring still describe the flip as a future step. P3, docs only.
4. **Decide the roster-credential model for non-spec-server projects:** per-project enrolled credentials versus
   shared roster users plus memberships. That decision governs whether Tier 1 is ever applied. Human decision.
5. **`penny-temp`: archive or confirm it is intentionally idle.** Human decision.

## 9. Cost / risk / rollback

- **Cost of this audit:** negligible. About 50 API GETs, 5 Logs Insights queries scanning about 25 MB each, and 40+40
  Cognito reads.
- **Risk of applying Tier 1:** it widens 15 shared credentials (`spec-writers`, stored in one secret) into up to
  5 more projects. This erodes the isolation ISO-6 bought, and fixes nothing observed.
- **Rollback for Tier 1:** `DELETE /projects/<slug>/members/<sub>` per row (idempotent), or
  `scripts/backfill_memberships.py --revoke --apply --project <slug>`. Note that `--revoke` targets what *that
  script* would create, not these rows.
- **Residual unknowns:**
  - Whether any read is being silently 404'd by isolation (see §5, candidate 2).
  - Whether the flag stayed `true` continuously since 2026-07-22. CloudTrail was bounded to 50 events, and
    environment values are hidden there anyway.

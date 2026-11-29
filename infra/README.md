# Spec Server — Infrastructure

AWS infrastructure for the **Spec Server** serverless stack. This is a small,
cheap, always-cheap web service: DynamoDB (on-demand), Lambda (arm64, scales to
zero), API Gateway **HTTP** API, Cognito (JWT), and CloudFront + S3 for the UI.

## Durable vs transient

- **Durable** lives in `terraform/` and is managed by Terraform: remote state,
  DynamoDB data tables + GSIs, Lambda + least-privilege IAM, API Gateway + JWT
  authorizer + custom domain, Cognito, CloudFront/S3 UI, Budgets + Cost Anomaly
  Detection + SNS, and the teardown reaper. Long-lived, changes rarely.
- **Transient** (per-branch / per-PR preview envs) is created via the **aws CLI /
  boto3**, NOT Terraform — an ephemeral Lambda alias + a scoped DynamoDB table
  prefix/throwaway table, tagged `transient=true` + `expiry=<UTC ISO>`. Kept out
  of Terraform state so the reaper can delete them without causing drift.

## Credentials — the dedicated profile (hard rule)

Every **mutating** `aws`/`terraform` command runs with the dedicated profile:

```bash
export AWS_PROFILE=spec-server-infra
```

Never mutate infra with default/SSO credentials. If `spec-server-infra` is not
configured, STOP and configure it (a scoped IAM principal for this stack) before
proceeding.

**Agents do NOT apply.** This directory is authored by the `aws-infra` agent but
**nothing is applied by agents**. `terraform apply` (and any mutating AWS call) is
owned by **deploy-coordinator**, run by a human once the `spec-server-infra`
profile exists. Agents may run read-only/offline checks only:
`terraform fmt`, and `terraform init -backend=false` + `terraform validate`.

## One-time remote-state bootstrap (chicken-and-egg)

Terraform stores its state in S3 with a DynamoDB lock table (see
`terraform/backend.tf`). Those two resources must exist **before** the first
`terraform init`, so they are created **once, out-of-band**. They are durable and
must **never** be tagged `transient=true`.

Pick a globally-unique suffix (e.g. the account ID or a random hex) and run, with
the dedicated profile:

```bash
export AWS_PROFILE=spec-server-infra
REGION=us-east-1
SUFFIX=<account-id-or-random>
BUCKET=spec-server-tfstate-$SUFFIX
LOCK=spec-server-tflock

# State bucket: versioned + encrypted + public access fully blocked.
aws s3api create-bucket --bucket "$BUCKET" --region "$REGION"
aws s3api put-bucket-versioning --bucket "$BUCKET" \
  --versioning-configuration Status=Enabled
aws s3api put-bucket-encryption --bucket "$BUCKET" \
  --server-side-encryption-configuration \
  '{"Rules":[{"ApplyServerSideEncryptionByDefault":{"SSEAlgorithm":"AES256"}}]}'
aws s3api put-public-access-block --bucket "$BUCKET" \
  --public-access-block-configuration \
  BlockPublicAcls=true,IgnorePublicAcls=true,BlockPublicPolicy=true,RestrictPublicBuckets=true

# Lock table: on-demand billing (no idle cost), key `LockID`.
aws dynamodb create-table --table-name "$LOCK" \
  --attribute-definitions AttributeName=LockID,AttributeType=S \
  --key-schema AttributeName=LockID,KeyType=HASH \
  --billing-mode PAY_PER_REQUEST \
  --tags Key=project,Value=spec-server Key=managed-by,Value=cli \
         Key=transient,Value=false Key=owner,Value=<owner>
```

> The state bucket + lock table are intentionally NOT managed inside the root
> module that uses them. Do not import them.

## Initialise Terraform (partial backend config)

`terraform/backend.tf` is a **partial** config — no bucket/key/region/table are
hardcoded. Copy the example, fill it in, and init:

```bash
cd terraform
cp backend.hcl.example backend.hcl          # gitignored
cp terraform.tfvars.example terraform.tfvars # gitignored
# edit both

export AWS_PROFILE=spec-server-infra
terraform init -backend-config=backend.hcl
```

## Plan / apply (deploy-coordinator only)

```bash
export AWS_PROFILE=spec-server-infra
terraform plan -out tfplan   # review EVERY change, especially data-table drops
terraform apply tfplan       # deploy-coordinator / human only
```

Never auto-apply changes that destroy or replace durable resources — the
DynamoDB data tables carry `prevent_destroy` + PITR and must never be dropped
silently.

### Agent marker rollout (9e76b046)

The `spec-agents` marker group (`aws_cognito_user_group.agents`, precedence 120) is code only until
applied. Order matters:

1. Deploy the code with `AUTH_REQUIRE_AGENT_GROUP` off (the default). That is safe whether or not the
   group exists.
2. Create the group (aws-infra): `terraform apply -target='aws_cognito_user_group.agents'`.
3. Mark existing agents: run `scripts/backfill_agents.py` as a dry run, then with `--apply`. `--apply`
   exits 2 on any UNRESOLVED or REVIEW verdict, or while the group is missing. Besides the roster and the
   enrolment table it sweeps the pool for agent-domain users on neither list, because a redeemed enrolment
   row is removed by the table's TTL within hours. Those are REVIEW until you check each by hand and name it
   with `--confirm-swept <username>`: the domain alone never proves an agent (an open-invite self-signup can
   pick an agent-domain address and is auto-verified). Clearing each REVIEW kind (step 5 needs `REVIEW: 0`):
   - a swept user that IS an agent: `--confirm-swept <username>`;
   - a swept user that is NOT an agent: mark the person `spec-humans` (approve with `"human": true`, or
     `scripts/backfill_humans.py`), after which it shows as SKIP on every run; or `--reject-swept <username>`,
     which is NOT remembered: pass the same names on every later run, the step-5 gate dry run included;
   - a swept user with an unverified e-mail (rewritten?): `--confirm-swept` does not apply; investigate, then
     fix or disable the account, or `--reject-swept` it once you have established it is not an agent;
   - a swept user you rejected that still holds `spec-agents`: remove it from `spec-agents` by hand (the
     script never removes groups);
   - an agent alias on a user carrying `spec-humans`/`spec-clients`, or a user holding both the agent marker
     and a human/client marker: decide by hand and remove the wrong group;
   - a marker member that is neither on an agent list nor on the agent domain: remove it from `spec-agents`
     unless it is an agent, in which case add it to the roster;
   - UNRESOLVED (a roster entry or redeemed enrolment with no pool user under its alias): fix the roster
     entry's `username` in the agent-credentials secret, or remove the stale roster entry or enrolment row.
4. Watch the logs for `agent_marker: fallback` WARNING lines. Agents' access tokens carry the groups they
   had when minted (`access_token_validity` is 1 h), so the lines only stop once every agent has
   re-authenticated after the backfill. Any that remain after that are unmarked identities: investigate.
5. **Gate before the flip, all three required** (an idle agent writes no log line, so step 4 alone is not
   enough):
   - a fresh `scripts/backfill_agents.py` dry run shows `ADD: 0`, `REVIEW: 0` and `UNRESOLVED: 0`;
   - at least 60 minutes have passed since the last `--apply`;
   - the most recent `agent_marker: fallback` line is more than an hour old.
6. Flip the switch through Terraform only (aws-infra / deploy-coordinator): set
   `auth_require_agent_group = true` (`infra/terraform/variables.tf`, wired to `AUTH_REQUIRE_AGENT_GROUP`
   in `lambda.tf`) and run the reviewed plan/apply. Never use `aws lambda update-function-configuration
   --environment`: it replaces the whole environment map (an API outage), and any flip made outside
   Terraform is reverted by the next apply. After the flip an unmarked agent gets 403 "This token does not
   carry the agent marker group..." and should re-authenticate.

After the flip, an agent that is blocked, unblocked and re-approved has lost its marker (block strips it), so its
telemetry 403s until `scripts/backfill_agents.py --apply` marks it again (with `--confirm-swept` if its enrolment
row has expired).

Rollback: set `auth_require_agent_group = false` and plan/apply. The group and its members can stay (they
grant nothing). Never destroy `aws_cognito_user_group.agents` while the switch is on: that drops every
membership and every agent's telemetry then 403s. Reverting the code alone is safe.

### Client group rollout and the client alarms (aece19bb, ae2e0b02)

`aws_cognito_user_group.clients` (`spec-clients`) is created only after its alarms exist:

1. Apply the alarms (aws-infra / deploy-coordinator): `terraform apply
   -target='aws_cloudwatch_log_metric_filter.client_alarms' -target='aws_cloudwatch_metric_alarm.client_alarms'
   -target='aws_cloudwatch_metric_alarm.client_scope_bypass'`
   (`infra/terraform/client_alarms.tf`; every alarm goes to the cost-alerts topic, about $0.10/month each).
   Keep it targeted: an untargeted apply also creates `spec-clients` (step 3) before the alarms are proven. One
   targeted apply is quota-safe in any order, since no client filter uses regex, so the 5-regex-filter limit can
   only be approached by the old v2 filters it destroys.
2. Confirm the group is absent or empty in the live pool:
   `aws cognito-idp list-users-in-group --user-pool-id "$COGNITO_USER_POOL_ID" --group-name spec-clients`
   (`$COGNITO_USER_POOL_ID` from the gitignored `.env`). `ResourceNotFoundException` means the group is absent,
   which passes; an empty `Users` list also passes. Any member gets 404 on every route, admins included.
3. Only then `terraform apply -target='aws_cognito_user_group.clients'`.

Runbook, one line per alarm (each alarm's description carries the same text):

- **`spec-server-dev-client-confined`**: a `spec-clients` token hit a non-portal route (`client_confined endpoint=...
  method=...` WARN line). A staff user is in `spec-clients` by mistake: remove them from the group and have them
  sign in again (groups apply only at token refresh, within 1 h). A real client can trip it too: `endpoint=None` is
  an unrouted URL (a typed or stale link), so one hit is not proof. Repeated hits on a portal page are a portal UI bug.
- **`spec-server-dev-client-scope-bypass`**: `client_event` = `client_unscoped_read`, `client_storage_denied` or
  `client_scope_unused`, billing reads excepted (metric math: all refusals minus billing). A portal route bypassed
  the scoped-read facade and a client got a 404 (nothing leaked). The log line's `read`/`endpoint` names the route.
- **`spec-server-dev-client-billing-denied`**: the same refusal with `read` = `client_billing_inputs`. The client's
  billing summary returned 404. Fix the billing route's scope.
- **`spec-server-dev-client-history-unknown`**: a client read found no client-attach marker and showed no history.
  Run `scripts/backfill_client_markers.py` (dry run, then `--apply`).
- **`spec-server-dev-client-audit-refused`** (highest priority; email only, to the shared cost-alerts inbox; there is
  no pager): `client audit Put refused (entry <id>)` or `rate audit Put refused (entry <id>)`. A portal-settings or
  rate write was not saved because its audit row was refused. Look the entry up before anyone retries; never disable
  this alarm. Both lines are on `main` (`app/storage/dynamo.py`).

Every emitter is on `main` (b3082f4). **Re-run the pattern check whenever an emitter's format changes** (read-only):
`aws logs test-metric-filter --filter-pattern "<pattern>" --log-event-messages "<line>"` for each filter in
`client_alarms.tf`, against one genuine line per event copied from the emitter and the forgeries that file lists. Every
genuine line must match and no forgery may.

Every pattern is a **space-delimited, positional** pattern anchored to the Lambda TEXT log prefix
(`[LEVEL]\t<ts>\t<request-id>\t`): field 1 is the level, field 4 the first token of the message. It is never a JSON
field pattern, because a raw JSON object at the end of a caller-influenced text line forges those. **It is never a
`%regex%` either: CloudWatch Logs allows at most 5 regex metric filters per log group**, and v2 hit
`LimitExceededException` at 8 in wave 26. Do not add a regex filter to the API log group without counting the regex
filters already on it (`aws logs describe-metric-filters`, any pattern containing `%`). Keep `ts="20*Z"` and
`rid="*-*-*-*-*"` in every pattern: without them the runtime's own `[ERROR] <Type>: <message>` line forges the alarm.
If the function ever moves to JSON log format they stop matching, so redo them in the same change.

### 412 alarms on the ETag-guarded routes (f62c125e)

`infra/terraform/etag_alarms.tf` filters the API Gateway access-log group (JSON field patterns, forgery-proof) into
four metrics and raises two alarms to the cost-alerts topic (about $1/month in all):

- **`<name_prefix>-etag-412-project-folders`** (`spec-server-dev-...` in this stack): at least 3 and more than half (strict
  `> 0.5`) of the last hour's `PUT /me/project-folders` writes returned 412. A few 412s are normal lost races (the UI retries
  each one, so a two-writer race hour reads at most 0.5 and the `>= 3` guard keeps it out; 0.75 had missed the 28 Nov
  13:00 regression hour at 0.6, task 9b8b8f02); nearly all failing means If-Match handling regressed. 3+ simultaneous
  writers (e.g. three stale tabs), a rebase-conflict give-up, or a retry crossing the hour boundary can also read above
  0.5 and page. To tell a race from a regression, make one round trip through the public hostname (Cloudflare is in the
  path, where 6496d010 broke). GET `/api/v1/me/project-folders` with `curl --compressed`, then PUT `{"folders": <the GET's
  folders>}` (not the whole GET body: that is a 422) with `If-Match: W/"v<n>"`, where `<n>` is from the GET's ETag. Send
  the weak form yourself even if the ETag came back strong: Cloudflare weakens it only when it compresses, and it may not
  compress a small body, so echoing a strong tag would not exercise the 6496d010 path. Keep the bearer token out of the
  command line, shell history, logs and tickets (e.g. `curl -H @<0600 file>`; AGENTS_API.md, "Authenticating to the
  deployed server"). A 412 on two fresh GET-then-PUT round trips (your own open tab may save in between) means If-Match
  handling regressed. A 200 means the hour was contention, which shows in the access log as 412s followed within seconds
  by a 200 on the same path. The no-op PUT bumps your own folder version, so it may cost one of your own open tabs one
  extra 412.
  6496d010 was Cloudflare weakening the response ETag to `W/"v<n>"`, the client echoing it back, and the server not stripping `W/`.
  Look first at `app/helpers.py` `expected_version_from_request` (shared by both routes), then `app/blueprints/me.py`.
  Filter the access-log group on `status` 412 for the path.
- **`<name_prefix>-etag-412-task-mutations`**: the same, but it keeps the 0.75 threshold (`>=`), for the routes that honour If-Match: `PATCH /projects/<slug>/tasks/<ident>`
  and `POST .../tasks/<ident>/complete|release|status` (look at `app/blueprints/tasks.py` after the helper). Notes, relations,
  renew, claim-next, commits and DELETE are excluded from the denominator. Requests sent without If-Match (it is optional)
  still count, so this alarm is less sensitive than the folders one. Separate alarm so agent traffic cannot mask a folders-only regression.

Deploy: apply TARGETED only (`-target=aws_cloudwatch_log_metric_filter.etag -target=aws_cloudwatch_metric_alarm.etag_412_share`,
expect 6 to add), because an untargeted plan currently carries unrelated drift. Once the f62c125e alarms exist,
the 9b8b8f02 threshold change is 1 in-place change (the folders alarm only; the task alarm shows no change); applied
together with f62c125e it is still 6 to add.

The ratio is the 412 share of (412 + 2xx), not 412 over 2xx, so it stays in [0,1]. **Re-run the pattern check whenever the
`access_log_settings` format in `apigw.tf` changes** (read-only): `aws logs test-metric-filter --filter-pattern "<pattern>"
--log-event-messages "<line>"` for each pattern in `etag_alarms.tf`, one genuine line each plus the forgeries listed in its header.

## Prod hardening (AUTH-8): Cognito MFA + advanced security

The human sign-in path (native WebAuthn passkeys / email-OTP spoken straight to
the cognito-idp JSON API — the Hosted UI and the OAuth Authorization-Code flow
were removed in db3f4963) can be hardened for prod via a single toggle. In the
**prod** `terraform.tfvars`:

```hcl
enable_mfa = true
```

This does two things (both OFF by default so dev/local stays frictionless and
cost-free):

- Sets the user pool `mfa_configuration = "OPTIONAL"` with TOTP
  (`software_token_mfa_configuration`). **OPTIONAL** (not `ON`) is deliberate: it
  lets existing users keep signing in while they enroll a TOTP authenticator,
  rather than locking out everyone who has not yet registered a factor. TOTP
  only — no SMS, so no per-message SNS cost.
- Sets `advanced_security_mode = "ENFORCED"` (adaptive / compromised-credential
  risk detection). This is billed **per monthly active user** under the Cognito
  "Plus" feature plan, so keep it on for prod only.

The M2M `client_credentials` agents use the machine flow and never receive an
MFA challenge — they are unaffected by `enable_mfa` regardless of its value.

## Offline checks agents may run

```bash
cd terraform
terraform fmt -recursive
terraform init -backend=false   # no backend, no creds, no network state
terraform validate
```

## Files

| File                      | Purpose                                                        |
| ------------------------- | ------------------------------------------------------------- |
| `versions.tf`             | Terraform + provider version pins (`aws ~> 5.0`, random, archive). |
| `backend.tf`              | S3 + DynamoDB remote-state backend (partial config).          |
| `backend.hcl.example`     | Template for the gitignored `backend.hcl`.                    |
| `providers.tf`            | AWS provider + `default_tags` (mandatory tag set); us-east-1 alias for ACM/CloudFront. |
| `variables.tf`            | Inputs + the merged `tags` local.                            |
| `budgets.tf`              | AWS Budgets + Cost Anomaly Detection + SNS alerts.           |
| `main.tf`                 | Stack overview + module boundaries for INFRA-2..6 / AUTH-1.   |
| `outputs.tf`              | Region, account, budget ARN, alerts topic ARN.               |
| `terraform.tfvars.example`| Template for the gitignored `terraform.tfvars`.              |

## Tagging (mandatory)

Every resource carries `project=spec-server`, `owner`, `managed-by`
(`terraform`|`cli`), `transient` (`true`|`false`). Transient resources also carry
`expiry` (UTC ISO) and optionally `protect=true`. The durable module applies the
first four via provider `default_tags`. Never tag the state bucket, lock table,
data tables, or the reaper itself `transient=true`.

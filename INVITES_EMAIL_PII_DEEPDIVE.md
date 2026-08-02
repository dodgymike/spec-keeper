# INVITES_EMAIL_PII_DEEPDIVE — SEC-FIX-18

**Task:** `2eeb98eb-44ac-4076-8e72-735a41b5c18a` (SEC-FIX-18, P1) · owner `deep-diver`
**Status of this document:** DESIGN ONLY. Nothing was implemented. No `.tf`, `.py` or config file
was edited; no `terraform` command and no mutating `aws` call was run.
**Date:** 2026-08-02 · Region `eu-west-1` · Account `$AWS_ACCOUNT_ID`

> **Baseline caveat — read this first.** The worktree this investigation ran in
> (`agent-ae64fbe22d13c4b93`) is at `51f1bac`, which is **behind `main` (`830f7c3`)**. `main`
> contains SEC-FIX-15 (`bc4d593`) and the SIGNUP_PEPPER footgun removal; the worktree does not.
> **Every code/Terraform citation below is against `main`**, cross-checked against live AWS.
> Reading these files from a stale worktree will show different content and different line numbers.

> **Citation convention.** Citations are by **file → symbol / resource name**, not bare line
> numbers. The task brief itself cited `app/blueprints/admin.py:174` and `:1225`; on `main` the
> actual sites are `:175` and `:1249`. Line numbers in this repo rot, and that rot has already
> produced a false security status once (see §6, the SIGNUP trap).

---

## 1. Symptom

The dedicated invites store `spec-server-dev-invites` holds a **reversible identifier for a human's
email address** and is encrypted with the **shared AWS-managed** DynamoDB key rather than a
dedicated customer-managed CMK.

Two distinct, compounding weaknesses:

1. **Unsalted, un-peppered SHA-256 over an enumerable address space.** `email_binding` is
   `sha256(lower(strip(email)))`. Email addresses are low-entropy and enumerable. Anyone who can
   read the table (a `Scan`, a PITR restore, a support export) can dictionary-attack every
   plausible address offline at negligible cost. The hash is one-way in the cryptographic sense
   and *not* one-way in the threat-model sense.
2. **Shared AWS-managed key.** `alias/aws/dynamodb` gives no independent key policy, no
   per-store CloudTrail attribution, and no "disable one key to revoke this dataset" lever — the
   exact three properties SEC-FIX-15 bought for the sibling signups table.

A third weakness the task brief did not mention, found during the trace (§4): a **second** unsalted
email hash, `used_email_hash`, is written into the same table by the PreSignUp Lambda and is
**never read by anything**. It is pure PII residue.

The docstring in `app/schemas.py` → `InviteIn.email` (`"The address itself is never stored — only
its SHA-256 hash (email_binding)."`) is *literally true and materially misleading*: it presents
hashing as the privacy control, when for an enumerable input an un-peppered hash is a reversible
encoding.

---

## 2. Evidence table

| # | Claim | Citation (file → symbol / resource) | What I actually observed |
|---|---|---|---|
| E1 | The invites table's ONLY key is `code_hash`. **No GSI, no LSI.** | `infra/terraform/invites.tf` → `resource "aws_dynamodb_table" "invites"` (`hash_key = "code_hash"`; a single `attribute` block for `code_hash`; no `global_secondary_index` / `local_secondary_index` block anywhere in the file) | Confirmed in Terraform **and live**: `describe-table` returned `Keys=[{code_hash,HASH}]`, `Attrs=[{code_hash,S}]`, `"GSI": null`, `"LSI": null`. |
| E2 | `email_binding` is therefore a **plain, schema-less attribute** — NOT a key. | Same resource; the file's own comment: *"Only the key attribute is declared; every other attribute (status, **email_binding**, approved, created_at, expires_at) is schema-less."* | Confirmed. `email_binding` appears in no `AttributeDefinitions` live. |
| E3 | The invites table is on the **AWS-managed** key, not a CMK. | `infra/terraform/invites.tf` → `aws_dynamodb_table.invites` → `server_side_encryption { enabled = true }` with **no** `kms_key_arn` | Live `describe-table`: `SSEType: KMS`, `KMSMasterKeyArn: .../key/12b4a774-2270-4519-a9aa-75e8cd97f202`. `kms describe-key` on that id → `"KeyManager": "AWS"`, description *"Default key that protects my DynamoDB data when no other key is defined"*; `kms list-aliases --key-id` → **`alias/aws/dynamodb`**. Task premise CONFIRMED. |
| E4 | The sibling signups table IS on a customer-managed CMK. | `infra/terraform/signups.tf` (on `main`) → `resource "aws_kms_key" "signups"` + `resource "aws_kms_alias" "signups"` (`alias/${local.name_prefix}-signups`), referenced by `aws_dynamodb_table.signups` → `server_side_encryption { kms_key_arn = aws_kms_key.signups.arn }` | Live: signups table `KMSMasterKeyArn .../key/4d43b250-6ea4-4a5f-8568-c71e73e9b253`; `list-aliases` → **`alias/spec-server-dev-signups`**; `describe-key` → `"KeyManager": "CUSTOMER"`. Task premise CONFIRMED. |
| E5 | `email_binding` is WRITTEN by the API Lambda in **two** places. | `app/blueprints/admin.py` → `InvitesCollection.post` (`item["email_binding"] = _hash(email)`) and `app/blueprints/admin.py` → `_provision_signup` (`"email_binding": _hash(_norm_email(email))`) | Confirmed on `main` at `:175` and `:1249` (brief said `:174`/`:1225` — rotted). Both call the same module-local `_hash`. |
| E6 | The hash function is plain SHA-256, explicitly documented as un-peppered. | `app/blueprints/admin.py` → `_hash` | Docstring: *"The code carries 128 bits of entropy, so a plain (un-peppered) hash is sufficient."* **The reasoning is correct for the 128-bit CODE and simply does not transfer to the EMAIL** — but one `_hash` serves both. This is the root of the bug. |
| E7 | `email_binding` is COMPARED FOR EQUALITY by a **different component** — the PreSignUp Lambda. | `infra/terraform/presignup_lambda/handler.py` → `_burn` → `ConditionExpression="… AND (attribute_not_exists(email_binding) OR email_binding = :eb)"`, with `:eb = _hash(_norm_email(email))` from that file's own `_hash` | Confirmed. This is a **vendored, independent copy** of the hash function with its own docstring repeating the same 128-bit-code rationale. |
| E8 | The only *other* reader treats it as a **boolean presence check**, never comparing the value. | `app/blueprints/admin.py` → `InvitesCollection.get` → `"email_bound": bool(it.get("email_binding"))` | Confirmed. Value never returned to a client, never compared. |
| E9 | A **second** unsalted email hash, `used_email_hash`, is written and **never read**. | `infra/terraform/presignup_lambda/handler.py` → `_burn` → `UpdateExpression="SET #s = :used, used_at = :now, used_email_hash = :eb"` | Repo-wide grep for `used_email_hash` across `*.py`/`*.tf`/`*.ts`/`*.tsx` returns exactly 3 hits: the write, its docstring, and one test assertion (`tests/test_presignup.py`). **Zero production readers.** |
| E10 | The PreSignUp Lambda has **no pepper plumbing whatsoever**. | `infra/terraform/invites.tf` → `aws_lambda_function.presignup` → `environment { variables = { INVITES_TABLE = … } }` | Live `get-function-configuration --query 'keys(Environment.Variables)'` on `spec-server-dev-presignup` → **`["INVITES_TABLE"]`** and nothing else. (Values were never printed.) |
| E11 | The PreSignUp role has **only** `dynamodb:UpdateItem` + logs. **No KMS. No Secrets Manager.** | `infra/terraform/invites.tf` → `data "aws_iam_policy_document" "presignup_permissions"` (sids `BurnInvite`, `OwnLogGroup`) | Live `get-role-policy` on `spec-server-dev-presignup-exec` → exactly two statements: `BurnInvite: dynamodb:UpdateItem`, `OwnLogGroup: logs:*`. **This is the CMK move's blast radius (§7).** |
| E12 | The app Lambda's invites grant likewise has **no KMS statement**. | `infra/terraform/invites.tf` → `data "aws_iam_policy_document" "app_invites_access"` → sid `AppManageInvites`: `PutItem`, `GetItem`, `Scan` only | Confirmed in Terraform. |
| E13 | Live record count: **4 total, all 4 email-bound, 2 active-and-bound, 2 carrying `used_email_hash`.** | live `dynamodb scan --select COUNT` (read-only) | `Count=4`; `attribute_exists(email_binding)` → `Count=4`; `attribute_exists(email_binding) AND status='active'` → `Count=2`; `attribute_exists(used_email_hash)` → `Count=2`. `TableSizeBytes=992`. **The re-key blast radius is 2 live records.** |
| E14 | Switching DynamoDB SSE to a CMK is an **in-place `UpdateTable`, not a replace** — proven in this very repo. | `bc4d593` (SEC-FIX-15) commit message + `DECISIONS.md` → *"SEC-FIX-14 / SEC-FIX-15 / SEC-FIX-13 — signup-queue infra hardening (2026-07-25)"* | Commit body: *"In-place UpdateTable SSE swap (no replace/destroy) … No data-bearing resource replaced."* DECISIONS.md: *"repoint the signups table SSE at it via an in-place DynamoDB `UpdateTable` (**plan showed `~ update in-place`, 0 destroy**)"*. Same provider constraint (`infra/terraform/versions.tf` → `hashicorp/aws ~> 5.0`), same account, applied live. |
| E15 | The invites table carries BOTH destroy guards. | `infra/terraform/invites.tf` → `aws_dynamodb_table.invites` → `deletion_protection_enabled = true` and `lifecycle { prevent_destroy = true }` | Live `describe-table` → `DeletionProtectionEnabled: true`. These are a **tripwire, not an obstacle** — see §7. |
| E16 | Invites has PITR on, so old ciphertext/hashes survive the change window. | `infra/terraform/invites.tf` → `aws_dynamodb_table.invites` → `point_in_time_recovery { enabled = true }` | Confirmed in Terraform. Relevant to rollback AND to the residual-exposure note in §10. |

### Commands run (all read-only)

```
aws sts get-caller-identity                     # $AWS_ACCOUNT_ID, user/feeds.deployer
aws dynamodb describe-table --table-name spec-server-dev-invites
aws dynamodb describe-table --table-name spec-server-dev-signups
aws dynamodb scan --table-name spec-server-dev-invites --select COUNT [--filter-expression ...]
aws kms describe-key / list-aliases --key-id <both keys>
aws lambda get-function-configuration --query 'keys(Environment.Variables)'   # KEYS ONLY
aws iam get-role-policy --role-name spec-server-dev-presignup-exec
```

`--select COUNT` returns only a count; no item, no attribute value, no email hash was retrieved or
printed. Lambda environments were queried with `keys(...)` so **no environment value (including any
pepper or secret) was ever fetched or displayed**.

---

## 3. Q1 — Is `email_binding` a key attribute? **NO.** (CONFIRMED)

`email_binding` is a **plain, schema-less attribute** on a table whose sole key is `code_hash`,
with **no GSI and no LSI** (E1, E2 — confirmed both in Terraform and against the live table).

**This is the single most important finding in the document, because it makes SEC-FIX-18
categorically less dangerous than the signup pepper hazard it resembles.**

| | Signups (`f63fe523`) | Invites (SEC-FIX-18) |
|---|---|---|
| Role of the hash | **Partition key** — `pk = SIGNUP#<email_hash>` | Plain attribute |
| Effect of changing the hash fn | Every existing record becomes **unreachable** — you cannot even `GetItem` it, because you can no longer construct its key. Orphaned. | Every record stays **fully reachable** by `code_hash`. Readable, listable, updatable, deletable. |
| What actually breaks | Retrieval | Only one **equality comparison** inside one `ConditionExpression` |
| Cutover class | Data migration (re-key / backfill / dual-read) | Config change + invalidate-and-re-mint |

Re-keying `email_binding` **orphans nothing**. It invalidates a *lookup comparison*. Those two
need — exactly as the brief anticipated — completely different cutovers, and the invites one is
the cheap one.

---

## 4. Q2 — Every call site, and what breaks the instant the hash changes

**Writers (both in the API Lambda, `spec-server-dev-api`):**

| Site | Symbol | Writes |
|---|---|---|
| W1 | `app/blueprints/admin.py` → `InvitesCollection.post` | `email_binding` (when the admin supplies an `email`) |
| W2 | `app/blueprints/admin.py` → `_provision_signup` | `email_binding` (always — minting the approved-signup invite) |

**Writer (in the PreSignUp Lambda, `spec-server-dev-presignup`):**

| Site | Symbol | Writes |
|---|---|---|
| W3 | `infra/terraform/presignup_lambda/handler.py` → `_burn` | `used_email_hash` (on every successful burn) |

**Readers:**

| Site | Symbol | How it reads | Breaks on hash change? |
|---|---|---|---|
| R1 | `infra/terraform/presignup_lambda/handler.py` → `_burn` | **Equality**, inside the atomic burn `ConditionExpression`: `(attribute_not_exists(email_binding) OR email_binding = :eb)` | **YES — this is the only thing that breaks.** |
| R2 | `app/blueprints/admin.py` → `InvitesCollection.get` | **Presence only**: `bool(it.get("email_binding"))` → `email_bound` | No. Immune to the hash function. |
| R3 | *(none)* — `used_email_hash` | — | No reader exists (E9). |
| R4 | UI (`ui/**`) | — | Repo-wide grep over `*.ts`/`*.tsx` for `email_binding` / `used_email_hash`: **zero hits.** The UI never sees it. |

### The exact failure mode

Change the hash function on the mint side only, and any **pre-existing, `status=active`,
email-bound** invite becomes permanently unredeemable: the invitee presents a valid code, `_burn`'s
condition fails on the `email_binding = :eb` clause, DynamoDB raises
`ConditionalCheckFailedException`, and `_burn` converts it to `InviteError`. `handler` then raises
the deliberately **generic** message:

> `"Signup is invite-only. Your invite code is invalid or has expired."`

That genericity is a *deliberate anti-enumeration property* of the design (the handler docstring:
*"Every rejection — missing, used, expired, or e-mail-mismatched invite — surfaces as the SAME
generic message, so there is no enumeration oracle"*). During a botched cutover it becomes an
**anti-debugging property**: a lockout is indistinguishable from a legitimate rejection, at the
user, in the logs, and in CloudWatch. There is no signal that says "your pepper is mismatched."

**Live blast radius: 2 records** (E13) — the 2 `active` + email-bound invites. The other 2 are
already `used` and unredeemable regardless.

**Latent landmine — direction of failure is asymmetric.** Pepper the **PreSignUp** side first and
you break *all* email-bound invites, including newly minted ones — a total signup outage. Pepper
the **mint** side first and you break only the 2 pre-existing rows, and only until they are
re-minted. **Order matters: if the two components are ever deployed out of lockstep, deploy the
PreSignUp side LAST.** Better still, use a dual-accept window (Option B2) so ordering cannot
matter at all.

---

## 5. Q3 — How many live invite records exist? **4 total; 2 in the blast radius.**

Measured, not guessed (E13, read-only `scan --select COUNT` against `spec-server-dev-invites`,
`eu-west-1`, account `$AWS_ACCOUNT_ID`):

| Query | Count |
|---|---|
| All items | **4** (`TableSizeBytes` 992) |
| `attribute_exists(email_binding)` | **4** — every single invite is email-bound |
| `attribute_exists(email_binding) AND status = 'active'` | **2** ← **the cutover blast radius** |
| `attribute_exists(used_email_hash)` | **2** |

`describe-table`'s `ItemCount` (4) agreed with the scan, so there is no stale-metadata ambiguity.

**Implication that should drive the decision:** this is a **2-record** cutover. Any option whose
engineering cost exceeds "re-mint two invites" is over-engineered. A dual-read window, a backfill
script, a migration number, a DynamoDB Streams re-hasher — all of that machinery is being
considered to preserve **two rows** that an admin can regenerate with two API calls.

*Bound on this evidence:* counts are a point-in-time snapshot (2026-08-02). Invites carry a ~14-day
TTL, so the population turns over; the count should be re-taken immediately before any cutover.
It is very unlikely to grow by an order of magnitude — this is a hand-operated invite flow.

---

## 6. Q4 — Which COMPONENT computes `email_binding`? **Two of them, and that is the whole problem.**

The brief warns about a specific trap: on the SIGNUP side, only the **worker**
(`infra/terraform/signup_worker_lambda/signup.py` → `email_hash`) computes the hash, and a previous
security review wrongly attested that control from the **API Lambda's** environment.

I checked whether that trap applies here. **It does not — the INVITES situation is the mirror
image, and it is worse.**

- **SIGNUPS:** one computing component (the worker). `main` has since made this explicit and
  removed the decorative var — `infra/terraform/lambda.tf` now carries the comment *"NO
  SIGNUP_PEPPER HERE, DELIBERATELY. `email_hash()` is computed in exactly ONE place — the signup
  worker … a pepper on this function was dead config AND a footgun."* Live confirmation: the API
  Lambda's env key list contains **no** `SIGNUP_PEPPER` (E-check, keys only); the worker's does.
- **INVITES:** **two** computing components, in **two separate Lambda functions**, with **two
  independently vendored copies** of `_hash`:
  1. `spec-server-dev-api` → `app/blueprints/admin.py` → `_hash` — **writes** the binding (W1, W2).
  2. `spec-server-dev-presignup` → `infra/terraform/presignup_lambda/handler.py` → `_hash` —
     **verifies** the binding (R1).

There is no shared module, no import, no packaging link between them. They agree today only
because both are literally `hashlib.sha256(value.encode("utf-8")).hexdigest()`.

**Therefore, for INVITES, a pepper is a distributed-agreement problem, not a config toggle.** Both
functions must receive the *same* pepper value, and any divergence is silent (§4).

**Applying the brief's own discipline to my own claims:** the presence of an env var on a Lambda
proves the var exists on that function, not that a control works. So:

- I verified the PreSignUp Lambda's env is **exactly `["INVITES_TABLE"]`** (E10) — so there is
  today no pepper on the verifying component, and no plumbing to deliver one.
- I verified its **IAM role** grants only `dynamodb:UpdateItem` + logs (E11) — so it cannot read
  Secrets Manager and cannot use a KMS key. A Secrets-Manager-sourced pepper for this component is
  **a new IAM grant, not a config line**.
- I did **not** read, and will not read, any pepper value. Every Lambda env query used
  `keys(Environment.Variables)`.

**Adjacent live finding (NOT this task; flagged, not fixed).** `spec-server-dev-signup-worker` has
`SIGNUP_PEPPER` **present but empty** — verified by a length check that never printed the value
(result: `ABSENT-OR-EMPTY`). So signup email hashes are, right now, in production, **unsalted**.
`DECISIONS.md` tracks this as `SEC-FIX-15-PEPPER`, and `f63fe523` is the pepper-cutover hazard.
That is the *same* class of exposure as SEC-FIX-18 but on the harder (key-attribute) side. It
should not be bundled into this task, and SEC-FIX-18 should not be closed while a reader believes
it also covered signups.

---

## 7. Q5 — Does moving invites onto a CMK require REPLACING the table?

# **NO. A REPLACE IS NOT REQUIRED. THIS IS NOT A HARD STOP.**

Three independent lines of evidence:

1. **Empirical, in this repo, on this account, with this provider.** SEC-FIX-15 (`bc4d593`) did
   *exactly* this operation on the sibling signups table: added `kms_key_arn` to an existing
   `aws_dynamodb_table` that also had `prevent_destroy` + `deletion_protection_enabled`.
   `DECISIONS.md` records **"plan showed `~ update in-place`, 0 destroy"**, and the commit body
   records **"No data-bearing resource replaced."** It was applied live.
2. **Live end state.** `spec-server-dev-signups` is today on `alias/spec-server-dev-signups`
   (`KeyManager: CUSTOMER`) — the swap demonstrably completed (E4).
3. **Provider semantics.** `hashicorp/aws ~> 5.0` (`infra/terraform/versions.tf`);
   `server_side_encryption.kms_key_arn` is not `ForceNew` — it maps to the DynamoDB `UpdateTable`
   `SSESpecification` parameter. AWS re-encrypts in place; the operation is asynchronous
   (`SSEDescription.Status` passes through `UPDATING`) and the table stays available.

**`prevent_destroy` is a tripwire, not an obstacle.** If a future provider version *did* plan a
replace, `prevent_destroy = true` would make `terraform plan` **hard-fail** rather than quietly
destroy 4 invite rows. That is the desired behaviour and the reason not to remove it. The
non-negotiable gate is therefore procedural:

> **The plan output MUST show `~ update in-place` and `0 to destroy` for
> `aws_dynamodb_table.invites`. If it shows `-/+ must be replaced`, STOP — do not apply, do not
> touch `prevent_destroy`, and escalate.**

### The actual danger in (a) is IAM, not replacement

This is the landmine. Once the table is on a CMK, **every** principal touching it needs
`kms:Decrypt` + `kms:GenerateDataKey` on that key, or its calls fail with `AccessDenied`. Today
(E11, E12) **neither** invites principal has any KMS grant:

| Principal | Operation | KMS needed | Has it today? | Consequence if missed |
|---|---|---|---|---|
| `spec-server-dev-presignup-exec` (`presignup_permissions` → `BurnInvite`) | `UpdateItem` (burn) | `Decrypt` + `GenerateDataKey` | **NO** | **Every invite redemption fails.** `_burn` raises, `handler`'s bare-`except` **fails closed** → *"Signup could not be processed."* → **total signup outage**, and the generic-message design means it looks like ordinary invalid-code rejections. |
| `lambda_exec` (app role, via `app_invites_access`) | `PutItem` (mint), `GetItem`, `Scan` (list) | `GenerateDataKey` (+ `Decrypt` for read) | **NO** | Admins cannot mint or list invites; `_provision_signup` throws, leaving approved signups un-provisioned. |

SEC-FIX-15 solved precisely this for signups and is the template to copy: scoped to the one key
ARN, bounded by `kms:ViaService = dynamodb.<region>.amazonaws.com`, granted to **both** roles. Note
the asymmetry to watch: signups needed 2 grantees; **invites needs 2 as well, but one of them is a
role SEC-FIX-15 never touched** (`presignup-exec`). Copying the signups patch without adding the
PreSignUp grant produces the outage above.

**Ordering rule for (a): create the key and grant BOTH IAM policies FIRST, in a plan/apply that
precedes (or is at minimum in the same apply as) the table's SSE swap.** IAM is eventually
consistent; the SSE swap is not instantaneous either, so a brief overlap is tolerable, but
grants-after-swap is a live outage.

---

## 8. The fix, split into (a) and (b)

The brief's instinct is right: these are two different changes with two different blast radii, and
they should be two different tasks.

### (a) The CMK move — infra-only, **ships alone**

- **Touches:** `infra/terraform/invites.tf` only — add `aws_kms_key.invites` +
  `aws_kms_alias.invites` (`alias/spec-server-dev-invites`), set `kms_key_arn` on
  `aws_dynamodb_table.invites`, and add a scoped `kms:Decrypt`/`GenerateDataKey` statement
  (`ViaService=dynamodb`) to **both** `presignup_permissions` **and** `app_invites_access`.
- **Touches no application code.** No hash changes. No re-keying. No data migration.
- **Does it strand records?** No. At-rest encryption is transparent; item content is unchanged.
- **Can it ship alone? YES — and it should.** It is independent of the peppering decision, it is
  the lower-risk half, and it needs no owner decision beyond "yes". Nothing in (b) depends on it,
  and nothing in (a) depends on (b).
- **What it does and does not buy:** it buys key-policy isolation, rotation, CloudTrail
  attribution, and a revocation lever. **It does not make the hash any less reversible.** An
  attacker who can `Scan` the table (the app role can — sid `AppManageInvites`) reads *decrypted*
  items and is completely unaffected by (a). (a) hardens the at-rest/exfiltrated-backup path only.
  Shipping (a) alone and calling SEC-FIX-18 done would be a false status.

### (b) The peppering — the part that re-keys stored data

- **Touches:** `app/blueprints/admin.py` → `_hash` (or a new `_email_binding`),
  `infra/terraform/presignup_lambda/handler.py` → `_hash`/`_burn`, `app/config.py`, plus Terraform
  env wiring in **both** `infra/terraform/lambda.tf` (API) and `infra/terraform/invites.tf`
  (PreSignUp), plus a pepper source.
- **Blast radius:** the 2 live `active` email-bound invites (E13).
- **Not rollback-safe in the naive form:** once rows are re-minted under the new pepper, reverting
  the pepper invalidates *those*.

**Design note — keep the code hash and the email hash separate.** Today one `_hash` serves both the
128-bit invite code and the low-entropy email, in *both* components. The un-peppered rationale is
**correct for the code and wrong for the email**. The fix should split them into two named
functions (`_code_hash`, `_email_binding`) so a future reader cannot re-merge them. **Do not pepper
`code_hash`** — it is the partition key (E1), so peppering *it* would reproduce the f63fe523
orphaning hazard exactly, on a table where it currently does not exist. That is the single most
dangerous over-reach available in this task.

**Free PII reduction — `used_email_hash` (E9).** It is written on every burn and read by nothing.
Do not pepper it: **stop writing it**, and let TTL sweep the 2 rows that carry it. This removes an
entire reversible-PII attribute for a one-line deletion, with zero readers to break. (If an audit
trail of "which address burned this invite" is genuinely wanted, that is a new, deliberate
requirement — and it belongs peppered, or in the signups store, not accreted here.)

**Pepper delivery — the honest caveat.** The cheapest option matching repo precedent is a
Terraform-generated `random_password.invite_pepper` (mirroring
`infra/terraform/security_secrets.tf` → `random_password.signup_pepper`) injected as an env var
into both functions. That needs **no new IAM and no new Secrets Manager secret**. But be honest
about what it buys: a Lambda env var is readable by any principal with
`lambda:GetFunctionConfiguration`. **I demonstrated this incidentally — I could enumerate both
functions' env keys with a read-only role, and only chose not to fetch values.** So an env-var
pepper defeats the *table-dump / PITR-export / `dynamodb:Scan`* attacker (the actual threat model
here) and does **not** defeat an attacker who already has broad Lambda read. Secrets Manager moves
the boundary but costs a new secret plus a **new IAM grant on `presignup-exec`** (E11) plus a
cold-start fetch on the signup hot path. Also: a Terraform-generated pepper lands in `.tfstate` —
acceptable only because the state bucket is already the trust boundary for `random_password.signup_pepper`.

---

## 9. Cutover options for (b)

All four assume (a) has shipped or is shipping independently.

### Option B0 — Risk-accept and document; do (a) only

- **Destroy/replace?** No. **Strands records?** No. **Dual-read window?** No. **New IAM/secret?** No.
- **Rollback:** N/A.
- **Cost:** zero engineering.
- **Trade-off:** leaves reversible email PII in the table. Defensible-ish (`email_binding` is
  defence-in-depth — the real gate is the 128-bit code — and there are 4 records), but it does not
  close SEC-FIX-18, and it leaves the misleading `app/schemas.py` → `InviteIn.email` docstring
  standing. **If chosen, the docstring MUST be corrected and the task closed as risk-accepted, not
  fixed.** Also leaves `used_email_hash` accreting.

### Option B1 — Big-bang re-pepper + invalidate-and-re-mint  ← **RECOMMENDED**

Pepper both components in one coordinated deploy; accept that the 2 pre-existing active bound
invites stop working; re-mint them.

- **Destroy/replace?** No.
- **Strands records?** No — records stay fully reachable by `code_hash` (§3). It **invalidates 2
  bindings**, which is a different and much smaller thing.
- **Dual-read window?** No.
- **New IAM or secret?** With a Terraform `random_password` env-var pepper: **neither**. With
  Secrets Manager: a new secret **and** a new IAM grant on `presignup-exec` (E11).
- **Rollback:** revert the pepper env var on both functions → the 2 original invites work again,
  *provided* nothing was re-minted yet. After re-minting, roll forward (re-mint again), don't roll back.
- **Trade-off:** briefly, an invitee mid-flow gets a generic rejection with no diagnostic (§4). At
  a population of 2 hand-issued invites, that is a message to two people, not an incident.
- **Why it fits:** the cost of preserving the 2 rows exceeds the cost of re-creating them.

### Option B2 — Dual-accept window (accept old OR new hash), then narrow

Ship the PreSignUp condition as
`(attribute_not_exists(email_binding) OR email_binding = :eb_new OR email_binding = :eb_old)`;
mint only new-style; drop `:eb_old` after the ~14-day TTL has swept every old row.

- **Destroy/replace?** No. **Strands records?** No. **Dual-read window?** Yes, by construction.
- **New IAM or secret?** Same as B1 — but the PreSignUp Lambda must now compute **both** hashes,
  i.e. hold the pepper *and* retain the un-peppered path.
- **Rollback:** the cleanest of all options — during the window both hash generations are valid, so
  either component can be reverted independently with no user-visible effect. **It also removes the
  deploy-ordering hazard in §4 entirely.**
- **Trade-off:** requires a **second** deploy to remove `:eb_old`, and that second deploy is
  exactly the kind of follow-up that gets forgotten — leaving a permanent un-peppered acceptance
  path that silently negates the whole fix. It buys ordering-safety for a 2-row population.
- **Verdict:** correct engineering for a large table; **disproportionate here**, unless the owner
  wants zero-ordering-risk more than they want a single deploy. This is the credible alternative
  to B1 and the reason the decision in §11 is phrased as it is.

### Option B3 — Delete `email_binding` entirely

Remove the pin; rely on the 128-bit code plus the fact that the join link is emailed only to the
intended address.

- **Destroy/replace?** No. **Strands records?** No. **Dual-read window?** No. **New IAM/secret?** No.
- **Rollback:** re-add the attribute; old rows lack it and are treated as open invites.
- **Trade-off:** best possible privacy outcome (the PII simply stops existing) and the simplest
  code, but it **removes a real security control**: today a leaked/forwarded invite link cannot be
  redeemed by a different address. `_provision_signup` in particular relies on the pin so an
  approved signup's link can only be used by the approved person. **Not recommended** — this trades
  a confidentiality problem for an authorization problem.

### Option B4 (considered and REJECTED) — per-row random salt stored on the row

- Storing a random salt in the same item defeats precomputed rainbow tables but **not** the actual
  attack. Anyone with the dump has the salt; the address space is ~thousands of guesses per row;
  4 rows × a dictionary is still trivial. It looks like a fix and is not one.
- **Rejected.** The defence must be a key held **outside** the table (a pepper), which is precisely
  what B1/B2 do.

---

## 10. Recommendation

**Ship (a) now, as its own task, decoupled from (b).** It is in-place (E14), needs no owner
decision, and its only real risk — the two missing KMS grants (E11, E12) — is fully characterised
above and copies a proven in-repo template. Gate it on `~ update in-place / 0 to destroy`.

**For (b), take Option B1** (big-bang re-pepper + re-mint the 2 invites), with:
- `_hash` split into `_code_hash` / `_email_binding` in **both** components; **`code_hash` stays
  un-peppered** (it is the partition key — peppering it recreates the f63fe523 orphaning bug).
- The pepper delivered as a Terraform-generated `random_password` env var to **both**
  `spec-server-dev-api` and `spec-server-dev-presignup`, mirroring `random_password.signup_pepper`
  — no new secret, no new IAM.
- **`used_email_hash` no longer written at all** (E9 — zero readers; free PII removal).
- The `app/schemas.py` → `InviteIn.email` docstring corrected to stop presenting a bare hash as the
  privacy control.
- If the two components cannot be guaranteed to deploy together, **either** deploy PreSignUp last
  (§4) **or** fall back to Option B2.

**Rationale in one line:** re-keying costs 2 records that an admin can re-mint in two API calls, so
every mechanism designed to preserve them is more expensive and more failure-prone than the loss it
prevents.

**Residual exposure to state plainly when closing:** PITR is enabled on invites (E16), so
un-peppered `email_binding` values remain recoverable from the backup window even after (a) and (b)
ship. This is expected and acceptable — it ages out with the PITR window — but SEC-FIX-18 should
not be closed claiming the old hashes are gone.

---

## 11. THE DECISION I NEED FROM THE OWNER

> **For the peppering half (b): may we invalidate the 2 live email-bound invites and re-mint them
> (Option B1, one coordinated deploy), or do you require the no-lockout dual-accept window
> (Option B2, two deploys and a removal step that must not be forgotten)?**

(The CMK half (a) needs no decision — it is in-place, code-free, and I recommend it proceeds
immediately as a separate task.)

---

## 12. SPEC-ready task breakdown

Atomic tasks for the orchestrator / spec-keeper to add via
`POST /api/v1/projects/spec-server/tasks`. **`SPEC.md` is a GENERATED MIRROR — do not hand-edit.**
SEC-FIX-18 stays `in_progress` pending §11.

| # | Proposed task | Depends on | Chain |
|---|---|---|---|
| T1 | **SEC-FIX-18a — CMK for the invites table.** Add `aws_kms_key.invites` + `aws_kms_alias.invites` (`alias/spec-server-dev-invites`, rotation on, root-IAM-delegation policy per `aws_kms_key.signups`); set `kms_key_arn` on `aws_dynamodb_table.invites`. **Terraform only.** | — | aws-infra → reviewer → security |
| T2 | **SEC-FIX-18a-IAM — KMS grants for BOTH invites principals.** Add scoped `kms:Decrypt` + `kms:GenerateDataKey` (`ViaService=dynamodb.eu-west-1.amazonaws.com`, key ARN only) to `presignup_permissions` **and** `app_invites_access`. **Must land in the same apply as, or before, T1.** Missing the PreSignUp grant = total signup outage (§7). | — | aws-infra → reviewer → security |
| T3 | **Deploy wave for T1+T2.** Gate: plan MUST show `~ update in-place` / `0 to destroy` for `aws_dynamodb_table.invites`; if it shows replace, STOP and escalate. Post-apply smoke: mint an invite, list invites, redeem one end-to-end. | T1, T2 | deploy-coordinator |
| T4 | **SEC-FIX-18b — split `_hash` into `_code_hash` / `_email_binding` in BOTH components**, no behaviour change yet (`_email_binding` initially un-peppered). Pure refactor across `app/blueprints/admin.py` and `infra/terraform/presignup_lambda/handler.py`. Makes T6 a one-line change in two places. | — | feature-runner |
| T5 | **SEC-FIX-18b — stop writing `used_email_hash`.** Remove it from `_burn`'s `UpdateExpression`; update the docstring and `tests/test_presignup.py`. Zero production readers (E9). Independently shippable. | — | feature-runner |
| T6 | **SEC-FIX-18b — pepper `_email_binding` in both components** (`INVITE_PEPPER`; `app/config.py` + `random_password.invite_pepper`; env wiring in `lambda.tf` AND `invites.tf`). **`code_hash` stays un-peppered.** BLOCKED on the §11 decision. | §11, T4 | feature-runner |
| T7 | **Parity/lockstep test:** assert `admin._email_binding` and the PreSignUp handler's `_email_binding` produce identical output for the same pepper + address. This is the only mechanical defence against the silent divergence in §4/§6. | T4 | test-engineer |
| T8 | **Re-mint the invalidated invites** post-T6 deploy (count re-measured immediately before; 2 as of 2026-08-02). Notify the affected invitees. | T6 | deploy-coordinator |
| T9 | **Correct `app/schemas.py` → `InviteIn.email` docstring** — a bare SHA-256 over an enumerable address is not the privacy control. Required under B0 too. | — | documentation |
| T10 | **Re-assert `SEC-FIX-15-PEPPER` / `f63fe523`** with the live evidence in §6: `spec-server-dev-signup-worker`'s `SIGNUP_PEPPER` is **set but empty**, so signup email hashes are unsalted in production *today*. Separate task; must not be silently absorbed into SEC-FIX-18. | — | spec-keeper |

---

## 13. Cost / risk / rollback

**Cost.** One new CMK: **~$1/month** + ~$0.03 per 10k requests. At 4 items and a hand-operated
invite flow the request cost is effectively zero. DynamoDB per-request cost is unchanged
(`PAY_PER_REQUEST`). No new secret under the recommended pepper delivery ⇒ no Secrets Manager
charge. **Total ≈ $1/month.**

**Risk register.**

| Risk | Severity | Mitigation |
|---|---|---|
| KMS grant missed on `presignup-exec` → **every signup fails closed**, masked by the generic rejection message | **HIGH** | T2 before/with T1; post-apply end-to-end redemption smoke (T3) |
| Plan shows replace instead of in-place | Low (E14 disproves) | Hard gate in T3; `prevent_destroy` fails the plan rather than destroying data |
| Pepper diverges between the two components → silent, undiagnosable lockout | **HIGH** | T7 parity test; single Terraform variable feeding both env wirings; deploy PreSignUp last, or Option B2 |
| Someone peppers `code_hash` too → orphans every invite (the f63fe523 bug, newly introduced) | **HIGH** | T4's explicit split + an inline comment; reviewer gate |
| 2 invitees locked out during B1 | Low | Re-mint (T8); notify |
| Old hashes recoverable from PITR after the fix | Accepted | Ages out with the PITR window; stated at closure (§10) |

**Rollback.**
- **(a)** Revert `kms_key_arn` → another in-place `UpdateTable` back to `alias/aws/dynamodb`. **Do
  not delete or disable the CMK while any item is still encrypted under it** — disabling the key
  makes the table unreadable. Order: swap SSE back first, *then* schedule key deletion (30-day
  window per the signups precedent).
- **(b)** Revert the pepper env var on **both** functions — valid only until re-minting (T8) has
  occurred; after that, roll forward. Under Option B2 rollback is clean throughout the window.
- Both halves are revertible without data loss because **no record is ever orphaned** (§3) —
  everything remains addressable by `code_hash`.

---

## 14. What I could NOT verify, and why

1. **I did not run `terraform plan` for the invites CMK change.** Plan is technically read-only,
   but it requires the S3+DynamoDB state lock and could collide with a live agent, and the brief
   forbids implementation. So *"the invites SSE swap is in-place"* is an **inference** — a strong
   one, from the SEC-FIX-15 precedent applied to an equivalent resource with the same provider
   (E14) — **not a plan I observed**. This is precisely why T3 carries a hard plan gate.
2. **I could not read the Spec Server backlog or post task notes.** The deployed API returned
   `{"message":"Unauthorized"}` for both `2eeb98eb-…` and `f63fe523`; minting a token via
   `scripts/agent_token.py` requires the `spec-server-dev/agent-credentials` secret, which I am
   explicitly forbidden to read. The local dogfood server on `:8080` is **down** (`curl` exit 7,
   HTTP `000`). So the required `kind=report` / `kind=model` notes **could not be posted** — see
   the handback note at the end. My understanding of `f63fe523` and SEC-FIX-15 comes from the
   repo's `DECISIONS.md` and git history, not from the backlog itself.
3. **I did not read any pepper value.** Every Lambda env query used `keys(Environment.Variables)`.
   The one exception — establishing whether the worker's `SIGNUP_PEPPER` is empty — used a length
   check whose only output was the literal string `ABSENT-OR-EMPTY`. I therefore cannot state what
   any pepper *is*, only whether it is present/empty. That is sufficient for this design.
4. **I did not read any invite item.** All counts came from `--select COUNT`, which returns no
   attribute values. So I have **not** verified that the stored `email_binding` values are in fact
   `sha256(lower(strip(email)))` of real addresses — that is established from the **code** (E5–E7),
   not from the data.
5. **Counts are a point-in-time snapshot** (2026-08-02) of a TTL-swept table. Re-measure
   immediately before any cutover (T8).
6. **I did not verify the live API Lambda's deployed code matches `main`.** The env-var evidence
   (no `SIGNUP_PEPPER` on `spec-server-dev-api`) is consistent with `main`'s Terraform being
   applied, but I did not compare the deployed artifact hash to the repo. My **code** claims are
   claims about `main`, not proof about the running bundle.
7. **I did not check CloudTrail** for historical `Scan`/export activity against
   `spec-server-dev-invites` — so I cannot say whether the un-peppered hashes have ever actually
   been read by anyone. That would be the disproof/confirmation test for "has this been exploited",
   which is a separate question from "is it exploitable" (it is).
8. **Search bounds.** Call-site tracing was a repo-wide grep for `email_binding` and
   `used_email_hash` across `*.py`, `*.tf`, `*.ts`, `*.tsx`, `*.js`, `*.md`, excluding
   `node_modules`. A caller reaching these attributes via a computed/dynamic attribute name would
   not have been found — I saw no evidence of such a pattern, and DynamoDB attribute access here is
   all literal.

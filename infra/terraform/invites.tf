# invites.tf
# =============================================================================
# HA-2 — Invite-only human signup: the dedicated invites store + the Cognito
# PreSignUp burn Lambda.
#
# SELF-CONTAINED on purpose (its own variables + outputs). It reads only
# `local.name_prefix` / `local.tags` (variables.tf) and, to grant least-priv
# access, the app-Lambda execution role from iam.tf (READ reference, not an
# edit) — exactly as reaper.tf references sibling resources. Nothing is moved
# into variables.tf / outputs.tf / main.tf, so this stays merge-conflict-free
# with the parallel HA-3 pool work.
#
# IMPORTANT — this file does NOT edit cognito.tf. The PreSignUp trigger is wired
# on the pool at the passkey cutover by the parallel HA-3 agent / orchestrator,
# who reads the `presignup_lambda_arn` OUTPUT below. This file only grants
# `cognito-idp.amazonaws.com` permission to invoke the function (scoped to the
# pool ARN passed via var.cognito_user_pool_arn) so the wiring is ready.
#
# DEDICATED table (NOT the app single-table `${name_prefix}-app`): invites are an
# auth artifact, not a storage-abstraction entity. Key = code_hash: only the
# SHA-256 HASH of the 128-bit code is ever stored (never plaintext), so a table
# dump cannot recover a live code. On-demand billing, PITR, and a TTL attribute
# (`expires_at`, ~14d) garbage-collect spent/expired invites.
# =============================================================================

# ---------------------------------------------------------------------------
# Variables (scoped to HA-2; kept in this file on purpose)
# ---------------------------------------------------------------------------
variable "cognito_user_pool_arn" {
  description = <<-EOT
    ARN of the Cognito user pool that will invoke the PreSignUp Lambda. Passed in
    (rather than read from cognito.tf) so this file NEVER edits cognito.tf — the
    HA-3 pool cutover owns that file. Empty (default) skips the invoke permission
    so `terraform validate` passes before the pool ARN is known; wire it at the
    passkey cutover alongside the pool's pre_sign_up trigger = presignup_lambda_arn.
  EOT
  type        = string
  default     = ""
}

variable "invite_log_retention_days" {
  description = "CloudWatch retention (days) for the PreSignUp Lambda log group. Finite so logs never accrue cost forever."
  type        = number
  default     = 30
}

variable "invite_join_base_url" {
  description = <<-EOT
    Base URL the single-use invite JOIN link is built from. The API Lambda appends
    the literal path `/join?code=<code>` in two places — the admin invite-mint
    response (app/blueprints/admin.py:180) and the approve-a-signup email
    (app/blueprints/admin.py:1229).

    This one IS the SPA origin: /join is a real client-side route that renders
    outside the auth gate (ui/src/App.tsx:106 -> pages/JoinPage.tsx, which reads
    ?code at JoinPage.tsx:33), and CloudFront maps 404/403 -> /index.html
    (cloudfront.tf:301-304) so the deep link boots the SPA. Verified live
    2026-07-26: https://spec.elasticninja.com/join?code=... => 200 text/html.

    APP LAMBDA ONLY — the signup worker never reads this var (it does not build
    join links), so it is deliberately absent from signups.tf's worker env.

    Empty => the approve email carries an UNCLICKABLE relative link
    (`/join?code=`), which is the outage this default fixes. It was previously not
    wired in Terraform AT ALL, so app/config.py's ""-default was live in prod.
  EOT
  type        = string
  default     = "https://spec.elasticninja.com"
}

# ---------------------------------------------------------------------------
# Locals
# ---------------------------------------------------------------------------
locals {
  invites_table_name = "${local.name_prefix}-invites"
  presignup_name     = "${local.name_prefix}-presignup"
}

# ---------------------------------------------------------------------------
# SEC-FIX-18 — customer-managed KMS CMK encrypting the invites table.
#
# The table was previously encrypted with the shared AWS-MANAGED `aws/dynamodb`
# key (what `server_side_encryption { enabled = true }` selects when no
# kms_key_arn is given — verified live: key 12b4a774-…, KeyManager=AWS,
# "Default key that protects my DynamoDB data when no other key is defined").
#
# It is worth a dedicated key even though no plaintext email is stored: the table
# holds `email_binding` (a peppered HMAC of the invitee's email; legacy rows: a
# bare sha256) and a code_hash — auth
# artifacts whose disclosure is a privacy problem even though neither is
# reversible in bulk. A CMK gives an independent key policy + rotation, CloudTrail
# visibility of every Decrypt/GenerateDataKey against THIS store, and the ability
# to revoke access by disabling one key. Mirrors the signups CMK (signups.tf,
# SEC-FIX-15) and the agent-credentials CMK (cognito.tf, SEC-SECRET-1) exactly.
# ~$1/mo for the key + rotation.
#
# The CMK is the at-rest half only. The other half — `email_binding` was an
# UNSALTED sha256 of the email, brute-forceable against a known address list
# however the table is encrypted — is fixed by ACCESS-3: new bindings are
# `h1:` + HMAC-SHA256(INVITE_PEPPER, email), see random_password.invite_pepper
# below. Rows minted before that deploy keep their legacy hash until expires_at
# (then TTL, ~48h lag), and PITR restore points retain legacy `email_binding` /
# `used_email_hash` values for its ~35-day window beyond that. Do not claim the
# old hashes are gone before then.
#
# The key policy grants ONLY the account-root IAM delegation (the standard
# "govern the key via IAM" statement); every actual grantee (the PreSignUp burn
# role, the app Lambda role, and — via DynamoDB's own service grant created at
# UpdateTable time — the DynamoDB service) reaches the key through IAM policies +
# DynamoDB's grant, never a wildcard key-policy principal.
#
# CRITICAL: switching the table SSE from the AWS-managed key to this CMK is an
# in-place DynamoDB UpdateTable (SSE key swap), NOT a table replacement — no data
# is moved or dropped. prevent_destroy + deletion_protection back this up.
# ---------------------------------------------------------------------------
data "aws_iam_policy_document" "invites_kms" {
  statement {
    sid       = "EnableIAMRootPermissions"
    effect    = "Allow"
    actions   = ["kms:*"]
    resources = ["*"]
    principals {
      type        = "AWS"
      identifiers = ["arn:aws:iam::${data.aws_caller_identity.current.account_id}:root"]
    }
  }
}

resource "aws_kms_key" "invites" {
  description             = "CMK encrypting the Spec Server invites DynamoDB table (SEC-FIX-18). Holds invite code_hash + email_binding (a sha256 email binding) at rest; scoped grants only — the PreSignUp burn role + app Lambda role decrypt via IAM (kms:ViaService=dynamodb), DynamoDB via its own service grant."
  deletion_window_in_days = 30
  enable_key_rotation     = true
  policy                  = data.aws_iam_policy_document.invites_kms.json

  tags = local.tags
}

resource "aws_kms_alias" "invites" {
  name          = "alias/${local.name_prefix}-invites"
  target_key_id = aws_kms_key.invites.key_id
}

# ---------------------------------------------------------------------------
# ACCESS-3 / SEC-FIX-18 — the email-binding HMAC pepper.
#
# ONE resource feeds BOTH consumers — the API Lambda (lambda.tf, which MINTS the
# binding in app/blueprints/admin.py) and the PreSignUp Lambda (below, which
# VERIFIES it) — so the two can never diverge. A divergence is SILENT: the burn's
# generic reject message makes a pepper mismatch indistinguishable from a normal
# "invalid invite" (INVITES_EMAIL_PII_DEEPDIVE.md §4). Mirrors
# random_password.signup_pepper (security_secrets.tf). The value lands in tfstate
# (the state bucket is already the trust boundary for signup_pepper) and in both
# functions' env; it is deliberately NOT an output.
#
# Rotating it does NOT orphan rows — email_binding is a plain attribute,
# code_hash is the key — but it makes every ACTIVE email-bound invite minted
# under the old value unredeemable (generic "invalid invite", no alarm).
# ROTATION IS ANY REPLACEMENT: taint, `-replace`, `state rm` + re-create, a
# move into a module without a `moved {}` block, AND any edit to `length`,
# `special` or `keepers` below. A plan line "random_password.invite_pepper must
# be replaced" is an invite outage: STOP. Rotate only deliberately, then re-mint
# the active bound invites (GET /api/v1/admin/invites lists them).
# prevent_destroy blocks the accidental cases; it cannot stop a revert that
# deletes this block — never roll back by removing it (roll back API code only).
# ---------------------------------------------------------------------------
resource "random_password" "invite_pepper" {
  length  = 48
  special = false

  lifecycle {
    prevent_destroy = true
  }
}

# ---------------------------------------------------------------------------
# The invites table (dedicated; NOT the app single-table store).
# ---------------------------------------------------------------------------
resource "aws_dynamodb_table" "invites" {
  name         = local.invites_table_name
  billing_mode = "PAY_PER_REQUEST" # on-demand: no idle cost, scales to zero
  hash_key     = "code_hash"

  # Only the key attribute is declared; every other attribute (status,
  # email_binding, approved, created_at, expires_at) is schema-less.
  attribute {
    name = "code_hash"
    type = "S"
  }

  # TTL: DynamoDB garbage-collects spent/expired invites once expires_at passes.
  # The PreSignUp burn ALSO bounds on expires_at in its conditional write, so an
  # expired-but-not-yet-swept invite still cannot be redeemed (TTL delete lags).
  ttl {
    attribute_name = "expires_at"
    enabled        = true
  }

  # Invites are low-value + short-lived, but PITR is cheap insurance against an
  # accidental bulk delete and mirrors the app table's posture.
  point_in_time_recovery {
    enabled = true
  }

  # SEC-FIX-18 — encrypt with the customer-managed CMK above (was the shared AWS-
  # managed aws/dynamodb key). Adding kms_key_arn is an in-place UpdateTable (SSE
  # key swap), NOT a table replacement — plan MUST show `~ update in-place`.
  server_side_encryption {
    enabled     = true
    kms_key_arn = aws_kms_key.invites.arn
  }

  # SEC-DATA-1 — the invite store is an auth artifact whose loss would break the
  # invite-only signup flow. Belt-and-suspenders against accidental deletion:
  # DynamoDB-side deletion protection (blocks a raw DeleteTable API call outside
  # Terraform) + the Terraform lifecycle guard (blocks `terraform destroy`).
  # Mirrors the app + agent-enrollments tables' posture.
  deletion_protection_enabled = true

  tags = local.tags

  lifecycle {
    prevent_destroy = true
  }
}

# ---------------------------------------------------------------------------
# PreSignUp Lambda deployment artifact — zipped locally by the archive provider
# so offline `terraform validate`/`plan` succeed with no build tooling or AWS.
# ---------------------------------------------------------------------------
data "archive_file" "presignup" {
  type        = "zip"
  source_dir  = "${path.module}/presignup_lambda"
  output_path = "${path.module}/.terraform/spec-server-presignup.zip" # gitignored .terraform/
}

# ---------------------------------------------------------------------------
# Log group — explicit + finite retention, scoped in the IAM policy below.
# ---------------------------------------------------------------------------
resource "aws_cloudwatch_log_group" "presignup" {
  name              = "/aws/lambda/${local.presignup_name}"
  retention_in_days = var.invite_log_retention_days

  tags = local.tags
}

# ---------------------------------------------------------------------------
# PreSignUp Lambda execution role — LEAST PRIVILEGE.
# It only BURNS invites (UpdateItem, conditional) and writes its own logs. It
# needs NO SES (it sends no email) and NO Cognito admin API (approval is by
# group, done by an admin later — not here).
# ---------------------------------------------------------------------------
data "aws_iam_policy_document" "presignup_assume" {
  statement {
    sid     = "LambdaAssumeRole"
    effect  = "Allow"
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["lambda.amazonaws.com"]
    }
  }
}

resource "aws_iam_role" "presignup" {
  name               = "${local.presignup_name}-exec"
  description        = "Execution role for the invite-burn PreSignUp Lambda. Least-privilege: conditional UpdateItem on the invites table + its own log group only. No SES, no Cognito admin."
  assume_role_policy = data.aws_iam_policy_document.presignup_assume.json

  tags = local.tags
}

data "aws_iam_policy_document" "presignup_permissions" {
  # Consume an invite: a single conditional UpdateItem on the invites table.
  # Scoped to exactly this table ARN — no GSIs, no wildcards, no other table.
  statement {
    sid       = "BurnInvite"
    effect    = "Allow"
    actions   = ["dynamodb:UpdateItem"]
    resources = [aws_dynamodb_table.invites.arn]
  }

  # SEC-FIX-18 — decrypt/encrypt the invites table's CMK-protected items. Scoped
  # to EXACTLY the invites CMK and further bound to kms:ViaService=dynamodb so the
  # role can only exercise the key THROUGH DynamoDB, never as a direct KMS call.
  # A conditional UpdateItem both reads and rewrites the item, so it needs
  # kms:Decrypt AND kms:GenerateDataKey — without both, the burn fails closed and
  # NO invite can be redeemed (every sign-up breaks).
  statement {
    sid    = "InvitesTableCmk"
    effect = "Allow"
    actions = [
      "kms:Decrypt",
      "kms:GenerateDataKey",
    ]
    resources = [aws_kms_key.invites.arn]
    condition {
      test     = "StringEquals"
      variable = "kms:ViaService"
      values   = ["dynamodb.${var.aws_region}.amazonaws.com"]
    }
  }

  # Write ONLY into this function's own log group + streams.
  statement {
    sid    = "OwnLogGroup"
    effect = "Allow"
    actions = [
      "logs:CreateLogStream",
      "logs:PutLogEvents",
    ]
    resources = ["${aws_cloudwatch_log_group.presignup.arn}:*"]
  }
}

resource "aws_iam_role_policy" "presignup_permissions" {
  name   = "${local.presignup_name}-policy"
  role   = aws_iam_role.presignup.id
  policy = data.aws_iam_policy_document.presignup_permissions.json
}

# ---------------------------------------------------------------------------
# The PreSignUp function (python3.12, arm64).
# ---------------------------------------------------------------------------
resource "aws_lambda_function" "presignup" {
  function_name = local.presignup_name
  description   = "Cognito PreSignUp trigger: atomically burns a single-use invite code (conditional write, no double-spend), enforces optional email-binding, auto-confirms + auto-verifies email. Adds NO group (pending until an admin approves)."

  role          = aws_iam_role.presignup.arn
  architectures = ["arm64"]
  runtime       = "python3.12"
  handler       = "handler.handler"

  filename         = data.archive_file.presignup.output_path
  source_code_hash = data.archive_file.presignup.output_base64sha256

  memory_size = 128
  timeout     = 10

  environment {
    variables = {
      INVITES_TABLE = aws_dynamodb_table.invites.name
      # ACCESS-3 — MUST be the same value the API Lambda mints with (lambda.tf).
      INVITE_PEPPER = random_password.invite_pepper.result
    }
  }

  depends_on = [
    aws_cloudwatch_log_group.presignup,
    aws_iam_role_policy.presignup_permissions,
  ]

  tags = local.tags
}

# ---------------------------------------------------------------------------
# Allow the Cognito user pool to invoke the PreSignUp Lambda. Gated on
# var.cognito_user_pool_arn so validate passes before the pool ARN is known; the
# HA-3 cutover supplies it (and sets the pool's pre_sign_up = presignup_lambda_arn).
# ---------------------------------------------------------------------------
resource "aws_lambda_permission" "cognito_invoke_presignup" {
  count = var.cognito_user_pool_arn != "" ? 1 : 0

  statement_id  = "AllowCognitoPreSignUpInvoke"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.presignup.function_name
  principal     = "cognito-idp.amazonaws.com"
  source_arn    = var.cognito_user_pool_arn
}

# ---------------------------------------------------------------------------
# Grant the APP Lambda (iam.tf role) least-priv access to the invites table so
# the admin endpoint (POST/GET /api/v1/admin/invites) can mint + list invites.
# Attached here (referencing the sibling role) rather than editing iam.tf, so
# both files stay conflict-free. The app mints (PutItem), reads (GetItem) and
# lists (Query on the status GSI is not present -> Scan) invites; scoped to this
# table ARN only.
# ---------------------------------------------------------------------------
data "aws_iam_policy_document" "app_invites_access" {
  statement {
    sid    = "AppManageInvites"
    effect = "Allow"
    actions = [
      "dynamodb:PutItem",
      "dynamodb:GetItem",
      "dynamodb:Scan",
    ]
    resources = [aws_dynamodb_table.invites.arn]
  }

  # SEC-FIX-18 — the app Lambda mints (PutItem), reads (GetItem) and lists (Scan)
  # invites, so once the table moves to a CMK it needs the same scoped kms grant
  # or the admin invite endpoints break with AccessDenied. Identical scoping to
  # the PreSignUp role: only the invites CMK, only via DynamoDB.
  statement {
    sid    = "AppInvitesTableCmk"
    effect = "Allow"
    actions = [
      "kms:Decrypt",
      "kms:GenerateDataKey",
    ]
    resources = [aws_kms_key.invites.arn]
    condition {
      test     = "StringEquals"
      variable = "kms:ViaService"
      values   = ["dynamodb.${var.aws_region}.amazonaws.com"]
    }
  }
}

resource "aws_iam_role_policy" "app_invites_access" {
  name   = "${local.name_prefix}-app-invites-access"
  role   = aws_iam_role.lambda_exec.id # iam.tf — the app Lambda role (read ref)
  policy = data.aws_iam_policy_document.app_invites_access.json
}

# ---------------------------------------------------------------------------
# Outputs
# ---------------------------------------------------------------------------
output "invites_table_name" {
  description = "Name of the dedicated invites DynamoDB table. Wire to the app Lambda as INVITES_TABLE so the admin endpoint can mint/list invites."
  value       = aws_dynamodb_table.invites.name
}

output "invites_table_arn" {
  description = "ARN of the invites DynamoDB table."
  value       = aws_dynamodb_table.invites.arn
}

output "presignup_lambda_arn" {
  description = "ARN of the invite-burn PreSignUp Lambda. The HA-3 pool cutover wires this as the user pool's pre_sign_up trigger (in cognito.tf, which THIS file never edits) and passes the pool ARN back via var.cognito_user_pool_arn so the invoke permission is created."
  value       = aws_lambda_function.presignup.arn
}

output "presignup_lambda_name" {
  description = "Name of the PreSignUp Lambda function."
  value       = aws_lambda_function.presignup.function_name
}

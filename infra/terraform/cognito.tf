# cognito.tf
# =============================================================================
# AUTH-1 / AUTH-9 — Cognito authentication for the Spec Server.
#
# AUTH-9 REWORK (cost): the original design gave every AI agent its own
# machine-to-machine (client_credentials) app client. Cognito bills ~$6/mo PER
# M2M app client, so 5 agents => ~$30/mo, which blew the $20 budget. This file
# now uses ordinary Cognito USER auth instead, which is MAU-priced and FREE
# below 50k monthly active users. The handful of agent "users" cost nothing.
#
#   * AGENTS (AI coding agents): a single PUBLIC app client (`agents`, no secret)
#     using the USER_PASSWORD / SRP auth flows. Each agent is a Cognito USER with
#     a strong generated permanent password (kept in ONE Secrets Manager secret,
#     referenced by ARN — never in git/outputs). Agents call InitiateAuth
#     (USER_PASSWORD_AUTH) to mint a JWT; authorization is by GROUP membership
#     (spec-admins / spec-writers / spec-readers) carried in the `cognito:groups`
#     claim, which the app (AUTH-2) enforces per route/method.
#
#   * HUMAN (React UI): OAuth2 Authorization Code + PKCE via the Cognito Hosted
#     UI. Public SPA client (no secret), openid/email/profile scopes. UNCHANGED.
#
# There is NO OAuth2 resource server / custom scopes and NO client_credentials
# grant anymore: agent authorization is group-based, not scope-based.
#
# This file is deliberately SELF-CONTAINED (its own variables + outputs) so it
# stays merge-conflict-free with the parallel dynamodb.tf work. It only reuses
# `local.tags` and `local.name_prefix` from the INFRA-1 skeleton. Provider
# default_tags already stamps the mandatory tag set on every taggable resource;
# explicit `tags = local.tags` blocks below are redundant-but-clear.
#
# PROD HARDENING (AUTH-8): set `enable_mfa = true` in the prod tfvars to turn on
# OPTIONAL TOTP MFA on the human sign-in path AND advanced_security_mode=ENFORCED.
# Default is false so dev/local stays frictionless and cost-free (advanced
# security bills per monthly active user). See var.enable_mfa.
#
# HA-1 (passkeys + email-OTP first factor): the pool is upgraded to the
# Cognito ESSENTIALS feature plan and gains NATIVE WebAuthn passkeys + a
# choice-based (USER_AUTH) sign-in flow for HUMANS, mirroring the bird auth
# module. The AGENT path (USER_PASSWORD_AUTH on the `agents` client) is
# deliberately left untouched — agents keep minting JWTs exactly as before.
# The five CUSTOM_AUTH / message trigger Lambdas (pre_sign_up, define/create/
# verify_auth_challenge, custom_message) are HA-2/HA-3's work; this task only
# wires their ARNs as OPTIONAL variables (empty by default => no lambda_config
# block, so HA-1 does NOT depend on HA-2/HA-3 and causes no drift when unset).
#
# COST: ESSENTIALS is a paid Cognito feature plan (~$0.015 / monthly active
# user, i.e. free for the first tier of MAUs, then per-MAU). Agent "users" are
# not human-interactive MAUs; the human side has no users yet. This keeps the
# service well inside the $20 budget at this scale, but it is NOT the old
# free LITE tier — revisit if human MAUs grow.
# =============================================================================

# ---------------------------------------------------------------------------
# Variables (scoped to AUTH-1/AUTH-9; kept in this file on purpose)
# ---------------------------------------------------------------------------

# NOTE (db3f4963, 2026-07-26): `cognito_domain_prefix` was REMOVED along with the
# Cognito Hosted-UI domain it named. HA-4 moved humans to native WebAuthn
# passkeys / email-OTP driven straight against the cognito-idp JSON API, so the
# hosted Managed Login pages were never loaded again. See the removed-resource
# note above `aws_cognito_user_pool_client.ui` for the full rationale + rollback.

variable "agent_clients" {
  description = "BOOTSTRAP AI-agent USERS created in the pool by Terraform — NOT the full roster (the other ~15 agents are enrolled by scripts/enrol_agents.py, which owns the live secret's `users` map; see local.agent_group_map). One Cognito user (with a strong generated permanent password) is created per name; all share the single public `agents` app client and are authorized by GROUP membership. `spec-keeper` and `aws-infra` are placed in spec-admins; every other name here in spec-writers. Do not add an already-enrolled agent to this list — see the warning on local.agent_group_map."
  type        = list(string)
  default     = ["spec-keeper", "implementer", "reviewer", "security", "aws-infra"]
}

variable "agent_admins" {
  description = "Subset of var.agent_clients placed in the spec-admins group; everyone else goes to spec-writers. Kept as a variable so the admin set is auditable/overridable without editing the role-map expression."
  type        = list(string)
  default     = ["spec-keeper", "aws-infra"]
}

variable "agent_username_domain" {
  description = "DNS-style domain used to synthesize each agent user's Cognito username/email. The pool signs users in by email (username_attributes = [\"email\"]), so agent slugs like `spec-keeper` become `spec-keeper@<domain>`. Not a real mailbox — agent users never receive email (creation is SUPPRESSed). The app authenticates with the full `username` recorded in the agent-credentials secret."
  type        = string
  default     = "agents.spec-server.internal"
}

# NOTE (db3f4963, 2026-07-26): `ui_callback_urls` / `ui_logout_urls` were REMOVED
# with the OAuth Authorization-Code flow they configured. The SPA performs no
# redirect-based sign-in, so these were unreachable redirect targets pointing at
# routes the SPA does not even serve.

# AUTH-8 — prod hardening toggle for the HUMAN sign-in path.
#
# When true (prod):
#   * The user pool enables OPTIONAL TOTP (software-token) MFA — see the
#     mfa_configuration + software_token_mfa_configuration below.
#   * Cognito advanced security (compromised-credential / adaptive risk
#     detection) is switched to ENFORCED.
#
# Kept OFF by default so dev/local stays frictionless AND cost-free: advanced
# security ("Plus" feature plan) is billed per monthly-active-user, so it must
# only ever be on for prod. To harden prod, set `enable_mfa = true` in the prod
# tfvars (see the header comment / infra/README.md prod section).
variable "enable_mfa" {
  description = "Prod hardening for the human sign-in path: when true, enable OPTIONAL TOTP MFA on the user pool and set advanced_security_mode = ENFORCED. Default false keeps dev/local MFA-off and cost-free (advanced security is billed per MAU). NOTE (HA-1): advanced_security_mode=ENFORCED requires the Cognito PLUS feature plan; with user_pool_tier=ESSENTIALS this must stay OFF. Turning enable_mfa on in prod now also requires bumping user_pool_tier to PLUS."
  type        = bool
  default     = false
}

# ---------------------------------------------------------------------------
# HA-1 — native WebAuthn passkeys.
# ---------------------------------------------------------------------------

# WebAuthn Relying-Party ID. This is DOMAIN-PINNED: a passkey enrolled against
# one RP-ID cannot be used from another origin, and CHANGING this value RESETS
# (invalidates) every enrolled passkey. It MUST match the origin the human UI is
# actually served from — that is spec.elasticninja.com (HA-8 moved the UI there).
# The default is pinned to that live origin so a missing/empty tfvars can never
# silently set the RP-ID back to the old CloudFront host (which would make every
# enrolled passkey fail from the real origin). There are no human users yet, so
# no passkey reset is incurred by this change.
variable "webauthn_rp_id" {
  description = "WebAuthn Relying-Party ID (the registrable domain the passkey is bound to). Must match the origin the human UI is served from (spec.elasticninja.com). Domain-pinned: changing it invalidates all enrolled passkeys."
  type        = string
  default     = "spec.elasticninja.com"
}

# ---------------------------------------------------------------------------
# HA-1 — CUSTOM_AUTH / message trigger Lambda ARNs (OPTIONAL seams for HA-2/HA-3).
#
# Each defaults to "" so that, until HA-2/HA-3 create the trigger Lambdas, NO
# lambda_config block is emitted on the pool (see local.any_lambda_trigger and
# the dynamic "lambda_config" block below). That keeps THIS task free of any
# dependency on those Lambdas and prevents Terraform drift when they are unset.
# HA-2/HA-3 wire their functions by setting these in tfvars — no edit to this
# file required.
# ---------------------------------------------------------------------------
variable "presignup_lambda_arn" {
  description = "ARN of the pre_sign_up trigger Lambda (HA-2/HA-3). Empty => not wired."
  type        = string
  default     = ""
}

variable "define_auth_lambda_arn" {
  description = "ARN of the define_auth_challenge trigger Lambda (HA-2/HA-3), used for the email-OTP CUSTOM_AUTH flow. Empty => not wired."
  type        = string
  default     = ""
}

variable "create_auth_lambda_arn" {
  description = "ARN of the create_auth_challenge trigger Lambda (HA-2/HA-3). Empty => not wired."
  type        = string
  default     = ""
}

variable "verify_auth_lambda_arn" {
  description = "ARN of the verify_auth_challenge_response trigger Lambda (HA-2/HA-3). Empty => not wired."
  type        = string
  default     = ""
}

variable "custom_message_lambda_arn" {
  description = "ARN of the custom_message trigger Lambda (HA-2/HA-3), used to render the email-OTP message. Empty => not wired."
  type        = string
  default     = ""
}

# NOTE (db3f4963, 2026-07-26): `enable_managed_login_branding` and the
# `terraform_data.ui_managed_login_branding` local-exec that consumed it were
# REMOVED. Managed Login (v2) branding only skins the hosted Managed Login pages,
# which are served from the Hosted-UI domain — now deleted. The toggle had been
# `false` since HA-4, so it never created anything; leaving it would only invite
# someone to flip it and get an opaque failure with no domain to brand.

# ---------------------------------------------------------------------------
# Locals
# ---------------------------------------------------------------------------

locals {
  # Per-agent group assignment for the BOOTSTRAP roster only.
  #
  # SCOPE (1efb424f / b9732865 — read before "reconciling" this with the script):
  # this classifier covers ONLY `var.agent_clients`, the five bootstrap agents
  # Terraform itself creates as `aws_cognito_user.agent`. It is NOT the roster
  # classifier. The FULL live roster (20 agents) is provisioned out-of-band by
  # `scripts/enrol_agents.py`, which owns the live `users` map in the
  # agent-credentials secret — hence the `ignore_changes = [secret_string]` on
  # `aws_secretsmanager_secret_version.agent_credentials` below. Terraform never
  # sees, and must never claim to classify, agents outside `var.agent_clients`.
  #
  # Do NOT add an existing script-enrolled agent to `var.agent_clients` to "bring
  # it under Terraform": `aws_cognito_user` would collide with the live user, and
  # because the secret version ignores changes, Terraform's freshly generated
  # password would never reach the secret — the agent would be unable to
  # authenticate at all. Change such an agent's group with the Cognito API and
  # update the secret record, as b9732865 did.
  #
  # The previous comment here claimed "no agent is placed in spec-readers by
  # default". That was false in the live pool from the moment the script's
  # READERS set was introduced (`backlog-triage`), and is now true again only
  # because b9732865 emptied that set. `spec-readers` remains defined for
  # read-only human/actor use; two agents in it would still be classified by the
  # script, never here.
  agent_group_map = {
    for name in var.agent_clients :
    name => contains(var.agent_admins, name) ? "spec-admins" : "spec-writers"
  }

  # Full synthetic username (email alias) each agent signs in with.
  agent_usernames = {
    for name in var.agent_clients :
    name => "${name}@${var.agent_username_domain}"
  }

  # HA-1 — CUSTOM_AUTH / message trigger ARNs, keyed by their lambda_config
  # attribute name. Empty strings mean "not wired yet" (HA-2/HA-3 fill them).
  lambda_triggers = {
    pre_sign_up                    = var.presignup_lambda_arn
    define_auth_challenge          = var.define_auth_lambda_arn
    create_auth_challenge          = var.create_auth_lambda_arn
    verify_auth_challenge_response = var.verify_auth_lambda_arn
    custom_message                 = var.custom_message_lambda_arn
  }

  # Only emit a lambda_config block once at least one trigger ARN is set, so the
  # default (all empty) pool carries NO lambda_config and stays independent of
  # HA-2/HA-3.
  any_lambda_trigger = length([for arn in values(local.lambda_triggers) : arn if arn != ""]) > 0

  # The JWT audiences accepted by BOTH the API GW authorizer (apigw.tf) and the
  # app-level validator (lambda.tf reads this for COGNITO_AUDIENCE): the public
  # `agents` client id + the human UI client id.
  cognito_agent_audiences = [
    aws_cognito_user_pool_client.agents.id,
    aws_cognito_user_pool_client.ui.id,
  ]
}

# ---------------------------------------------------------------------------
# User pool
# ---------------------------------------------------------------------------
resource "aws_cognito_user_pool" "this" {
  name = "${local.name_prefix}-pool"

  # HA-1 — ESSENTIALS feature plan. REQUIRED for native WebAuthn passkeys and
  # email-OTP (choice-based USER_AUTH) sign-in. This is a per-MAU-priced paid
  # plan (see the header COST note); it is an in-place UpdateUserPool, not a
  # replacement, so no users/groups are lost when moving off the free plan.
  user_pool_tier = "ESSENTIALS"

  # Humans sign in with their email address; agent users use a synthetic email.
  username_attributes      = ["email"]
  auto_verified_attributes = ["email"]

  # Self-signup is ENABLED but gated by the PreSignUp trigger (HA-2), which burns
  # a single-use invite code — so it is invite-only in practice, not open signup.
  # allow_admin_create_user_only=true would BLOCK the SignUp API entirely and
  # break the invite/passkey join flow ("SignUp is not permitted for this user
  # pool"). Agent users are still created by Terraform via admin_create_user.
  admin_create_user_config {
    allow_admin_create_user_only = false
  }

  # HA-1 — native WebAuthn passkeys. relying_party_id is domain-pinned to the
  # UI host (var.webauthn_rp_id); user_verification=required forces a local
  # gesture (biometric/PIN) so the passkey is a genuine second-factor-grade
  # authenticator, matching the bird module.
  web_authn_configuration {
    relying_party_id  = var.webauthn_rp_id
    user_verification = "required"
  }

  # HA-1 — choice-based first-factor policy. PASSWORD keeps the agents'
  # USER_PASSWORD_AUTH path alive; WEB_AUTHN enables passkey sign-in for humans.
  # EMAIL_OTP is deliberately NOT a first-auth factor here: per the bird QAFIX-1
  # hardening, email-OTP is reachable ONLY via CUSTOM_AUTH (the define/create/
  # verify_auth_challenge Lambdas), never as a standalone first factor.
  sign_in_policy {
    allowed_first_auth_factors = ["PASSWORD", "WEB_AUTHN"]
  }

  # HA-1 — recovery is admin-only: self-service ForgotPassword is disabled so a
  # stolen mailbox cannot reset an account. Humans recover via an admin reset;
  # agent users never recover (their passwords live in Secrets Manager).
  account_recovery_setting {
    recovery_mechanism {
      name     = "admin_only"
      priority = 1
    }
  }

  # HA-1 — CUSTOM_AUTH / message trigger Lambdas (email-OTP flow). Emitted ONLY
  # when at least one ARN variable is set, so the default pool has no
  # lambda_config and this task does not depend on HA-2/HA-3. Each attribute is
  # null (omitted) unless its ARN is provided.
  dynamic "lambda_config" {
    for_each = local.any_lambda_trigger ? [1] : []
    content {
      pre_sign_up                    = var.presignup_lambda_arn != "" ? var.presignup_lambda_arn : null
      define_auth_challenge          = var.define_auth_lambda_arn != "" ? var.define_auth_lambda_arn : null
      create_auth_challenge          = var.create_auth_lambda_arn != "" ? var.create_auth_lambda_arn : null
      verify_auth_challenge_response = var.verify_auth_lambda_arn != "" ? var.verify_auth_lambda_arn : null
      custom_message                 = var.custom_message_lambda_arn != "" ? var.custom_message_lambda_arn : null
    }
  }

  password_policy {
    minimum_length                   = 12
    require_lowercase                = true
    require_uppercase                = true
    require_numbers                  = true
    require_symbols                  = true
    temporary_password_validity_days = 7
  }

  # AUTH-8 — MFA for the HUMAN (PKCE) sign-in path, gated by var.enable_mfa.
  #
  # Mode choice: OPTIONAL (not ON) when enabled. OPTIONAL lets existing users
  # keep signing in while they enroll a TOTP authenticator on their own cadence
  # — flipping straight to "ON" would immediately lock out every user who has
  # not yet registered a factor. Dev/local stays "OFF" (default). Only TOTP
  # (software_token) is enabled — no SMS, so no per-message SNS cost.
  mfa_configuration = var.enable_mfa ? "OPTIONAL" : "OFF"

  # Cognito rejects a software_token_mfa_configuration block when MFA is OFF
  # ("can't turn off MFA and configure an MFA together"), so only emit it when
  # MFA is enabled.
  dynamic "software_token_mfa_configuration" {
    for_each = var.enable_mfa ? [1] : []
    content {
      enabled = true
    }
  }

  # AUTH-8 — Cognito advanced security (adaptive/compromised-credential risk
  # detection). ENFORCED only in prod because it is billed per monthly active
  # user under the Cognito "Plus" feature plan; OFF by default keeps dev free.
  user_pool_add_ons {
    advanced_security_mode = var.enable_mfa ? "ENFORCED" : "OFF"
  }

  schema {
    name                     = "email"
    attribute_data_type      = "String"
    required                 = true
    mutable                  = true
    developer_only_attribute = false

    string_attribute_constraints {
      min_length = 1
      max_length = 256
    }
  }

  tags = local.tags
}

# ---------------------------------------------------------------------------
# REMOVED (db3f4963, 2026-07-26): the Hosted-UI domain
# (`spec-server-auth-cq2fvv.auth.eu-west-1.amazoncognito.com`), its
# `random_string.cognito_domain_suffix`, and the Managed Login (v2) branding
# local-exec. HA-4 replaced the hosted Authorization-Code/PKCE flow with native
# WebAuthn passkeys + email-OTP spoken directly to the cognito-idp JSON API, so
# the hosted pages became unreachable dead infra. Evidence recorded at removal
# time: the LIVE SPA bundle contains zero occurrences of `amazoncognito`,
# `oauth2`, `authorize`, `redirect_uri` or `response_type`; the SPA serves no
# `/auth/callback` route; and the only client with OAuth enabled was `ui`.
# Do NOT re-add a domain without a consumer — a Cognito domain prefix is a
# GLOBAL namespace, and the deleted `spec-server-auth-cq2fvv` prefix is now
# claimable by any AWS account, so re-creating it may yield a different name.
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# Groups — the authorization vocabulary carried in the `cognito:groups` JWT
# claim. Lower precedence = higher priority, so spec-admins wins when a user is
# in multiple groups.
# ---------------------------------------------------------------------------
resource "aws_cognito_user_group" "this" {
  for_each = {
    spec-admins  = { precedence = 0, description = "Full admin: projects/epics/reservations + all task writes/reads." }
    spec-writers = { precedence = 10, description = "Create/claim/complete/update tasks (task write + read)." }
    spec-readers = { precedence = 20, description = "Read-only access to tasks/specs." }
  }

  name         = each.key
  user_pool_id = aws_cognito_user_pool.this.id
  precedence   = each.value.precedence
  description  = each.value.description
}

# The positive HUMAN marker (53e2f746, decision 2026-11-17). Deliberately a
# SEPARATE resource, not a fourth key in the map above: it grants NO permission
# (app/config.py AUTH_GROUP_HUMAN is not in the group->permission map) and must
# be creatable on its own with
#   terraform apply -target='aws_cognito_user_group.humans'
# without touching the permission groups. Membership is admin-assigned only
# (POST /api/v1/admin/users/<u>/approve with human=true, or
# scripts/backfill_humans.py); agent users are never added (cognito.tf
# aws_cognito_user_in_group.agent, app/blueprints/enroll.py). Precedence 100
# sorts it after every permission group; no IAM role is attached, so it never
# influences cognito:preferred_role.
resource "aws_cognito_user_group" "humans" {
  name         = "spec-humans"
  user_pool_id = aws_cognito_user_pool.this.id
  precedence   = 100
  description  = "Human marker (staff/managers/clients). Grants no permission; read by caller_is_human()."
}

# The CLIENT principal group (ACCESS-5, decision H2). Like `humans`, a SEPARATE
# resource that grants NO permission (app/config.py AUTH_GROUP_CLIENT is not in
# the group->permission map), creatable on its own with
#   terraform apply -target='aws_cognito_user_group.clients'
# A token carrying it is CONFINED server-side to app.helpers.CLIENT_ALLOWED_ENDPOINTS:
# every other route answers 404, whatever other groups or project memberships
# the user has. A client user's project visibility comes only from the
# client_members link plus the client's project attachments. Precedence 110
# sorts it after every other group; no IAM role, so it never influences
# cognito:preferred_role. The name must match AUTH_GROUP_CLIENT (default
# spec-clients; the Lambda sets no override).
# Pre-check (aece19bb): apply the client_confined alarm in client_alarms.tf
# FIRST and confirm the group is absent or empty in the live pool; a staff user
# in it by mistake gets 404 everywhere. Runbook: infra/README.md "Client group
# rollout and the client alarms".
resource "aws_cognito_user_group" "clients" {
  name         = "spec-clients"
  user_pool_id = aws_cognito_user_pool.this.id
  precedence   = 110
  description  = "Client principals (lookhere portal). Grants no permission; confined to the client route allow-list."
}

# The positive AGENT marker (9e76b046, decision 2026-11-21). Like `humans` and
# `clients`, a SEPARATE resource that grants NO permission (app/config.py
# AUTH_GROUP_AGENT is not in the group->permission map), creatable on its own:
#   terraform apply -target='aws_cognito_user_group.agents'   # aws-infra only
# Agent-run telemetry writes (app.helpers.require_agent_writer) require it once
# AUTH_REQUIRE_AGENT_GROUP is on. Members: every roster and enrolled agent
# (scripts/backfill_agents.py for existing ones; scripts/enrol_agents.py and the
# enrolment redeem add new ones). Never a human or a client. Precedence 120 sorts
# it after every other group; no IAM role. The name must match AUTH_GROUP_AGENT
# (default spec-agents; the Lambda sets no override).
resource "aws_cognito_user_group" "agents" {
  name         = "spec-agents"
  user_pool_id = aws_cognito_user_pool.this.id
  precedence   = 120
  description  = "Agent marker (roster and enrolled agents). Grants no permission; read by require_agent_writer()."
}

# ---------------------------------------------------------------------------
# AGENT app client — single PUBLIC client (no secret) shared by all agent users.
# USER_PASSWORD / SRP / REFRESH auth only. NO OAuth/hosted-UI flows, NO
# client_credentials (that grant is what billed per client). MAU-priced -> free
# at this scale.
# ---------------------------------------------------------------------------
resource "aws_cognito_user_pool_client" "agents" {
  name         = "${local.name_prefix}-agents"
  user_pool_id = aws_cognito_user_pool.this.id

  generate_secret = false

  # Direct-auth flows for machine agents. No hosted UI, no OAuth code/token
  # endpoints, no client_credentials.
  explicit_auth_flows = [
    "ALLOW_USER_PASSWORD_AUTH",
    "ALLOW_REFRESH_TOKEN_AUTH",
    "ALLOW_USER_SRP_AUTH",
  ]
  allowed_oauth_flows_user_pool_client = false
  supported_identity_providers         = ["COGNITO"]

  access_token_validity  = 1
  id_token_validity      = 1
  refresh_token_validity = 30
  token_validity_units {
    access_token  = "hours"
    id_token      = "hours"
    refresh_token = "days"
  }

  enable_token_revocation       = true
  prevent_user_existence_errors = "ENABLED"
}

# ---------------------------------------------------------------------------
# Human SPA client — reworked by HA-1 for the NATIVE WebAuthn / choice-based
# sign-in path, and by HA-4 for the SPA that actually shipped. PUBLIC client
# (no secret), NO OAuth: the SPA calls the cognito-idp JSON API directly
# (InitiateAuth USER_AUTH -> WEB_AUTHN / EMAIL_OTP, RespondToAuthChallenge,
# RefreshToken) and never performs a browser redirect.
#
# db3f4963 (2026-07-26) turned the OAuth code flow OFF and dropped the callback/
# logout URL lists. They pointed at `https://do153mulmuok3.cloudfront.net/auth/
# callback|/callback` and `http://localhost:5173/...` — note the PRODUCTION
# origin `https://spec.elasticninja.com` was never in the list, so an
# Authorization-Code flow from production could only ever have failed
# `redirect_mismatch`. The flow was not merely unused, it was non-functional.
# Re-enabling means: set allowed_oauth_flows_user_pool_client = true, restore
# allowed_oauth_flows/scopes, add callback_urls/logout_urls, AND re-create a
# Hosted-UI domain (deleted in the same change).
# ---------------------------------------------------------------------------
resource "aws_cognito_user_pool_client" "ui" {
  name         = "${local.name_prefix}-ui"
  user_pool_id = aws_cognito_user_pool.this.id

  generate_secret                      = false
  allowed_oauth_flows_user_pool_client = false
  supported_identity_providers         = ["COGNITO"]

  # Explicit EMPTY lists, not omitted arguments. These are Optional+Computed in
  # the AWS provider, so simply deleting the arguments produces NO diff and the
  # stale callback/logout URLs would survive in Cognito forever. Setting them to
  # [] is what actually clears them.
  allowed_oauth_flows  = []
  allowed_oauth_scopes = []
  callback_urls        = []
  logout_urls          = []

  # HA-1 — native auth flows for humans:
  #   ALLOW_USER_AUTH          -> choice-based sign-in (WEB_AUTHN passkeys, and
  #                               EMAIL_OTP once the CUSTOM_AUTH Lambdas land).
  #   ALLOW_CUSTOM_AUTH        -> the email-OTP CUSTOM_AUTH challenge flow.
  #   ALLOW_REFRESH_TOKEN_AUTH -> keep the session alive.
  # USER_PASSWORD / SRP are intentionally dropped from the HUMAN client (the
  # AGENT client keeps USER_PASSWORD_AUTH — see aws_cognito_user_pool_client.agents).
  explicit_auth_flows = ["ALLOW_USER_AUTH", "ALLOW_CUSTOM_AUTH", "ALLOW_REFRESH_TOKEN_AUTH"]

  access_token_validity  = 1
  id_token_validity      = 1
  refresh_token_validity = 30
  token_validity_units {
    access_token  = "hours"
    id_token      = "hours"
    refresh_token = "days"
  }

  enable_token_revocation       = true
  prevent_user_existence_errors = "ENABLED"
}

# ---------------------------------------------------------------------------
# Agent USERS — one per var.agent_clients, each with a strong generated
# permanent password and placed in the appropriate group.
# ---------------------------------------------------------------------------

# Strong password per agent. Satisfies the pool password policy (>=12, upper +
# lower + number + symbol). Never emitted as a plain output — only stored in the
# single agent-credentials secret below.
resource "random_password" "agent" {
  for_each = toset(var.agent_clients)

  length           = 24
  min_lower        = 2
  min_upper        = 2
  min_numeric      = 2
  min_special      = 2
  override_special = "!@#%^*()-_=+" # policy-safe symbols (avoid quotes/backslash)
}

# Setting `password` (not `temporary_password`) makes the provider call
# AdminSetUserPassword with Permanent=true, so no first-login reset is needed.
# message_action = SUPPRESS => no invite email is sent (these are machine users).
resource "aws_cognito_user" "agent" {
  for_each = toset(var.agent_clients)

  user_pool_id   = aws_cognito_user_pool.this.id
  username       = local.agent_usernames[each.key]
  password       = random_password.agent[each.key].result
  message_action = "SUPPRESS"

  attributes = {
    email          = local.agent_usernames[each.key]
    email_verified = "true"
  }
}

resource "aws_cognito_user_in_group" "agent" {
  for_each = toset(var.agent_clients)

  user_pool_id = aws_cognito_user_pool.this.id
  group_name   = aws_cognito_user_group.this[local.agent_group_map[each.key]].name
  username     = aws_cognito_user.agent[each.key].username
}

# ---------------------------------------------------------------------------
# Secrets Manager: ONE secret holding all agent credentials (cost — a single
# secret, not one per agent). JSON shape consumed by scripts/agent_token.py:
#   { "pool_id", "client_id", "region",
#     "users": { "<slug>": { "username", "password", "groups": [...] } } }
# Only the secret ARN is exported — values never leave AWS / never hit git.
# ---------------------------------------------------------------------------
# ---------------------------------------------------------------------------
# SEC-SECRET-1 — customer-managed KMS CMK encrypting the agent-credentials
# secret (was the AWS-managed aws/secretsmanager key). ~$1/mo for the CMK.
#
# The key policy is the load-bearing part: it must let every principal that can
# READ the secret reach kms:Decrypt, or agent auth breaks. It grants exactly two
# things, and NOTHING wider:
#
#   1. EnableIAMRootPermissions — the account root gets kms:* on the key. This is
#      the standard AWS "delegate key access control to IAM" statement: it lets
#      IAM policies in THIS account govern the key and guarantees the account can
#      never lock itself out of its own CMK. Admin/CLI readers (agent_token.py
#      runs with an IAM user's creds — e.g. the deployer) reach kms:Decrypt via
#      their IAM permissions by virtue of this delegation.
#
#   2. AllowSecretsManagerUse — ANY principal in THIS account may use the key,
#      but ONLY indirectly through Secrets Manager (kms:ViaService =
#      secretsmanager.<region>.amazonaws.com) and only from this account
#      (kms:CallerAccount). This exactly replicates the behaviour of the
#      aws/secretsmanager managed key, so every current GetSecretValue caller
#      (agent runners minting tokens, the admin/CLI) keeps decrypting with NO IAM
#      change: "if you can GetSecretValue, you can decrypt". This is the grant
#      that prevents an agent lockout; narrowing it would break agent auth.
#
# The app Lambda deliberately reads NO secret (it validates JWTs against the
# public JWKS — see iam.tf: Secrets Manager is intentionally not granted), so no
# Lambda role needs a kms:Decrypt grant here. Verified: no secretsmanager
# GetSecretValue is granted to any Lambda role in this stack.
#
# SEC-FIX-9 (P2, 2026-07) — ASSESSED and INTENTIONALLY RETAINED (no policy
# change). The AllowSecretsManagerUse `Principal = "*"` was flagged as a wildcard
# decrypt grant. It is the CORRECT pattern here, not a bug:
#   * There is NO stable, non-admin IAM principal that legitimately decrypts this
#     secret. Agents authenticate as Cognito USERS (USER_PASSWORD_AUTH) and have
#     NO IAM identity. The secret is read only by whoever runs
#     scripts/agent_token.py with AWS creds — ad-hoc admin/deployer/CI identities
#     (today: IAM user feeds.deployer via the Admins group's AdministratorAccess,
#     plus account root by delegation). Hardcoding those ARNs would duplicate the
#     IAM control and risk locking out future/rotated deployer or CI identities.
#   * The REAL control lives at the IAM GetSecretValue layer and was verified
#     intact: enumerating every customer-managed policy in the account, only two
#     grant secretsmanager:GetSecretValue, and BOTH are scoped by condition/ARN to
#     OTHER secrets (a SageMaker DataZone-tagged secret; the birdup
#     origin-auth-token secret) — neither reaches this secret. No resource policy
#     on the secret. So the only path to plaintext today is admin-level identities.
#   * The two bounding conditions were verified present and correct against the
#     LIVE key policy (no drift): kms:ViaService = secretsmanager.<region> (decrypt
#     only THROUGH Secrets Manager, never direct KMS) and kms:CallerAccount =
#     this account (no cross-account use). This mirrors the aws/secretsmanager
#     managed key exactly.
#   * Residual risk (accepted): a FUTURE broad secretsmanager:GetSecretValue grant
#     to an in-account principal would gain decrypt. The guardrail is procedural —
#     treat any new `GetSecretValue` with Resource="*" (or matching this ARN) as a
#     security-review item; do NOT add one without scoping. See DECISIONS.md
#     (SEC-FIX-9) for the full rationale.
# ---------------------------------------------------------------------------
data "aws_iam_policy_document" "agent_credentials_kms" {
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

  statement {
    sid    = "AllowSecretsManagerUse"
    effect = "Allow"
    actions = [
      "kms:Decrypt",
      "kms:Encrypt",
      "kms:ReEncrypt*",
      "kms:GenerateDataKey*",
      "kms:CreateGrant",
      "kms:DescribeKey",
    ]
    resources = ["*"]
    principals {
      type        = "AWS"
      identifiers = ["*"]
    }
    condition {
      test     = "StringEquals"
      variable = "kms:ViaService"
      values   = ["secretsmanager.${var.aws_region}.amazonaws.com"]
    }
    condition {
      test     = "StringEquals"
      variable = "kms:CallerAccount"
      values   = [data.aws_caller_identity.current.account_id]
    }
  }
}

resource "aws_kms_key" "agent_credentials" {
  description             = "CMK encrypting the Spec Server agent-credentials Secrets Manager secret (SEC-SECRET-1). Policy replicates aws/secretsmanager: any in-account GetSecretValue reader decrypts via kms:ViaService; account root delegates to IAM."
  deletion_window_in_days = 30
  enable_key_rotation     = true
  policy                  = data.aws_iam_policy_document.agent_credentials_kms.json

  tags = local.tags
}

resource "aws_kms_alias" "agent_credentials" {
  name          = "alias/${local.name_prefix}-agent-credentials"
  target_key_id = aws_kms_key.agent_credentials.key_id
}

resource "aws_secretsmanager_secret" "agent_credentials" {
  name        = "${local.name_prefix}/agent-credentials"
  description = "All Spec Server AI-agent Cognito user credentials (username/password + groups) + pool/client/region. Consumed by scripts/agent_token.py to mint JWTs via USER_PASSWORD_AUTH."

  # SEC-SECRET-1 — encrypt with the customer-managed CMK above (was the AWS-
  # managed aws/secretsmanager key). In-place update (UpdateSecret KmsKeyId), NOT
  # a replacement; existing versions stay readable and future writes use the CMK.
  kms_key_id = aws_kms_key.agent_credentials.key_id

  # Fast recovery in dev; values are re-derivable by re-applying (new passwords).
  recovery_window_in_days = 7

  tags = local.tags
}

resource "aws_secretsmanager_secret_version" "agent_credentials" {
  secret_id = aws_secretsmanager_secret.agent_credentials.id

  secret_string = jsonencode({
    pool_id   = aws_cognito_user_pool.this.id
    client_id = aws_cognito_user_pool_client.agents.id
    region    = var.aws_region
    users = {
      for name in var.agent_clients : name => {
        username = aws_cognito_user.agent[name].username
        password = random_password.agent[name].result
        groups   = [local.agent_group_map[name]]
      }
    }
  })

  # The full agent roster is provisioned by scripts/enrol_agents.py (the
  # aws_cognito_user provider resource cannot create permanent-password users on
  # this pool — see the script header). That script owns the live secret's
  # `users` map (all enrolled agents, not just var.agent_clients), so Terraform
  # must NOT revert it on the next apply. Terraform still creates the secret and
  # seeds the initial bootstrap agents; the script merges the rest in place.
  lifecycle {
    ignore_changes = [secret_string]
  }
}

# ---------------------------------------------------------------------------
# Outputs — consumed by AUTH-2 (app JWT validator), AUTH-3 (API GW JWT
# authorizer), and scripts/agent_token.py. NO secret values here, only ARNs.
# ---------------------------------------------------------------------------

output "cognito_user_pool_id" {
  description = "Cognito user pool ID."
  value       = aws_cognito_user_pool.this.id
}

output "cognito_issuer_url" {
  description = "OIDC issuer URL. AUTH-3 sets this as the JWT authorizer `issuer`; AUTH-2 uses it to build the discovery/JWKS URL and to validate the token `iss` claim."
  value       = "https://${aws_cognito_user_pool.this.endpoint}"
}

output "cognito_jwks_uri" {
  description = "JWKS URI. AUTH-2's app-level validator fetches signing keys here to verify RS256 JWT signatures."
  value       = "https://${aws_cognito_user_pool.this.endpoint}/.well-known/jwks.json"
}

output "cognito_agents_client_id" {
  description = "Public `agents` app client ID used by all AI-agent users (USER_PASSWORD_AUTH)."
  value       = aws_cognito_user_pool_client.agents.id
}

output "cognito_ui_client_id" {
  description = "Public SPA (human) app client ID for the Authorization Code + PKCE flow."
  value       = aws_cognito_user_pool_client.ui.id
}

output "cognito_agent_audiences" {
  description = "JWT audiences accepted by the API GW authorizer + app validator: [agents client id, UI client id]. apigw.tf and lambda.tf read this."
  value       = local.cognito_agent_audiences
}

output "cognito_agent_credentials_secret_arn" {
  description = "ARN of the single Secrets Manager secret holding ALL agent credentials (username/password/groups + pool/client/region). Grant agent runners secretsmanager:GetSecretValue on THIS ARN only. Values are never output."
  value       = aws_secretsmanager_secret.agent_credentials.arn
}

# REMOVED (db3f4963, 2026-07-26): output "cognito_hosted_ui_domain" — the
# Hosted-UI domain it exposed no longer exists. Nothing consumed it: the SPA
# talks to `https://cognito-idp.${var.aws_region}.amazonaws.com` directly.

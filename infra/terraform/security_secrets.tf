# security_secrets.tf
# =============================================================================
# SEC-PII-1 (signup pepper — UNRESOLVED) + SEC-EDGE-1 (origin-lock secret).
#
# Two strong secrets generated IN TERRAFORM STATE via the `random` provider
# (already used by cognito.tf `random_password.agent`). They are NEVER placed in
# tfvars, never printed, never committed:
#   - origin_lock : the Cloudflare<->app shared origin-header secret (SEC-EDGE-1).
#     Cloudflare injects it on the `X-Origin-Lock` header via a Transform Rule;
#     the app compares it to ORIGIN_LOCK_SECRET to reject requests that bypass
#     the CDN. Read it out with `terraform output -raw origin_lock_secret` to
#     configure the Cloudflare rule.
#   - signup_pepper : DELIBERATELY RETAINED, CURRENTLY UNREFERENCED. Read the
#     block above the resource before touching it.
#
# `special = false` keeps both values env-var-safe (no quoting/escaping hazards
# in the Lambda environment block).
#
# SELF-CONTAINED on purpose (its own variable + output), so it stays merge-
# conflict-free with parallel work on lambda.tf / variables.tf / outputs.tf.
# =============================================================================

# ---------------------------------------------------------------------------
# Generated secrets (in-state; not tfvars, not printed).
# ---------------------------------------------------------------------------

# SEC-PII-1 — RESOLVED 2026-08-07 (task f63fe523). This resource is now LIVE and
# CONSUMED: `local.signup_pepper_effective` (signups.tf) feeds it to the signup
# WORKER's `SIGNUP_PEPPER`, and to nothing else.
#
# History, kept because it explains the shape of this: it used to feed
# SIGNUP_PEPPER to the API Lambda (lambda.tf). That was the WRONG process — the
# API never computes an email_hash. Task 468868fe removed that dead wiring,
# leaving this generator temporarily unreferenced; it was retained ON PURPOSE
# rather than tidied away, precisely so this cutover had a value to adopt.
# (SECURITY_DEEPDIVE.md's old "SIGNUP_PEPPER (set)" attestation was sampling that
# inert API-side copy, while the worker's real one was empty.)
#
# The cutover: the worker had SIGNUP_PEPPER="" (length 0) in prod, so every
# stored email_hash was an unsalted SHA-256. It could not be fixed by a bare
# apply, because `pk = SIGNUP#<email_hash>` — introducing a pepper re-keys every
# existing record and approve/reject then 404 on rows already in the table. It
# was applied in the window where the signups table had aged out to EMPTY under
# its 7-day TTL (verified by live Scan, Count=0, immediately before the apply),
# so there was nothing to re-key and no migration was needed.
#
# CHANGING OR ROTATING THIS VALUE RE-KEYS EVERY STORED HASH. `random_password`
# will not regenerate on its own, but tainting/replacing it, or setting
# `var.signup_pepper` to a different value, silently orphans every existing
# signup row. Only do it against an empty table or with a re-hash migration.
resource "random_password" "signup_pepper" {
  length  = 48
  special = false
}

resource "random_password" "origin_lock" {
  length  = 48
  special = false
}

# ---------------------------------------------------------------------------
# Variable — the staged origin-lock rollout switch.
# ---------------------------------------------------------------------------
variable "origin_lock_mode" {
  description = "Origin-lock enforcement mode (SEC-EDGE-1). 'off' (default) => the app ignores the origin-lock header (first apply is a no-op for origin-lock); 'warn' => log a mismatch but still serve; 'enforce' => reject requests missing/mismatching the shared secret. Stay 'off' until the Cloudflare Transform Rule injecting X-Origin-Lock is confirmed."
  type        = string
  default     = "off"

  validation {
    condition     = contains(["off", "warn", "enforce"], var.origin_lock_mode)
    error_message = "origin_lock_mode must be one of: off, warn, enforce."
  }
}

# ---------------------------------------------------------------------------
# Output — the origin-lock secret (SENSITIVE), so the orchestrator can read it
# via `terraform output -raw origin_lock_secret` to set the Cloudflare rule.
# The pepper is deliberately NOT output.
# ---------------------------------------------------------------------------
output "origin_lock_secret" {
  description = "The Cloudflare<->app shared origin-lock header secret (SEC-EDGE-1). Configure the Cloudflare Transform Rule to inject this as X-Origin-Lock. Read with: terraform output -raw origin_lock_secret."
  value       = random_password.origin_lock.result
  sensitive   = true
}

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

# SEC-PII-1 — KEEP THIS RESOURCE. It is intentionally UNREFERENCED right now, and
# `terraform plan` will therefore never show it changing. Do not "tidy it away".
#
# History: it used to feed SIGNUP_PEPPER to the API Lambda (lambda.tf). That was
# the WRONG process — the API never computes an email_hash. Task 468868fe removed
# that dead wiring, which leaves this generator with no consumer.
#
# It is retained on purpose, because deleting it would erase the last trace of
# SEC-PII-1 from the stack while the actual finding is still OPEN: the signup
# WORKER (signups.tf), the sole caller of email_hash(), receives the raw
# `var.signup_pepper`, which is UNSET in prod — verified live 2026-07-26:
# `spec-server-dev-signup-worker` has SIGNUP_PEPPER="" (length 0). Every stored
# email_hash is therefore an unsalted SHA-256 today. (Note SECURITY_DEEPDIVE.md's
# "SIGNUP_PEPPER (set)" attestation was sampling the inert API-side copy.)
#
# DO NOT simply wire this value onto the worker to "fix" it. `pk =
# SIGNUP#<email_hash>`, so introducing a pepper re-keys every existing record and
# approve/reject start 404ing on signups already in the table. That cutover is
# tracked as task f63fe523-2bbd-4195-82b6-7d24ec89ef4a and needs a re-hash
# migration, not a bare apply.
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

"""Environment-driven configuration for the Spec Server Flask app."""
from __future__ import annotations

import os


def _bool(name: str, default: bool = False) -> bool:
    val = os.environ.get(name)
    if val is None:
        return default
    return val.strip().lower() in {"1", "true", "yes", "on"}


#: The longest an invite may stay valid, in days. ``InviteIn.ttl_days`` enforces
#: it on a mint; ``invite_ttl_days`` clamps the ``INVITE_TTL_DAYS`` default to
#: it too (2e09b554), so the PreSignUp legacy-binding window (ACCESS-3) is
#: bounded by config as well as by the schema.
INVITE_TTL_MAX_DAYS = 90


def invite_ttl_days(raw: str | None) -> int:
    """``INVITE_TTL_DAYS`` (default 14) clamped to ``1..INVITE_TTL_MAX_DAYS``.

    Parsing is unchanged: a value that is not an integer still raises at boot."""
    days = int(raw) if raw is not None else 14
    return max(1, min(INVITE_TTL_MAX_DAYS, days))


class Config:
    # --- Database -------------------------------------------------------
    SQLALCHEMY_DATABASE_URI = os.environ.get(
        "DATABASE_URL",
        "postgresql+psycopg://spec:spec@localhost:5432/specserver",
    )
    SQLALCHEMY_TRACK_MODIFICATIONS = False
    # Pin every Postgres session to UTC (e11815c0). Most models.py timestamp columns
    # are naive ``TIMESTAMP`` written with an AWARE utcnow(); psycopg 3 binds that
    # as timestamptz and Postgres converts it with the SESSION TimeZone, so a
    # non-UTC server/database default would store local wall time instead of UTC
    # and skew every comparison against it (data-reviewer reproduced +14h/-8h).
    # A libpq startup option outranks ALTER DATABASE/ROLE ... SET timezone.
    SQLALCHEMY_ENGINE_OPTIONS = {
        "pool_pre_ping": True,
        "connect_args": {"options": "-c TimeZone=UTC"},
    }

    # --- Storage backend (DEC-4) ---------------------------------------
    # Which storage adapter to use: "postgres" (reference/default) or "dynamodb".
    # Both are fully implemented and behave identically (parity enforced by
    # tests/test_parity.py). Default keeps behaviour identical for local/Postgres
    # runs; the dynamodb adapter reads DYNAMODB_TABLE / DYNAMODB_ENDPOINT_URL /
    # AWS_* from the environment.
    STORAGE_BACKEND = os.environ.get("STORAGE_BACKEND", "postgres")

    # --- Logging (LOCK-7 follow-up) --------------------------------------
    # Root logger level, applied once at startup by app._configure_logging.
    # Default INFO (not the logging-module built-in WARNING): WARNING is cheaper
    # on CloudWatch ingest, but it leaves exactly the gap this closes — no
    # timeline of when/by whom a wedged lease was acquired, since lock_acquired/
    # lock_released/lock_recovered/lock_reaped are all INFO and only the
    # lock_stolen/lock_broken/lock_expired anomalies are WARNING. The lock INFO
    # lines are per-lease-transition, not per-request, so the added volume is
    # bounded; the noisy per-request third-party loggers (werkzeug/requests/
    # sqlalchemy/...) are floored separately in _configure_logging.
    LOG_LEVEL = os.environ.get("LOG_LEVEL", "INFO")

    # --- Behaviour ------------------------------------------------------
    # Default lease TTL (seconds) for a claimed task.
    LEASE_DEFAULT_TTL = int(os.environ.get("LEASE_DEFAULT_TTL", "1800"))
    # Hard server-side cap on a task lease's life, applied to the heartbeat
    # (LOCK-10, `POST /tasks/{id}/renew`). The task lease's twin of LOCK_MAX_TTL
    # below, and it exists for the same reason: the expired-lease reclaim in
    # claim-next is the ONLY thing that returns an abandoned task to the pool, so
    # an uncapped TTL would let one caller park a task's lease years out and
    # switch that safety net off. A larger request is CLAMPED, not rejected
    # (same contract as LOCK_MAX_TTL) — which is also what stops an absurd value
    # reaching `timedelta(seconds=...)` and raising OverflowError -> 500.
    LEASE_MAX_TTL = int(os.environ.get("LEASE_MAX_TTL", "3600"))           # 1 h

    # --- Request body size (PORT-6, ONBOARD-10) --------------------------
    # Global max request body in bytes. Flask returns a clean, descriptive 413
    # (see the RequestEntityTooLarge handler in app/__init__.py) above this
    # instead of a bare 500 mid-read — but that descriptive 413 only wins if
    # this limit sits BELOW the deployed platform's own cap. Deployed, the app
    # runs as a Lambda behind an API Gateway HTTP API (Mangum + a2wsgi); the
    # binding cap on that path is Lambda's 6 MB synchronous invocation payload
    # limit, since the ENTIRE proxy event (body + headers + requestContext) has
    # to fit in 6 MB, and a body API Gateway *would* mark binary is base64-
    # expanded x4/3 before it counts against that limit — budget for that worst
    # case even though the two content types /import accepts (text/markdown,
    # application/json) are text and are not expanded today. The previous
    # default (8 MiB) sat ABOVE the effective ~4.5 MB (~4.3 MiB) raw-body
    # ceiling implied by that 6 MB cap, so an import in that band would be
    # rejected outright by Lambda (RequestEntityTooLarge) and surface as the
    # platform's generic error, never reaching this handler's message. 4 MiB
    # raw keeps the base64 worst case (~5.6 MB) safely under 6 MB and still
    # fits many thousands of tasks (the in-repo SPEC.md averages ~350 B/task;
    # the 413 message itself quotes a deliberately conservative 4 KB/task).
    # Only raise this via MAX_CONTENT_LENGTH_BYTES if you also raise/verify the
    # platform cap — past ~4.5 MB the platform, not this value, binds.
    MAX_CONTENT_LENGTH = int(
        os.environ.get("MAX_CONTENT_LENGTH_BYTES", str(4 * 1024 * 1024))
    )

    # --- Response body size (list truncation) ----------------------------
    # The RESPONSE-side twin of MAX_CONTENT_LENGTH above, budgeting for the
    # platform's own expansion just like that comment's request-side x4/3
    # base64 reasoning — except the expansion mechanism here is NOT base64
    # framing. Deployed, the app is a Lambda behind an API Gateway HTTP API
    # via Mangum: for `application/json` responses Mangum takes the PLAIN-TEXT
    # branch (no base64), but the body is then embedded as a JSON STRING
    # inside the Lambda response envelope (`{"statusCode": ..., "body":
    # "<body>"}`), which the runtime re-`json.dumps`s — every `"` becomes
    # `\"` and every `\` becomes `\\`, inflating the body a second time.
    # Measured envelope inflation: 1.001x for plain prose, 1.107x for short
    # fields, 1.167x for CJK, and 1.557x for note bodies containing pasted
    # JSON — a 4,993,296-byte body produced a 7,774,918-byte envelope, over
    # the 6 MiB cap, so the previous 5,000,000 default still 500s. The
    # RIGOROUS ceiling is 2.0 (a body of only quotes/backslashes doubles;
    # Flask's JSON provider escapes raw control characters, so nothing worse
    # is possible): 2 * 3,000,000 = 6,000,000 bytes, provably under the
    # 6,291,456-byte (6 MiB) cap for ANY content, with headroom left for the
    # envelope's own framing (statusCode/headers/etc). list_page_response
    # trims the page and signals truncation via X-Has-More/Link instead of
    # ever hitting that ceiling.
    LIST_MAX_BYTES = int(os.environ.get("LIST_MAX_BYTES", str(3_000_000)))

    # --- Per-project isolation (ISO-4) ---------------------------------
    # When True, project-scoped routes additionally require the VERIFIED caller
    # to be a member of the project whose role grants the route's permission
    # (reader=>read, writer=>read+write, admin=>read+write+admin); a global
    # spec-admin bypasses. A non-member read 404s (existence hidden), a non-member
    # write/admin 403s. Default False => DORMANT: behaviour is byte-for-byte
    # identical to the global-group-only model. Flip ON only after every project
    # has its creator-admin + intended members backfilled (creator-auto-admin at
    # create_project runs regardless of this flag, so it is safe to flip later).
    PROJECT_ISOLATION_ENFORCED = _bool("PROJECT_ISOLATION_ENFORCED", False)

    # --- Invites (HA-2) -------------------------------------------------
    # Dedicated DynamoDB invites table backing invite-only human signup (NOT the
    # app single-table store). The admin endpoints (POST/GET /api/v1/admin/invites)
    # read/write it via boto3. Wired from terraform output `invites_table_name`.
    # UNSET (the local-dev default) => the admin invite endpoints return 501 so a
    # local run without the table is graceful rather than crashing.
    INVITES_TABLE = os.environ.get("INVITES_TABLE") or None
    # Days a freshly-minted invite stays valid (TTL). ~14d mirrors the bird gate.
    # Clamped to 1..INVITE_TTL_MAX_DAYS (90), the same bound InviteIn.ttl_days has.
    INVITE_TTL_DAYS = invite_ttl_days(os.environ.get("INVITE_TTL_DAYS"))
    # Base URL the join link is built from (e.g. https://spec.elasticninja.com).
    # The plaintext code is appended as ?code=<code>; empty => a relative link.
    INVITE_JOIN_BASE_URL = os.environ.get("INVITE_JOIN_BASE_URL", "")
    # ACCESS-3 / SEC-FIX-18 — HMAC pepper for an invite's email_binding. MUST equal
    # the PreSignUp Lambda's INVITE_PEPPER (both are fed from one Terraform
    # random_password.invite_pepper, invites.tf). Empty/short (< 32 chars) =>
    # minting an EMAIL-BOUND invite (incl. approve-a-signup) returns 503 rather
    # than storing an un-peppered address hash. Open invites are unaffected.
    # Secret: never log it; it lives only in the Lambda env / tfstate.
    INVITE_PEPPER = os.environ.get("INVITE_PEPPER", "")
    # DynamoDB endpoint override for local dev / tests (e.g. DynamoDB Local).
    DYNAMODB_ENDPOINT_URL = os.environ.get("DYNAMODB_ENDPOINT_URL") or None
    AWS_REGION = os.environ.get("AWS_REGION") or None

    # --- Agent enrollment tokens (ONBOARD-1/2) --------------------------
    # Dedicated DynamoDB table backing single-use agent-enrollment tokens (an
    # auth artifact, like invites — NOT the app single-table store). The admin
    # endpoints (POST/GET/DELETE /api/v1/admin/agent-enrollments) mint/list/revoke
    # via boto3. Wired from terraform output `agent_enrollments_table_name`. UNSET
    # (the local-dev default) => those endpoints return 501 so a local run without
    # the table is graceful rather than crashing. Only the SHA-256 token_hash is
    # ever stored; the plaintext token is returned ONCE and never persisted/logged.
    AGENT_ENROLLMENTS_TABLE = os.environ.get("AGENT_ENROLLMENTS_TABLE") or None
    # Seconds a freshly-minted enrollment token stays valid (TTL). Short-lived by
    # design (default 1h) — the redeem step (ONBOARD-3) also bounds on expires_at.
    ENROLL_TTL_SECONDS = int(os.environ.get("ENROLL_TTL_SECONDS", "3600"))
    # Base URL the enrollment link is built from (the UI origin). The plaintext
    # token rides in the fragment: f"{ENROLL_BASE_URL}/enroll#token=<token>".
    ENROLL_BASE_URL = os.environ.get("ENROLL_BASE_URL", "https://spec.elasticninja.com")
    # --- Agent enrollment REDEEM (ONBOARD-3) response knobs -------------------
    # The public redeem endpoint (POST /api/v1/agent-enrollments/redeem) hands a
    # newly-provisioned agent everything it needs to talk to the cloud API. These
    # describe the DEPLOYED API/pool so the returned recipe is copy-paste ready.
    # API base URL the onboarded agent should call (the deployed API origin).
    ENROLL_API_BASE = os.environ.get("ENROLL_API_BASE", "https://api.spec.elasticninja.com")
    # Cognito app-client id the agent mints tokens against (USER_PASSWORD_AUTH,
    # no client secret). UNSET => omitted from the recipe. Wired from terraform.
    ENROLL_COGNITO_CLIENT_ID = os.environ.get("ENROLL_COGNITO_CLIENT_ID") or None
    # Email-as-username domain for agent sign-in aliases (mirrors
    # scripts/enrol_agents.py): the alias is f"{agent_name}@{ENROLL_AGENT_DOMAIN}".
    ENROLL_AGENT_DOMAIN = os.environ.get("ENROLL_AGENT_DOMAIN", "agents.spec-server.internal")

    # --- Public request->approve signup queue (HA-7, bird Path A) ----------
    # The heavy public self-service path: POST /api/v1/signup (uniform-202
    # anti-enumeration intake) -> SQS -> worker -> GET /api/v1/validate magic
    # link -> admin approve -> provision (mint an HA-2 invite + SES join link).
    # Every knob is UNSET by default so a local run degrades gracefully: the
    # intake still returns its uniform 202 (without enqueuing), validate returns
    # the neutral "invalid", and approve provisions without sending email.
    #
    # Dedicated signups DynamoDB table (${name_prefix}-signups). Wired from the
    # signups.tf output `signups_table_name`. UNSET => validate/admin-signups
    # endpoints return the neutral/501 graceful paths.
    SIGNUPS_TABLE = os.environ.get("SIGNUPS_TABLE") or None
    # SQS intake queue URL the public POST /signup enqueues to (signups.tf output
    # `signup_intake_queue_url`). UNSET => intake returns 202 without enqueuing.
    SIGNUP_INTAKE_QUEUE_URL = os.environ.get("SIGNUP_INTAKE_QUEUE_URL") or None
    SQS_ENDPOINT_URL = os.environ.get("SQS_ENDPOINT_URL") or None
    # Per-IP fixed-window DynamoDB rate-limit counter for the public routes
    # (${name_prefix}-signup-ratelimit). UNSET => the in-app limiter fails open
    # (the edge/CDN limiter is the durable backstop).
    SIGNUP_RATELIMIT_TABLE = os.environ.get("SIGNUP_RATELIMIT_TABLE") or None
    SIGNUP_RATELIMIT_MAX = int(os.environ.get("SIGNUP_RATELIMIT_MAX", "5"))
    SIGNUP_RATELIMIT_WINDOW_S = int(os.environ.get("SIGNUP_RATELIMIT_WINDOW_S", "60"))
    # SEC-FIX-13 — degrade posture: when a CONFIGURED counter table ERRORS (DDB
    # pressure), the limiter must not fail fully open. It logs a WARNING and falls
    # back to a weak process-local per-instance soft cap at this budget (default
    # 10x the normal cap). Deliberately generous so a transient blip never blocks a
    # legit burst; the deterministic backstop is the edge/API-GW throttle
    # (SEC-FIX-14). Unset => computed as SIGNUP_RATELIMIT_MAX * 10.
    SIGNUP_RATELIMIT_DEGRADE_MAX = int(
        os.environ.get("SIGNUP_RATELIMIT_DEGRADE_MAX")
        or int(os.environ.get("SIGNUP_RATELIMIT_MAX", "5")) * 10
    )
    # Cloudflare Turnstile server-side secret. When SET, POST /signup verifies the
    # submitted turnstile_token server-side (a failed/absent token is dropped as a
    # bot). UNSET (dev default) => the Turnstile check is skipped entirely.
    TURNSTILE_SECRET = os.environ.get("TURNSTILE_SECRET") or None
    # Optional origin allow-list for the public routes. When SIGNUP_ENFORCE_ORIGIN
    # is on AND this is non-empty, POST /signup requires the Origin/Referer to
    # match one of these; enforcement off => skipped (dev default); enforcement ON
    # with this EMPTY => denies everything (fail closed, SEC-FIX-17). Exact-scheme
    # +host match.
    SIGNUP_ALLOWED_ORIGINS = [
        o.strip() for o in os.environ.get("SIGNUP_ALLOWED_ORIGINS", "").split(",") if o.strip()
    ]
    SIGNUP_ENFORCE_ORIGIN = _bool("SIGNUP_ENFORCE_ORIGIN", False)
    # Base URL the magic-link validation link is built from (e.g.
    # https://spec.elasticninja.com). The worker appends /validate?token=<link>.
    SIGNUP_VALIDATE_BASE_URL = os.environ.get("SIGNUP_VALIDATE_BASE_URL", "")
    # Per-email resend cap enforced async by the worker (never an oracle).
    SIGNUP_RESEND_CAP = int(os.environ.get("SIGNUP_RESEND_CAP", "3"))

    # --- SES transactional email (HA-6) --------------------------------------
    # Verified SES sender + configuration set for the auth/signup emails. Wired
    # from ses.tf outputs `ses_email_verification_pending`/`ses_from_address` and
    # `ses_configuration_set_name`. UNSET => email sends are skipped in dev.
    SES_FROM_ADDRESS = os.environ.get("SES_FROM_ADDRESS") or None
    SES_CONFIG_SET = os.environ.get("SES_CONFIG_SET") or None

    # Optional bearer tokens. Empty => auth disabled (local-only default).
    API_KEYS = [
        k.strip() for k in os.environ.get("API_KEYS", "").split(",") if k.strip()
    ]

    # --- Billing grantors (ACCESS-4, decision H1) ---------------------------
    # Comma-separated VERIFIED Cognito ``sub``s that may grant the money-bearing
    # membership: role ``manager`` or ``billing: true`` on POST /members (to GRANT
    # one the stored membership does not hold; keeping it needs none, 7fed3218). The
    # caller must ALSO pass the members route's global-admin gate. EMPTY (the
    # default) means nobody can grant them through the API: fail closed. Without
    # this list, any spec-admins token, including an admin AGENT, could
    # self-grant manager and read money, which H1 forbids. List only human
    # owners, never an agent principal. The values are Cognito subs (opaque
    # UUIDs). Keep them in gitignored config anyway, like the pool ids.
    BILLING_GRANTOR_SUBS = frozenset(
        s.strip() for s in os.environ.get("BILLING_GRANTOR_SUBS", "").split(",")
        if s.strip()
    )

    # --- Jira integration SSRF guard (SEC-FIX-1) -----------------------------
    # Allow-list of host suffixes a project's Jira `base_url` may target. The
    # server calls that URL server-side (transition-cache warmup + on every task
    # completion), so an unvalidated value is an authenticated SSRF primitive.
    # Default is Jira Cloud (`.atlassian.net`); override (comma-separated) ONLY to
    # deliberately permit a self-hosted Jira host, e.g.
    # JIRA_ALLOWED_HOST_SUFFIXES=.atlassian.net,.jira.mycorp.com
    # Regardless of this list, https is required and IP-literal
    # private/loopback/link-local hosts (and `localhost`) are always rejected.
    JIRA_ALLOWED_HOST_SUFFIXES = [
        s.strip() for s in os.environ.get(
            "JIRA_ALLOWED_HOST_SUFFIXES", ".atlassian.net"
        ).split(",") if s.strip()
    ]

    # --- Jira token encryption key (SEC-FIX-12) ------------------------------
    # The Fernet key(s) that encrypt a project's stored Jira API token. Two knobs
    # (the ARN takes precedence; env is the local/dev fallback):
    #   JIRA_TOKEN_ENCRYPTION_KEY_SECRET_ARN — when set, the key material is loaded
    #     ONCE at first use from this Secrets Manager secret (CMK-encrypted like
    #     agent-credentials) and cached in-process; the raw env var is ignored.
    #   JIRA_TOKEN_ENCRYPTION_KEY — the direct value used when no ARN is set.
    # Either source may hold a SINGLE key or a COMMA-SEPARATED list; with a list
    # the FIRST key is primary (used to encrypt) and ALL keys can decrypt
    # (cryptography's MultiFernet), which is how a zero-downtime key rotation
    # works: prepend the new key, re-encrypt lazily, then drop the old one.
    # Both UNSET (the local/dev default) => encrypt/decrypt fail closed with
    # EncryptionKeyMissing, so Jira stays prod-disabled-safe. The key material is
    # NEVER logged. app/crypto.py reads these from the environment directly (at
    # call time) so tests can monkeypatch them; they are registered here for
    # documentation and boot-guard visibility.
    JIRA_TOKEN_ENCRYPTION_KEY_SECRET_ARN = (
        os.environ.get("JIRA_TOKEN_ENCRYPTION_KEY_SECRET_ARN") or None
    )

    # --- Per-authenticated-principal API throttle (SEC-DOS-2) ----------------
    # A per-`sub` in-app rate limit layered AFTER the JWT is verified, on the
    # authenticated /api/v1 data-plane, so one token/tenant cannot starve the
    # single stage-wide API Gateway budget shared across ALL tokens. Keyed ONLY
    # on the VERIFIED access-token `sub` (never client input). FAILS OPEN: the
    # limiter is DISABLED unless API_RATELIMIT_TABLE is set, and any DynamoDB
    # error allows the request (never 429 a legit agent on a counter hiccup).
    # Reuses the signup-ratelimit DynamoDB table (distinct `apisub#` key
    # namespace) to avoid new infra/IAM. Generous default (120 req / 10 s per
    # sub) sits well above normal agent usage; both knobs are env-tunable.
    # Global spec-admins are EXEMPT (trusted operators — never throttle recovery
    # work). UNSET (the local/dev default) => the throttle is off (fail open).
    API_RATELIMIT_TABLE = os.environ.get("API_RATELIMIT_TABLE") or None
    API_RATELIMIT_MAX = int(os.environ.get("API_RATELIMIT_MAX", "120"))
    API_RATELIMIT_WINDOW_S = int(os.environ.get("API_RATELIMIT_WINDOW_S", "10"))
    # BILLING-5: a SEPARATE per-`sub` budget for the report routes, on the same
    # table (key namespace `report#`) and with the same fail-open rules, because
    # one report can read up to 20,000 items. Applies to every caller, global
    # admins included. Off whenever API_RATELIMIT_TABLE is unset.
    REPORT_RATELIMIT_MAX = int(os.environ.get("REPORT_RATELIMIT_MAX", "30"))
    # Clamped to >= 1: a 0 window would divide by zero inside the fail-open
    # limiter and silently disable it (security gate P2-3).
    REPORT_RATELIMIT_WINDOW_S = max(1, int(os.environ.get("REPORT_RATELIMIT_WINDOW_S", "60")))

    # --- Origin lock (SEC-EDGE-1) --------------------------------------------
    # The raw API Gateway execute-api hostname bypasses Cloudflare's WAF/rate
    # limits. Cloudflare injects a shared-secret request header on traffic it
    # proxies; when enforcing, the app rejects any request lacking it, so the
    # only reachable path is through Cloudflare. Staged rollout so we never break
    # live agents before confirming Cloudflare actually injects the header:
    #   off     (default) => hook is a no-op (current behaviour; safe default).
    #   warn              => log a WARNING on a missing/invalid header, do NOT block.
    #   enforce           => 403 on a missing/invalid header (fail-closed).
    # ORIGIN_LOCK_SECRET empty also degrades to off (never fail-closed with no
    # secret to compare against). The secret is compared constant-time and is
    # NEVER logged/echoed. Terraform wires these exact names.
    ORIGIN_LOCK_SECRET = os.environ.get("ORIGIN_LOCK_SECRET", "")
    ORIGIN_LOCK_MODE = os.environ.get("ORIGIN_LOCK_MODE", "off")
    ORIGIN_LOCK_HEADER = os.environ.get("ORIGIN_LOCK_HEADER", "X-Origin-Lock")

    # --- Cognito JWT auth (AUTH-2, group model per AUTH-10) -------------
    # Precedence ladder (see app/helpers.require_api_key):
    #   1. COGNITO_ISSUER set  -> require & validate a Cognito RS256 JWT and
    #                             enforce the permission derived from the token's
    #                             cognito:groups membership.
    #   2. else API_KEYS set   -> static bearer check (backward-compat).
    #   3. else                -> open (local-only default, unchanged).
    #
    # COGNITO_ISSUER is the OIDC issuer (terraform output `cognito_issuer_url`).
    # COGNITO_JWKS_URI defaults to "<issuer>/.well-known/jwks.json" when unset
    # (terraform output `cognito_jwks_uri`).
    COGNITO_ISSUER = os.environ.get("COGNITO_ISSUER") or None
    COGNITO_JWKS_URI = os.environ.get("COGNITO_JWKS_URI") or None
    # Accepted audiences (aud) OR client_id values — now the *agents* app-client
    # id plus the *UI* app-client id (comma-separated). Cognito access tokens
    # carry no `aud`, so we match `client_id` too. Empty => audience check
    # skipped. e.g. COGNITO_AUDIENCE=<agents_client_id>,<ui_client_id>
    COGNITO_AUDIENCE = [
        a.strip() for a in os.environ.get("COGNITO_AUDIENCE", "").split(",") if a.strip()
    ]
    # Expected `token_use` claim. Cognito access tokens use "access".
    COGNITO_TOKEN_USE = os.environ.get("COGNITO_TOKEN_USE", "access") or None
    # JWKS cache TTL (seconds) and clock leeway (seconds) for exp/nbf.
    JWKS_CACHE_TTL = int(os.environ.get("JWKS_CACHE_TTL", "3600"))
    # Min seconds between JWKS refetches driven by an unknown `kid` (bounds a
    # bogus-kid flood into at most one outbound fetch per interval — anti-DoS).
    JWKS_MIN_REFRESH_INTERVAL = int(os.environ.get("JWKS_MIN_REFRESH_INTERVAL", "30"))
    # Clock-skew tolerance (seconds) applied to exp/iat/nbf during JWT decode
    # (app/helpers.verify_jwt). A small non-zero default (SEC-FIX-4) absorbs
    # benign skew between Cognito's issuance clock and this server so a token
    # verified moments after issuance isn't 401'd for a fraction-of-a-second
    # iat/nbf-in-the-future. Env-overridable; keep it modest (skew, not lifetime).
    AUTH_LEEWAY = int(os.environ.get("AUTH_LEEWAY", "45"))
    # Access-token claim carrying the caller's Cognito group list.
    AUTH_GROUPS_CLAIM = os.environ.get("AUTH_GROUPS_CLAIM", "cognito:groups")
    # Group names -> permissions (union'd per user in app/helpers):
    #   AUTH_GROUP_ADMIN  => {read, write, admin}   (project/agent management)
    #   AUTH_GROUP_WRITE  => {read, write}          (task/epic/reservation/... writes)
    #   AUTH_GROUP_READ   => {read}                 (GET/HEAD)
    AUTH_GROUP_ADMIN = os.environ.get("AUTH_GROUP_ADMIN", "spec-admins")
    AUTH_GROUP_WRITE = os.environ.get("AUTH_GROUP_WRITE", "spec-writers")
    AUTH_GROUP_READ = os.environ.get("AUTH_GROUP_READ", "spec-readers")
    # The positive HUMAN marker (53e2f746, decision 2026-11-17). Membership grants
    # NO permission — it is not in the group->permission map above — it only
    # answers "is the verified caller a human?" (app.helpers.caller_is_human).
    # Admin-assigned only: /approve with human=true adds it; agent enrolment never
    # does. It is the ONLY human-vs-agent signal; the agent email suffix is
    # user-writable and must never be used for that decision. A blank override
    # falls back to the default (an empty group name would match nothing).
    AUTH_GROUP_HUMAN = (os.environ.get("AUTH_GROUP_HUMAN") or "").strip() or "spec-humans"
    # The CLIENT-role marker (STATUSLOG-9, ACCESS-5). Grants nothing: a token
    # carrying it is CONFINED to app.helpers.CLIENT_ALLOWED_ENDPOINTS (every other
    # route 404s, whatever other groups or memberships it has), never holds
    # billing, and is served client allow-list serializers
    # (app.helpers.caller_is_client). Must differ from the permission groups and
    # AUTH_GROUP_HUMAN (boot refuses otherwise). Blank -> the default.
    AUTH_GROUP_CLIENT = (os.environ.get("AUTH_GROUP_CLIENT") or "").strip() or "spec-clients"
    # The positive AGENT marker (9e76b046, decision 2026-11-21). Grants NO
    # permission (not in the group->permission map); it only answers "is the
    # verified caller an agent?" for agent-run telemetry writes
    # (app.helpers.require_agent_writer). Joined by scripts/enrol_agents.py, the
    # enrolment redeem, and scripts/backfill_agents.py for existing agents. Must
    # differ from the permission groups, AUTH_GROUP_HUMAN and AUTH_GROUP_CLIENT
    # (boot refuses otherwise). Blank -> the default.
    AUTH_GROUP_AGENT = (os.environ.get("AUTH_GROUP_AGENT") or "").strip() or "spec-agents"
    # Rollout switch for the agent marker. OFF (the default) while the group may
    # not exist yet or is not yet backfilled: a verified writer that is neither
    # human nor client and does NOT carry AUTH_GROUP_AGENT still writes telemetry
    # (the TELEM-2 negative rule) and a WARNING is logged. ON once
    # scripts/backfill_agents.py --apply has run: such a caller gets 403.
    AUTH_REQUIRE_AGENT_GROUP = _bool("AUTH_REQUIRE_AGENT_GROUP", False)

    # --- Sprint policy (SPRINT-12, SPRINTS_DEEPDIVE.md §7.4, H-S6) -------
    # The sprint policy of every project that has never set its own
    # ``sprint_policy``: ``off`` (default; nothing is checked) or ``advisory``
    # (task/epic writes that leave an open item without a sprint carry the
    # ``sprint_missing`` advisory). Never ``enforced``: that is a per-project
    # decision. Anything else refuses to boot.
    SPRINT_POLICY_DEFAULT = (os.environ.get("SPRINT_POLICY_DEFAULT") or "off").strip().lower()

    # --- Admin user-lifecycle API (HA-5) --------------------------------
    # Cognito user pool the admin endpoints (GET/POST /api/v1/admin/users...)
    # manage humans (and agents) in, via boto3 cognito-idp admin actions.
    # Approve/reject/block/delete/promote all operate on this pool. UNSET (the
    # local-dev default) => those endpoints return 501 so a local run without a
    # pool is graceful. Wired from terraform output `cognito_user_pool_id`.
    COGNITO_USER_POOL_ID = os.environ.get("COGNITO_USER_POOL_ID") or None

    # --- CORS (AUTH-7) --------------------------------------------------
    # Exact-match allow-list of browser origins for the dashboard. Empty =>
    # CORS disabled (local-only default). "*" is intentionally NOT honoured:
    # we never reflect a wildcard while Authorization/credentials are in play.
    CORS_ORIGINS = [
        o.strip() for o in os.environ.get("CORS_ORIGINS", "").split(",") if o.strip()
    ]
    CORS_MAX_AGE = int(os.environ.get("CORS_MAX_AGE", "600"))
    CORS_ALLOW_HEADERS = os.environ.get(
        "CORS_ALLOW_HEADERS", "Authorization, Content-Type, If-Match, Idempotency-Key"
    )
    CORS_ALLOW_METHODS = os.environ.get(
        "CORS_ALLOW_METHODS", "GET, HEAD, POST, PATCH, PUT, DELETE, OPTIONS"
    )
    # Response headers browsers are allowed to let JS read (CORS-safelisted
    # headers are exposed automatically; anything else needs this). Needed for
    # the dashboard to read the list-truncation headers (app.helpers.
    # list_page_response) cross-origin. Deliberately narrow — only these three.
    CORS_EXPOSE_HEADERS = os.environ.get(
        "CORS_EXPOSE_HEADERS", "X-Total-Count, X-Has-More, Link"
    )

    # --- Advisory resource leases (LOCK-3) ------------------------------
    # TTL knobs for POST /projects/{slug}/locks — mutual exclusion over a NAMED
    # resource outside the server (a deploy wave, a preview env, a worktree).
    # Distinct from LEASE_DEFAULT_TTL above, which is the per-TASK lease.
    #
    # The default is deliberately SHORTER than the task lease's 1800 s: a task
    # lease blocks only that task, a resource lease blocks EVERY agent that needs
    # that resource, so a short default plus a heartbeat (renew every TTL/3) beats
    # a long default. LOCK_MAX_TTL is a hard server-side cap that stops one
    # runaway agent parking `deploy:prod` for a day; a larger request is CLAMPED,
    # never rejected, and the granted ttl_seconds is reported back.
    #
    # The DynamoDB adapter reads these same two names from os.environ (as it does
    # for every setting), so both backends clamp identically.
    LOCK_DEFAULT_TTL = int(os.environ.get("LOCK_DEFAULT_TTL", "900"))    # 15 min
    LOCK_MAX_TTL = int(os.environ.get("LOCK_MAX_TTL", "3600"))           # 1 h

    # --- flask-smorest / OpenAPI ---------------------------------------
    API_TITLE = "Spec Server"
    API_VERSION = "v1"
    OPENAPI_VERSION = "3.0.3"
    OPENAPI_URL_PREFIX = "/"
    OPENAPI_JSON_PATH = "openapi.json"
    OPENAPI_SWAGGER_UI_PATH = "/docs"
    OPENAPI_SWAGGER_UI_URL = "https://cdn.jsdelivr.net/npm/swagger-ui-dist/"
    API_SPEC_OPTIONS = {
        "info": {
            "description": (
                "A concurrency-safe task/spec management API for AI coding "
                "agents. Replaces flat SPEC.md files: atomically claim the next "
                "task, complete it, and reserve collision-proof migration/table "
                "numbers. Each agent keeps its specs separate via the `owner` "
                "field on a shared per-project backlog."
            ),
        },
        "servers": [{"url": "/", "description": "This server"}],
    }


class TestConfig(Config):
    TESTING = True
    SQLALCHEMY_DATABASE_URI = os.environ.get(
        "TEST_DATABASE_URL", Config.SQLALCHEMY_DATABASE_URI
    )
    # Pinned so a stray LOG_LEVEL env var can't flip the test baseline.
    LOG_LEVEL = "INFO"
    # Auth OFF in tests unless a test opts in via its own config subclass —
    # pinned here so a stray COGNITO_*/CORS_* env var can't flip the baseline.
    API_KEYS = []
    # No billing grantors unless a test opts in (ACCESS-4), same rationale.
    BILLING_GRANTOR_SUBS = frozenset()
    # SPRINT-12: pinned so a stray SPRINT_POLICY_DEFAULT can't flip the baseline.
    SPRINT_POLICY_DEFAULT = "off"
    # Per-project isolation OFF by default so a stray PROJECT_ISOLATION_ENFORCED
    # env var can't flip the baseline; the ISO-4 tests set it on a subclass.
    PROJECT_ISOLATION_ENFORCED = False
    COGNITO_ISSUER = None
    COGNITO_JWKS_URI = None
    COGNITO_AUDIENCE = []
    CORS_ORIGINS = []
    # Invites off by default so a stray INVITES_TABLE env can't flip the baseline;
    # tests that exercise the admin endpoint set it explicitly on a subclass.
    INVITES_TABLE = None
    # A fixed, obviously-fake pepper so email-bound mint paths are testable. NOT a
    # secret and never used outside the test suite.
    INVITE_PEPPER = "test-only-invite-pepper-not-a-secret-000"
    # Agent-enrollment token table off by default (same rationale) — tests that
    # exercise the mint/list/revoke endpoints set it explicitly on a subclass.
    AGENT_ENROLLMENTS_TABLE = None
    # User-admin pool off by default (same rationale) — tests that exercise the
    # admin user endpoints set COGNITO_USER_POOL_ID explicitly on a subclass.
    COGNITO_USER_POOL_ID = None
    # Signup queue (HA-7) off by default so a stray env var can't flip the
    # baseline; the signup tests set these explicitly on a subclass.
    SIGNUPS_TABLE = None
    SIGNUP_INTAKE_QUEUE_URL = None
    SIGNUP_RATELIMIT_TABLE = None
    TURNSTILE_SECRET = None
    SIGNUP_ALLOWED_ORIGINS = []
    SIGNUP_ENFORCE_ORIGIN = False
    SES_FROM_ADDRESS = None
    SES_CONFIG_SET = None
    # Origin lock (SEC-EDGE-1) OFF by default so a stray ORIGIN_LOCK_* env var
    # can't flip the baseline; the origin-lock tests set these on a subclass.
    ORIGIN_LOCK_SECRET = ""
    ORIGIN_LOCK_MODE = "off"
    ORIGIN_LOCK_HEADER = "X-Origin-Lock"
    # Per-`sub` API throttle (SEC-DOS-2) OFF by default so a stray
    # API_RATELIMIT_TABLE env var can't flip the baseline; the throttle tests set
    # it explicitly on a subclass (and inject an in-memory counter table).
    API_RATELIMIT_TABLE = None
    # Jira token-encryption secret ARN (SEC-FIX-12) OFF by default so a stray env
    # var can't flip the baseline; the crypto tests set/patch it explicitly.
    JIRA_TOKEN_ENCRYPTION_KEY_SECRET_ARN = None

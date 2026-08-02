"""Application factory for the Spec Server."""
from __future__ import annotations

import click
from flask import Flask

from .config import Config
from .extensions import api, db
from .storage import make_storage
from .storage.errors import (
    BackendUnavailable,
    Conflict,
    LockHeld,
    LockNotHeld,
    NotFound,
    VersionConflict,
)


def create_app(config_object: type = Config) -> Flask:
    app = Flask(__name__)
    app.config.from_object(config_object)

    _validate_config(app)

    db.init_app(app)
    api.init_app(app)

    # Import models so SQLAlchemy is aware of them before create_all / queries.
    from . import models  # noqa: F401
    from . import idempotency  # noqa: F401  (HARDEN-3: registers IdempotencyKey)

    # Storage abstraction (SLS-2 / DEC-4): blueprints call current_app.storage.
    app.storage = make_storage(app.config)
    _register_origin_lock(app)
    _register_error_handlers(app)
    _register_cors(app)

    # Plain Flask blueprint (health probes) — not part of the OpenAPI surface.
    from .blueprints.health import bp as health_bp
    app.register_blueprint(health_bp)

    # flask-smorest blueprints (documented in OpenAPI).
    from .blueprints.admin import blp as admin_blp  # HA-2
    from .blueprints.agents import blp as agents_blp
    from .blueprints.chains import blp as chains_blp  # LOG-3
    from .blueprints.enroll import blp as enroll_blp  # ONBOARD-3 public redeem
    from .blueprints.epics import blp as epics_blp
    from .blueprints.jira_config import blp as jira_config_blp  # JIRA-5
    from .blueprints.jira_sync_retry import blp as jira_sync_retry_blp  # JIRA-11
    from .blueprints.locks import blp as locks_blp  # LOCK-4
    from .blueprints.log import blp as log_blp
    from .blueprints.members import blp as members_blp  # ISO-3
    from .blueprints.ports import blp as ports_blp
    from .blueprints.projects import blp as projects_blp
    from .blueprints.reservations import blp as reservations_blp
    from .blueprints.signup import blp as signup_blp  # HA-7
    from .blueprints.tasks import blp as tasks_blp

    api.register_blueprint(projects_blp)
    api.register_blueprint(agents_blp)
    api.register_blueprint(epics_blp)
    api.register_blueprint(members_blp)  # ISO-3 project-membership management
    api.register_blueprint(tasks_blp)
    api.register_blueprint(reservations_blp)
    api.register_blueprint(locks_blp)  # LOCK-4 advisory resource leases
    api.register_blueprint(ports_blp)
    api.register_blueprint(log_blp)
    api.register_blueprint(chains_blp)
    api.register_blueprint(admin_blp)
    api.register_blueprint(signup_blp)  # HA-7 public signup queue
    api.register_blueprint(enroll_blp)  # ONBOARD-3 public agent-enrollment redeem
    api.register_blueprint(jira_config_blp)  # JIRA-5
    api.register_blueprint(jira_sync_retry_blp)  # JIRA-11

    _register_cli(app)
    return app


def _validate_config(app: Flask) -> None:
    """Fail-closed boot guards for config foot-guns (ISO-7).

    ``PROJECT_ISOLATION_ENFORCED`` (ISO-4) authorizes project-scoped routes off
    the VERIFIED caller ``sub``, which exists ONLY on the Cognito JWT path. If it
    is turned ON while Cognito auth is not configured (``COGNITO_ISSUER`` unset —
    i.e. local/auth-off mode), ``require_project_perm`` has no verified identity
    and fails closed on EVERY project-scoped route, bricking the whole API with
    misleading 403/404s. Refuse to boot rather than come up in that state."""
    if app.config.get("PROJECT_ISOLATION_ENFORCED") and not app.config.get("COGNITO_ISSUER"):
        raise RuntimeError(
            "PROJECT_ISOLATION_ENFORCED is ON but COGNITO_ISSUER is unset: "
            "per-project isolation enforcement requires Cognito JWT auth so the "
            "caller has a verified identity to authorize against. Without it every "
            "project-scoped route fails closed (403/404), bricking the API. Set "
            "COGNITO_ISSUER, or turn PROJECT_ISOLATION_ENFORCED off."
        )

    # SEC-FIX-17: the signup/enroll origin-guard (`_origin_ok`) now fails CLOSED
    # when SIGNUP_ENFORCE_ORIGIN is on but SIGNUP_ALLOWED_ORIGINS is empty (it used
    # to fail open — enforcing nothing while reporting itself enabled). WARN-only,
    # not a raise: this guard runs on every boot including ones where the operator
    # hasn't set the allow-list yet, and a misconfig here should be loud but must
    # not brick the whole API (same reasoning as the SEC-FIX-2/SEC-FIX-3 guards
    # below — hard-failing boot on a misconfig would brick recovery).
    if app.config.get("SIGNUP_ENFORCE_ORIGIN") and not app.config.get("SIGNUP_ALLOWED_ORIGINS"):
        app.logger.warning(
            "signup: SIGNUP_ENFORCE_ORIGIN is on but SIGNUP_ALLOWED_ORIGINS is "
            "empty; the signup/enroll origin guard now DENIES every public "
            "signup/enroll request (fail-closed per SEC-FIX-17). Set "
            "SIGNUP_ALLOWED_ORIGINS to the intended origin(s), or turn "
            "SIGNUP_ENFORCE_ORIGIN off."
        )

    # Cognito ("prod") mode = COGNITO_ISSUER is set. The next two guards assert two
    # security controls that MUST hold whenever real JWT auth is active. Both are
    # WARN-only (like the origin-lock empty-secret heads-up): prod already sets both
    # correctly, and hard-failing boot on a misconfig would brick recovery — a loud
    # startup WARNING makes a regression visible without taking the API down.
    if app.config.get("COGNITO_ISSUER"):
        # SEC-FIX-3: with no accepted audience/client_id, _check_audience returns
        # early — the `aud`/`client_id` binding is fail-open, so a token minted for
        # a DIFFERENT app client would be accepted. Prod pins COGNITO_AUDIENCE.
        if not app.config.get("COGNITO_AUDIENCE"):
            app.logger.warning(
                "auth: COGNITO_ISSUER is set but COGNITO_AUDIENCE is empty; the "
                "token audience/client_id check is DISABLED (fail-open) — tokens "
                "from any Cognito app client in this pool are accepted. Set "
                "COGNITO_AUDIENCE to the intended app-client id(s)."
            )
        # SEC-FIX-2: the origin lock is what keeps the raw execute-api hostname
        # (which bypasses Cloudflare's WAF/rate limits) unreachable. If it is not
        # enforcing — or has no secret to compare against — that bypass is open.
        origin_mode = (app.config.get("ORIGIN_LOCK_MODE") or "off").strip().lower()
        if origin_mode != "enforce" or not app.config.get("ORIGIN_LOCK_SECRET"):
            app.logger.warning(
                "origin-lock: COGNITO_ISSUER is set but the origin lock is not "
                "enforcing (ORIGIN_LOCK_MODE=%s, secret %s); the raw execute-api "
                "bypass of Cloudflare's WAF/rate limits is NOT mitigated. Set "
                "ORIGIN_LOCK_MODE=enforce with a non-empty ORIGIN_LOCK_SECRET.",
                origin_mode,
                "set" if app.config.get("ORIGIN_LOCK_SECRET") else "empty",
            )


def _register_origin_lock(app: Flask) -> None:
    """Origin-lock gate (SEC-EDGE-1): staged off/warn/enforce switch.

    The raw API Gateway ``execute-api`` hostname bypasses Cloudflare's WAF/rate
    limits. Cloudflare injects a shared-secret request header (``ORIGIN_LOCK_HEADER``)
    on every path it proxies; when enforcing we reject any request lacking it, so
    the only reachable path is through Cloudflare. Staged so we never break live
    agents before confirming Cloudflare actually injects the header:

    * ``off`` (or an empty ``ORIGIN_LOCK_SECRET``) -> no-op (safe default).
    * ``warn``    -> log a WARNING on a missing/invalid header; do NOT block.
    * ``enforce`` -> 403 (generic ``Forbidden.``) on a missing/invalid header.

    Registered in ``create_app`` before the blueprints so it runs FIRST — ahead of
    the per-handler auth check. The provided header is compared to the secret in
    constant time (``hmac.compare_digest``); neither the secret nor the provided
    value is ever logged or echoed. CORS preflight ``OPTIONS`` is answered by API
    Gateway before the Lambda, so it never reaches this hook.
    """
    import hmac

    from flask import request
    from flask_smorest import abort

    mode = (app.config.get("ORIGIN_LOCK_MODE") or "off").strip().lower()
    secret = app.config.get("ORIGIN_LOCK_SECRET") or ""
    header = app.config.get("ORIGIN_LOCK_HEADER") or "X-Origin-Lock"

    # Misconfig heads-up (do not crash): enforcing with no secret degrades to off,
    # which silently disables the gate — warn once at startup so it's visible.
    if mode == "enforce" and not secret:
        app.logger.warning(
            "origin-lock: ORIGIN_LOCK_MODE=enforce but ORIGIN_LOCK_SECRET is empty; "
            "the origin gate is DISABLED (fail-open)."
        )

    # Safe default: no gate wiring at all when off or unconfigured.
    if mode == "off" or not secret:
        return

    secret_bytes = secret.encode("utf-8")

    @app.before_request
    def _origin_lock():
        # Compare on bytes: header values are latin-1 in Werkzeug, and
        # hmac.compare_digest on str raises TypeError for non-ASCII — comparing
        # bytes keeps a hostile non-ASCII header a clean mismatch, never a 500.
        provided = (request.headers.get(header) or "").encode("utf-8", "ignore")
        if hmac.compare_digest(provided, secret_bytes):
            return None
        if mode == "warn":
            app.logger.warning(
                "origin-lock: request without valid origin header (path=%s)",
                request.path,
            )
            return None
        # enforce: generic 403 with no hint that an origin header is expected.
        abort(403, message="Forbidden.")


#: Floor for the ``Retry-After`` on a lease 409 (LOCK-4). The honest answer is
#: "when the current lease expires", but never less than this: the per-principal
#: throttle allows 120 requests / 10 s (``API_RATELIMIT_MAX``), so a client that
#: obeys a sub-second Retry-After would spend its whole budget spinning on a lock.
#: Matches the agent-side back-off floor in ``AGENT_MUTEX_DEEPDIVE.md`` §6.4.
_LOCK_RETRY_AFTER_FLOOR = 5


def _retry_after_seconds(expires_at) -> int:
    """Whole seconds until ``expires_at`` (a lease 409's Retry-After), floored.

    ``None`` (a ``lock_not_held``, which has no expiry to report) -> the floor."""
    import math
    from datetime import datetime, timezone

    if expires_at is None:
        return _LOCK_RETRY_AFTER_FLOOR
    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=timezone.utc)
    remaining = (expires_at - datetime.now(timezone.utc)).total_seconds()
    return max(_LOCK_RETRY_AFTER_FLOOR, int(math.ceil(remaining)))


def _register_error_handlers(app: Flask) -> None:
    """Map backend-neutral storage errors to the HTTP status codes the API used
    before the storage abstraction. The body matches the flask-smorest error
    envelope the old ``abort(...)`` calls produced (``code``/``status``/``message``)
    so API consumers see byte-identical error responses."""
    from flask import jsonify
    from werkzeug.exceptions import RequestEntityTooLarge
    from werkzeug.http import HTTP_STATUS_CODES

    def _handler(status: int):
        def handle(err):
            return jsonify(
                code=status,
                status=HTTP_STATUS_CODES.get(status, "Unknown"),
                message=str(err),
            ), status
        return handle

    def _backend_unavailable(err):
        # SEC-FIX-6: BackendUnavailable is raised across the storage layer with the
        # raw driver/backend exception text (e.g. a psycopg OperationalError naming
        # the host/dbname, or a boto ClientError). That detail is useful for
        # server-side triage but MUST NOT reach the client — return a FIXED neutral
        # message and log the real cause instead. Status + envelope shape unchanged.
        app.logger.error("backend unavailable: %s", err)
        return jsonify(
            code=503,
            status=HTTP_STATUS_CODES.get(503, "Service Unavailable"),
            message="Backend temporarily unavailable.",
        ), 503

    def _lock_conflict(err):
        """The 409 for both resource-lease conflicts (LOCK-4).

        Registered for the ``LockHeld``/``LockNotHeld`` SUBCLASSES of ``Conflict``
        (Flask picks the most specific registered handler on the MRO), so the
        status code is the SAME 409 the generic handler would give — no new status
        code enters the contract, and 412 stays reserved for ``If-Match``.

        The only difference is the body: ``code`` carries the machine-readable
        discriminator (``lock_held`` / ``lock_not_held``) instead of the numeric
        status, because "who holds it and until when" is the one question the loser
        actually has. (It is therefore the one field in the error contract whose
        TYPE varies — a string here, an int everywhere else.)

        ``Retry-After`` is attached to ``lock_held`` ONLY. There, retrying is the
        correct response — acquire deliberately never blocks, so the caller backs
        off, and polling sooner than the current lease's expiry cannot succeed. A
        ``lock_not_held`` is NOT retryable: the caller is not the holder, so it must
        stop touching the resource, and a Retry-After would invite a loop that can
        never succeed."""
        body = {
            "code": err.code,
            "status": HTTP_STATUS_CODES.get(409, "Conflict"),
            "message": str(err),
            "resource": err.resource,
        }
        if not isinstance(err, LockHeld):
            return jsonify(body), 409
        body["holder"] = err.holder
        body["expires_at"] = err.expires_at.isoformat() if err.expires_at else None
        body["fence"] = err.fence
        return jsonify(body), 409, {
            "Retry-After": str(_retry_after_seconds(err.expires_at)),
        }

    app.register_error_handler(NotFound, _handler(404))
    app.register_error_handler(Conflict, _handler(409))
    app.register_error_handler(LockHeld, _lock_conflict)
    app.register_error_handler(LockNotHeld, _lock_conflict)
    app.register_error_handler(VersionConflict, _handler(412))
    app.register_error_handler(BackendUnavailable, _backend_unavailable)

    def _too_large(err):  # PORT-6: oversize import body -> a useful 413, not 500.
        limit = app.config.get("MAX_CONTENT_LENGTH")
        approx = f" (~{limit // 4096} tasks)" if limit else ""
        return jsonify(
            code=413,
            status=HTTP_STATUS_CODES.get(413, "Request Entity Too Large"),
            message=(
                f"Payload too large; the request body limit is {limit} bytes"
                f"{approx}. Split the SPEC.md into smaller imports, or raise "
                "MAX_CONTENT_LENGTH_BYTES on the server."
            ),
        ), 413

    app.register_error_handler(RequestEntityTooLarge, _too_large)


def _register_cors(app: Flask) -> None:
    """Config-driven CORS for the dashboard (AUTH-7).

    Echoes only exact allow-listed origins — never ``*`` — because the API is
    used with ``Authorization``/credentials, and ``*`` with credentials is both
    forbidden by browsers and unsafe. No-op when ``CORS_ORIGINS`` is empty."""
    from flask import request

    allow = set(app.config.get("CORS_ORIGINS") or [])
    if not allow:
        return

    methods = app.config.get("CORS_ALLOW_METHODS", "GET, HEAD, POST, PATCH, PUT, DELETE, OPTIONS")
    headers = app.config.get("CORS_ALLOW_HEADERS", "Authorization, Content-Type, If-Match, Idempotency-Key")
    max_age = str(app.config.get("CORS_MAX_AGE", 600))

    @app.after_request
    def _apply_cors(resp):
        origin = request.headers.get("Origin")
        if origin and origin in allow:
            resp.headers["Access-Control-Allow-Origin"] = origin
            resp.headers.add("Vary", "Origin")
            resp.headers["Access-Control-Allow-Credentials"] = "true"
            if request.method == "OPTIONS":
                resp.headers["Access-Control-Allow-Methods"] = methods
                resp.headers["Access-Control-Allow-Headers"] = headers
                resp.headers["Access-Control-Max-Age"] = max_age
        return resp


def _register_cli(app: Flask) -> None:
    @app.cli.command("init-db")
    def init_db() -> None:
        """Create all tables (idempotent). Used by the container entrypoint."""
        db.create_all()
        click.echo("Spec Server schema is ready.")

    @app.cli.command("drop-db")
    def drop_db() -> None:
        """Drop all tables. Destructive — dev only."""
        db.drop_all()
        click.echo("Dropped all tables.")

    @app.cli.command("reap-locks")
    @click.argument("slug", required=False)
    def reap_locks(slug: str | None) -> None:
        """Sweep stale advisory resource leases (LOCK-7). One project, or all.

        HYGIENE AND VISIBILITY ONLY — never correctness. An expired lease is
        already reclaimed INLINE by the next acquire's conditional write, and every
        read path reports the EFFECTIVE state, so an expired lease reads `expired`
        whether or not this ever runs (AGENT_MUTEX_DEEPDIVE.md 4.6). What this adds
        is a tidy stored `state` and, more usefully, one WARNING log line per lease
        whose holder never released it — the wedged-holder-nobody-noticed signal.

        Deliberately on-demand rather than a scheduled EventBridge+Lambda reaper
        (see DECISIONS.md): nothing waits on it, so paying for infra to run it
        every 15 minutes would buy no observable behaviour. Run it from a shell, or
        from a cron/scheduler later if the volume ever justifies one:

            flask reap-locks              # every project
            flask reap-locks spec-server  # one project

        Against the DEPLOYED table this needs prod credentials plus
        STORAGE_BACKEND=dynamodb and DYNAMODB_TABLE=<table> in the environment —
        which makes it aws-infra / deploy-coordinator territory, not a routine
        agent action. It is always safe to re-run: the sweep is idempotent.
        """
        store = app.storage
        slugs = [slug] if slug else [p.slug for p in store.list_projects()]
        total, failed = 0, []
        for one in slugs:
            try:
                count = store.reap_locks(one)
            except NotFound:
                raise click.ClickException(f"No such project: {one}") from None
            except Exception as exc:  # noqa: BLE001 — one bad project must not
                # abort the sweep of the others; report and carry on, then exit
                # non-zero so a caller (or a future cron) still sees the failure.
                failed.append(one)
                click.echo(f"{one}: FAILED ({exc})", err=True)
                continue
            total += count
            click.echo(f"{one}: {count} stale lease(s) marked expired")
        click.echo(f"total: {total} stale lease(s) across {len(slugs)} project(s)")
        if failed:
            raise click.ClickException(
                f"{len(failed)} project(s) could not be swept: {', '.join(failed)}")

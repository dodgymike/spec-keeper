"""Application factory for the Spec Server."""
from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta, timezone

import click
from flask import Flask

from .config import Config
from .extensions import api, db
from .storage import make_storage
from .storage.errors import (
    BackendUnavailable,
    Conflict,
    InvalidInput,
    LockHeld,
    LockNotHeld,
    NotFound,
    NotPermitted,
    ReportTooLarge,
    RunFrozen,
    TaskHeld,
    TimerRunning,
    VersionConflict,
)

_log = logging.getLogger(__name__)

#: ``flask reap-timers`` (TIME-6): how far back past the cap it looks for
#: entries by start time (a week, so a missed week of runs is still covered),
#: the most it may look (366 days), and how many timers one run may close.
REAP_TIMERS_LOOKBACK_HOURS = 168.0
REAP_TIMERS_MAX_LOOKBACK_HOURS = 366 * 24.0
REAP_TIMERS_LIMIT = 500


def create_app(config_object: type = Config) -> Flask:
    app = Flask(__name__)
    app.config.from_object(config_object)

    # Must run before _validate_config (which already emits app.logger.warning
    # calls) and before anything else touches app.logger: once root has a
    # handler, Flask's own has_level_handler check attaches nothing to the
    # "app" logger, avoiding a double emission of every app.* line (Flask's
    # default_handler would otherwise land on "app", an ancestor of
    # app.storage.locks).
    _configure_logging(app)

    _validate_config(app)

    db.init_app(app)
    api.init_app(app)

    # Import models so SQLAlchemy is aware of them before create_all / queries.
    from . import models  # noqa: F401
    from . import idempotency  # noqa: F401  (HARDEN-3: registers IdempotencyKey)

    # Storage abstraction (SLS-2 / DEC-4): blueprints call current_app.storage.
    app.storage = make_storage(app.config)
    _register_origin_lock(app)
    _register_client_confinement(app)
    _register_error_handlers(app)
    _register_cors(app)
    # SPRINT-1: ``advisories`` on 2xx write responses + X-Spec-Advisory.
    from . import advisories
    advisories.register(app)
    # 257ba424: registered LAST so it runs FIRST among after_request hooks,
    # so its 404 still gets the CORS headers like every other 404.
    from .scoped_reads import client_scope_backstop
    app.after_request(client_scope_backstop)

    # Plain Flask blueprint (health probes) — not part of the OpenAPI surface.
    from .blueprints.health import bp as health_bp
    app.register_blueprint(health_bp)

    # flask-smorest blueprints (documented in OpenAPI).
    from .blueprints.admin import blp as admin_blp  # HA-2
    from .blueprints.agents import blp as agents_blp
    from .blueprints.chains import blp as chains_blp  # LOG-3
    from .blueprints.clients import blp as clients_blp  # CLIENT-3
    from .blueprints.enroll import blp as enroll_blp  # ONBOARD-3 public redeem
    from .blueprints.epics import blp as epics_blp
    from .blueprints.jira_config import blp as jira_config_blp  # JIRA-5
    from .blueprints.jira_sync_retry import blp as jira_sync_retry_blp  # JIRA-11
    from .blueprints.locks import blp as locks_blp  # LOCK-4
    from .blueprints.log import blp as log_blp
    from .blueprints.me import blp as me_blp  # per-user project folders
    from .blueprints.members import blp as members_blp  # ISO-3
    from .blueprints.ports import blp as ports_blp
    from .blueprints.projects import blp as projects_blp
    from .blueprints.reservations import blp as reservations_blp
    from .blueprints.signup import blp as signup_blp  # HA-7
    from .blueprints.tasks import blp as tasks_blp
    from .blueprints.timers import blp as timers_blp  # TIME-4
    from .blueprints.rates import blp as rates_blp  # BILLING-3
    from .blueprints.reports import blp as reports_blp  # BILLING-5
    from .blueprints.telemetry import blp as telemetry_blp  # TELEM-2
    from .blueprints.model_prices import blp as model_prices_blp  # TELEM-3
    from .blueprints.portal import blp as portal_blp  # PORTAL-2 client portal
    from .blueprints.milestones import blp as milestones_blp  # SPRINT-4
    from .blueprints.sprints import blp as sprints_blp  # SPRINT-4

    api.register_blueprint(projects_blp)
    api.register_blueprint(agents_blp)
    api.register_blueprint(epics_blp)
    api.register_blueprint(members_blp)  # ISO-3 project-membership management
    api.register_blueprint(clients_blp)  # CLIENT-3 clients + project attachments
    api.register_blueprint(me_blp)  # /me/project-folders (per-user layout)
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
    api.register_blueprint(timers_blp)  # TIME-4 timers + time entries (own-time guard)
    api.register_blueprint(rates_blp)  # BILLING-3 rates (money guard, billing only)
    api.register_blueprint(reports_blp)  # BILLING-5 reports (own-time guard; money by billing)
    api.register_blueprint(telemetry_blp)  # TELEM-2 agent-run ingestion (agents only, no money)
    api.register_blueprint(model_prices_blp)  # TELEM-3 model prices (money guard, billing only)
    api.register_blueprint(portal_blp)  # PORTAL-2 (client-portal guard: client tokens only)
    api.register_blueprint(milestones_blp)  # SPRINT-4 milestones (write role, If-Match)
    api.register_blueprint(sprints_blp)  # SPRINT-4 sprints (write role, If-Match)

    _register_cli(app)
    return app


#: Third-party loggers floored to at least INFO regardless of LOG_LEVEL: at
#: DEBUG both log full request URLs including query strings (e.g. a
#: `/join?code=<invite>` link), but their INFO request lines stay useful in
#: local dev.
_LIB_INFO_FLOOR = ("werkzeug", "requests")

#: Third-party loggers floored to at least WARNING regardless of LOG_LEVEL — a
#: HIGHER floor than _LIB_INFO_FLOOR because these log sensitive/high-volume
#: material AT INFO, not only at DEBUG: sqlalchemy/psycopg log bound SQL
#: parameters; mangum logs "method path status" once per HTTP cycle at INFO,
#: and Cognito usernames ARE email addresses, so an admin-users route would
#: write a real email into a 30-day CloudWatch log group
#: (INVITES_EMAIL_PII_DEEPDIVE.md); botocore logs credential provenance and
#: urllib3 full redirect URLs; at DEBUG the AWS/HTTP clients also dump signed
#: request headers; alembic narrates every migration/autogenerate step at INFO.
#: Both floor lists use max(), i.e. they only ever make a library QUIETER than
#: LOG_LEVEL asks, never louder.
#:
#: Known, deliberate gap: SQLAlchemy's ``echo=True``/``SQLALCHEMY_ECHO`` sets
#: INFO EXPLICITLY on the child logger ``sqlalchemy.engine.Engine``, and an
#: explicit child level beats this inherited parent one — so echo would log full
#: SQL with bound parameters. Nothing in this repo enables echo (checked in
#: app/config.py, app/extensions.py, app/storage/postgres.py), and flooring the
#: Engine logger by name would silently break a debugging switch an operator
#: turned on ON PURPOSE. Never enable echo in a deployed environment.
_LIB_WARNING_FLOOR = (
    "sqlalchemy", "psycopg", "mangum", "botocore", "boto3", "urllib3", "s3transfer",
    "alembic",
)


def _resolve_level(raw: str) -> tuple[int, str | None]:
    """Tolerantly parse a LOG_LEVEL value into a stdlib logging level.

    Accepts a level name case-insensitively (via getLevelNamesMapping, Python
    3.11+) or a numeric string. Deliberately does NOT use logging.getLevelName
    as the parser: for an unknown name it returns the string "Level FOO"
    instead of raising, which would then blow up inside setLevel.

    Anything unparseable, or outside 0 < level <= CRITICAL, falls back to
    INFO — NOTSET/0 on the ROOT logger means "emit everything", not "off", so
    it's a trap, and a level above CRITICAL would silently disable even the
    alarm-bearing WARNINGs. Returns (level, bad_value_or_None) so the caller
    can log the fallback without failing boot; bad_value is always the
    stripped str form (never the raw input) and is None when empty, since an
    unset/empty LOG_LEVEL is "use the default", not a misconfiguration.
    """
    name = str(raw if raw is not None else "").strip()
    level = logging.getLevelNamesMapping().get(name.upper())
    if level is None:
        try:
            level = int(name)
        except ValueError:
            level = None
    if level is None or not (0 < level <= logging.CRITICAL):
        return logging.INFO, (name or None)
    return level, None


def _configure_logging(app: Flask) -> None:
    """LOG_LEVEL-driven root logging config, applied once at startup.

    Sets root's LEVEL always — a missing handler was never the reason the
    LOCK-7 INFO lines (lock_acquired/lock_released/lock_recovered/lock_reaped)
    were dropped; root sitting at logging's built-in default WARNING was.

    A StreamHandler is added ONLY when root has no handlers yet. That single
    `if not root.handlers` is the whole idempotency + Lambda story:
      (i) create_app() runs many times per pytest process; a second handler
          would duplicate every line.
      (ii) on AWS Lambda the runtime has ALREADY installed its own root
          handler (with its own JSON formatter when AWS_LAMBDA_LOG_FORMAT=
          JSON) — adding a second would duplicate every line and break that
          format. This is also why logging.basicConfig() is the WRONG call
          here: it is a documented no-op when root already has handlers, so
          on Lambda it would set no level at all and the fix would silently
          do nothing.
      (iii) under gunicorn root has NO handlers (gunicorn only configures its
          own gunicorn.error/gunicorn.access loggers), so we install one.

    Because we override root's level after the runtime configured it,
    LOG_LEVEL is authoritative in the deployed shape and takes precedence over
    Lambda's AWS_LAMBDA_LOG_LEVEL / advanced logging controls.
    """
    level, bad_value = _resolve_level(app.config.get("LOG_LEVEL", "INFO"))

    root = logging.getLogger()
    root.setLevel(level)
    if not root.handlers:
        handler = logging.StreamHandler()
        handler.setFormatter(
            logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s")
        )
        root.addHandler(handler)

    # SECURITY floors (see the module constants above): preserve today's
    # behaviour for third-party libs, not re-tune ours — today root sits at
    # WARNING so none of these emit; moving root to INFO would newly switch
    # them on without this.
    for name in _LIB_INFO_FLOOR:
        logging.getLogger(name).setLevel(max(level, logging.INFO))
    for name in _LIB_WARNING_FLOOR:
        logging.getLogger(name).setLevel(max(level, logging.WARNING))

    # Emitted LAST, after root's level and handler are both in place —
    # emitting earlier means it leaves only via logging.lastResort, or is
    # dropped entirely on a second create_app() in a process whose root is
    # already above WARNING. %r (not %s) neutralises embedded CR/LF and
    # U+2028/U+2029 before they reach the log stream; truncated to 50 chars so
    # a hostile value can't write an essay into the log. Never fails boot.
    if bad_value is not None:
        logging.getLogger(__name__).warning(
            "invalid LOG_LEVEL=%r, falling back to INFO", bad_value[:50]
        )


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

    # ACCESS-5: AUTH_GROUP_CLIENT confines every token that carries it. If it
    # named a permission group or the human marker, every such caller would be
    # confined (404 everywhere) or every client would read as staff. Refuse to
    # boot rather than come up in either state.
    if app.config.get("COGNITO_ISSUER"):
        from .helpers import client_group, human_group
        cfg = app.config
        clash = {cfg.get("AUTH_GROUP_ADMIN", "spec-admins"),
                 cfg.get("AUTH_GROUP_WRITE", "spec-writers"),
                 cfg.get("AUTH_GROUP_READ", "spec-readers"), human_group(cfg)}
        if client_group(cfg) in clash:
            raise RuntimeError(
                "AUTH_GROUP_CLIENT names a permission group or AUTH_GROUP_HUMAN; "
                "the client group must be its own group (it confines every token "
                "that carries it). Set AUTH_GROUP_CLIENT to a distinct group.")
        # 9e76b046: the agent marker lets its holder write agent-run telemetry.
        # Naming a permission, human or client group would mark every such
        # caller an agent. Refuse to boot (require_agent_writer also fails
        # closed on it, for a config changed after boot).
        from .helpers import agent_group
        if agent_group(cfg) in clash | {client_group(cfg)}:
            raise RuntimeError(
                "AUTH_GROUP_AGENT names a permission group, AUTH_GROUP_HUMAN or "
                "AUTH_GROUP_CLIENT; the agent marker must be its own group. Set "
                "AUTH_GROUP_AGENT to a distinct group.")

    # SPRINT-12: the server-wide sprint policy default is ``off`` or
    # ``advisory``; ``enforced`` is only ever a per-project choice (§7.4).
    from .sprint_policy import DEFAULT_POLICIES
    if (app.config.get("SPRINT_POLICY_DEFAULT") or "off") not in DEFAULT_POLICIES:
        raise RuntimeError(
            "SPRINT_POLICY_DEFAULT must be 'off' or 'advisory' (enforced is a "
            "per-project setting, never a server default).")

    # ACCESS-4: billing grantors are verified Cognito subs. Without Cognito the
    # list can never match anyone, and in the no-auth local mode every caller is
    # treated as a grantor anyway. A configured list therefore signals a deploy
    # that meant to have Cognito auth and does not. Refuse to boot.
    if app.config.get("BILLING_GRANTOR_SUBS") and not app.config.get("COGNITO_ISSUER"):
        raise RuntimeError(
            "BILLING_GRANTOR_SUBS is set but COGNITO_ISSUER is unset: billing "
            "grantors are verified Cognito subs, and without Cognito auth the "
            "billing permission is either open to everyone (no auth) or to nobody "
            "(API_KEYS). Set COGNITO_ISSUER, or clear BILLING_GRANTOR_SUBS."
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


def _register_client_confinement(app: Flask) -> None:
    """ACCESS-5: confine ``spec-clients`` tokens to the client allow-list.

    An app-level ``before_request`` registered after the origin lock and before
    every blueprint, so it runs before routing errors, blueprint hooks and
    request-body parsing: a client token off ``helpers.CLIENT_ALLOWED_ENDPOINTS``
    gets one uniform 404. ``helpers._verify_cognito_caller`` re-applies the same
    check on every authenticated route (the authoritative backstop)."""
    from .helpers import client_confinement_hook
    from .scoped_reads import install_scope_guard

    app.before_request(client_confinement_hook)
    # 257ba424: an unscoped scoped read inside a client request fails closed.
    install_scope_guard(app.storage)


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
    from .storage.sprints import SprintConflict
    from .storage.sprint_close import SprintUnprocessable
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
        if isinstance(err, TaskHeld):
            # 9e44bf07: who holds the task, so a retried claim that already
            # landed is recognisable (``owner`` == your slug) without parsing
            # the message. The same caller can already read it via GET.
            body["owner"] = err.owner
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
    # TIME-3: storage-layer refusals whose message is safe to return verbatim.
    app.register_error_handler(InvalidInput, _handler(422))
    app.register_error_handler(NotPermitted, _handler(403))

    def _timer_running(err):
        """TIME-4: ``409 code=timer_running``. ``entry`` is the running entry ONLY
        when it is the verified caller's own (it always is for a start: H9 is per
        person), so no path can ever put someone else's time in this body, and
        only in a project the caller can still see (cfd836f3), else
        ``hidden: true`` instead."""
        from .helpers import current_identity
        from .schemas import TimeEntryOut
        from .storage.timers import capped
        body = {"code": err.code, "status": HTTP_STATUS_CODES.get(409, "Conflict"),
                "message": str(err)}
        sub = (current_identity() or {}).get("sub")
        entry = getattr(err, "entry", None)
        if entry is not None and sub and entry.principal_sub == sub:
            # cfd836f3: never an entry in a project the caller has left.
            # A storage error here cannot reach the 503 handler (it is raised
            # inside an error handler): fail closed to ``hidden``.
            from .helpers import caller_can_see_project
            from .storage.errors import BackendUnavailable
            try:
                visible = caller_can_see_project(entry.project)
            except BackendUnavailable:
                visible = False
            if visible:
                body["entry"] = TimeEntryOut().dump(capped(entry))
            else:
                body["hidden"] = True
        return jsonify(body), 409

    app.register_error_handler(TimerRunning, _timer_running)

    def _report_too_large(err):
        """BILLING-4/5: ``422 code=report_too_large``. The generic ``InvalidInput``
        handler puts the numeric status in ``code``, which would drop the
        discriminator; this subclass handler (Flask picks the most specific on
        the MRO) keeps it, as ``_lock_conflict`` does for ``lock_held``. A
        report too large to read or return is refused, never truncated."""
        return jsonify(code=err.code,
                       status=HTTP_STATUS_CODES.get(422, "Unprocessable Entity"),
                       message=str(err)), 422

    app.register_error_handler(ReportTooLarge, _report_too_large)

    def _run_frozen(err):
        """TELEM-2: ``409 code=run_frozen`` (string ``code``, as ``lock_held``)."""
        return jsonify(code=err.code, status=HTTP_STATUS_CODES.get(409, "Conflict"),
                       message=str(err)), 409

    app.register_error_handler(RunFrozen, _run_frozen)

    def _sprint_conflict(err):
        """SPRINT-4: a sprint/milestone 409 with its STRING ``code``
        (``sprint_active_exists``, ``sprint_not_planned``, ``sprint_not_open``,
        ``sprint_is_backlog``, ``milestone_closed``,
        ``milestone_has_open_sprints``), as ``lock_held``. The subclass handler
        (most specific on the MRO) keeps the discriminator the generic
        ``Conflict`` handler would replace with 409. ``details`` are
        server-built (``active_sprint``: a stored sprint key), never input."""
        body = {"code": err.code, "status": HTTP_STATUS_CODES.get(409, "Conflict"),
                "message": str(err)}
        for k, v in (err.details or {}).items():
            body.setdefault(k, v)
        return jsonify(body), 409

    app.register_error_handler(SprintConflict, _sprint_conflict)

    def _sprint_unprocessable(err):
        """SPRINT-9: a close/cancel 422 with its STRING ``code``
        (``carry_over_target_required``, ``carry_over_target_invalid``); the
        subclass handler keeps the discriminator the ``InvalidInput`` handler
        would replace with 422."""
        body = {"code": err.code,
                "status": HTTP_STATUS_CODES.get(422, "Unprocessable Entity"),
                "message": str(err)}
        for k, v in (err.details or {}).items():
            body.setdefault(k, v)
        return jsonify(body), 422

    app.register_error_handler(SprintUnprocessable, _sprint_unprocessable)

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
    forbidden by browsers and unsafe. No-op when ``CORS_ORIGINS`` is empty.

    THIS APPLIES ONLY when app-level CORS is active, i.e. ``CORS_ORIGINS`` is
    non-empty — the local/self-hosted path. On the DEPLOYED server this code
    never runs: ``CORS_ORIGINS`` is not set in ``infra/terraform/lambda.tf``'s
    Lambda environment, so ``allow`` is empty and ``_apply_cors`` is never
    registered at all. The deployed server instead uses API Gateway HTTP API's
    gateway-managed CORS (``cors_configuration`` in
    ``infra/terraform/apigw.tf``), which answers preflight itself and — this is
    the part that matters — REPLACES, not merges with, any CORS headers the
    Lambda integration returns; whatever ``expose_headers`` is set there is the
    only thing a deployed browser ever sees, regardless of what this function
    sets. Widening it for the list-truncation headers there is a separate infra
    task (aws-infra territory), not something fixable in this app-level code."""
    from flask import request

    allow = set(app.config.get("CORS_ORIGINS") or [])
    if not allow:
        return

    methods = app.config.get("CORS_ALLOW_METHODS", "GET, HEAD, POST, PATCH, PUT, DELETE, OPTIONS")
    headers = app.config.get("CORS_ALLOW_HEADERS", "Authorization, Content-Type, If-Match, Idempotency-Key")
    max_age = str(app.config.get("CORS_MAX_AGE", 600))
    expose_headers = app.config.get("CORS_EXPOSE_HEADERS", "X-Total-Count, X-Has-More, Link")

    @app.after_request
    def _apply_cors(resp):
        origin = request.headers.get("Origin")
        if origin and origin in allow:
            resp.headers["Access-Control-Allow-Origin"] = origin
            resp.headers.add("Vary", "Origin")
            resp.headers["Access-Control-Allow-Credentials"] = "true"
            # Browsers only surface CORS-safelisted response headers to JS —
            # the dashboard needs this to read the list-truncation headers
            # (app.helpers.list_page_response) on a cross-origin GET.
            resp.headers["Access-Control-Expose-Headers"] = expose_headers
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

    @app.cli.command("reap-agent-runs")
    @click.argument("slug", required=False)
    @click.option("--ttl-hours", default=None, type=click.FloatRange(min=0, min_open=True),
                  help="Close open runs with no post for this long (default 12).")
    @click.option("--limit", default=500, show_default=True, type=click.IntRange(min=1),
                  help="Stop after closing this many runs per project; re-run for the rest.")
    def reap_agent_runs(slug: str | None, ttl_hours: float | None, limit: int) -> None:
        """Close abandoned agent runs (TELEM-3). One project, or all.

        An OPEN run (running/blocked) whose last post (the server-owned
        ``last_received_at``) is older than the TTL is closed as ``aborted``
        with ``source=reaped`` and ``ended_at`` = its last activity. The close
        is conditional (still open, same seq), so a racing post wins. It is a
        SOFT freeze: a later higher-seq post from the run's owner reopens it.
        On DynamoDB the sweep also clears stale open-run markers. Idempotent.

            flask reap-agent-runs              # every project
            flask reap-agent-runs spec-server  # one project

        Against the DEPLOYED table this needs prod credentials plus
        STORAGE_BACKEND=dynamodb and DYNAMODB_TABLE=<table>: aws-infra /
        deploy-coordinator territory, not a routine agent action.
        """
        from .storage import agent_runs as AR

        store = app.storage
        hours = ttl_hours if ttl_hours is not None else AR.REAP_TTL_HOURS
        cutoff = datetime.now(timezone.utc) - timedelta(hours=hours)
        if slug:
            try:
                store.get_project(slug)
            except NotFound:
                raise click.ClickException(f"No such project: {slug}") from None
            slugs = [slug]
        else:
            slugs = [p.slug for p in store.list_projects()]
        total, failed = 0, []
        for one in slugs:
            try:
                n = store.reap_agent_runs(one, cutoff=cutoff, limit=limit)
            except NotFound:
                # 45429d8a: deleted (or being deleted) since the list was read;
                # its runs go with the delete, so there is nothing to sweep.
                db.session.rollback()
                click.echo(f"{one}: skipped (project deleted or being deleted)")
                continue
            except Exception as exc:  # noqa: BLE001 -- report, carry on
                db.session.rollback()
                failed.append(one)
                click.echo(f"{one}: FAILED ({type(exc).__name__})", err=True)
                continue
            total += n
            click.echo(f"{one}: {n} run(s) reaped"
                       + (" (limit reached; re-run)" if n >= limit else ""))
        click.echo(f"total: {total} run(s) reaped across {len(slugs)} project(s)")
        if failed:
            raise click.ClickException(
                f"{len(failed)} project(s) could not be swept: {', '.join(failed)}")

    @app.cli.command("model-prices-add")
    @click.argument("path", type=click.Path(exists=True, dir_okay=False))
    @click.option("--by", "created_by", required=True,
                  help="Who is adding these prices (recorded on each row).")
    def model_prices_add(path: str, created_by: str) -> None:
        """Add model price rows from a JSON file (TELEM-3). Insert-only.

        The file is a JSON list of objects, each with ``price_class``
        (``<model>|<speed>|<tier>|<context>``), ``currency``, optional
        ``effective_from`` (ISO-8601 with an offset; default now), and
        ``per_mtok_minor`` / ``per_request_minor`` (integer minor units). Every
        row is validated before any is written; a change is a new row with a
        later ``effective_from``, a correction a back-dated one.

        Rows are then written ONE AT A TIME, not atomically: on a failure, the
        rows already echoed ``added`` were written. Re-run only the remainder;
        re-running the whole file adds duplicate rows (harmless for pricing --
        an identical newer row wins the tie -- but noisy in the history).

            flask model-prices-add prices.json --by operator-name
        """
        import json as _json
        from .storage import model_prices as MP
        from .storage.errors import InvalidInput

        with open(path, encoding="utf-8") as fh:
            rows = _json.load(fh)
        if not isinstance(rows, list) or not rows:
            raise click.ClickException("The file must hold a non-empty JSON list.")
        now = datetime.now(timezone.utc)
        try:
            MP.require_created_by(created_by)
        except InvalidInput as exc:
            raise click.ClickException(f"--by: {exc}") from None
        try:
            for i, row in enumerate(rows):
                MP.validate_new(row, now=now)
        except InvalidInput as exc:
            raise click.ClickException(f"row {i}: {exc}") from None
        for row in rows:
            dto = app.storage.create_model_price(row, created_by=created_by)
            click.echo(f"added {dto.price_class} from {dto.effective_from.isoformat()} "
                       f"({dto.public_id})")

    @app.cli.command("reap-timers")
    @click.argument("slug", required=False)
    @click.option("--lookback-hours", default=REAP_TIMERS_LOOKBACK_HOURS,
                  show_default=True,
                  type=click.FloatRange(min=0, min_open=True,
                                        max=REAP_TIMERS_MAX_LOOKBACK_HOURS),
                  help="Also check every entry that reached the cap in this many "
                       "hours, whoever started it.")
    @click.option("--limit", default=REAP_TIMERS_LIMIT, show_default=True,
                  type=click.IntRange(min=1),
                  help="Stop after closing this many timers; re-run for the rest.")
    def reap_timers(slug: str | None, lookback_hours: float, limit: int) -> None:
        """Close running timers past the cap (TIME-6). One project, or all.

        A running time entry older than ``TIMER_MAX_HOURS`` (default 12) is
        closed at ``started_at`` + cap with ``source=cap``, through the same
        ``stop_timer`` path as a person's own stop, with ``cap_only`` so the
        decision is made on the entry as locked or strongly read: a timer whose
        ``started_at`` was moved forward since it was listed is left running.
        Reads already show such an entry as capped; closing it also frees its
        place in the per-task runner limit and the person's running slot.

        What it checks, so the work per run is bounded:

        * every project member's one running timer (any age), and
        * every entry that STARTED between ``now - cap - lookback`` and
          ``now - cap`` (``--lookback-hours``, default a week), which covers
          non-members (an import, a member removed before cfd836f3).

        It closes at most ``--limit`` timers per run and says when more may
        remain. ``--limit`` bounds closes, not reads: an entry already closed at
        the cap inside the window is re-read (and not counted) on every run.
        Idempotent and safe beside live traffic: re-running closes nothing new,
        and a racing stop, start or delete simply wins.

            flask reap-timers              # every project
            flask reap-timers spec-server  # one project

        Against the DEPLOYED table this needs prod credentials plus
        STORAGE_BACKEND=dynamodb and DYNAMODB_TABLE=<table>, which makes it
        aws-infra / deploy-coordinator territory, not a routine agent action.
        """
        from .storage import timers as T

        store = app.storage
        at = T.now()
        cap = T.timer_max()
        if slug:
            try:
                store.get_project(slug)
            except NotFound:
                raise click.ClickException(f"No such project: {slug}") from None
            slugs = [slug]
        else:
            slugs = [p.slug for p in store.list_projects()]

        def _failed(one: str, what: str, exc: Exception) -> None:
            # Postgres: a database error leaves the session's transaction
            # aborted, and every later read or close would fail on it; roll it
            # back so one bad step costs only itself (a no-op on DynamoDB).
            db.session.rollback()
            if one not in failed:
                failed.append(one)
            # The type only: a database error's text can carry bound
            # parameters (a principal id, times).
            click.echo(f"{one}: FAILED to {what} ({type(exc).__name__})", err=True)

        # entry id -> (project slug, principal), in the order they are found.
        candidates: dict[str, tuple[str, str]] = {}
        seen_subs: set[str] = set()
        failed: list[str] = []
        lo = at - cap - timedelta(hours=lookback_hours)
        hi = at - cap
        for one in slugs:
            if not T.slug_ok(one):
                continue  # no timer can run on a legacy slug (7827c32d)
            try:
                members = store.list_members(one)
            except Exception as exc:  # noqa: BLE001 — as reap-locks: report, carry on
                _failed(one, "list members", exc)
                members = []
            for m in members:
                sub = m.principal_sub
                if sub in seen_subs:
                    continue
                seen_subs.add(sub)
                try:
                    dto = store.get_running_timer(sub)
                except InvalidInput:
                    continue  # not a uuid principal: it cannot run a timer
                except Exception as exc:  # noqa: BLE001
                    _failed(one, "read a member's timer", exc)
                    continue
                if dto is None or dto.source != "cap":
                    continue
                if slug and dto.project != slug:
                    continue
                candidates.setdefault(dto.public_id, (dto.project, sub))
            try:
                listed = store.list_time_entries(one, start=lo, end=hi)
            except Exception as exc:  # noqa: BLE001
                _failed(one, "list time entries", exc)
                listed = []
            for dto in listed:
                # Reads cap on read, so a running entry past the cap reads
                # source=cap. So does one already closed at the cap: the stop
                # below is a no-op for it, and is not counted.
                if dto.source == "cap":
                    candidates.setdefault(dto.public_id, (one, dto.principal_sub))

        closed: dict[str, int] = {}
        total = 0
        more = False
        for entry_id, (one, sub) in candidates.items():
            if total >= limit:
                more = True
                break
            try:
                before = store.get_time_entry(one, entry_id)
                if before.source != "cap":
                    continue
                after = store.stop_timer(one, entry_id, principal_sub=sub,
                                         cap_only=True)
            except NotFound:
                continue  # deleted since it was listed
            except Exception as exc:  # noqa: BLE001
                _failed(one, f"close entry {entry_id}", exc)
                continue
            # Counted when the stored entry changed and ended at the cap. A
            # person's stop or start landing between the two calls also closes
            # it at the cap, so the count can include such a concurrent close.
            if after.version != before.version and after.source == "cap":
                total += 1
                closed[one] = closed.get(one, 0) + 1
                _log.warning("%s", json.dumps({"timer_event": "reaped",
                                               "project": one, "entry": entry_id,
                                               "task": after.task_pubid}))
        for one in slugs:
            if one in closed:
                click.echo(f"{one}: {closed[one]} timer(s) closed at the cap")
        hours = cap.total_seconds() / 3600
        click.echo(f"total: {total} timer(s) closed at the cap across "
                   f"{len(slugs)} project(s) (cap {hours:g} h)")
        if more:
            click.echo(f"limit of {limit} reached; more may remain, re-run")
        if failed:
            raise click.ClickException(
                f"{len(failed)} project(s) could not be reaped: {', '.join(failed)}")

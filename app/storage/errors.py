"""Backend-neutral storage errors (SLS-2.1).

Adapters raise these instead of leaking SQLAlchemy ``IntegrityError`` or calling
``flask_smorest.abort`` directly. ``create_app`` registers one HTTP error handler
per type so status codes stay identical across backends:

    NotFound            -> 404
    Conflict            -> 409
      LockHeld          -> 409   (resource lease taken;    code="lock_held")
      LockNotHeld       -> 409   (not the lease's holder;  code="lock_not_held")
    VersionConflict     -> 412   (optimistic-lock / If-Match mismatch)
    BackendUnavailable  -> 503   (Postgres down / DynamoDB throttle after retries)

The two lock errors are ``Conflict`` SUBCLASSES on purpose: Flask resolves an
error handler by walking the exception's MRO, so the already-registered 409
handler covers them and no new status code enters the contract.
"""
from __future__ import annotations


class StorageError(Exception):
    """Base class for all backend-neutral storage errors."""


class NotFound(StorageError):
    """A requested entity (project/epic/task/... by slug/key/public_id) is absent."""


class Conflict(StorageError):
    """A uniqueness constraint was violated (duplicate key / reservation value)."""


class LockHeld(Conflict):
    """Acquire lost: the resource lease is held by a live holder (-> 409).

    Deliberately a ``Conflict`` subclass, so the existing 409 handler catches it
    and NO new HTTP code is introduced. It is NOT a ``VersionConflict``: 412 is
    reserved for ``If-Match`` optimistic locking and overloading it would blur two
    different contracts. Callers disambiguate on the machine-readable ``code``.

    Carries the current holder so the blueprint can answer the only question the
    loser actually has — who has it and until when (``{"code", "resource",
    "holder", "expires_at", "fence"}`` + a ``Retry-After``).
    """

    code = "lock_held"

    def __init__(self, resource: str, holder: str | None = None,
                 expires_at=None, fence: int | None = None):
        super().__init__(f"Resource lease '{resource}' is held.")
        self.resource = resource
        self.holder = holder
        self.expires_at = expires_at
        self.fence = fence


class LockNotHeld(Conflict):
    """Renew/release rejected: the caller is not the current holder (-> 409).

    Raised when the holder or the fence does not match, or the lease already
    expired. Renew NEVER resurrects an expired lease — a paused holder must not
    silently reclaim a resource another agent has already taken.
    """

    code = "lock_not_held"

    def __init__(self, resource: str, message: str | None = None):
        super().__init__(message or f"Resource lease '{resource}' is not held by you.")
        self.resource = resource


class VersionConflict(StorageError):
    """Optimistic-lock mismatch: the caller's If-Match version is stale (-> 412)."""


class BackendUnavailable(StorageError):
    """The backend is unreachable/throttled after retries (-> 503)."""

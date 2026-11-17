#!/usr/bin/env python3
"""Backfill the ``spec-humans`` marker group onto existing HUMAN users (53e2f746).

The human-vs-agent decision (2026-11-17) is a positive, admin-assigned Cognito
group, ``spec-humans`` (``AUTH_GROUP_HUMAN``), read from the verified token's
``cognito:groups`` by ``app.helpers.caller_is_human``. New humans get it on
``POST /api/v1/admin/users/<u>/approve`` with ``human: true``. This script gives
it to the humans who were approved BEFORE that existed.

Classification (never the e-mail suffix)
-----------------------------------------
A user is an AGENT if it is in the **agent-credentials roster** (the Secrets
Manager secret every agent signs in from — authoritative for Terraform-managed
agents) OR is an **enrolled agent** (a row in the agent-enrollments table, whose
deterministic Cognito alias is re-derived exactly as ``app/blueprints/enroll.py``
does). Roster/enrolment aliases are resolved to the immutable Cognito ``sub`` via
``AdminGetUser`` and matched on ``sub`` as well as alias. The pool signs in by
e-mail, so an agent that rewrites its own e-mail stops resolving under its alias:
every roster entry and every REDEEMED enrolment that does not resolve is
reported, and ``--apply`` refuses while any remain (it never guesses).

Every other user is a human CANDIDATE, and is ADDED only if all of these hold:

- enabled (a blocked/rejected user is skipped — re-approval marks it);
- already holds a permission group (admin/write/read) — a pending user is
  skipped, because ``/approve`` with ``human: true`` marks it;
- ``email_verified`` is true — a user that changed its own e-mail
  (``UpdateUserAttributes``) loses verification until it proves the new
  mailbox (defence in depth only; the unresolved-alias refusal is the real
  guard against a renamed agent);
- its e-mail is NOT on the synthetic agent domain. This never DECIDES "human";
  it only refuses to auto-mark an identity that looks like an agent but is
  absent from both agent sources (an inconsistency a human must look at).

Anything held back for a human to look at is printed as ``REVIEW``.

Flags / safety
--------------
- Dry-run by DEFAULT: prints every user it WOULD add, and why, and every skip.
  Writes nothing. ``--apply`` is required to call ``AdminAddUserToGroup``.
- ``--apply`` refuses (exit 2) if any roster entry or redeemed enrolment cannot
  be resolved to a pool user (the agent list would be incomplete) or the marker
  group does not exist yet (apply the Terraform first).
- Output names users by Cognito username (a sub UUID) and a masked e-mail whose
  domain is still shown: keep it on the operator console, never paste it into
  AGENT_LOG.md or a task note.
- Idempotent: users already in the marker group are skipped; re-runs are no-ops.
- Read-only on the secret: only each roster record's ``username`` is read. No
  password, token, or secret value is ever printed. E-mails are masked and the
  pool id is printed as its last 6 characters only.

Env
---
``POOL_ID`` (REQUIRED; ``COGNITO_USER_POOL_ID`` is the fallback — no default, per
CLAUDE.md), ``AGENT_CREDENTIALS_SECRET_ARN`` (or ``AGENT_CREDENTIALS_SECRET``,
REQUIRED), ``AGENT_ENROLLMENTS_TABLE`` (REQUIRED — terraform output
``agent_enrollments_table_name``), ``REGION`` (eu-west-1),
``ENROLL_AGENT_DOMAIN`` (agents.spec-server.internal), ``AUTH_GROUP_HUMAN``
(spec-humans), ``AUTH_GROUP_ADMIN``/``WRITE``/``READ`` (spec-admins/writers/readers).

AWS permissions for the operator running it: cognito-idp ListUsers,
AdminListGroupsForUser, AdminGetUser, GetGroup, AdminAddUserToGroup (apply only);
secretsmanager GetSecretValue on the agent-credentials secret; dynamodb Scan on
the agent-enrollments table.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys


def _env(name: str, default: str | None = None) -> str | None:
    val = (os.environ.get(name) or "").strip()
    return val or default


POOL_ID = _env("POOL_ID") or _env("COGNITO_USER_POOL_ID")
REGION = _env("REGION", "eu-west-1")
SECRET_ID = _env("AGENT_CREDENTIALS_SECRET_ARN") or _env("AGENT_CREDENTIALS_SECRET")
ENROLLMENTS_TABLE = _env("AGENT_ENROLLMENTS_TABLE")
AGENT_DOMAIN = _env("ENROLL_AGENT_DOMAIN", "agents.spec-server.internal")
HUMAN_GROUP = _env("AUTH_GROUP_HUMAN", "spec-humans")
ACCESS_GROUPS = frozenset({
    _env("AUTH_GROUP_ADMIN", "spec-admins"),
    _env("AUTH_GROUP_WRITE", "spec-writers"),
    _env("AUTH_GROUP_READ", "spec-readers"),
})

ADD = "ADD"
SKIP = "SKIP"
REVIEW = "REVIEW"


def _require_config() -> None:
    """Fail fast (exit 2, before any AWS call or output) on missing config."""
    missing = []
    if not POOL_ID:
        missing.append("POOL_ID (or COGNITO_USER_POOL_ID)")
    if not SECRET_ID:
        missing.append("AGENT_CREDENTIALS_SECRET_ARN (or AGENT_CREDENTIALS_SECRET)")
    if not ENROLLMENTS_TABLE:
        missing.append("AGENT_ENROLLMENTS_TABLE")
    if missing:
        print(
            "Missing required configuration: " + ", ".join(missing) + ". No default "
            "is substituted — a silent misconfiguration would classify against the "
            "wrong pool or an incomplete agent list. See the gitignored .env and "
            "`terraform -chdir=infra/terraform output`.",
            file=sys.stderr,
        )
        raise SystemExit(2)
    if HUMAN_GROUP in ACCESS_GROUPS:
        print(
            "AUTH_GROUP_HUMAN names a permission group; refusing — marking a user "
            "human would grant it that permission.",
            file=sys.stderr,
        )
        raise SystemExit(2)


# --------------------------------------------------------------------------- #
# Pure logic (unit-testable; no I/O)
# --------------------------------------------------------------------------- #
def roster_aliases(secret: dict) -> dict[str, str]:
    """Roster key -> lower-cased Cognito sign-in alias, from the secret's ``users``.

    Reads ONLY ``username`` (falling back to the key, as agent_token does); the
    password field is never touched."""
    users = secret.get("users") if isinstance(secret, dict) else None
    if not isinstance(users, dict):
        raise ValueError("agent-credentials secret has no 'users' map")
    out: dict[str, str] = {}
    for key, rec in users.items():
        rec = rec if isinstance(rec, dict) else {}
        alias = str(rec.get("username") or key).strip().lower()
        if alias:
            out[str(key)] = alias
    return out


# Mirrors app/blueprints/enroll.py (_sanitize_localpart / _provisioned_username /
# _DIGEST_HEX / _LOCALPART_MAX) and admin._hash. tests/test_human_marker.py
# (test_enrolled_alias_matches_server_derivation) pins this copy so it cannot drift.
_LOCALPART_MAX = 20
_DIGEST_HEX = 16


def _sanitize_localpart(value: str) -> str:
    v = (value or "").strip().lower()
    v = re.sub(r"[^a-z0-9._-]+", "-", v)
    v = v.strip("._-")[:_LOCALPART_MAX].strip("._-")
    return v or "x"


def enrolled_alias(agent_name: str, project_slug: str, domain: str) -> str:
    digest = hashlib.sha256(
        f"{agent_name}\x00{project_slug}".encode("utf-8")
    ).hexdigest()[:_DIGEST_HEX]
    return (
        f"{_sanitize_localpart(agent_name)}.{_sanitize_localpart(project_slug)}"
        f".{digest}@{domain}"
    ).lower()


def enrollment_aliases(rows, domain: str, *, redeemed_only: bool = False) -> set[str]:
    """Derived Cognito aliases for enrolment rows.

    ``redeemed_only`` keeps rows that were ever redeemed: ``used_at`` is set OR
    status is ``used``. The admin revoke flips status to ``revoked`` without a
    ``#s = active`` condition and never clears ``used_at``, so status alone would
    let a redeemed-then-revoked agent (whose Cognito user stays live) slip out of
    the unresolved-alias refusal."""
    out: set[str] = set()
    for it in rows or []:
        if redeemed_only and it.get("used_at") is None and it.get("status") != "used":
            continue
        name, slug = it.get("agent_name"), it.get("project_slug")
        if name and slug:
            out.add(enrolled_alias(str(name), str(slug), domain))
    return out


def mask_email(email: str | None) -> str:
    if not email or "@" not in email:
        return "-"
    local, _, dom = email.partition("@")
    return f"{local[:1]}***@{dom}"


def classify(users, *, agent_subs, agent_aliases, human_group, access_groups, agent_domain):
    """Return ``[(user, verdict, reason)]`` for every pool user.

    ``users``: dicts with ``username``, ``sub``, ``email``, ``email_verified``
    (bool), ``enabled`` (bool), ``groups`` (list). Agent detection is by roster /
    enrolment ONLY; the agent-domain check below can only HOLD a user back."""
    suffix = f"@{agent_domain.lower()}" if agent_domain else None
    out = []
    for u in users:
        email = (u.get("email") or "").strip().lower()
        uname = (u.get("username") or "").strip().lower()
        groups = set(u.get("groups") or [])
        if (u.get("sub") and u["sub"] in agent_subs) or uname in agent_aliases or (
            email and email in agent_aliases
        ):
            out.append((u, SKIP, "agent (roster or enrollment)"))
        elif human_group in groups:
            out.append((u, SKIP, "already marked"))
        elif not u.get("enabled", False):
            out.append((u, SKIP, "disabled (blocked/rejected); re-approval marks it"))
        elif not (groups & access_groups):
            out.append((u, SKIP, "pending (no permission group); approval marks it"))
        elif not u.get("email_verified", False):
            out.append((u, REVIEW, "e-mail not verified (changed e-mail?) - check by hand"))
        elif suffix and (email.endswith(suffix) or uname.endswith(suffix)):
            out.append((u, REVIEW, "agent-domain identity absent from roster and enrollments"))
        else:
            out.append((u, ADD, "not an agent (roster/enrollments); approved; verified e-mail"))
    return out


# --------------------------------------------------------------------------- #
# Live I/O
# --------------------------------------------------------------------------- #
def _attrs(user, key="Attributes"):
    return {a.get("Name"): a.get("Value") for a in (user.get(key) or [])}


def load_secret(secret_id: str) -> dict:
    import boto3

    resp = boto3.client("secretsmanager", region_name=REGION).get_secret_value(
        SecretId=secret_id
    )
    return json.loads(resp["SecretString"])


def scan_enrollments(table_name: str) -> list[dict]:
    import boto3

    table = boto3.resource("dynamodb", region_name=REGION).Table(table_name)
    kwargs = {
        "ProjectionExpression": "agent_name, project_slug, #s, used_at",
        "ExpressionAttributeNames": {"#s": "status"},  # reserved word
    }
    rows: list[dict] = []
    while True:
        resp = table.scan(**kwargs)
        rows.extend(resp.get("Items", []))
        if not resp.get("LastEvaluatedKey"):
            return rows
        kwargs["ExclusiveStartKey"] = resp["LastEvaluatedKey"]


def resolve_sub(idp, alias: str, pool_id: str | None = None) -> str | None:
    """Cognito ``sub`` for a sign-in alias, or None if no such user. Any other
    error (throttle, auth) propagates: the run aborts before any write."""
    from botocore.exceptions import ClientError

    try:
        got = idp.admin_get_user(UserPoolId=pool_id or POOL_ID, Username=alias)
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") == "UserNotFoundException":
            return None
        raise
    return _attrs(got, "UserAttributes").get("sub")


def resolve_agents(idp, roster: dict[str, str], enroll_rows, domain: str,
                   pool_id: str | None = None):
    """Resolve every agent alias to its immutable ``sub``.

    Returns ``(agent_subs, agent_aliases, unresolved)``. ``unresolved`` lists every
    alias that SHOULD name a live pool user but does not: every roster entry and
    every REDEEMED enrolment (status=used). The pool signs in by e-mail, so an
    agent that rewrote its e-mail no longer resolves under its alias and would
    otherwise fall through to the human checks; ``--apply`` refuses while this
    list is non-empty. An unredeemed enrolment has no user yet, so its ``None``
    is expected and not reported."""
    redeemed = enrollment_aliases(enroll_rows, domain, redeemed_only=True)
    every_enrolled = enrollment_aliases(enroll_rows, domain)
    agent_aliases = set(roster.values()) | every_enrolled
    agent_subs: set[str] = set()
    unresolved: list[str] = []
    for key, alias in sorted(roster.items()):
        sub = resolve_sub(idp, alias, pool_id)
        if sub:
            agent_subs.add(sub)
        else:
            unresolved.append(f"roster entry {key!r}")
    for alias in sorted(every_enrolled):
        sub = resolve_sub(idp, alias, pool_id)
        if sub:
            agent_subs.add(sub)
        elif alias in redeemed:
            unresolved.append(f"redeemed enrolment {alias.split('@', 1)[0]!r}")
    return agent_subs, agent_aliases, unresolved


def list_users(idp) -> list[dict]:
    users: list[dict] = []
    for page in idp.get_paginator("list_users").paginate(UserPoolId=POOL_ID):
        for raw in page.get("Users", []):
            a = _attrs(raw)
            username = raw.get("Username")
            groups: list[str] = []
            for gp in idp.get_paginator("admin_list_groups_for_user").paginate(
                UserPoolId=POOL_ID, Username=username
            ):
                groups.extend(g["GroupName"] for g in gp.get("Groups", []))
            users.append({
                "username": username,
                "sub": a.get("sub"),
                "email": a.get("email"),
                "email_verified": str(a.get("email_verified", "")).lower() == "true",
                "enabled": bool(raw.get("Enabled", False)),
                "groups": groups,
            })
    return users


def _parse_args(argv) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description="Add existing human users to the spec-humans marker group (53e2f746).",
    )
    p.add_argument("--apply", action="store_true",
                   help="Actually add users. Without this the run is a dry-run.")
    return p.parse_args(argv)


def main(argv=None) -> int:
    args = _parse_args(sys.argv[1:] if argv is None else argv)
    _require_config()
    mode = "APPLY" if args.apply else "DRY-RUN"
    print(f"== spec-humans BACKFILL [{mode}] ==  pool=...{POOL_ID[-6:]}  group={HUMAN_GROUP}")

    import boto3

    idp = boto3.client("cognito-idp", region_name=REGION)
    try:
        roster = roster_aliases(load_secret(SECRET_ID))
        rows = scan_enrollments(ENROLLMENTS_TABLE)
    except Exception as exc:  # noqa: BLE001 - generic: never surface secret material
        print(f"ERROR: could not load the agent lists ({type(exc).__name__}).", file=sys.stderr)
        return 2

    agent_subs, agent_aliases, unresolved = resolve_agents(idp, roster, rows, AGENT_DOMAIN)
    print(f"Agents: roster={len(roster)} enrolment-rows={len(rows)} "
          f"resolved-subs={len(agent_subs)} unresolved={len(unresolved)}")
    for what in unresolved:
        print(f"  ! {what} has no pool user under its alias (renamed e-mail? deleted?)")

    decisions = classify(
        list_users(idp), agent_subs=agent_subs, agent_aliases=agent_aliases,
        human_group=HUMAN_GROUP, access_groups=ACCESS_GROUPS, agent_domain=AGENT_DOMAIN,
    )
    for verdict in (ADD, REVIEW, SKIP):
        rows = [d for d in decisions if d[1] == verdict]
        print(f"\n{verdict}: {len(rows)}")
        for u, _, reason in rows:
            print(f"  {u['username']:<38} {mask_email(u.get('email')):<32} {reason}")

    to_add = [u for u, v, _ in decisions if v == ADD]
    if not args.apply:
        print(f"\nDRY-RUN: nothing written. --apply would add {len(to_add)} user(s).")
        return 0
    if unresolved:
        print("\nREFUSING --apply: unresolved roster/redeemed-enrolment aliases (the "
              "agent list is incomplete; resolve them by hand first).",
              file=sys.stderr)
        return 2
    try:
        idp.get_group(GroupName=HUMAN_GROUP, UserPoolId=POOL_ID)
    except idp.exceptions.ResourceNotFoundException:
        print(f"\nREFUSING --apply: group {HUMAN_GROUP!r} does not exist; apply the "
              "Terraform first.", file=sys.stderr)
        return 2

    failed = 0
    for u in to_add:
        try:
            idp.admin_add_user_to_group(
                UserPoolId=POOL_ID, Username=u["username"], GroupName=HUMAN_GROUP
            )
            print(f"  ok   {u['username']}")
        except Exception as exc:  # noqa: BLE001
            failed += 1
            print(f"  FAIL {u['username']} ({type(exc).__name__})")
    print(f"\nBACKFILL done: added={len(to_add) - failed} failed={failed}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())

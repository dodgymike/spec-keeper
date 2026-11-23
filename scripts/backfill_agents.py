#!/usr/bin/env python3
"""Backfill the ``spec-agents`` marker group onto existing AGENT users (9e76b046).

The human decision of 2026-11-21 adds a POSITIVE agent marker: a Cognito group,
``spec-agents`` (``AUTH_GROUP_AGENT``), read from the verified token's
``cognito:groups`` by ``app.helpers.require_agent_writer``. Agent-run telemetry
writes require it once ``AUTH_REQUIRE_AGENT_GROUP`` is on. New agents join it
on enrolment (``scripts/enrol_agents.py`` and the enrolment redeem); this script
gives it to the agents enrolled BEFORE that existed.

Who is an agent (never the e-mail suffix)
-----------------------------------------
Exactly the identities ``scripts/backfill_humans.py`` treats as agents: every
entry of the **agent-credentials roster** (the Secrets Manager secret every
agent signs in from) and every **enrolled agent** (a row in the
agent-enrollments table, whose Cognito alias is re-derived exactly as
``app/blueprints/enroll.py`` does). Each alias is resolved with
``AdminGetUser``; the marker is added by the resolved Cognito username (the
immutable ``sub`` on this pool).

The enrolment table forgets: its DynamoDB TTL is on ``expires_at``, which a
redeem keeps, so a redeemed row is garbage-collected hours after it is used
(data-reviewer). So the pool is ALSO swept (``ListUsers``) for users on the
synthetic agent domain (``ENROLL_AGENT_DOMAIN``) that neither list names. The
domain NEVER decides "agent" on its own: a self-signup that burns an open
invite is auto-verified by the PreSignUp Lambda and may pick an agent-domain
address, so "enabled, verified, on the domain, approved" also describes a
person (data-reviewer re-verify). Every swept candidate is therefore REVIEW,
and is ADDed only when the operator names it, after checking it by hand, with
``--confirm-swept <username>`` (repeatable), or SKIPped when the operator
found it is not an agent and names it with ``--reject-swept <username>``
(neither flag is remembered: a confirm persists through the marker it adds,
but a reject must be repeated on every run, so marking a person
``spec-humans`` is the lasting way to settle them). A
named user that is not swept refuses the run, so a typo cannot pass silently,
and so does a name given to both flags.

Verdicts
--------
- ``ADD``: resolved from an agent list, not marked yet, and carrying neither
  the human nor the client marker; or a swept user named by ``--confirm-swept``.
- ``SKIP``: already marked; an enrolment never redeemed (no user yet); and, for
  swept users only: ``SWEPT-MEMBER`` (marked but on neither list, reported on
  every run), disabled, no permission group, a human or client WITHOUT the
  agent marker (not an agent), or named by ``--reject-swept`` and not carrying
  the agent marker.
- ``REVIEW``: held back for a human, and ``--apply`` refuses while any remain:
  an agent alias that resolves to a user carrying ``spec-humans`` or
  ``spec-clients`` (marking it would let a person write telemetry as an agent);
  a swept user carrying the agent marker AND a human or client marker; a swept
  user named by ``--reject-swept`` that still carries the agent marker (remove
  it from spec-agents by hand); an
  unconfirmed swept candidate; a swept user whose e-mail is unverified; or a
  marker member that is neither on a list nor on the agent domain.
- ``UNRESOLVED``: a roster entry or a REDEEMED enrolment with no pool user
  under its alias (renamed e-mail? deleted?). ``--apply`` refuses while any
  remain, because the agent list would be incomplete; it never guesses.

Flags / safety
--------------
- Dry-run by DEFAULT: prints every user it WOULD add and every skip, and
  writes nothing. ``--apply`` is required to call ``AdminAddUserToGroup``.
- ``--apply`` refuses (exit 2) on any ``UNRESOLVED`` or ``REVIEW`` verdict, or
  when the marker group does not exist yet (apply its Terraform first:
  ``aws_cognito_user_group.agents``; aws-infra only).
- Idempotent: users already in the marker group are skipped; a re-run after a
  successful apply adds nothing and exits 0.
- Read-only on the secret: only each roster record's ``username`` is read. No
  password, token or secret value is ever printed. E-mails are masked and the
  pool id is printed as its last 6 characters only. The output names users by
  Cognito username (a sub): keep it on the operator console, never paste it
  into AGENT_LOG.md or a task note.

Env
---
``POOL_ID`` (REQUIRED; ``COGNITO_USER_POOL_ID`` is the fallback, no default, per
CLAUDE.md), ``AGENT_CREDENTIALS_SECRET_ARN`` (or ``AGENT_CREDENTIALS_SECRET``,
REQUIRED), ``AGENT_ENROLLMENTS_TABLE`` (REQUIRED), ``REGION`` (eu-west-1),
``ENROLL_AGENT_DOMAIN`` (agents.spec-server.internal), ``AUTH_GROUP_AGENT``
(spec-agents), ``AUTH_GROUP_HUMAN`` (spec-humans), ``AUTH_GROUP_CLIENT``
(spec-clients), ``AUTH_GROUP_ADMIN``/``WRITE``/``READ``.

AWS permissions for the operator running it: cognito-idp AdminGetUser,
AdminListGroupsForUser, ListUsers, GetGroup, ListUsersInGroup, AdminAddUserToGroup (apply
only); secretsmanager GetSecretValue on the agent-credentials secret; dynamodb
Scan on the agent-enrollments table.
"""
from __future__ import annotations

import argparse
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
# The pure helpers are shared with the human backfill, so both scripts agree on
# who is an agent (backfill_humans pins its alias derivation to the server's).
from backfill_humans import (  # noqa: E402
    enrollment_aliases, load_secret, mask_email, roster_aliases, scan_enrollments)


def _env(name: str, default: str | None = None) -> str | None:
    val = (os.environ.get(name) or "").strip()
    return val or default


POOL_ID = _env("POOL_ID") or _env("COGNITO_USER_POOL_ID")
REGION = _env("REGION", "eu-west-1")
SECRET_ID = _env("AGENT_CREDENTIALS_SECRET_ARN") or _env("AGENT_CREDENTIALS_SECRET")
ENROLLMENTS_TABLE = _env("AGENT_ENROLLMENTS_TABLE")
AGENT_DOMAIN = _env("ENROLL_AGENT_DOMAIN", "agents.spec-server.internal")
AGENT_GROUP = _env("AUTH_GROUP_AGENT", "spec-agents")
HUMAN_GROUP = _env("AUTH_GROUP_HUMAN", "spec-humans")
CLIENT_GROUP = _env("AUTH_GROUP_CLIENT", "spec-clients")
ACCESS_GROUPS = frozenset({
    _env("AUTH_GROUP_ADMIN", "spec-admins"),
    _env("AUTH_GROUP_WRITE", "spec-writers"),
    _env("AUTH_GROUP_READ", "spec-readers"),
})

ADD = "ADD"
SKIP = "SKIP"
REVIEW = "REVIEW"
UNRESOLVED = "UNRESOLVED"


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
        print("Missing required configuration: " + ", ".join(missing) + ". No default "
              "is substituted: a silent misconfiguration would mark users in the wrong "
              "pool or from an incomplete agent list.", file=sys.stderr)
        raise SystemExit(2)
    if AGENT_GROUP in ACCESS_GROUPS | {HUMAN_GROUP, CLIENT_GROUP}:
        print("AUTH_GROUP_AGENT names a permission, human or client group; refusing: "
              "the agent marker must be its own group.", file=sys.stderr)
        raise SystemExit(2)


# --------------------------------------------------------------------------- #
# Pure logic (unit-testable; no I/O)
# --------------------------------------------------------------------------- #
def agent_aliases(roster: dict[str, str], enroll_rows, domain: str):
    """``[(label, alias, must_resolve)]`` for every agent identity: each roster
    entry and each REDEEMED enrolment must resolve; an unredeemed enrolment has
    no user yet and may not."""
    redeemed = enrollment_aliases(enroll_rows, domain, redeemed_only=True)
    out = [(f"roster entry {key!r}", alias, True) for key, alias in sorted(roster.items())]
    for alias in sorted(enrollment_aliases(enroll_rows, domain)):
        out.append((f"enrolment {alias.split('@', 1)[0]!r}", alias, alias in redeemed))
    return out


def classify_domain_users(users, seen, *, agent_group, human_group, client_group,
                          access_groups, agent_domain, confirmed=frozenset(),
                          rejected=frozenset()):
    """Verdicts for pool users on the agent domain that no alias named
    (``seen``: usernames already classified). ``users``: dicts with
    ``username``, ``email``, ``email_verified``, ``enabled`` and ``groups``.
    A candidate is ADD only when its username is in ``confirmed``."""
    suffix = f"@{agent_domain.lower()}"
    out = []
    for u in users:
        if u["username"] in seen or not (u.get("email") or "").lower().endswith(suffix):
            continue
        groups = set(u.get("groups") or [])
        label = "agent-domain user (no enrolment row left)"
        person = bool(groups & {human_group, client_group})
        if person and agent_group in groups:
            out.append((label, u, REVIEW, "carries the agent marker AND the human or client "
                        "marker: remove the wrong one by hand"))
        elif person:
            # Marking them spec-humans is how an operator settles a person on
            # the agent domain; it must clear the gate (reviewer re-verify).
            out.append((label, u, SKIP, "a human or client: not an agent"))
        elif u["username"] in rejected and agent_group in groups:
            # A reject must never become an all-clear for a user that keeps
            # the marker (security re-verify): the script never removes groups.
            out.append((label, u, REVIEW, "rejected as not an agent but carries the agent "
                        "marker: remove it from spec-agents by hand"))
        elif u["username"] in rejected:
            out.append((label, u, SKIP, "rejected by the operator: not an agent"))
        elif agent_group in groups:
            # Reported on every run, never silently folded into the agent list
            # (security re-verify): marked earlier with --confirm-swept or by
            # hand, but on neither list, so a human should keep an eye on it.
            out.append((label, u, SKIP, "SWEPT-MEMBER: marked, but on neither agent list; "
                        "re-check it by hand"))
        elif not u.get("enabled", False):
            out.append((label, u, SKIP, "disabled (blocked); not marked"))
        elif not (groups & access_groups):
            out.append((label, u, SKIP, "no permission group; not marked"))
        elif not u.get("email_verified", False):
            out.append((label, u, REVIEW, "e-mail not verified (rewritten?) - check by hand"))
        elif u["username"] in confirmed:
            out.append((label, u, ADD, "agent-domain user confirmed by the operator"))
        else:
            out.append((label, u, REVIEW, "agent-domain user on neither agent list: check it "
                        "by hand, then name it with --confirm-swept"))
    return out


def classify(resolved, members, *, agent_group, human_group, client_group,
             domain_verdicts=()):
    """Return ``[(label, user_or_None, verdict, reason)]``.

    ``resolved``: ``[(label, must_resolve, user_or_None)]``, a user being a dict
    with ``username``, ``email`` and ``groups``. ``members``: usernames already
    in the marker group. One verdict per pool user (the first alias that names
    it), plus one REVIEW for each marked user that is on neither agent list."""
    out, seen = [], set()
    for label, must, user in resolved:
        if user is None:
            out.append((label, None, UNRESOLVED if must else SKIP,
                        "no pool user under its alias" if must
                        else "enrolment not redeemed (no user yet)"))
            continue
        if user["username"] in seen:
            continue
        seen.add(user["username"])
        groups = set(user.get("groups") or [])
        if groups & {human_group, client_group}:
            out.append((label, user, REVIEW,
                        "carries the human or client marker: never marked an agent"))
        elif agent_group in groups:
            out.append((label, user, SKIP, "already marked"))
        else:
            out.append((label, user, ADD, "agent (roster or enrolment), not marked yet"))
    for d in domain_verdicts:
        seen.add(d[1]["username"])
        out.append(d)
    for username in sorted(set(members) - seen):
        out.append(("marker member", {"username": username, "groups": [agent_group]},
                    REVIEW, "in the marker group but on neither agent list"))
    return out


# --------------------------------------------------------------------------- #
# Live I/O
# --------------------------------------------------------------------------- #
def _idp():
    import boto3
    return boto3.client("cognito-idp", region_name=REGION)


def resolve_user(idp, alias: str) -> dict | None:
    """The pool user for a sign-in alias, with its groups, or None. Any other
    error (throttle, auth) propagates: the run aborts before any write."""
    from botocore.exceptions import ClientError
    try:
        got = idp.admin_get_user(UserPoolId=POOL_ID, Username=alias)
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") == "UserNotFoundException":
            return None
        raise
    username = got["Username"]
    attrs = {a.get("Name"): a.get("Value") for a in got.get("UserAttributes") or []}
    groups: list[str] = []
    for page in idp.get_paginator("admin_list_groups_for_user").paginate(
            UserPoolId=POOL_ID, Username=username):
        groups.extend(gr["GroupName"] for gr in page.get("Groups", []))
    return {"username": username, "email": attrs.get("email"), "groups": groups}


def list_pool_users(idp, agent_domain: str) -> list[dict]:
    """Pool users on the agent domain, with their groups (the agent-domain
    sweep). The domain is checked on the ListUsers record BEFORE the per-user
    group call, so the cost follows the agent-domain users, not the pool."""
    suffix = f"@{agent_domain.lower()}"
    users: list[dict] = []
    for page in idp.get_paginator("list_users").paginate(UserPoolId=POOL_ID):
        for raw in page.get("Users", []):
            a = {x.get("Name"): x.get("Value") for x in raw.get("Attributes") or []}
            if not (a.get("email") or "").lower().endswith(suffix):
                continue
            username = raw.get("Username")
            groups: list[str] = []
            for gp in idp.get_paginator("admin_list_groups_for_user").paginate(
                    UserPoolId=POOL_ID, Username=username):
                groups.extend(gr["GroupName"] for gr in gp.get("Groups", []))
            users.append({"username": username, "email": a.get("email"),
                          "email_verified": str(a.get("email_verified", "")).lower() == "true",
                          "enabled": bool(raw.get("Enabled", False)), "groups": groups})
    return users


def group_members(idp) -> list[str] | None:
    """Usernames in the marker group, or None when the group does not exist."""
    try:
        idp.get_group(GroupName=AGENT_GROUP, UserPoolId=POOL_ID)
    except idp.exceptions.ResourceNotFoundException:
        return None
    out: list[str] = []
    for page in idp.get_paginator("list_users_in_group").paginate(
            UserPoolId=POOL_ID, GroupName=AGENT_GROUP):
        out.extend(u["Username"] for u in page.get("Users", []))
    return out


def _parse_args(argv) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description="Add existing agent users to the spec-agents marker group (9e76b046).")
    p.add_argument("--apply", action="store_true",
                   help="Actually add users. Without this the run is a dry-run.")
    p.add_argument("--confirm-swept", action="append", default=[], metavar="USERNAME",
                   help="Mark this agent-domain user found by the pool sweep (repeatable). "
                        "Only after checking by hand that it is an agent.")
    p.add_argument("--reject-swept", action="append", default=[], metavar="USERNAME",
                   help="Skip this agent-domain user found by the pool sweep (repeatable), "
                        "after checking by hand that it is NOT an agent.")
    return p.parse_args(argv)


def main(argv=None) -> int:
    args = _parse_args(sys.argv[1:] if argv is None else argv)
    _require_config()
    mode = "APPLY" if args.apply else "DRY-RUN"
    print(f"== {AGENT_GROUP} BACKFILL [{mode}] ==  pool=...{POOL_ID[-6:]}")
    idp = _idp()
    try:
        roster = roster_aliases(load_secret(SECRET_ID))
        rows = scan_enrollments(ENROLLMENTS_TABLE)
    except Exception as exc:  # noqa: BLE001 - generic: never surface secret material
        print(f"ERROR: could not load the agent lists ({type(exc).__name__}).", file=sys.stderr)
        return 2
    aliases = agent_aliases(roster, rows, AGENT_DOMAIN)
    resolved = [(label, must, resolve_user(idp, alias)) for label, alias, must in aliases]
    members = group_members(idp)
    group_exists = members is not None
    seen = {u["username"] for _, _, u in resolved if u is not None}
    domain = classify_domain_users(
        list_pool_users(idp, AGENT_DOMAIN), seen, agent_group=AGENT_GROUP, human_group=HUMAN_GROUP,
        client_group=CLIENT_GROUP, access_groups=ACCESS_GROUPS, agent_domain=AGENT_DOMAIN,
        confirmed=frozenset(args.confirm_swept), rejected=frozenset(args.reject_swept))
    swept = {d[1]["username"]: d for d in domain}
    both = set(args.confirm_swept) & set(args.reject_swept)
    unknown = sorted((set(args.confirm_swept) | set(args.reject_swept)) - set(swept))
    if both or unknown:
        print(f"REFUSING: {len(unknown)} --confirm-swept/--reject-swept name(s) are not swept "
              "agent-domain users (typo, or already on an agent list), and "
              f"{len(both)} are given to both flags.", file=sys.stderr)
        return 2
    for name in sorted(set(args.confirm_swept)):
        _label, _u, verdict, reason = swept[name]
        if verdict != ADD:  # security/data P2: a confirm that did nothing says so
            print(f"  note: --confirm-swept {name}: not added ({reason})", file=sys.stderr)
    decisions = classify(resolved, members or [], agent_group=AGENT_GROUP,
                         human_group=HUMAN_GROUP, client_group=CLIENT_GROUP,
                         domain_verdicts=domain)
    print(f"Agents: roster={len(roster)} enrolment-rows={len(rows)} "
          f"group={'present' if group_exists else 'MISSING'} members={len(members or [])}")
    for verdict in (ADD, REVIEW, UNRESOLVED, SKIP):
        sel = [d for d in decisions if d[2] == verdict]
        print(f"\n{verdict}: {len(sel)}")
        for label, user, _, reason in sel:
            who = user["username"] if user else "-"
            mail = mask_email(user.get("email")) if user else "-"
            print(f"  {who:<38} {mail:<32} {label}: {reason}")
    to_add = [u for _, u, v, _ in decisions if v == ADD]
    if not args.apply:
        print(f"\nDRY-RUN: nothing written. --apply would add {len(to_add)} user(s).")
        return 0
    blocked = [d for d in decisions if d[2] in (REVIEW, UNRESOLVED)]
    if blocked:
        print(f"\nREFUSING --apply: {len(blocked)} REVIEW/UNRESOLVED verdict(s); resolve "
              "them by hand first (the agent list is incomplete or ambiguous).",
              file=sys.stderr)
        return 2
    if not group_exists:
        print(f"\nREFUSING --apply: group {AGENT_GROUP!r} does not exist; apply its "
              "Terraform first (aws-infra).", file=sys.stderr)
        return 2
    failed = 0
    for u in to_add:
        try:
            idp.admin_add_user_to_group(
                UserPoolId=POOL_ID, Username=u["username"], GroupName=AGENT_GROUP)
            print(f"  ok   {u['username']}")
        except Exception as exc:  # noqa: BLE001
            failed += 1
            print(f"  FAIL {u['username']} ({type(exc).__name__})")
    print(f"\nBACKFILL done: added={len(to_add) - failed} failed={failed}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())

#!/usr/bin/env python3
"""Enrol AI-agent Cognito users for the deployed Spec Server (idempotent).

Why a script (not Terraform): the `aws_cognito_user` resource creates users via
AdminCreateUser WITHOUT a create-time password, which the pool rejects
("User is required to have a password") once MessageAction=SUPPRESS is in play,
and the PreSignUp trigger further blocks non-invite creation. The CLI path works:
AdminCreateUser(--temporary-password, SUPPRESS) — the PreSignUp handler bypasses
`PreSignUp_AdminCreateUser` — then AdminSetUserPassword(--permanent) so
USER_PASSWORD_AUTH returns tokens directly.

Idempotent: agents already present in the credentials secret are left untouched.
New agents are created, set to a strong permanent password, added to exactly one
capability group plus the ``spec-agents`` marker (9e76b046; grants nothing), and
merged into the secret. Agents already in the secret are NOT touched, so they are
marked by ``scripts/backfill_agents.py`` instead.

Group assignment (the pool has exactly these three: spec-admins/writers/readers):
  ADMINS   -> spec-admins   read+write+admin
  READERS  -> spec-readers  read only
  anything else (the DEFAULT) -> spec-writers  read+write

**The default is write-capable, and the roster defaults to every
`.claude/agents/*.md` stem** — so adding an agent markdown file and re-running
this script provisions a WRITE-capable Cognito identity as a side effect. That is
easy to miss, so unclassified agents are called out explicitly in the summary.

READERS is empty by default and should usually stay that way — see the comment on
the constant. `spec-readers` is narrower than it looks in the wrong direction: it
also forbids taking a **resource lease**, which is a write. An agent that reads
the backlog but leases anything (a dispatcher, a preview-env owner) needs
`spec-writers`. Express "read-only" with the per-project membership role
(`role=reader`) instead, which binds per project rather than platform-wide.

**A group alone is NOT access, and this script only does the group half.**
`PROJECT_ISOLATION_ENFORCED` is `true` in prod, so `require_project_perm`
(`app/helpers.py:397-410`) additionally demands a per-project membership row —
and only a `spec-admins` caller bypasses it. So a freshly enrolled `spec-readers`
or `spec-writers` agent authenticates successfully and then **404s on every
project-scoped route** until it is also made a member:

    POST /api/v1/projects/<slug>/members  {"sub": "<cognito sub>", "role": "reader"}
    # roles: reader=read, writer=read+write, admin=read+write+admin
    # or, in bulk: python scripts/backfill_memberships.py --apply

This is why the existing admin agents appear to "just work" — they are in
`spec-admins` and skip the membership check entirely. Do not read their success
as evidence that a new reader will work.

Usage:  python scripts/enrol_agents.py [agent-name ...]
        (no args => the full .claude/agents/ roster)
Env:    POOL_ID (REQUIRED, with COGNITO_USER_POOL_ID as a fallback if POOL_ID is
        unset — this repo is public, so no default is baked in; see
        .env.example or `terraform -chdir=infra/terraform output
        cognito_user_pool_id`), REGION, SECRET_ID, AGENT_DOMAIN,
        ADMINS(comma), READERS(comma).
"""
from __future__ import annotations
import json, os, secrets, string, subprocess, sys, pathlib

POOL_ID = os.environ.get("POOL_ID") or os.environ.get("COGNITO_USER_POOL_ID")
REGION = os.environ.get("REGION", "eu-west-1")
SECRET_ID = os.environ.get("SECRET_ID", "spec-server-dev/agent-credentials")
DOMAIN = os.environ.get("AGENT_DOMAIN", "agents.spec-server.internal")


def _require_pool_id() -> bool:
    """Fail fast (before any AWS call or output) if POOL_ID is unset/empty.

    No placeholder default is substituted — a silent misconfiguration here
    would enrol/mutate users against the wrong Cognito user pool. Returns
    True/False (rather than raising) so the call site can `return 2` like every
    other guard in `main()`, instead of mixing exit styles."""
    if not POOL_ID:
        print(
            "POOL_ID is not set (COGNITO_USER_POOL_ID fallback also unset). Export "
            "the Cognito user-pool id before running this script — it is in the "
            "gitignored .env (POOL_ID or COGNITO_USER_POOL_ID), or: "
            "terraform -chdir=infra/terraform output cognito_user_pool_id",
            file=sys.stderr,
        )
        return False
    return True


def _names(env: str, default: str) -> set[str]:
    """Comma-separated env list -> set, tolerating spaces and empty entries.

    A bare ``"".split(",")`` yields ``[""]``, so ``ADMINS=""`` would otherwise
    produce a set containing the empty string; and an unstripped `" aws-infra"`
    would silently never match a roster name.
    """
    return {n.strip() for n in os.environ.get(env, default).split(",") if n.strip()}


ADMINS = _names("ADMINS", "spec-keeper,aws-infra")

# READERS is EMPTY by default (b9732865). `backlog-triage` used to be the sole
# entry, and that was wrong for a specific, non-obvious reason: `spec-readers`
# grants only `read`, but taking a resource lease (`POST /projects/<slug>/locks`)
# is a WRITE (`app/blueprints/locks.py:238`). So triage could not acquire its own
# lease and delegated the acquire to `spec-keeper` — and because `holder` is
# derived server-side from the token, two concurrent triage runs presented the
# SAME holder, so the second acquire returned 200 (idempotent re-acquire) instead
# of 409. The mutual-exclusion gate silently degraded to advisory-only.
#
# Keep this set EMPTY unless an agent genuinely takes no lease and performs no
# write of any kind. A read-only posture is still expressible, and is now
# expressed where it actually binds: the per-project membership role
# (`role=reader`), which is enforced by `require_project_perm` ON TOP of the
# group. Prefer that lever — it is per-project rather than platform-wide.
READERS = _names("READERS", "")

GROUP_ADMIN, GROUP_WRITE, GROUP_READ = "spec-admins", "spec-writers", "spec-readers"
# 9e76b046: the positive AGENT marker (app/config.py AUTH_GROUP_AGENT). Grants
# no permission; agent-run telemetry writes require it once
# AUTH_REQUIRE_AGENT_GROUP is on. Every NEW agent joins it next to its single
# capability group. Agents enrolled before it existed: scripts/backfill_agents.py.
GROUP_AGENT = (os.environ.get("AUTH_GROUP_AGENT") or "").strip() or "spec-agents"


def aws(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["aws", *args], capture_output=True, text=True)


def _safe_err(r: subprocess.CompletedProcess, pw: str = "", prefix: str = "") -> str:
    """Last stderr line, with the password redacted and no IndexError on empty stderr.

    Truncation is not sanitisation: botocore's own ParamValidationError text can
    echo parameter material, and this password is on the `aws` argv.
    """
    line = (r.stderr.strip().splitlines() or [""])[-1]
    if pw:
        line = line.replace(pw, "***")
    return (prefix + line)[:160]


def genpw() -> str:
    alph = string.ascii_letters + string.digits
    return "Ag1!" + "".join(secrets.choice(alph) for _ in range(22))


def known_agents() -> set[str]:
    """Every agent that has a prompt file — the universe, regardless of this run."""
    d = pathlib.Path(__file__).resolve().parent.parent / ".claude" / "agents"
    return {p.stem for p in d.glob("*.md")}


def roster() -> list[str]:
    if len(sys.argv) > 1:
        return sys.argv[1:]
    return sorted(known_agents())


def group_for(name: str) -> str:
    """The single Cognito group this agent gets. ADMINS and READERS are disjoint."""
    if name in ADMINS:
        return GROUP_ADMIN
    if name in READERS:
        return GROUP_READ
    return GROUP_WRITE


def main() -> int:
    # Fail before touching Cognito: a name in both sets has no safe reading, and
    # silently picking either the higher or the lower privilege would be wrong.
    markers = {(os.environ.get("AUTH_GROUP_HUMAN") or "").strip() or "spec-humans",
               (os.environ.get("AUTH_GROUP_CLIENT") or "").strip() or "spec-clients"}
    if GROUP_AGENT in {GROUP_ADMIN, GROUP_WRITE, GROUP_READ} | markers:
        print(f"config error: AUTH_GROUP_AGENT={GROUP_AGENT!r} names a permission, human or "
              "client group; the agent marker must be its own group", file=sys.stderr)
        return 2
    both = ADMINS & READERS
    if both:
        print(f"config error: {sorted(both)} listed in BOTH ADMINS and READERS", file=sys.stderr)
        return 2

    # Both checks below fail in the same DANGEROUS direction if left out: a name that
    # does not match its intended classification falls through to write-by-default.
    # Compare against the whole agent universe, NOT this run's roster — a targeted
    # run legitimately names a subset, and `spec-keeper` being absent from
    # `enrol_agents.py backlog-triage` is normal, not a typo.
    universe = known_agents()
    names = roster()

    unmatched = (ADMINS | READERS) - universe
    if unmatched:
        print(f"config error: {sorted(unmatched)} in ADMINS/READERS match no agent prompt file "
              "(typo? wrong case?) — refusing, because an unmatched READERS entry silently "
              "grants WRITE", file=sys.stderr)
        return 2

    # A mistyped name on argv would mint a brand-new WRITE-capable identity under a
    # plausible-looking name. Allow a deliberate non-roster identity only when it has
    # been explicitly classified, so nothing reaches the default by accident.
    stray = [n for n in names if n not in universe and n not in (ADMINS | READERS)]
    if stray:
        print(f"config error: {sorted(stray)} have no agent prompt file and are not in "
              "ADMINS/READERS — refusing, because they would be enrolled as "
              f"{GROUP_WRITE} by default. Fix the spelling, or classify them explicitly.",
              file=sys.stderr)
        return 2

    # Config guards above are pure/local; this is the last check before the first
    # actual AWS call (secretsmanager get-secret-value, next).
    if not _require_pool_id():
        return 2

    sec = json.loads(
        aws("secretsmanager", "get-secret-value", "--secret-id", SECRET_ID,
            "--region", REGION, "--query", "SecretString", "--output", "text").stdout
    )
    users = sec.setdefault("users", {})
    created, skipped, failed, defaulted, unmarked = [], [], [], [], []
    for name in names:
        if name in users:
            skipped.append(name)
            continue
        username = f"{name}@{DOMAIN}"
        group = group_for(name)
        pw = genpw()
        r = aws("cognito-idp", "admin-create-user", "--user-pool-id", POOL_ID,
                "--region", REGION, "--username", username, "--message-action", "SUPPRESS",
                "--temporary-password", pw,
                "--user-attributes", f"Name=email,Value={username}", "Name=email_verified,Value=true")
        if r.returncode != 0 and "UsernameExistsException" not in r.stderr:
            failed.append((name, _safe_err(r, pw)))
            continue
        # These were previously unchecked. That mattered: if the group-add failed
        # (a group that does not exist, a throttle), the user was still written to
        # the secret claiming a group it did not hold — the secret is what every
        # agent reads to know its own authority, so a wrong entry there is worse
        # than a failed enrolment. Cognito has no transaction, so record only what
        # we have confirmed.
        r = aws("cognito-idp", "admin-set-user-password", "--user-pool-id", POOL_ID,
                "--region", REGION, "--username", username, "--password", pw, "--permanent")
        if r.returncode != 0:
            failed.append((name, _safe_err(r, pw, "set-password: ")))
            continue
        r = aws("cognito-idp", "admin-add-user-to-group", "--user-pool-id", POOL_ID,
                "--region", REGION, "--username", username, "--group-name", group)
        if r.returncode != 0:
            failed.append((name, _safe_err(r, pw, f"add-to-group {group}: ")))
            continue
        # The agent marker. A missing group (its Terraform not applied yet) is
        # not a failed enrolment: the agent works, unmarked, and the backfill
        # marks it later. Any other error is a failure, as above.
        marked = True
        r = aws("cognito-idp", "admin-add-user-to-group", "--user-pool-id", POOL_ID,
                "--region", REGION, "--username", username, "--group-name", GROUP_AGENT)
        if r.returncode != 0:
            if "ResourceNotFoundException" not in r.stderr:
                failed.append((name, _safe_err(r, pw, f"add-to-group {GROUP_AGENT}: ")))
                continue
            marked = False
            unmarked.append(name)
        # VERIFY the resulting membership rather than assuming the add produced it.
        # AdminAddUserToGroup is ADDITIVE, and our idempotency key is the SECRET, not
        # Cognito — so a user that already exists in the pool in another group (an
        # earlier run, a manual add, or app/blueprints/enroll.py, which hardcodes
        # spec-writers) gets this group stacked ON TOP. The token would then union to
        # read+write while the secret recorded a single read-only group: precisely the
        # false record the checks above exist to prevent, and fatal to the point of
        # READERS, whose whole purpose is "this identity cannot write".
        r = aws("cognito-idp", "admin-list-groups-for-user", "--user-pool-id", POOL_ID,
                "--region", REGION, "--username", username,
                "--query", "Groups[].GroupName", "--output", "json")
        actual = sorted(json.loads(r.stdout or "[]")) if r.returncode == 0 else None
        wanted = sorted([group, GROUP_AGENT] if marked else [group])
        if actual != wanted:
            failed.append((name, f"group mismatch: wanted {wanted}, user has {actual} — NOT "
                                 "written to the secret; fix the membership by hand"))
            continue
        users[name] = {"username": username, "password": pw, "groups": [group]}
        created.append(f"{name}->{group}")
        if group == GROUP_WRITE:
            defaulted.append(name)
    if created:
        r = aws("secretsmanager", "put-secret-value", "--secret-id", SECRET_ID,
                "--region", REGION, "--secret-string", json.dumps(sec))
        if r.returncode != 0:
            # Same rule as above, one step further out: the secret IS the record. If
            # this write is lost the Cognito users exist but their passwords died with
            # this process, and nothing else would tell the operator to re-run.
            print("  ! FAIL secret write:", _safe_err(r), file=sys.stderr)
            print("    The Cognito users listed above EXIST but their passwords were NOT saved.",
                  file=sys.stderr)
            print("    Re-run: enrolment resets each password and re-saves.", file=sys.stderr)
            return 1
    print(f"created={len(created)} skipped={len(skipped)} failed={len(failed)} | secret users={len(users)}")
    for c in created:
        print("  +", c)
    for n, e in failed:
        print("  ! FAIL", n, e)
    if unmarked:
        print(f"  ! {len(unmarked)} agent(s) NOT in {GROUP_AGENT} (the group does not exist "
              "yet): apply its Terraform, then run scripts/backfill_agents.py --apply:")
        for n in unmarked:
            print("      ", n)
    if defaulted:
        print(f"  ! {len(defaulted)} agent(s) got WRITE access by DEFAULT, not by explicit choice:")
        for n in defaulted:
            print("      ", n)
        print("       If any of these only READ: a re-run will NOT downgrade them — the")
        print("       over-privileged user exists and still authenticates. Fix explicitly:")
        print(f"         aws cognito-idp admin-remove-user-from-group --user-pool-id {POOL_ID} \\")
        print(f"           --username <name>@{DOMAIN} --group-name {GROUP_WRITE}")
        print(f"       then add {GROUP_READ} and correct the 'groups' field in {SECRET_ID}.")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())

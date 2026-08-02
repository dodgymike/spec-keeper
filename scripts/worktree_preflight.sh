#!/usr/bin/env bash
#
# worktree_preflight.sh — refuse to commit from a STALE worktree base.
#
# THE HAZARD (AGENTS-11)
# ----------------------
# `git worktree add <path>` resolves its start-point at creation time. If the
# harness that launches an agent passes a ref that has since moved — or a
# recorded SHA captured before the last few merges landed — the new worktree's
# HEAD sits at an ANCESTOR of `main` rather than at its tip. Everything then
# looks normal: the tree is clean, tests pass, `git diff` shows exactly the
# feature you wrote. But the commit you produce is missing every commit that
# landed on `main` after that stale point, so merging it SILENTLY REVERTS them.
# The diff disguises a partial revert as a feature. This hazard has produced
# four distinct failure shapes in this project, including a phantom duplicate
# backlog task resurrected from a reverted state.
#
# THE CHECK
# ---------
# Exactly one question, asked with the one plumbing command that answers it
# reliably:
#
#     git merge-base --is-ancestor <base-ref> HEAD
#
# If <base-ref> (default `main`) is an ancestor of HEAD, the worktree contains
# every commit on the base and a commit here can only ADD. If it is not, the
# base has commits HEAD does not, and committing risks a silent revert.
#
# NOT USED, DELIBERATELY: `git merge-tree`. It is not a reliable conflict
# pre-check — it has cleared a merge in this repo that then failed on the real
# merge. This script therefore checks ANCESTRY ONLY and makes no claim about
# whether a later merge will conflict.
#
# USAGE
#   scripts/worktree_preflight.sh [WORKTREE_PATH]     # default: cwd
#
# ENV
#   PREFLIGHT_BASE_REF   ref the worktree must be caught up with (default: main)
#
# EXIT CODES (distinct, so an agent harness can branch on them)
#   0  OK      — base ref is an ancestor of HEAD; safe to commit.
#   1  STALE   — base ref has commits HEAD lacks; DO NOT COMMIT.
#   2  ERROR   — not a git worktree, base ref missing, unborn HEAD, etc.
#
# Written in POSIX shell syntax so it runs correctly under `sh` as well as
# `bash`; `set -eu` only (no pipefail, which is not POSIX).

set -eu

BASE_REF="${PREFLIGHT_BASE_REF:-main}"
TARGET="${1:-.}"

die() {
    printf '%s\n' "worktree-preflight: ERROR: $1" >&2
    exit 2
}

# Single-quote a value for safe inclusion in the printed remediation commands.
# Without this, a path or ref containing a quote or `;` would produce a
# copy-pasteable line that runs something the operator did not intend.
shq() {
    printf "'%s'" "$(printf '%s' "$1" | sed "s/'/'\\\\''/g")"
}

# A base ref starting with `-` would be parsed by git as an option; the
# `^{commit}` suffix happens to prevent that today, which is incidental, not a
# guarantee. Reject it outright.
case "$BASE_REF" in
    -*) die "base ref must not start with '-': $BASE_REF" ;;
esac

[ -d "$TARGET" ] || die "no such directory: $TARGET"
# `--` matters: a directory literally named `-L`/`-P`/`-` would otherwise be
# parsed by `cd` as an OPTION, silently landing in $HOME/$OLDPWD and validating
# the wrong tree — a false PASS from the exact gate this script provides.
cd -- "$TARGET" || die "cannot enter directory: $TARGET"

git rev-parse --is-inside-work-tree >/dev/null 2>&1 \
    || die "not inside a git work tree: $(pwd)"

# Resolve HEAD. An unborn HEAD (fresh repo, no commits) cannot be checked.
HEAD_SHA="$(git rev-parse --verify --end-of-options HEAD 2>/dev/null)" \
    || die "HEAD does not resolve to a commit (unborn branch?) in $(pwd)"

# Resolve the base ref. Prefer the local branch; fall back to origin/<ref> so
# the check still works in a clone that only has remote-tracking refs.
if git rev-parse --verify --quiet --end-of-options "$BASE_REF^{commit}" >/dev/null 2>&1; then
    RESOLVED_REF="$BASE_REF"
elif git rev-parse --verify --quiet --end-of-options "origin/$BASE_REF^{commit}" >/dev/null 2>&1; then
    RESOLVED_REF="origin/$BASE_REF"
else
    die "base ref '$BASE_REF' not found (tried '$BASE_REF' and 'origin/$BASE_REF')"
fi

BASE_SHA="$(git rev-parse --verify --end-of-options "$RESOLVED_REF^{commit}")"
# symbolic-ref (not rev-parse --abbrev-ref, which prints the literal "HEAD"
# when detached, so the fallback would never fire).
BRANCH="$(git symbolic-ref --short -q HEAD || echo '(detached)')"

# The one authoritative question. Distinguish "not an ancestor" (rc 1) from a
# real git failure (any other rc) instead of treating every non-zero as stale.
set +e
git merge-base --is-ancestor "$BASE_SHA" "$HEAD_SHA"
rc=$?
set -e

if [ "$rc" -eq 0 ]; then
    printf '%s\n' "worktree-preflight: OK"
    printf '%s\n' "  worktree : $(pwd)"
    printf '%s\n' "  branch   : $BRANCH"
    printf '%s\n' "  HEAD     : $(git rev-parse --short "$HEAD_SHA")"
    printf '%s\n' "  base     : $RESOLVED_REF @ $(git rev-parse --short "$BASE_SHA")"
    printf '%s\n' "  '$RESOLVED_REF' is an ancestor of HEAD — safe to commit."
    exit 0
fi

if [ "$rc" -ne 1 ]; then
    die "git merge-base --is-ancestor failed (exit $rc); ancestry NOT verified"
fi

# --- STALE -------------------------------------------------------------------
MISSING="$(git rev-list --count "$HEAD_SHA".."$BASE_SHA" 2>/dev/null || echo '?')"

{
    printf '%s\n' "worktree-preflight: STALE BASE — DO NOT COMMIT"
    printf '%s\n' ""
    printf '%s\n' "  worktree : $(pwd)"
    printf '%s\n' "  branch   : $BRANCH"
    printf '%s\n' "  HEAD     : $(git rev-parse --short "$HEAD_SHA")"
    printf '%s\n' "  base     : $RESOLVED_REF @ $(git rev-parse --short "$BASE_SHA")"
    printf '%s\n' ""
    printf '%s\n' "  '$RESOLVED_REF' is NOT an ancestor of HEAD."
    printf '%s\n' "  $MISSING commit(s) on '$RESOLVED_REF' are missing from this worktree."
    printf '%s\n' "  Committing here would silently REVERT them when merged — the diff"
    printf '%s\n' "  would look like your feature while quietly undoing other work."
    printf '%s\n' ""
    printf '%s\n' "  Missing commits (newest first):"
    git log --oneline --max-count=10 "$HEAD_SHA".."$BASE_SHA" 2>/dev/null \
        | sed 's/^/    /' || true
    if [ "$MISSING" != "?" ] && [ "$MISSING" -gt 10 ] 2>/dev/null; then
        printf '%s\n' "    ... and $((MISSING - 10)) more"
    fi
    printf '%s\n' ""
    printf '%s\n' "  REMEDIATION — pick one, then re-run this check:"
    printf '%s\n' ""
    printf '%s\n' "    1. Rebase this branch onto the current base:"
    printf '%s\n' "         git -C $(shq "$(pwd)") rebase $(shq "$RESOLVED_REF")"
    printf '%s\n' ""
    printf '%s\n' "    2. Or recreate the worktree from the current base:"
    printf '%s\n' "         git worktree remove $(shq "$(pwd)")"
    printf '%s\n' "         git worktree add $(shq "$(pwd)") -b <branch> $(shq "$RESOLVED_REF")"
    printf '%s\n' ""
    printf '%s\n' "  Re-run: scripts/worktree_preflight.sh $(shq "$(pwd)")"
} >&2

exit 1

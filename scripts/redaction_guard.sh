#!/usr/bin/env sh
#
# redaction_guard.sh — refuse to publish known identifier literals in tracked files.
#
# THE HAZARD (SEC-REDACT-1)
# -----------------------
# CLAUDE.md -> "Secrets & safety (hard rules)" forbids writing the AWS account
# ID, the Cognito user-pool id, or a Cognito app-client id into a tracked file,
# because this repository is PUBLIC. SEC-FIX-10 (c3dcb1a) and SEC-FIX-11
# (81a8a7e) removed every occurrence. Both REGRESSED within hours: later commits
# wrote the literals straight back in. The worst offender was the very commit
# whose message announced the rule.
#
# A rule that has been broken twice — once by its own announcement — is not
# being enforced by prose. This script is the mechanical enforcement.
#
# WHAT IT DOES
# ------------
# Reads the real values from the gitignored .env (never from a tracked file),
# then greps the tracked tree — working tree AND index — for them. Any hit is a
# refusal. It prints only `file:line`, NEVER the matched value or the matched
# line's content: a guard that echoes the secret it found would republish it
# into CI logs and agent transcripts, defeating its own purpose.
#
# It also matches the user-pool id's SUFFIX (the part after `_`) on its own.
# That is not hypothetical: the regression this script was written for included
# an occurrence of the bare suffix inside a `git grep` pattern, which a
# whole-value search missed entirely.
#
# FAIL CLOSED
# -----------
# If .env cannot be found, or any required key is missing/empty, this exits 2
# ("cannot verify") rather than 0. Silently passing when the values are
# unavailable would reproduce the exact hole it exists to close.
#
# FINDING .env ACROSS WORKTREES
# -----------------------------
# `.env` is gitignored, so `git worktree add` does NOT copy it — an agent
# worktree has no .env of its own. Resolving it only relative to the current
# worktree would therefore fail closed in every agent worktree and block all
# commits repo-wide. So the lookup falls back to the MAIN worktree's root
# (derived from `git rev-parse --git-common-dir`), which is where the real .env
# lives.
#
# USAGE
#   scripts/redaction_guard.sh [WORKTREE_PATH]      # default: cwd
#
# ENV
#   REDACTION_GUARD_ENV   explicit path to the .env to read values from
#
# NEVER RUN THIS UNDER `sh -x` / `bash -x`: shell tracing prints every expansion,
# including the four values, which is exactly what this script exists to prevent.
#
# EXIT CODES
#   0  CLEAN  — no tracked file contains any known literal.
#   1  FOUND  — a literal is present; DO NOT COMMIT.
#   2  ERROR  — could not verify (no .env, missing keys, not a worktree).
#              Treat as a stop, never as a pass.

set -eu

TARGET="${1:-.}"

die() {
    printf '%s\n' "redaction-guard: ERROR: $1" >&2
    printf '%s\n' "redaction-guard: could not verify — treat this as a STOP, not a pass." >&2
    exit 2
}

case "$TARGET" in
    -*) die "path must not start with '-': $TARGET" ;;
esac

[ -d "$TARGET" ] || die "no such directory: $TARGET"
cd -- "$TARGET" || die "cannot enter directory: $TARGET"

git rev-parse --is-inside-work-tree >/dev/null 2>&1 \
    || die "not inside a git work tree: $(pwd)"

TOPLEVEL="$(git rev-parse --show-toplevel)"

# --- locate .env -------------------------------------------------------------
ENV_FILE=""
if [ -n "${REDACTION_GUARD_ENV:-}" ]; then
    [ -f "$REDACTION_GUARD_ENV" ] \
        || die "REDACTION_GUARD_ENV points at a missing file: $REDACTION_GUARD_ENV"
    ENV_FILE="$REDACTION_GUARD_ENV"
elif [ -f "$TOPLEVEL/.env" ]; then
    ENV_FILE="$TOPLEVEL/.env"
else
    # Fall back to the MAIN worktree's root — see "FINDING .env" above.
    COMMON_DIR="$(git rev-parse --git-common-dir)"
    case "$COMMON_DIR" in
        /*) ;;
        *) COMMON_DIR="$TOPLEVEL/$COMMON_DIR" ;;
    esac
    MAIN_ROOT="$(dirname "$(CDPATH='' cd -- "$COMMON_DIR" && pwd)")"
    [ -f "$MAIN_ROOT/.env" ] && ENV_FILE="$MAIN_ROOT/.env"
fi

[ -n "$ENV_FILE" ] || die "no .env found (looked at \$REDACTION_GUARD_ENV, $TOPLEVEL/.env, and the main worktree root). Copy .env.example to .env and fill in the real values."

# Read one KEY's value from the .env without sourcing it (sourcing would execute
# arbitrary shell from a config file, and would leak every other variable too).
env_value() {
    sed -n "s/^[[:space:]]*\(export[[:space:]][[:space:]]*\)\{0,1\}$1[[:space:]]*=[[:space:]]*//p" "$ENV_FILE" \
        | tail -n 1 \
        | sed -e 's/^"//' -e "s/^'//" -e 's/"[[:space:]]*$//' -e "s/'[[:space:]]*$//" \
        | sed -e 's/[[:space:]]*$//' \
        | tr -d '\r'
}

# Every identifier this guard knows about is a single token of [A-Za-z0-9_-].
# Anything else means the .env line was not parsed the way the author intended —
# a trailing comment (`KEY=v # prod`), an unexpanded `$VAR`, an embedded space.
# Historically that silently produced a pattern that matches nothing, so the
# guard printed CLEAN while the real value sat in a tracked file. Treat every
# such parse as UNVERIFIABLE and die, so the failure mode is closed, not open.
require_well_formed() {
    _val="$1"; _key="$2"
    case "$_val" in
        *[!A-Za-z0-9_-]*)
            die "$_key in $ENV_FILE is not a bare identifier (stray space, quote, '#' comment or '\$VAR'?) — refusing to run a check that would silently pass" ;;
    esac
}

ACCOUNT_ID="$(env_value AWS_ACCOUNT_ID)"
# POOL_ID takes precedence, COGNITO_USER_POOL_ID is the fallback — the same
# precedence scripts/enrol_agents.py and scripts/backfill_memberships.py use.
POOL_ID_PRIMARY="$(env_value POOL_ID)"
POOL_ID_FALLBACK="$(env_value COGNITO_USER_POOL_ID)"
POOL_ID_VAL="$POOL_ID_PRIMARY"
[ -n "$POOL_ID_VAL" ] || POOL_ID_VAL="$POOL_ID_FALLBACK"
# If the two disagree, BOTH are real pool ids that have been used against this
# project — checking only the higher-precedence one would leave the other free to
# be published. Check both.
POOL_ID_EXTRA=""
if [ -n "$POOL_ID_PRIMARY" ] && [ -n "$POOL_ID_FALLBACK" ] \
   && [ "$POOL_ID_PRIMARY" != "$POOL_ID_FALLBACK" ]; then
    POOL_ID_EXTRA="$POOL_ID_FALLBACK"
fi
UI_CLIENT_ID="$(env_value COGNITO_UI_CLIENT_ID)"

require_well_formed "$ACCOUNT_ID"   AWS_ACCOUNT_ID
require_well_formed "$POOL_ID_VAL"  "POOL_ID/COGNITO_USER_POOL_ID"
require_well_formed "$UI_CLIENT_ID" COGNITO_UI_CLIENT_ID

MISSING=""
[ -n "$ACCOUNT_ID" ]   || MISSING="$MISSING AWS_ACCOUNT_ID"
[ -n "$POOL_ID_VAL" ]  || MISSING="$MISSING POOL_ID|COGNITO_USER_POOL_ID"
[ -n "$UI_CLIENT_ID" ] || MISSING="$MISSING COGNITO_UI_CLIENT_ID"
[ -z "$MISSING" ] \
    || die "missing/empty in $ENV_FILE:$MISSING (see .env.example)"

# --- build the pattern set ---------------------------------------------------
TMPDIR_GUARD="$(mktemp -d)" || die "cannot create a temporary directory"
trap 'rm -rf "$TMPDIR_GUARD"' EXIT HUP INT TERM
PATTERNS="$TMPDIR_GUARD/patterns"
: > "$PATTERNS"
chmod 600 "$PATTERNS"

# A too-short value would match almost every file and turn the guard into noise
# (or, worse, get "fixed" by disabling it). Refuse rather than misbehave.
add_pattern() {
    _v="$1"; _name="$2"
    if [ "${#_v}" -lt 6 ]; then
        die "$_name in $ENV_FILE is implausibly short (<6 chars) — refusing to grep for it"
    fi
    printf '%s\n' "$_v" >> "$PATTERNS"
}

add_pattern "$ACCOUNT_ID"   AWS_ACCOUNT_ID
add_pattern "$POOL_ID_VAL"  POOL_ID
add_pattern "$UI_CLIENT_ID" COGNITO_UI_CLIENT_ID

# The pool id's suffix on its own (see "WHAT IT DOES" above).
POOL_SUFFIX="${POOL_ID_VAL#*_}"
if [ "$POOL_SUFFIX" != "$POOL_ID_VAL" ]; then
    add_pattern "$POOL_SUFFIX" "the POOL_ID suffix"
fi

if [ -n "$POOL_ID_EXTRA" ]; then
    require_well_formed "$POOL_ID_EXTRA" COGNITO_USER_POOL_ID
    add_pattern "$POOL_ID_EXTRA" COGNITO_USER_POOL_ID
    _extra_suffix="${POOL_ID_EXTRA#*_}"
    [ "$_extra_suffix" = "$POOL_ID_EXTRA" ] \
        || add_pattern "$_extra_suffix" "the COGNITO_USER_POOL_ID suffix"
fi

# --- scan --------------------------------------------------------------------
# -a treats every tracked file as text, so a value hidden in a file git treats
# as binary is still caught. Only `file:line` is emitted; the matched content is
# discarded by awk before it can reach a log.
HITS="$TMPDIR_GUARD/hits"
: > "$HITS"

# The pathspec is `:/` — the REPOSITORY ROOT — not `.`. With `.` the scan covers
# only the current directory downwards, so running the pre-flight from `app/` or
# `ui/` searched a subtree while still reporting a whole-repo pass. The files
# that actually leak (AGENT_LOG.md, DECISIONS.md) live at the root, so that
# green light was exactly backwards.
#
# git grep exits 0 = matched, 1 = no match, >=2 = ERROR. Collapsing ">=2" into
# "no match" turns a broken index or an unreadable file into a CLEAN verdict, so
# the exit status is classified explicitly and anything unexpected is fatal.
# git-grep's own stderr cannot contain a matched line, so it is left visible.
# NOTE: each scan writes to a FILE and its status is checked in the MAIN shell.
# An earlier draft ran `{ scan; scan; } | awk ...`, which puts the scans in a
# pipeline subshell — `die`'s `exit` then killed only that subshell, awk saw an
# empty stream, and a `git grep` failure (exit 128, e.g. a corrupt index) was
# reported as CLEAN. That is the precise fail-open this function guards against,
# so the pipeline must not swallow it.
scan() {
    # $1: "" for the working tree, "--cached" for the index. $2: output file.
    _rc=0
    if [ -n "$1" ]; then
        git grep -a -n -z -F -f "$PATTERNS" "$1" -- :/ > "$2" || _rc=$?
    else
        git grep -a -n -z -F -f "$PATTERNS" -- :/ > "$2" || _rc=$?
    fi
    [ "$_rc" -le 1 ] || die "git grep failed (exit $_rc) — the tree was NOT verified"
}

scan ""         "$TMPDIR_GUARD/raw_worktree"
scan "--cached" "$TMPDIR_GUARD/raw_index"

cat "$TMPDIR_GUARD/raw_worktree" "$TMPDIR_GUARD/raw_index" \
    | awk -F'\0' 'NF>=3 { print $1 ":" $2 }' \
    | sort -u >> "$HITS"

COUNT="$(wc -l < "$HITS" | tr -d ' ')"

if [ "$COUNT" -eq 0 ]; then
    printf '%s\n' "redaction-guard: CLEAN"
    printf '%s\n' "  worktree : $TOPLEVEL"
    printf '%s\n' "  values   : read from $ENV_FILE (4 patterns, never printed)"
    printf '%s\n' "  no tracked file contains a known published identifier."
    exit 0
fi

{
    printf '%s\n' "redaction-guard: PUBLISHED IDENTIFIER FOUND — DO NOT COMMIT"
    printf '%s\n' ""
    printf '%s\n' "  worktree : $TOPLEVEL"
    printf '%s\n' "  $COUNT tracked location(s) contain a value from $ENV_FILE."
    printf '%s\n' "  (The value itself is deliberately NOT printed.)"
    printf '%s\n' ""
    printf '%s\n' "  Locations:"
    sed 's/^/    /' "$HITS"
    printf '%s\n' ""
    printf '%s\n' "  CLAUDE.md -> 'Secrets & safety (hard rules)': this repo is PUBLIC. Replace"
    printf '%s\n' "  each literal with the documented placeholder, keeping the surrounding"
    printf '%s\n' "  prose meaningful:"
    printf '%s\n' ""
    printf '%s\n' "    AWS account id      -> \$AWS_ACCOUNT_ID"
    printf '%s\n' "    Cognito pool id     -> \$COGNITO_USER_POOL_ID"
    printf '%s\n' "    Cognito UI client   -> \$COGNITO_UI_CLIENT_ID"
    printf '%s\n' ""
    printf '%s\n' "  The real values live only in the gitignored .env (see .env.example)."
    printf '%s\n' "  Re-run: scripts/redaction_guard.sh"
} >&2

exit 1

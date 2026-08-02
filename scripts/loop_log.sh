#!/usr/bin/env bash
# Append one line to the durable loop log.
#
# Why this exists: triage/loop runs have repeatedly finished without their report
# reaching the orchestrator — three in one session. The work still happened (branches
# appeared, tasks moved), but the only way to find out was to go digging through
# `git for-each-ref` and the backlog afterwards. This log is the record that survives
# a run that never reports, dies mid-flight, or is killed.
#
# Deliberately OUTSIDE the repo: an in-repo log would dirty the tree on every
# iteration and fight the clean-tree definition-of-done. Deliberately NOT the
# scratchpad either — that has been wiped repeatedly. Override with LOOP_LOG.
#
# Usage:  scripts/loop_log.sh <actor> <event> <message...>
#   actor    who is writing: orchestrator | backlog-triage | <agent-name>
#   event    START | DISPATCH | MERGE | DECISION | SKIP | END | ERROR
#   message  free text, one line
#
# Examples:
#   scripts/loop_log.sh backlog-triage START "lease fence=11 acquired"
#   scripts/loop_log.sh backlog-triage DISPATCH "AGENTS-11 -> feature-runner/opus, owns scripts/"
#   scripts/loop_log.sh backlog-triage END "released lease; 2 dispatched, 1 skipped (contended)"
#   scripts/loop_log.sh orchestrator MERGE "agent/ci-dynamodb-local -> 6546e57"
#
# Read it back:
#   tail -40 ~/spec-keeper-loop/loop.md
#   grep -E 'ERROR|SKIP' ~/spec-keeper-loop/loop.md
set -euo pipefail

LOOP_LOG="${LOOP_LOG:-$HOME/spec-keeper-loop/loop.md}"

if [ "$#" -lt 3 ]; then
  echo "usage: $0 <actor> <event> <message...>" >&2
  exit 2
fi

actor="$1"; event="$2"; shift 2
message="$*"

mkdir -p "$(dirname "$LOOP_LOG")"
if [ ! -s "$LOOP_LOG" ]; then
  {
    echo "# Spec Server — loop log"
    echo
    echo "Append-only. One line per event. Written by \`scripts/loop_log.sh\` so the"
    echo "format stays greppable; see that script for why this lives outside the repo."
    echo
    echo "\`| UTC | actor | event | message |\`"
    echo
    echo "| UTC | actor | event | message |"
    echo "|---|---|---|---|"
  } > "$LOOP_LOG"
fi

# Pipes would break the table; newlines would break one-line-per-event.
message="$(printf '%s' "$message" | tr '\n' ' ' | sed 's/|/\\|/g')"
printf '| %s | %s | %s | %s |\n' \
  "$(date -u '+%Y-%m-%dT%H:%M:%SZ')" "$actor" "$event" "$message" >> "$LOOP_LOG"

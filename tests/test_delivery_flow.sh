#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
skills=.codex-isolated/skills
ref=$skills/flow-01-task/references/delivery-flow.md

stage() {
  local file="$skills/$1/SKILL.md"
  grep -Fxq "name: $1" "$file"
  grep -Fq '../flow-01-task/references/delivery-flow.md' "$file"
  test -s "$skills/$1/../flow-01-task/references/delivery-flow.md"
  shift
  for term in "$@"; do grep -Fq "$term" "$file"; done
}

review() {
  grep -Fq "stage, attempt and operation" "$ref"
  grep -Fq "Lite" "$ref"
  grep -Fq "Full" "$ref"
  stage flow-01-task 'open PR/MR' 'Review Ready' 'Review Not Ready' 'git rev-list --left-right --count' 'Lifecycle: in-progress'
  stage flow-02-review 'Review Ready' 'DEV Ready' 'DEV Not Ready' 'backport'
  diff -u - <(grep -E '^\| (Critical|High|Medium|Low) ' "$ref") <<'ROWS'
| Critical | Critical | Critical | High |
| High | High | High | Medium |
| Medium | High | Medium | Low |
| Low | Medium | Low | Low |
ROWS
}

delivery() {
  stage flow-03-dev 'DEV Ready' 'PROD Ready' 'Not Ready' 'DEV-only' 'Closed' 'explicit approval' 'empty spool' 'task-page lint'
  stage flow-04-prod 'separate release PR/MR' 'Never move an existing tag' 'PROD Ready' 'PROD: Success' 'Rolled Back' Failed 'Not Verified' 'direct' 'backport' 'prod-deploy-only' 'iwiki-local' 'Closed' 'explicit approval'
}

closure() {
  stage flow-05-audit 'PROD: Success (Audit Pending)' 'Audit: Passed' Failed 'Not Verified' 'Effect: Achieved' 'Partially Achieved' 'Not Achieved' 'mandatory goals' 'empty spool' 'task-page lint' 'iwiki-local' Closed
  for old in flow-04-dev-test flow-05-prod flow-06-prod-test flow-07-done; do
    test ! -e "$skills/$old"
  done
}

hooks() {
  python3 tests/test_flow_gate.py
}

routing() {
  local rules=.codex-isolated/AGENTS.md
  grep -Fq 'Use Flow by default for new development tasks.' "$rules"
  grep -Fq '$flow-01-task' "$rules"
  if grep -Fq 'Use direct by default' "$rules"; then return 1; fi
  grep -E '^([1-5]\. (Answer conversational|Restore the recorded|Resolve conflicting|Honor explicit|Use Flow))' "$rules" | cut -c1 | paste -sd, | grep -Fxq '1,2,3,4,5'
}

usage() {
  grep -Fq '$flow-01-task' README.md
  grep -Fq '$flow-04-prod' README.md
  grep -Fq '$flow-05-audit' README.md
}

for check in review delivery closure hooks routing usage; do
  if [[ ${1:-$check} == "$check" ]]; then
    "$check"
    ran=yes
  fi
done
[[ ${ran:-} == yes ]]

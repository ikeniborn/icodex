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
  stage flow-01-task 'open PR/MR' 'Review Ready' 'Review Not Ready'
  stage flow-02-review 'Review Ready' 'DEV Ready' 'DEV Not Ready'
  diff -u - <(grep -E '^\| (Critical|High|Medium|Low) ' "$ref") <<'ROWS'
| Critical | Critical | Critical | High |
| High | High | High | Medium |
| Medium | High | Medium | Low |
| Low | Medium | Low | Low |
ROWS
}

delivery() {
  stage flow-03-dev 'DEV Ready' 'DEV Deployed' 'DEV Deploy Failed' 'explicit approval'
  stage flow-04-dev-test 'DEV Deployed' 'PROD Ready' 'Not Ready' 'explicit approval'
  stage flow-05-prod 'PROD Ready' 'PROD: Success' 'Rolled Back' Failed 'Not Verified' 'explicit approval'
}

closure() {
  stage flow-06-prod-test 'PROD: Success' 'Audit: Passed' Failed 'Not Verified' 'Effect: Achieved' 'Partially Achieved' 'Not Achieved'
  stage flow-07-done 'DEV-only' 'DEV Deployed' 'skip 04' 'PROD Ready' 'mandatory goals' 'empty spool' 'task-page lint' Closed
}

hooks() {
  python3 tests/test_flow_gate.py
}

for check in review delivery closure hooks; do
  if [[ ${1:-$check} == "$check" ]]; then
    "$check"
    ran=yes
  fi
done
[[ ${ran:-} == yes ]]

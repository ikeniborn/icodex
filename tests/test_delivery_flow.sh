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
  grep -Fq "optimization tool" "$ref"
  grep -Fq "deterministic code" "$ref"
  grep -Fq "Never delegate review" "$ref"
  grep -Fq "mock selection" "$ref"
  grep -Fq "Verify every operator edit" "$ref"
  stage flow-01-task 'open PR/MR' 'Review Ready' 'Review Not Ready' 'operator tool' 'mock selection'
  stage flow-02-review 'Review Ready' 'DEV Ready' 'DEV Not Ready' 'never delegate code or test review'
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
  stage flow-05-prod 'separate release PR/MR' 'Never move an existing tag' 'PROD Ready' 'PROD: Success' 'Rolled Back' Failed 'Not Verified' 'explicit approval'
}

closure() {
  stage flow-06-prod-test 'PROD: Success' 'Audit: Passed' Failed 'Not Verified' 'Effect: Achieved' 'Partially Achieved' 'Not Achieved'
  stage flow-07-done 'DEV-only' 'DEV Deployed' 'skip 04' 'PROD Ready' 'mandatory goals' 'empty spool' 'task-page lint' Closed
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
  grep -Fq '$flow-07-done' README.md
}

for check in review delivery closure hooks routing usage; do
  if [[ ${1:-$check} == "$check" ]]; then
    "$check"
    ran=yes
  fi
done
[[ ${ran:-} == yes ]]

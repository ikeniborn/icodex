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

for check in review; do
  if [[ ${1:-$check} == "$check" ]]; then
    "$check"
    ran=yes
  fi
done
[[ ${ran:-} == yes ]]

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
  for term in "$@"; do grep -Fq -- "$term" "$file"; done
}

review() {
  grep -Fq "stage, attempt and operation" "$ref"
  grep -Fq "Lite" "$ref"
  grep -Fq "Full" "$ref"
  grep -Fq "unverified hypothesis" "$ref"
  grep -Fq "synchronization failure" "$ref"
  grep -Fq "without technical jargon" "$ref"
  grep -Fq "business passport" "$ref"
  grep -Fq "optimization tool" "$ref"
  grep -Fq "deterministic code" "$ref"
  grep -Fq "mock selection" "$ref"
  grep -Fq "Never delegate review" "$ref"
  grep -Fq "Атлас" "$ref"
  grep -Fq "Research Ready" "$ref"
  grep -Fq "Research Blocked" "$ref"
  grep -Fq "Anti-duplication preflight" "$ref"
  grep -Fq "active sibling" "$ref"
  grep -Fq "dev-*" "$ref"
  grep -Fq "git worktree list" "$ref"
  grep -Fq "GitLab" "$ref"
  grep -Fq "GitHub" "$ref"
  grep -Fq "iWiki" "$ref"
  grep -Fq "backlog_spool.py" "$ref"
  grep -Fq "pending_backlog.jsonl" "$ref"
  grep -Fq "GitLab/GitHub Wiki" "$ref"
  local research="$skills/flow-00-research/SKILL.md"
  for file in "$research" "$ref"; do
    grep -F 'iclaude-mcp' "$file" | grep -F 'iclaude_run' | grep -F 'router: true' | grep -F 'sandbox: "read-only"' | grep -Fq -- '--router'
    if grep -Eq 'gpt-6.3-astra|reasoning_effort|icodex_job_wait|thread_id' "$file"; then return 1; fi
  done
  if grep -Fq icodex-mcp "$research"; then return 1; fi
  grep -Fq "Verify every operator edit" "$ref"
  stage flow-00-research 'Атлас' 'read-only' 'anti-duplication preflight' 'active sibling chats/sessions' 'dev-*' 'git worktree list' 'GitLab' 'GitHub' 'sufficient useful set' 'Stop-budget' 'Fast-exit' 'compact dossier' 'iclaude_job_wait' 'session_id' 'Research Ready' 'Research Blocked' '$flow-01-task' 'task-page lint' 'without technical jargon'
  stage flow-01-task 'anti-duplication preflight' 'active sibling chats/sessions' 'dev-*' 'git worktree list' 'open PR/MR' 'Review Ready' 'Review Not Ready' 'git rev-list --left-right --count' 'Lifecycle: in-progress' 'rejected alternatives' 'deferred to DEV/PROD' 'operator tool' 'mock selection' 'without technical jargon'
  stage flow-02-review 'Review Ready' 'DEV Ready' 'DEV Not Ready' 'backport' 'push fixes' 'commit SHA' 'repeat full review' 'never delegate code or test review' 'preserved business intent'
  diff -u - <(grep -E '^\| (Critical|High|Medium|Low) ' "$ref") <<'ROWS'
| Critical | Critical | Critical | High |
| High | High | High | Medium |
| Medium | High | Medium | Low |
| Low | Medium | Low | Low |
ROWS
}

delivery() {
  stage flow-03-dev 'DEV Ready' 'PROD Ready' 'Not Ready' 'DEV-only' 'Closed' 'explicit approval' 'empty spool' 'task-page lint' 'never weaken criteria' 'sync failure' 'DEV business summary' 'business passport'
  stage flow-04-prod 'separate release PR/MR' 'Never move an existing tag' 'PROD Ready' 'PROD: Success' 'Rolled Back' Failed 'Not Verified' 'direct' 'backport' 'prod-deploy-only' 'iwiki-local' 'verified restored version' 'sync failure' 'Closed' 'explicit approval' 'business passport' 'launch business summary'
}

closure() {
  stage flow-05-audit 'PROD: Success (Audit Pending)' 'Audit: Passed' Failed 'Not Verified' 'Effect: Achieved' 'Partially Achieved' 'Not Achieved' 'mandatory goals' 'absence of logged errors' 'root causes' 'empty spool' 'task-page lint' 'iwiki-local' 'sync failure' Closed 'business passport' 'Actualize existing backlog' 'preserve foreign active statuses' 'backlog_spool.py' 'GitLab Wiki/Issues' 'GitHub Wiki/Issues' 'pending_backlog.jsonl' 'completion-pending' '--mark-synced'
  test -x "$skills/flow-05-audit/scripts/backlog_spool.py"
  python3 -B tests/test_flow_backlog_spool.py
  python3 - <<'PY'
from pathlib import Path
for name in ("flow-03-dev", "flow-04-prod", "flow-05-audit"):
    txt = Path(f".codex-isolated/skills/{name}/SKILL.md").read_text()
    sync = txt.rfind("GitHub/GitLab wiki")
    closed = txt.rfind("set Closed with lifecycle done")
    assert 0 < sync < closed, f"sync must precede Closed in {name}"
PY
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
  grep -Fq '$flow-00-research' README.md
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

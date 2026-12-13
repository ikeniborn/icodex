---
name: git-workflow
description: Standardized git workflow with Conventional Commits. Use when starting, resuming, reopening or closing any repository topic, cleaning up merged work, creating a feature branch, staging commits, opening a PR, or when user says "commit", "create branch", "open PR", "fix commit message". Enforces commit prefix (feat/fix/docs/...), branch naming, PR template.
user-invocable: false
# version: 2.2.0
# tags: git, commit, branch, conventional-commits, toon
---

# Git Workflow v2.2

## Subagent Routing

Agent: `repo-safety-reviewer`

Use a subagent when branch status, dirty-file scope, diff review, staged-file planning, commit-message drafting, or PR readiness needs isolated read-only analysis.

Stay in the main context for all mutating git commands: checkout, branch creation, add, commit, push, and PR creation.

Return summary:
- decision: `OK`, `needs_work`, or `uncertain`
- evidence: current branch, relevant changed files, staged files, validation commands, and commit-message rationale
- risks: wrong branch, protected branch, unrelated dirty files, untracked secrets, missing validation, or unclear base branch
- next_action: the smallest main-context action required

Stop rule: unrelated dirty files, wrong branch, untracked secrets, missing validation, or unclear base branch blocks mutation until resolved. Main context keeps all mutating git commands: checkout, branch creation, add, commit, push, and PR creation.

Стандартизированный git workflow с Conventional Commits.

## Когда использовать

- При создании ветки (Phase 1.5) [NEW]
- При commit (Phase 5A)
- При создании PR (Phase 5B)

## Режимы работы

git-workflow поддерживает 2 режима:

**Mode 1: create-branch** (PHASE 1.5)
- Input: verified root, topic and base from the task context
- Actions: verify the base → create the sibling worktree → enter it
- Output: {branch, worktree, base_tip, switched: true}

**Mode 2: commit-and-push** (PHASE 5A)
- Input: files, commit_message
- Actions: stage → commit → push
- Output: {commit_hash, files_committed, pushed}
- Assumption: Already on correct branch (created in PHASE 1.5)

---

## References

### Git Conventions

**Branch Naming:** Use only `dev-<topic>` from the global Branch Workflow.

**Commit Message Format:**
```
@shared:GIT-CONVENTIONS.md#conventional-commits-format
```

Structure:
```
{type}: {summary}

{body}

🤖 Generated with Claude Code

Co-Authored-By: Claude Sonnet 4.5 <noreply@anthropic.com>
```

**Full specification:** См. `@shared:GIT-CONVENTIONS.md` для:
- Все commit types (feat, fix, refactor, etc.)
- Breaking changes format
- 35+ reference примеров

### TOON Format

**TOON Support:**
```
@shared:TOON-REFERENCE.md
```

git-workflow генерирует TOON для `validation_checks[]` когда >= 5 элементов.

**Target array:** validation_checks (pre-commit validation results)
**Token savings:** 20-30% для 5+ checks
**Implementation:** См. `@shared:TOON-REFERENCE.md#pattern-1-simple-array-conversion`

---

## Git Commands

### Commit

```bash
git add {files}
git commit -m "{message}"
```

### Push

```bash
git push -u origin {branch_name}
```

---

## Mode 1: Start or resume a topic

Follow the global Branch Workflow before any topic work, including profile and intent creation.
Override Superpowers consent prompts, in-place fallbacks, local merges and early cleanup.
The parent performs all Git mutations.

1. Identify the primary checkout from the first entry of `git worktree list --porcelain`.
   Set `root` to its absolute path. Never derive it from a linked checkout's basename.
2. Resolve `topic` from the ledger. Verify the selected `base` and integration target against origin.
   Use the remote default for a single base. Resolve competing long-lived bases with the user.
3. For an active topic, match the ledger, worktree registration, expected path and symbolic HEAD.
   Check that its PR/MR has not merged. Resume the matching pair without creating another one.
4. For a merged topic, complete guarded cleanup first. Never reattach a retired pair.
5. For a new or reopened topic, run this Bash block with exported `root`, `base` and `topic`.
   Stop on collisions or errors. Never reset an existing branch or fall back to working in place.

<!-- topic-start -->
```bash
set -euo pipefail
[[ "$topic" =~ ^[a-z0-9]+(-[a-z0-9]+)*$ ]]
branch="dev-$topic"
path="$root-$branch"
cd "$root"
git check-ref-format "refs/heads/$base"
remote=$(git ls-remote --heads origin "refs/heads/$branch")
[[ -z "$remote" && ! -e "$path" && ! -L "$path" ]]
git fetch origin "refs/heads/$base:refs/remotes/origin/$base"
base_tip=$(git rev-parse --verify "refs/remotes/origin/$base^{commit}")
git worktree add --no-track -b "$branch" "$path" "$base_tip"
[[ "$(git -C "$path" symbolic-ref HEAD)" == "refs/heads/$branch" ]]
[[ "$(git -C "$path" rev-parse HEAD)" == "$base_tip" ]]
git worktree list --porcelain
```

Set the working directory for every subsequent command to the verified sibling path.
Return the branch, worktree path and base tip. Verify the pair again before staging or pushing.
Keep the branch and worktree while the PR/MR is open. Integrate only through the approved PR/MR target.

## Chain completion only

Skip this step for startup, intermediate commits, direct work and LoEn.
After result reconciliation, run this check before completing a chain task.
Use the verified topic worktree root and set `topic` to the canonical ledger topic.

```bash
python3 "$CODEX_HOME/hooks/chain-gate.py" --finish "$topic"
```

On any failure, stop completion.
Check the intent approval, accepted continuation and document links.
Run `check-chain result` on the intent for `execute` or the plan for `full`.
Retry the completion check after correcting the evidence.
Obtain separate approval for publication.

## Guarded cleanup

After confirmed merge, inspect the topic pair. Before closing any topic, repeat for the whole repository.
Take the union of these inventories, including local-only and remote-only names.
Use the primary checkout for Git administration after leaving any worktree scheduled for removal.

```bash
git -C "$root" for-each-ref --format='%(refname) %(objectname)' 'refs/heads/dev-*'
git -C "$root" ls-remote --heads origin 'refs/heads/dev-*'
git -C "$root" worktree list --porcelain
```

For each branch, check both sides independently. Never infer merge from a branch name, PR creation, closure or ancestry alone.

1. Query the host for a merged PR/MR with the same source repository, exact source branch and intended target.
   Verify the merged source commit against the candidate tip, including for squash and rebase merges.
   Use the source SHA recorded at merge. Never substitute the merge result SHA.
2. Exclude protected branches, the base, open requests and active topics, including a new generation of the same name.
   Confirm that origin has one push destination matching the reviewed repository.
   If evidence is unavailable, skip that candidate and report why. Continue checking other candidates.
3. Confirm exclusive ownership before local removal. Preserve primary, active, dirty, locked, detached or ambiguous worktrees.
   Check for ignored files and nested work before removal. Never force-remove or prune unrelated registrations.
4. Only after these checks, export `request_state=merged`, the verified `branch`, full `merged_tip`, `root`, `base` and `side` (`local` or `origin`).
   Run the following block once per eligible side from outside the retiring tree.
   Use the exact reviewed tip for deletion. Never retry a failed lease with a newer tip.

<!-- topic-retire -->
```bash
set -euo pipefail
[[ "$request_state" == merged && "$branch" == dev-?* && "$branch" != "$base" ]]
git check-ref-format "refs/heads/$branch"
[[ "$merged_tip" =~ ^([0-9a-f]{40}|[0-9a-f]{64})$ ]]
cd "$root"
ref="refs/heads/$branch"
case "$side" in
  origin)
    destinations=$(git remote get-url --push --all origin)
    [[ -n "$destinations" && "$destinations" != *$'\n'* ]]
    git push --force-with-lease="$ref:$merged_tip" origin ":$ref"
    ;;
  local)
    [[ "$(git show-ref --verify --hash "$ref")" == "$merged_tip" ]]
    path=$(git for-each-ref --format='%(worktreepath)' "$ref")
    if [[ -n "$path" ]]; then
      [[ "$path" == "$root-$branch" && ! -L "$path" ]]
      [[ "$(git -C "$path" symbolic-ref HEAD)" == "$ref" ]]
      changes=$(git -C "$path" status --porcelain --ignored --untracked-files=all --ignore-submodules=none)
      [[ -z "$changes" ]]
      git worktree remove "$path"
    fi
    remaining=$(git for-each-ref --format='%(worktreepath)' "$ref")
    [[ -z "$remaining" ]]
    git update-ref --no-deref -d "$ref" "$merged_tip"
    ;;
  *) exit 1 ;;
esac
```

Refresh the inventories after cleanup. Verify each removal and record retained items with reasons.
If a step fails, preserve remaining state. Reinspect the host and local state before resuming.
If only the branch remains, retry that side after fresh verification. Never delete a replacement branch.
Report incomplete inspection or failed eligible cleanup to `task-ledger` before closure.

## Mode 2: Commit & Push (PHASE 5A)

### Usage

Called after code execution and validation to commit and push changes.

Verify the Mode 1 worktree. Obtain publication approval before pushing or opening a PR/MR.

### Commands

```bash
# Verify we're on the correct branch
current_branch=$(git branch --show-current)
if [[ "$current_branch" != "$expected_branch" || "$(git rev-parse --show-toplevel)" != "$root-$expected_branch" ]]; then
  echo "ERROR: Expected branch $expected_branch, but on $current_branch"
  exit 1
fi

git add {files}
git commit -m "{message}"
git push -u origin {branch}
```

---

## Output Schema

```json
{
  "git_result": {
    "mode": "commit-and-push",
    "branch": "dev-add-calculate-total",
    "commit_hash": "abc123def",
    "commit_message": "feat: add calculate_total method",
    "files_committed": ["service.py"],
    "pushed": true,
    "remote": "origin",
    "validation_checks": [
      {
        "check_id": 1,
        "check_name": "Syntax validation",
        "command": "python -m py_compile service.py",
        "status": "passed",
        "duration_ms": 120,
        "details": "No syntax errors"
      }
    ],
    "toon": {
      "validation_checks_toon": "validation_checks[5]{...}:\n  ...",
      "token_savings": "23.5%"
    }
  }
}
```

**Fields:**
- `mode` - Execution mode: "create-branch" (PHASE 1.5) or "commit-and-push" (PHASE 5A)
- `branch` - Branch name (dev-<topic>)
- `commit_hash` - Short commit SHA (only for mode: commit-and-push)
- `commit_message` - Full commit message (Conventional Commits format, only for mode: commit-and-push)
- `files_committed` - Array of file paths (only for mode: commit-and-push)
- `pushed` - Boolean (whether pushed to remote, only for mode: commit-and-push)
- `remote` - Remote name (usually "origin", only for mode: commit-and-push)
- `validation_checks` - Array of pre-commit validation results (optional, only for mode: commit-and-push)
- `toon` - TOON optimization (optional, if validation_checks >= 5, only for mode: commit-and-push)
- `switched` - Boolean (whether switched to new branch, only for mode: create-branch)
- `base_branch` - Base branch name (only for mode: create-branch)
- `timestamp` - ISO 8601 timestamp (only for mode: create-branch)

---

## Task Summary

После push выводить enhanced summary.

**Template:** `@template:task-summary`

**Example:**
```
═══════════════════════════════════════════════════════════
                    ✅ ЗАДАЧА ЗАВЕРШЕНА
═══════════════════════════════════════════════════════════

СТАТУС: ✓ COMPLETED

СДЕЛАНО:
- Добавлен метод calculate_total в BudgetService
- Написаны unit-тесты для нового метода

ФАЙЛЫ:
- app/services/budget_service.py (modified)
- tests/test_budget_service.py (created)

GIT:
- Branch: dev-add-calculate-total
- Commit: abc123def
- Pushed: origin/dev-add-calculate-total

VALIDATION:
- 5/5 checks passed (syntax, tests, lint, types, security)
- Total duration: 1.32s

═══════════════════════════════════════════════════════════
```

---

## Safety Rules

```yaml
NEVER:
  - force push to main/master
  - commit secrets/credentials (.env, API keys, tokens)
  - use --no-verify (bypasses pre-commit hooks)
  - amend others' commits (only your own unpushed commits)
  - push directly to protected branches (always create PR)

ALWAYS:
  - check branch before commit (git branch --show-current)
  - verify files to commit (git status, git diff)
  - use conventional commit format (type: summary)
  - include co-author for AI-generated code
  - run validation checks before commit (if configured)
```

---

## Domain-Specific Examples

### Example 1: Feature Branch Workflow (Standard)

**Task:** Add user authentication endpoint

**Workflow:**

1. Start the topic with Mode 1. Verify the sibling worktree before editing.

2. **Make changes:**
- Create `app/api/auth.py` (login endpoint)
- Create `app/services/jwt_service.py` (JWT generation)
- Create `tests/test_auth.py` (unit tests)

3. **Commit:**
```bash
git add app/api/auth.py app/services/jwt_service.py tests/test_auth.py
git commit -m "feat(api): add user authentication endpoint

Implement JWT-based authentication with login endpoint.
Supports email/password credentials and returns access token.

🤖 Generated with Claude Code

Co-Authored-By: Claude Sonnet 4.5 <noreply@anthropic.com>"
```

4. **Push:**
```bash
git push -u origin dev-user-authentication
```

**Output:**
```json
{
  "git_result": {
    "branch": "dev-user-authentication",
    "commit_hash": "a1b2c3d",
    "commit_message": "feat(api): add user authentication endpoint",
    "files_committed": ["app/api/auth.py", "app/services/jwt_service.py", "tests/test_auth.py"],
    "pushed": true,
    "remote": "origin"
  }
}
```

---

### Example 2: Hotfix Workflow (Emergency Fix)

**Task:** Fix critical SQL injection vulnerability

**Workflow:**

1. Start the topic with Mode 1. Verify the sibling worktree before editing.

2. **Fix issue:**
- Edit `app/api/auth.py` (use parameterized query)

3. **Commit with issue reference:**
```bash
git add app/api/auth.py
git commit -m "fix(security): prevent SQL injection in auth endpoint

Replace string concatenation with parameterized query.
Fixes critical security vulnerability.

Fixes #456

🤖 Generated with Claude Code

Co-Authored-By: Claude Sonnet 4.5 <noreply@anthropic.com>"
```

4. **Push immediately:**
```bash
git push -u origin dev-sql-injection-auth
```

**Output:**
```json
{
  "git_result": {
    "branch": "dev-sql-injection-auth",
    "commit_hash": "d4e5f6g",
    "commit_message": "fix(security): prevent SQL injection in auth endpoint",
    "files_committed": ["app/api/auth.py"],
    "pushed": true,
    "remote": "origin",
    "validation_checks": [
      {"check_id": 1, "check_name": "Security scan", "command": "bandit -r .", "status": "passed", "duration_ms": 340, "details": "No issues found"}
    ]
  }
}
```

---

### Example 3: Multi-File Refactoring

**Task:** Extract validation logic to separate class

**Workflow:**

1. Start the topic with Mode 1. Verify the sibling worktree before editing.

2. **Make changes:**
- Create `app/validators/order_validator.py` (new validator class)
- Modify `app/services/order_service.py` (use new validator)
- Update `tests/test_order_service.py` (update tests)
- Delete `app/utils/validation.py` (old validation code)

3. **Commit:**
```bash
git add app/validators/order_validator.py app/services/order_service.py tests/test_order_service.py
git rm app/utils/validation.py
git commit -m "refactor: extract validation logic to OrderValidator class

Move validation code from OrderService to separate validator.
No functional changes, improves testability and maintainability.

🤖 Generated with Claude Code

Co-Authored-By: Claude Sonnet 4.5 <noreply@anthropic.com>"
```

4. **Push:**
```bash
git push -u origin dev-extract-order-validator
```

**Output:**
```json
{
  "git_result": {
    "branch": "dev-extract-order-validator",
    "commit_hash": "h7i8j9k",
    "commit_message": "refactor: extract validation logic to OrderValidator class",
    "files_committed": [
      "app/validators/order_validator.py",
      "app/services/order_service.py",
      "tests/test_order_service.py"
    ],
    "files_deleted": ["app/utils/validation.py"],
    "pushed": true,
    "remote": "origin"
  }
}
```

---

### Example 4: Breaking Change Workflow

**Task:** Change API response format (breaking change)

**Workflow:**

1. Start the topic with Mode 1. Verify the sibling worktree before editing.

2. **Make breaking changes:**
- Modify `app/api/transactions.py` (nested response structure)
- Update `docs/API.md` (document breaking change)
- Update `tests/test_api.py` (update tests)

3. **Commit with breaking change marker:**
```bash
git add app/api/transactions.py docs/API.md tests/test_api.py
git commit -m "feat(api)!: change transaction response format

Return transactions in nested structure for better clarity.

BREAKING CHANGE: Response format changed from flat array
to nested object with pagination metadata. Update clients
to access data via response.data instead of response directly.

Migration guide: docs/migration/v2-api.md

🤖 Generated with Claude Code

Co-Authored-By: Claude Sonnet 4.5 <noreply@anthropic.com>"
```

4. **Push:**
```bash
git push -u origin dev-api-response-v2
```

**Output:**
```json
{
  "git_result": {
    "branch": "dev-api-response-v2",
    "commit_hash": "k0l1m2n",
    "commit_message": "feat(api)!: change transaction response format",
    "files_committed": ["app/api/transactions.py", "docs/API.md", "tests/test_api.py"],
    "pushed": true,
    "remote": "origin",
    "breaking_change": true
  }
}
```

---

### Example 5: Commit with Pre-Commit Validation

**Task:** Add calculate_total method with comprehensive validation

**Workflow:**

1. Start the topic with Mode 1. Verify the sibling worktree before editing.

2. **Make changes:**
- Add method to `app/services/budget_service.py`
- Add tests to `tests/test_budget_service.py`

3. **Commit triggers pre-commit hooks:**
```bash
git add app/services/budget_service.py tests/test_budget_service.py
git commit -m "feat: add calculate_total method to BudgetService

Implement method to sum amounts from budget facts.
This enables total calculation for budget reports.

🤖 Generated with Claude Code

Co-Authored-By: Claude Sonnet 4.5 <noreply@anthropic.com>"

# Pre-commit hooks automatically run:
# ✓ Syntax validation (150ms)
# ✓ Unit tests (680ms)
# ✓ Code linting (420ms)
# ✓ Type checking (290ms)
# ✓ Security scan (510ms)
# ✓ Code coverage (720ms)
```

4. **Push:**
```bash
git push -u origin dev-calculate-total
```

**Output (with TOON optimization):**
```json
{
  "git_result": {
    "branch": "dev-calculate-total",
    "commit_hash": "n3o4p5q",
    "commit_message": "feat: add calculate_total method to BudgetService",
    "files_committed": ["app/services/budget_service.py", "tests/test_budget_service.py"],
    "pushed": true,
    "remote": "origin",
    "validation_checks": [
      {"check_id": 1, "check_name": "Syntax validation", "command": "python -m py_compile *.py", "status": "passed", "duration_ms": 150, "details": "All files valid"},
      {"check_id": 2, "check_name": "Unit tests", "command": "pytest tests/", "status": "passed", "duration_ms": 680, "details": "24 passed, 0 failed"},
      {"check_id": 3, "check_name": "Code linting", "command": "pylint *.py", "status": "passed", "duration_ms": 420, "details": "Score: 9.2/10"},
      {"check_id": 4, "check_name": "Type checking", "command": "mypy *.py", "status": "passed", "duration_ms": 290, "details": "No type errors"},
      {"check_id": 5, "check_name": "Security scan", "command": "bandit -r .", "status": "passed", "duration_ms": 510, "details": "No issues"},
      {"check_id": 6, "check_name": "Code coverage", "command": "pytest --cov=app tests/", "status": "passed", "duration_ms": 720, "details": "Coverage: 87%"}
    ],
    "toon": {
      "validation_checks_toon": "validation_checks[6]{check_id,check_name,command,status,duration_ms,details}:\n  1,Syntax validation,python -m py_compile *.py,passed,150,All files valid\n  2,Unit tests,pytest tests/,passed,680,24 passed 0 failed\n  3,Code linting,pylint *.py,passed,420,Score: 9.2/10\n  4,Type checking,mypy *.py,passed,290,No type errors\n  5,Security scan,bandit -r .,passed,510,No issues\n  6,Code coverage,pytest --cov=app tests/,passed,720,Coverage: 87%",
      "token_savings": "26.1%",
      "size_comparison": "JSON: 1580 tokens, TOON: 1168 tokens"
    }
  }
}
```

---

### Example 6: Documentation Update

**Task:** Update API documentation

**Workflow:**

1. Start the topic with Mode 1. Verify the sibling worktree before editing.

2. **Update documentation:**
- Edit `docs/API.md` (add new endpoint documentation)
- Edit `README.md` (update getting started guide)

3. **Commit:**
```bash
git add docs/API.md README.md
git commit -m "docs: add API documentation for transaction endpoints

Document all CRUD endpoints with request/response examples.
Add authentication requirements and error codes.

🤖 Generated with Claude Code

Co-Authored-By: Claude Sonnet 4.5 <noreply@anthropic.com>"
```

4. **Push:**
```bash
git push -u origin dev-api-endpoints
```

**Output:**
```json
{
  "git_result": {
    "branch": "dev-api-endpoints",
    "commit_hash": "q6r7s8t",
    "commit_message": "docs: add API documentation for transaction endpoints",
    "files_committed": ["docs/API.md", "README.md"],
    "pushed": true,
    "remote": "origin"
  }
}
```

---

### Example 7: Performance Optimization

**Task:** Optimize database queries

**Workflow:**

1. Start the topic with Mode 1. Verify the sibling worktree before editing.

2. **Make optimizations:**
- Modify `app/services/transaction_service.py` (add index hints)
- Modify `app/models/transaction.py` (add composite index)
- Update `tests/test_performance.py` (verify improvements)

3. **Commit:**
```bash
git add app/services/transaction_service.py app/models/transaction.py tests/test_performance.py
git commit -m "perf: optimize transaction query performance

Add composite index on (user_id, date) for faster filtering.
Add query hints to use index efficiently.

Reduces query time from 450ms to 85ms (81% improvement).

🤖 Generated with Claude Code

Co-Authored-By: Claude Sonnet 4.5 <noreply@anthropic.com>"
```

4. **Push:**
```bash
git push -u origin dev-optimize-queries
```

**Output:**
```json
{
  "git_result": {
    "branch": "dev-optimize-queries",
    "commit_hash": "t9u0v1w",
    "commit_message": "perf: optimize transaction query performance",
    "files_committed": [
      "app/services/transaction_service.py",
      "app/models/transaction.py",
      "tests/test_performance.py"
    ],
    "pushed": true,
    "remote": "origin"
  }
}
```

---

## Integration with Other Skills

### structured-planning

**Uses git field from task_plan:**
```json
{
  "task_plan": {
    "git": {
      "branch_name": "dev-transaction-filtering",
      "commit_type": "feat",
      "commit_summary": "add transaction filtering endpoint"
    }
  }
}
```

git-workflow executes:
1. Verify `git.branch_name` against the Mode 1 topic worktree
2. Generate commit message from `git.commit_type` + `git.commit_summary`
3. Add co-author footer automatically

### validation-framework

**validation_checks integration:**

validation-framework results → git-workflow.validation_checks[]

If pre-commit hooks enabled, git-workflow runs validation before commit and includes results in output.

### pr-automation

**git_result usage:**

git-workflow output → pr-automation input

pr-automation uses `git_result.branch` для creating PR from current branch to target branch.

---

## Best Practices

### DO

1. **Always verify branch** before committing (`git branch --show-current`)
2. **Review staged files** before commit (`git diff --staged`)
3. **Use meaningful commit messages** (explain "why", not "what")
4. **Include issue references** when fixing bugs (`Fixes #123`)
5. **Mark breaking changes** with `!` and `BREAKING CHANGE:` footer
6. **Run validation checks** before commit (if configured)
7. **Push after commit** to backup work to remote

### DON'T

1. **Skip commit message body** for non-trivial changes
2. **Use generic messages** ("fix bug", "update code")
3. **Commit secrets** (use .gitignore for sensitive files)
4. **Force push** to shared branches (main, develop)
5. **Bypass pre-commit hooks** (--no-verify) without good reason
6. **Amend commits** after pushing to shared branch
7. **Push directly** to protected branches (always create PR)

---

## Version History

### v2.2.0 (2026-01-25)

- Centralized git conventions → `@shared:GIT-CONVENTIONS.md`
- Centralized TOON support → `@shared:TOON-REFERENCE.md`
- Added 7 complete workflow examples (feature, hotfix, multi-file, breaking, validation, docs, perf)
- Reduced duplication: -95 lines (TOON секция удалена)
- Enhanced task summary template

### v2.1.0 (2026-01-23)

- TOON Format Support для validation_checks[]
- Pre-commit validation checks массив
- Token savings: 20-30% для 5+ checks

### v2.0.0

- Initial standardized workflow
- Conventional Commits integration
- Co-authored commits для AI code

---

**Author:** Claude Code Team
**License:** MIT
**Support:** См. @shared:GIT-CONVENTIONS.md для полной git спецификации

## Changelog

### 2.2.0 (2026-01-25)

- Централизация: Branch naming и commit format → @shared:GIT-CONVENTIONS.md
- Централизация: TOON support → @shared:TOON-REFERENCE.md
- Добавлено: 7 полных workflow примеров (feature, hotfix, multi-file, etc.)
- Сокращено: -95 строк дублированного контента

### 2.1.0 (2026-01-23)

- TOON Format Support для validation_checks[] (26% token savings)
- Pre-commit validation checks массив

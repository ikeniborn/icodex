---
review:
  intent_hash: a2e26bc0f83b8337
  last_run: 2026-12-12
  phases:
    structure: { status: passed }
    completeness: { status: passed }
    clarity: { status: passed }
    consistency: { status: passed }
    alignment: { status: passed }
  findings: []
workflow:
  route: chain
  continuation: execute
result_check:
  verdict: needs_work
  source: intent
  intent_hash: a2e26bc0f83b8337
  last_run: 2026-12-12
  reviewed: true
  docs_checked: true
---
# Intent: topic-worktree-lifecycle

**Date:** 2026-12-12
**Status:** approved

## Objective
Isolate every repository topic and remove merged development work without losing local changes.

## Desired Outcomes
- Each new topic starts automatically on a fresh `dev-<topic>` branch in a sibling worktree without a creation prompt.
- All topic work stays in that branch and worktree. Resuming an active topic returns to its verified pair.
- Integration occurs only through a pull request or merge request. Opening the request preserves the pair for review.
- Confirmed integration removes the eligible worktree and merged local and origin branches. Reopening the issue creates a fresh pair from the updated base.
- Closing any topic checks all local and origin `dev-*` branches and their worktrees, including branches present on only one side. It removes eligible merged branches and worktrees and reports retained items.

## Health Metrics
- Zero topic edits in the primary worktree or another topic's worktree.
- Zero lost local changes, unmerged tips or unrelated worktrees.
- Zero eligible merged branches or worktrees left after successful cleanup.

## Strategic Context
- Interacts with: global AGENTS.md, git-workflow, task-ledger and Superpowers worktree and finishing instructions.
- Priority trade-off: Preserve user work when evidence is incomplete, even if cleanup remains pending.

## Constraints
### Steering
- Keep the sibling path `../<project>-<branch>` relative to the primary checkout.
- Apply the rules through maintained icodex instructions and skills across workflow routes.
### Hard
- Never fall back to in-place work or direct integration.
- Require verified merge evidence for the current tip and intended target, including squash and rebase cases.
- Match each branch tip to the merged request's source commit in the same repository. Check local and remote tips independently.
- Delete a remote branch only on `origin`. Require the server to reject deletion if the verified tip changes.
- Preserve protected branches and branches used by open requests.
- Preserve dirty, locked, active and ambiguous worktrees. Never force-remove a worktree.

## Autonomy Zones
- Full autonomy: Create isolated topic pairs and inspect merge evidence.
- Guarded: Automatically remove only verified merged local and origin `dev-*` branches and their clean, inactive worktrees. Record each outcome.
- Proposal-first: Resolve ambiguous base selection and scope changes with the user.
- No autonomy: Discard unmerged work or bypass existing publication approvals.

## Stop Rules
- Halt if: Branch or worktree isolation cannot be verified.
- Escalate if: Conflicting ownership or missing merge evidence prevents safe cleanup. Continue independent checks.
- Done when: Isolated repository scenarios show all five outcomes, including an open request, a reopened issue and a mixed local and origin cleanup sweep and a concurrent push. All three metrics hold.

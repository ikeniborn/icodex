---
workflow:
  route: chain
  continuation: full
review:
  intent_hash: 6a0d98c75a5770e9
  last_run: 2026-12-13
  phases:
    structure: { status: passed }
    completeness: { status: passed }
    clarity: { status: passed }
    consistency: { status: passed }
    alignment: { status: passed }
  findings:
    - id: F-001
      phase: completeness
      severity: CRITICAL
      section: "Stop Rules"
      section_hash: fd5ff026ab61cc13
      fragment: "Done when both"
      text: "The completion criteria lacked the required Done when: marker."
      fix: "Use the canonical marker for both criteria."
      verdict: fixed
      verdict_at: 2026-12-13
---
# Intent: harness-plugin-task-modes

**Date:** 2026-12-13
**Status:** approved

## Objective

Give icodex and iclaude the same task rules. Remove redundant startup instructions that compete with the selected workflow.

## Desired Outcomes

- Both harnesses use direct by default for bounded work. Chain requires an accepted intent workflow and supports execute and full.
- Ordinary sessions omit global Superpowers workflow instructions. Planning guidance appears only for chain/full. Debugging, testing, verification and review remain available on demand.
- Without an active loop or an explicit LoEn request, LoEn stays off. A completed loop alone does not activate it.
- An explicit request can start a loop. On startup, an active loop automatically enables its checks without a confirmation prompt.
- Completing the loop restores ordinary task routing. Automatic activation grants no permission to execute a stage.

## Health Metrics

- Zero unsolicited planning or loop prompts in ordinary direct sessions across both harnesses.
- Zero missed active-loop scope violations under enforcement. Zero lost loop artifacts or history entries after restart.
- Zero bypassed chain approvals and zero duplicate task records for a resumed topic.

## Strategic Context

- Interacts with: both launchers, plugin settings, skills, hooks, task-ledger, git-workflow and existing loop workspaces.
- Priority trade-off: preserve task safeguards before reducing startup context.

## Constraints

### Steering

- Keep shared task rules in the harness. Load specialized instructions for the selected mode.
- Use the existing Git and task lifecycle rules for every mode.

### Hard

- Preserve each harness's existing loop format, user data and approval boundaries.
- Keep LoEn independent of the chain. Preserve explicit runtime controls and their enforcement levels.
- Do not let generic plugin instructions override the selected mode.

## Autonomy Zones

- Full autonomy: inspect sources and prepare isolated fixtures.
- Guarded: change scoped instructions and activation behavior with focused checks and regression evidence.
- Proposal-first: obtain approval for changes to explicit override semantics or workspace formats.
- No autonomy: do not discard loop history, bypass approvals or publish without authorization.

## Stop Rules

- Halt if a change loses loop state or bypasses a required check.
- Escalate if the active topic cannot be identified safely or explicit settings conflict with required protection.
- Done when: both harnesses demonstrate matching direct, chain/execute and chain/full routing and meet every health metric.
- Done when: both demonstrate inactive startup, explicit loop start, automatic protection on restart and ordinary routing after completion.

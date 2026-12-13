---
review:
  spec_hash: 18909af7e6ffe5ed
  last_run: 2026-12-13
  phases:
    structure: { status: passed }
    coverage: { status: passed }
    clarity: { status: passed }
    consistency: { status: passed }
  findings:
    - id: F-001
      phase: clarity
      severity: WARNING
      section: "R3. Defer LoEn instructions and preserve checks"
      section_hash: 44ba0bb5cc9a6c03
      fragment: "Resolve explicit start and pending final evidence before the inactive check."
      text: "An inactive status could skip the closing evidence check."
      fix: "Resolve pending closure first and verify failure behavior."
      verdict: fixed
      verdict_at: 2026-12-13
    - id: F-002
      phase: clarity
      severity: WARNING
      section: "Verification and recovery"
      section_hash: 4224f9c81c865aa8
      fragment: "Missing resources or a user-owned name collision"
      text: "The acceptance matrix omitted negative checks for approvals and skill availability."
      fix: "Add rejected transitions, missing resources and name collisions."
      verdict: fixed
      verdict_at: 2026-12-13
chain:
  intent: docs/superpowers/intents/2026-12-13-harness-plugin-task-modes-intent.md
---
# Task modes and plugin activation in icodex and iclaude

This design applies to both repositories. The [approved intent](../intents/2026-12-13-harness-plugin-task-modes-intent.md) defines the outcomes. Its body hash is `6a0d98c75a5770e9`.

## R1. Select the workflow once

Keep the common rules in the maintained AGENTS.md and CLAUDE.md templates. Keep a short mode selector there. Load the selected procedure only after routing. Preserve the existing topic, task-ledger, worktree, permission and verification rules.

| Task | Procedure | Evidence required before completion |
|---|---|---|
| Bounded work | Use direct by default. | Record scoped evidence on the task page. |
| Accepted chain with execute | Work from the checked and approved intent. | Check the result against the intent. |
| Accepted chain with full | Review the design and plan before execution. | Check the result against the plan. |
| Explicit or resumed LoEn work | Use the native loop procedure. | Preserve native checkpoints and mirror milestones to the same task page. |

Preserve chain selection and continuation approvals. Align both fix-intent handoffs with the accepted continuation. An active loop enables its protections independently of any request to advance a stage. Do not select a new loop from task complexity.

## R2. Expose selected Superpowers skills

Disable global Superpowers activation, including its startup instructions. Keep local skill entry points with short descriptions. Load the upstream procedure only on an eligible invocation. Preserve native skill events for the chain gate. Do not rely on reading a Markdown file alone in iclaude.

| Availability | Skills |
|---|---|
| Direct and both chain continuations, on demand | systematic-debugging, test-driven-development, verification-before-completion, requesting-code-review, receiving-code-review |
| Full after the relevant upstream gate | brainstorming, writing-plans, executing-plans |
| Full with authorized delegation | subagent-driven-development, dispatching-parallel-agents |
| Excluded from harness-managed exposure | using-superpowers, using-git-worktrees, finishing-a-development-branch and unselected skills |

Keep the harness in charge of routing, Git and approvals when upstream instructions name excluded skills. Do not load Superpowers automatically during a loop.

In icodex, use the pinned cache and replace unconditional linking in lib/plugin/superpowers.sh. Remove stale links only when their targets identify an earlier harness-managed installation. Preserve user files and unrelated links. Report a collision before relying on the affected skill.

In iclaude, disable the global Superpowers plugin entry in the managed settings. Keep the marketplace available. Supply the selected skill resources through the isolated skill store independently of global plugin activation. Package the selected resources and their required references at installation or update time. Keep the upstream version and license with those resources. Verify availability on a clean installation without a pre-existing plugin cache. Preserve user-owned settings. Report missing resources at the affected operation. Never silently enable the complete plugin.

## R3. Defer LoEn instructions and preserve checks

Provide a minimal entry point for explicit loop start. Resolve the matching harness's plugin root and load its native loop-start procedure and assets on request. Expose subsequent loop procedures through the same resource resolution. Preserve the distinct approvals in the two native procedures.

Register a small harness hook dispatcher at launch. Keep the global plugin disabled to avoid duplicate handlers. Use each native hook manifest as the source of event matchers for pre-tool guards, post-tool audit and stop evidence. Resolve explicit start and pending final evidence before the inactive check. For an ordinary event with no applicable loop, return without loading loop procedures or running their guards.

For an explicit start, use a harness-owned bootstrap command that identifies the requested topic and worktree. Validate the topic and apply the native bootstrap rules before creating artifacts. Keep the exception limited to native setup operations. Reject unrelated changes during bootstrap. Re-evaluate the workspace on subsequent events so protection starts in the same session. Do not depend on reloading the host plugin catalog or changing the parent process environment from a child process.

| Workspace state | Required behavior |
|---|---|
| Absent or completed only | Leave LoEn inactive. Keep the explicit entry point available. |
| Valid active topic | Enable native checks automatically at startup and on subsequent events. Do not launch a stage. |
| Transition to completion | Keep the closing topic available to the final evidence check even when its status has just changed. Release protection only after that check succeeds. Resume ordinary routing when the loop closes. |
| Ambiguous or unreadable active state | Stop dependent mutations. Report the affected workspace and request resolution. Preserve the files. |

Resolve state relative to the relevant worktree. Respect the native artifact root. In icodex, validate the current loop policy and topic. In iclaude, resolve the current topic file and verify its policy status. If the native lookup searches topic directories, require an unambiguous active selection. A pointer alone cannot prove activity.

Distinguish an unset control from explicit off. Preserve explicit advisory, enforce and strict behavior. For automatic activation without an explicit level, use the native hook default of advisory in icodex and enforce in iclaude. If explicit off conflicts with required loop protection, stop affected work and surface the conflict. Do not change the setting or advance the loop.

## R4. Check results at Git completion

Move the result check from the excluded finishing skill to the completion step of git-workflow. Invoke the validator explicitly at that step. Loading git-workflow alone cannot distinguish startup from completion. Reuse chain-gate validation for the exact topic and accepted continuation. Require an OK result and a matching current body hash on the intent for execute or the plan for full. Reject missing, stale, failed or mismatched evidence before finishing. Report the required check-chain result action.

Keep topic creation, intermediate commits, direct work and LoEn independent of this chain completion check. Preserve all earlier chain transitions. A successful check grants no publication permission.

## Verification and recovery

Run the following checks separately in both harnesses. Use isolated homes and real launcher paths. Capture the effective catalog, loaded instructions, hook outcomes and task records. Compare global instruction bytes before and after under equivalent settings. Report the measured change separately from skill availability.

| Requirement | Passing observation |
|---|---|
| R1 | A bounded request produces no planning or loop prompt. Execute skips spec and plan. Full requires approval of both. Reject attempts to skip approval in either continuation. Resuming the topic uses one ledger record. |
| R2 | Fresh and upgraded homes omit global plugin instructions. Selected skills resolve on demand. Missing resources or a user-owned name collision stop the affected skill without enabling the plugin or overwriting files. Direct cannot initiate full planning. Unauthorized delegation is refused. Repeated launch preserves user files and settings. |
| R3 | Start a loop from an ordinary session. Verify checks before the first protected edit without a restart. Restart during the loop. Verify no prompts or stage execution, no duplicate hook actions and no lost artifacts or history. |
| R3 | Exercise absent, completed, ambiguous and unreadable state. Verify that final evidence runs once during closure and that a failed check prevents release. Test explicit controls, including off with an active loop. Under enforce and strict, block every out-of-scope edit. Under advisory, observe the warning. Verify ordinary routing after closure. |
| R4 | Exercise both result sources with valid, missing, stale, failed and other-topic evidence. Only matching valid results permit chain completion. Check that topic startup still works. |

If a host cannot deliver a required event, stop the affected operation and report the gap. Do not substitute an unprotected loop or a mandatory restart. Restore only harness-managed settings and links during rollback. Preserve loop data, history, task records and unrelated user configuration.

## Acceptance (from intent)

- Both harnesses use direct by default for bounded work. Chain requires an accepted intent workflow and supports execute and full.
- Ordinary sessions omit global Superpowers workflow instructions. Planning guidance appears only for chain/full. Debugging, testing, verification and review remain available on demand.
- Without an active loop or an explicit LoEn request, LoEn stays off. A completed loop alone does not activate it.
- An explicit request can start a loop. On startup, an active loop automatically enables its checks without a confirmation prompt.
- Completing the loop restores ordinary task routing. Automatic activation grants no permission to execute a stage.
- Done when: both harnesses demonstrate matching direct, chain/execute and chain/full routing and meet every health metric.
- Done when: both demonstrate inactive startup, explicit loop start, automatic protection on restart and ordinary routing after completion.
